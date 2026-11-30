"""Preflight checks: the tools the pipeline needs, the lockfile, line endings, and what is being committed.

Every check returns Finding values and takes what it inspects as arguments, so the tests can feed it
text and fake command results without touching git or the toolchain.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

MIN_PYTHON = (3, 11)
MIN_NODE = 20
BIG_FILE_BYTES = 5 * 1024 * 1024
ALLOW_MARK = "ci:allow-secret"
CRLF_OK_SUFFIXES = (".ps1", ".bat", ".cmd")

# Written so that this file does not match its own patterns: each one needs more than the text shown here.
SECRET_PATTERNS = {
    "private key": re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY"),
    "AWS access key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    "Slack token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
}

EOL_LINE = re.compile(r"^i/(\S+)\s+w/(\S+)\s+attr/.*?\t(.+)$")


@dataclass(frozen=True)
class Finding:
    level: str  # "error" fails the stage; "warning" is reported and the stage still passes
    message: str
    fix: str = ""


# The variables that point git at one repository. A git hook sets them to the repository it runs for, so a temporary
# repository created with them inherits that repository and can rewrite its config.
_REPOSITORY_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
)


def clean_git_env() -> dict:
    """The environment for git that finds its repository from the working directory, as in a shell."""
    return {k: v for k, v in os.environ.items() if k not in _REPOSITORY_VARIABLES}


def git(root: Path, *args: str) -> Tuple[int, str]:
    """Run git in the repository and return its exit code and standard output."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=root,
            env=clean_git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return 127, ""
    return done.returncode, done.stdout


# ----- the toolchain ----------------------------------------------------------------------------------


def _node_major(node: str) -> Optional[int]:
    try:
        text = subprocess.run([node, "--version"], capture_output=True, text=True, check=False).stdout
        return int(text.strip().lstrip("v").split(".")[0])
    except (OSError, ValueError):
        return None


def _rustup_components() -> Optional[str]:
    try:
        done = subprocess.run(
            ["rustup", "component", "list", "--installed"], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        return None
    return done.stdout if done.returncode == 0 else None


def tool_findings(
    which: Callable[[str], Optional[str]] = shutil.which,
    components: Callable[[], Optional[str]] = _rustup_components,
    node_major: Callable[[str], Optional[int]] = _node_major,
) -> List[Finding]:
    found: List[Finding] = []
    for exe in ("git", "cargo", "rustc"):
        if which(exe) is None:
            found.append(Finding("error", f"{exe} is not on PATH", "install it and open a new terminal"))
    if sys.version_info < MIN_PYTHON:
        found.append(
            Finding(
                "error",
                f"Python {sys.version_info.major}.{sys.version_info.minor} is too old; {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is needed",
                "run the pipeline with a newer Python",
            )
        )
    node = which("node")
    if node is None:
        found.append(
            Finding(
                "warning",
                "Node.js is not on PATH, so the typescript stage is skipped",
                "install Node.js 22, the version CI uses",
            )
        )
    else:
        major = node_major(node)
        if major is not None and major < MIN_NODE:
            found.append(
                Finding("warning", f"Node.js {major} is older than {MIN_NODE}", "install Node.js 22")
            )
    if which("cargo-audit") is None:
        found.append(
            Finding(
                "warning",
                "cargo-audit is not installed, so the audit stage is skipped",
                "cargo install cargo-audit --locked",
            )
        )
    listing = components()
    if listing is None:
        found.append(Finding("warning", "rustup is not available, so clippy and rustfmt cannot be checked"))
    else:
        installed = [line.split(" ")[0] for line in listing.splitlines()]
        if not any(name.startswith("clippy") for name in installed):
            found.append(Finding("error", "the clippy component is not installed", "rustup component add clippy"))
        if not any(name.startswith("rustfmt") for name in installed):
            found.append(Finding("warning", "the rustfmt component is not installed", "rustup component add rustfmt"))
    return found


# ----- the lockfile -----------------------------------------------------------------------------------


def lockfile_findings(root: Path, run: Callable = subprocess.run) -> List[Finding]:
    """Cargo must be able to use Cargo.lock as it is: `--locked` fails when the lock would need to change."""
    if not (root / "Cargo.lock").exists():
        return [Finding("error", "Cargo.lock is missing", "run cargo generate-lockfile and commit it")]
    try:
        done = run(
            ["cargo", "metadata", "--locked", "--format-version", "1"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return []  # cargo itself is reported by tool_findings
    if done.returncode != 0:
        lines = (done.stderr or "").strip().splitlines()
        reason = lines[-1] if lines else "cargo metadata --locked failed"
        return [
            Finding(
                "error",
                f"Cargo.lock does not match the manifests: {reason}",
                "run cargo metadata --format-version 1 >/dev/null, review the Cargo.lock change, and commit it",
            )
        ]
    return []


# ----- line endings -----------------------------------------------------------------------------------


def parse_eol(output: str) -> List[Tuple[str, str, str]]:
    """Entries of `git ls-files --eol`: (path, line endings in the index, line endings in the working tree)."""
    entries = []
    for line in output.splitlines():
        match = EOL_LINE.match(line)
        if match:
            entries.append((match.group(3), match.group(1), match.group(2)))
    return entries


def is_script(path: str) -> bool:
    return path.endswith(".sh") or path.startswith(".githooks/")


def eol_findings(entries: Sequence[Tuple[str, str, str]]) -> List[Finding]:
    found: List[Finding] = []
    for path, index_eol, worktree_eol in entries:
        if index_eol == "crlf" and not path.endswith(CRLF_OK_SUFFIXES):
            found.append(
                Finding("error", f"{path} is committed with CRLF line endings", f"git add --renormalize {path}")
            )
        if is_script(path) and worktree_eol == "crlf":
            found.append(
                Finding(
                    "error",
                    f"{path} has CRLF line endings in the working tree, which sh cannot run",
                    f"git checkout -- {path}",
                )
            )
    return found


def eol_entries(root: Path) -> List[Tuple[str, str, str]]:
    code, out = git(root, "ls-files", "--eol")
    return parse_eol(out) if code == 0 else []


# ----- git hooks --------------------------------------------------------------------------------------


def hooks_findings(root: Path) -> List[Finding]:
    _code, out = git(root, "config", "--get", "core.hooksPath")
    if out.strip() == ".githooks":
        return []
    return [
        Finding(
            "warning",
            "git hooks are not installed, so commits and pushes are not checked here",
            "python ci/ci.py hooks install",
        )
    ]


# ----- what is being committed ------------------------------------------------------------------------


def secret_findings(diff: str) -> List[Finding]:
    """Scan the added lines of a diff (git diff -U0) for credentials. A line with ALLOW_MARK is exempt."""
    found: List[Finding] = []
    path = "?"
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        text = line[1:]
        if ALLOW_MARK in text:
            continue
        for label, pattern in SECRET_PATTERNS.items():
            if pattern.search(text):
                found.append(
                    Finding(
                        "error",
                        f"{label} added to {path}",
                        f"remove it, or if it is a test fixture, mark that line with {ALLOW_MARK}",
                    )
                )
    return found


def staged_findings(root: Path, limit: int = BIG_FILE_BYTES) -> List[Finding]:
    found: List[Finding] = []
    code, text = git(root, "diff", "--cached", "--check")
    if code != 0:
        first = "; ".join(text.strip().splitlines()[:3]) or "whitespace problems or conflict markers"
        found.append(Finding("error", f"staged changes have problems: {first}", "fix the lines git lists"))
    _code, diff = git(root, "diff", "--cached", "-U0", "--no-color")
    found += secret_findings(diff)
    _code, names = git(root, "diff", "--cached", "--name-only", "--diff-filter=AM", "-z")
    for name in filter(None, names.split("\0")):
        path = root / name
        if path.is_file() and path.stat().st_size > limit:
            megabytes = path.stat().st_size / (1024 * 1024)
            found.append(
                Finding(
                    "error",
                    f"{name} is {megabytes:.1f} MB and staged",
                    "keep build output out of git: git rm --cached it, then add it to .gitignore",
                )
            )
    return found


def core_checkout(root: Path) -> Optional[Path]:
    """The TransferDaemon checkout that shares the core files: $TRANSFERD_CORE_CHECKOUT, or the sibling folder."""
    configured = os.environ.get("TRANSFERD_CORE_CHECKOUT")
    candidate = Path(configured) if configured else root.parent / "TransferDaemon"
    return candidate if (candidate / "core.manifest").is_file() else None


def git_bash(which: Callable[[str], Optional[str]] = shutil.which, windows: bool = os.name == "nt") -> Optional[str]:
    """A bash that runs the POSIX scripts. On Windows it is the bash of the Git for Windows install that provides
    `git`, found by walking up from git.exe. The WSL launcher in System32 is never used."""
    if not windows:
        return which("bash")
    git_exe = which("git")
    if git_exe is None:
        return None
    for ancestor in Path(git_exe).resolve().parents[:4]:
        for relative in ("bin/bash.exe", "usr/bin/bash.exe"):
            candidate = ancestor / relative
            if candidate.is_file():
                return str(candidate)
    return None
