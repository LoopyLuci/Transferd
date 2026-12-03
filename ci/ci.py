#!/usr/bin/env python3
"""Local CI for Transferd: the checks the GitHub workflow runs, the desktop app's tests, and preflight checks,
all run on this machine. See docs/LOCAL_CI.md for the stages, the profiles and the git hooks.

  python ci/ci.py                        run the full profile
  python ci/ci.py run --profile prepush  the checks before a push
  python ci/ci.py run --only clippy,test rerun chosen stages (their dependencies run too)
  python ci/ci.py check [--staged]       preflight only; --staged also checks what is about to be committed
  python ci/ci.py list                   the stages, their profiles and dependencies
  python ci/ci.py last                   the summary of the last run
  python ci/ci.py hooks install|uninstall|status

Exit codes: 0 the run passed (warnings allowed), 1 a stage failed or was blocked, 2 misuse or a broken definition.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from checks import (
    Finding,
    core_checkout,
    eol_entries,
    eol_findings,
    git,
    git_bash,
    hooks_findings,
    lockfile_findings,
    staged_findings,
    tool_findings,
)
from engine import (
    BLOCKED,
    FAIL,
    PASS,
    SKIP,
    WARN,
    ConfigError,
    Context,
    Pipeline,
    Record,
    Result,
    Stage,
    Step,
    now_iso,
    overall,
    run_steps,
    save_report,
)

ROOT = Path(__file__).resolve().parent.parent
PROFILES = ("precommit", "prepush", "full", "nightly")
CI_RUSTFLAGS: Tuple[Tuple[str, str], ...] = (("RUSTFLAGS", "-D warnings"),)  # the same as the GitHub workflow
STALE_LOCK_SECONDS = 6 * 3600


def default_jobs() -> int:
    return max(1, min(4, os.cpu_count() or 2))


def base_env() -> dict:
    env = dict(os.environ)
    env.update(
        {
            "CARGO_TERM_COLOR": "never",
            "CARGO_TERM_PROGRESS_WHEN": "never",
            "PYTHONUTF8": "1",
            "CI_LOCAL": "1",
        }
    )
    return env


def cargo(*args: str, env: Tuple[Tuple[str, str], ...] = (), timeout: Optional[float] = None) -> Step:
    return Step(("cargo", *args), env=env, timeout=timeout)


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def interop_env(ctx: Context) -> Tuple[Tuple[str, str], ...]:
    """The reference binaries the Python and TypeScript interop tests and the GUI tests need."""
    return (
        ("TRANSFERD_INTEROP_PEER", str(ctx.exe("target/debug/examples/interop_peer"))),
        ("TRANSFERD_RELAYD", str(ctx.exe("target/debug/relayd"))),
    )


def findings_result(ctx: Context, stage: str, findings: Sequence[Finding]) -> Result:
    for finding in findings:
        text = f"{finding.level.upper()}: {finding.message}"
        if finding.fix:
            text += f"\n    fix: {finding.fix}"
        ctx.note(stage, text)
    if not findings:
        ctx.note(stage, "no findings")
    errors = [f for f in findings if f.level == "error"]
    where = f" (log: {Context.log_name(stage)})"
    if errors:
        shown = "; ".join(f.message for f in errors[:2])
        more = f" (+{len(errors) - 2} more)" if len(errors) > 2 else ""
        return Result(FAIL, shown + more + where)
    warnings = [f for f in findings if f.level == "warning"]
    if warnings:
        return Result(WARN, "; ".join(w.message for w in warnings[:2]))
    return Result(PASS, "all checks clear")


def fingerprint(*parts: object) -> str:
    """A stamp for an install: changes when any file or version it depends on changes."""
    digest = hashlib.sha256()
    for part in parts:
        if isinstance(part, Path):
            digest.update(part.read_bytes())
        else:
            digest.update(str(part).encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


# The python stage builds its virtual environment with Python 3.11, the version CI pins. On Windows, Python 3.13 hangs
# in tests/test_overlay.py::test_a_session_runs_over_real_sockets_after_the_handshake (a known issue, not diagnosed yet);
# the suite passes on 3.11.
PYTHON_STAGE_VERSION = "3.11"


def python_stage_interpreter() -> Optional[Tuple[str, ...]]:
    """The command for a Python 3.11: the Windows launcher's 3.11, or whichever python on the PATH is 3.11."""
    for command in (("py", "-3.11"), ("python3.11",), ("python3",), ("python",)):
        try:
            done = subprocess.run(
                [*command, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0 and done.stdout.strip() == PYTHON_STAGE_VERSION:
            return command
    return None


def venv_version(venv: Path) -> Optional[str]:
    """The Python version a virtual environment was created with, from its pyvenv.cfg."""
    cfg = venv / "pyvenv.cfg"
    if not cfg.exists():
        return None
    for line in cfg.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() in ("version_info", "version"):
            return value.strip()
    return None


def ensure_venv(
    ctx: Context,
    stage: str,
    venv: Path,
    source: Path,
    requirement: str,
    interpreter: Optional[Sequence[str]] = None,
    version: Optional[str] = None,
) -> Optional[Result]:
    """Create the stage's virtual environment and install `requirement` into it, only when its stamp is stale.

    With `version`, an environment built with another Python is rebuilt, so the stage runs on the version it pins."""
    python = venv_python(venv)
    if version is not None and python.exists():
        if not (venv_version(venv) or "").startswith(version + "."):
            shutil.rmtree(venv)
    if not python.exists():
        command = tuple(interpreter) if interpreter else (sys.executable,)
        if ctx.run(stage, Step((*command, "-m", "venv", str(venv)), timeout=300)) != 0:
            return Result(FAIL, f"could not create the virtual environment in {venv} (log: {Context.log_name(stage)})")
    stamp_value = fingerprint(source, sys.version, requirement)
    stamp = venv / ".ci-stamp"
    if stamp.exists() and stamp.read_text(encoding="utf-8") == stamp_value:
        ctx.note(stage, "dependencies are up to date; the install is skipped")
        return None
    install = Step((str(python), "-m", "pip", "install", "--quiet", "-e", requirement), timeout=900)
    if ctx.run(stage, install) != 0:
        return Result(FAIL, f"pip install -e {requirement} failed (log: {Context.log_name(stage)})")
    stamp.write_text(stamp_value, encoding="utf-8")
    return None


# ----- the stages -------------------------------------------------------------------------------------


def _preflight(ctx: Context) -> Result:
    findings: List[Finding] = []
    findings += tool_findings()
    findings += lockfile_findings(ctx.root)
    findings += eol_findings(eol_entries(ctx.root))
    findings += hooks_findings(ctx.root)
    if ctx.profile == "precommit":
        findings += staged_findings(ctx.root)
    return findings_result(ctx, "preflight", findings)


def _fmt(ctx: Context) -> Result:
    result = run_steps(ctx, "fmt", [cargo("fmt", "--all", "--", "--check")], "every file is rustfmt-clean")
    if result.status == FAIL:
        return Result(FAIL, f"files are not rustfmt-clean (log: {Context.log_name('fmt')})")
    return result


def _clippy(ctx: Context) -> Result:
    step = cargo("clippy", "--workspace", "--all-features", "--", "-D", "warnings", env=CI_RUSTFLAGS)
    return run_steps(ctx, "clippy", [step], "no warnings")


def _test(ctx: Context) -> Result:
    step = cargo("test", "--workspace", "--all-features", env=CI_RUSTFLAGS, timeout=3600)
    return run_steps(ctx, "test", [step], "every Rust test passed")


def _interop_bins(ctx: Context) -> Result:
    return run_steps(
        ctx,
        "interop-bins",
        [
            cargo("build", "-p", "transferd-overlay", "--example", "interop_peer", env=CI_RUSTFLAGS),
            cargo("build", "-p", "relayd", "--bin", "relayd", env=CI_RUSTFLAGS),
        ],
        "interop_peer and relayd are built",
    )


def _relay_build(ctx: Context) -> Result:
    step = cargo("build", "--release", "-p", "relayd", "-p", "transferd-relay", "-p", "transferd-cat", env=CI_RUSTFLAGS)
    return run_steps(ctx, "relay-build", [step], "release relay binaries are built")


def _python(ctx: Context) -> Result:
    interpreter = python_stage_interpreter()
    if interpreter is None:
        return Result(FAIL, "the python stage needs Python 3.11: install it, and make `py -3.11` or `python3.11` available")
    venv = ctx.root / "target" / "ci" / "venv-python"
    failure = ensure_venv(
        ctx,
        "python",
        venv,
        ctx.root / "python" / "pyproject.toml",
        "python[test]",
        interpreter=interpreter,
        version=PYTHON_STAGE_VERSION,
    )
    if failure is not None:
        return failure
    step = Step((str(venv_python(venv)), "-m", "pytest", "python/tests", "-q"), env=interop_env(ctx), timeout=1200)
    return run_steps(ctx, "python", [step], "pytest passed, including interop")


def _typescript(ctx: Context) -> Result:
    node, npm = shutil.which("node"), shutil.which("npm")
    if node is None or npm is None:
        return Result(SKIP, "needs Node.js 20 or newer with npm (CI uses 22)")
    typescript = ctx.root / "typescript"
    lock = typescript / "package-lock.json"
    stamp_value = fingerprint(lock, subprocess.run([node, "--version"], capture_output=True, text=True).stdout)
    stamp = typescript / "node_modules" / ".ci-stamp"
    if not (stamp.exists() and stamp.read_text(encoding="utf-8") == stamp_value):
        result = run_steps(ctx, "typescript", [Step((npm, "--prefix", "typescript", "ci"), timeout=900)])
        if result.status == FAIL:
            return result
        stamp.write_text(stamp_value, encoding="utf-8")
    else:
        ctx.note("typescript", "dependencies are up to date; npm ci is skipped")
    step = Step((npm, "--prefix", "typescript", "test"), env=interop_env(ctx), timeout=900)
    return run_steps(ctx, "typescript", [step], "node tests passed, including interop")


def _gui(ctx: Context) -> Result:
    gui = ctx.root / "gui"
    python = venv_python(gui / ".venv")
    if not python.exists():
        return Result(SKIP, "no GUI virtual environment: create it as gui/README.md describes")
    env = (("TRANSFERD_RELAYD", str(ctx.exe("target/debug/relayd"))),)
    return run_steps(
        ctx,
        "gui",
        [
            Step((str(python), "-m", "pytest", "tests", "-q"), cwd="gui", env=env, timeout=1800),
            Step((str(python), "-m", "pyflakes", "transferd_gui", "tests", "run.py"), cwd="gui", timeout=300),
        ],
        "desktop app tests and pyflakes passed",
    )


def _audit(ctx: Context) -> Result:
    if shutil.which("cargo-audit") is None:
        return Result(SKIP, "cargo-audit is not installed: cargo install cargo-audit --locked")
    return run_steps(ctx, "audit", [Step(("cargo", "audit"), timeout=900)], "no vulnerabilities (warnings allowed)")


def _core_sync(ctx: Context) -> Result:
    checkout = core_checkout(ctx.root)
    if checkout is None:
        return Result(SKIP, "no TransferDaemon checkout beside this one (set TRANSFERD_CORE_CHECKOUT)")
    bash = git_bash()
    if bash is None:
        return Result(SKIP, "no bash found; Git for Windows provides one")
    step = Step((bash, "scripts/sync-core.sh", checkout.as_posix(), "--check"), timeout=300)
    result = run_steps(ctx, "core-sync", [step], "core files match TransferDaemon")
    if result.status == FAIL:
        # The script's own hint names the wrong direction when run from here. The copy goes from Transferd
        # into TransferDaemon, so the command runs in the TransferDaemon checkout, pointing at this one.
        return Result(
            FAIL,
            f"core files differ from TransferDaemon (log: {Context.log_name('core-sync')}); fix: run "
            f"scripts/sync-core.sh {ctx.root.as_posix()} inside {checkout.as_posix()}",
        )
    return result


def _selftest(ctx: Context) -> Result:
    step = Step((sys.executable, "-m", "unittest", "discover", "-s", "ci/tests", "-q"), timeout=300)
    return run_steps(ctx, "selftest", [step], "the pipeline's own tests passed")


def _fuzz(ctx: Context) -> Result:
    if shutil.which("cargo-fuzz") is None:
        return Result(SKIP, "cargo-fuzz is not installed: cargo install cargo-fuzz --locked")
    listing = subprocess.run(["rustup", "toolchain", "list"], capture_output=True, text=True, check=False).stdout
    if "nightly" not in listing:
        return Result(SKIP, "no nightly toolchain: rustup toolchain install nightly")
    step = cargo("+nightly", "fuzz", "run", "fuzz_relay_protocol", "--", "-max_total_time=120", timeout=900)
    return run_steps(ctx, "fuzz", [step], "fuzz smoke passed")


def build_stages(*, strict_fmt: bool = False) -> List[Stage]:
    """Declaration order is the order in which the cargo lane runs stages that are ready at the same time."""
    everything = ("prepush", "full", "nightly")
    return [
        Stage("preflight", "tools, lockfile, line endings, staged changes", _preflight,
              profiles=("precommit", *everything)),
        Stage("fmt", "rustfmt check", _fmt, needs=("preflight",), lane="cargo",
              profiles=everything, informational=not strict_fmt),
        Stage("clippy", "clippy, warnings are errors", _clippy, needs=("preflight",), lane="cargo",
              profiles=everything),
        Stage("test", "cargo test, whole workspace", _test, needs=("clippy",), lane="cargo", profiles=everything),
        Stage("interop-bins", "build interop_peer and relayd", _interop_bins, needs=("test",), lane="cargo",
              profiles=everything),
        Stage("relay-build", "release relay binaries", _relay_build, needs=("test",), lane="cargo",
              profiles=("full", "nightly")),
        Stage("python", "Python tests, including interop", _python, needs=("interop-bins",),
              profiles=everything),
        Stage("typescript", "TypeScript tests, including interop", _typescript, needs=("interop-bins",),
              profiles=("full", "nightly")),
        Stage("gui", "desktop app tests and pyflakes", _gui, needs=("interop-bins",), profiles=("full", "nightly")),
        Stage("audit", "cargo audit", _audit, needs=("preflight",), profiles=("full", "nightly")),
        Stage("core-sync", "core files match TransferDaemon", _core_sync, needs=("preflight",),
              profiles=("full", "nightly")),
        Stage("selftest", "tests of this pipeline", _selftest, profiles=("precommit", *everything)),
        Stage("fuzz", "fuzz smoke on the nightly toolchain", _fuzz, needs=("test",), lane="cargo",
              profiles=("nightly",)),
    ]


# ----- running ----------------------------------------------------------------------------------------


class RunLock:
    """One run at a time: a hook and a manual run must not both drive cargo. A lock older than
    STALE_LOCK_SECONDS is taken over, since its run cannot still be going."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> "RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            age = time.time() - self.path.stat().st_mtime
            if age < STALE_LOCK_SECONDS:
                raise RuntimeError(
                    f"another run is in progress ({self.path}, {age / 60:.0f} min old). "
                    "If no run is going, delete that file."
                )
        self.path.write_text(f"{os.getpid()} {now_iso()}\n", encoding="utf-8")
        return self

    def __exit__(self, *exc: object) -> None:
        self.path.unlink(missing_ok=True)


def new_run_id() -> str:
    _code, sha = git(ROOT, "rev-parse", "--short", "HEAD")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{sha.strip() or 'nogit'}"


def repo_state() -> dict:
    _code, commit = git(ROOT, "rev-parse", "HEAD")
    _code, branch = git(ROOT, "rev-parse", "--abbrev-ref", "HEAD")
    _code, status = git(ROOT, "status", "--porcelain")
    return {
        "commit": commit.strip() or None,
        "branch": branch.strip() or None,
        "dirty": bool(status.strip()),
    }


def execute(
    pipeline: Pipeline,
    selected: Sequence[Stage],
    label: str,
    *,
    jobs: int,
    fail_fast: bool,
    extra: dict,
) -> int:
    run_id = new_run_id()
    run_dir = ROOT / "target" / "ci" / "runs" / run_id
    ctx = Context(ROOT, run_dir, label, base_env())
    names = [stage.name for stage in selected]
    print(f"Transferd local CI  profile={label}  run={run_id}")
    print(f"stages ({len(names)}): {', '.join(names)}   jobs={jobs}")
    meta = {
        "run_id": run_id,
        "profile": label,
        "started": now_iso(),
        "jobs": jobs,
        "fail_fast": fail_fast,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "stages": names,
        **repo_state(),
        **extra,
    }
    began = time.monotonic()
    with RunLock(ROOT / "target" / "ci" / "run.lock"):
        records = pipeline.run(selected, ctx, jobs=jobs, fail_fast=fail_fast)
    wall = time.monotonic() - began
    meta["finished"] = now_iso()
    meta["wall_seconds"] = round(wall, 1)
    report = save_report(ROOT, run_dir, meta, records)
    print_summary(records, wall, report)
    return 1 if overall(records) == FAIL else 0


def print_summary(records: Sequence[Record], wall: float, report: Path) -> None:
    print()
    print(f"{'stage':<14}{'status':<9}{'time':>8}  detail")
    for record in records:
        print(f"{record.name:<14}{record.status.upper():<9}{record.seconds:>7.1f}s  {record.detail}")
    verdict = overall(records).upper()
    failed = [r.name for r in records if r.status in (FAIL, BLOCKED)]
    tail = f"  failed: {', '.join(failed)}" if failed else ""
    print(f"\nResult: {verdict}  in {wall:.1f}s{tail}")
    try:
        shown = report.relative_to(ROOT)
    except ValueError:
        shown = report
    print(f"report: {shown}")


def cmd_run(args: argparse.Namespace) -> int:
    pipeline = Pipeline(build_stages(strict_fmt=args.strict_fmt))
    if args.only:
        selected = pipeline.select(only=args.only)
        label = "custom"
    else:
        label = args.profile or "full"
        selected = pipeline.select(profile=label)
    return execute(pipeline, selected, label, jobs=args.jobs, fail_fast=args.fail_fast, extra={})


def cmd_check(args: argparse.Namespace) -> int:
    label = "precommit" if args.staged else "custom"
    pipeline = Pipeline(build_stages())
    selected = pipeline.select(only=["preflight"])
    return execute(pipeline, selected, label, jobs=1, fail_fast=True, extra={"check_only": True})


def cmd_list(_args: argparse.Namespace) -> int:
    stages = build_stages()
    print(f"{'stage':<13}{'lane':<7}{'profiles':<40}{'needs':<16}title")
    for stage in stages:
        print(
            f"{stage.name:<13}{(stage.lane or '-'):<7}{','.join(stage.profiles):<40}"
            f"{(','.join(stage.needs) or '-'):<16}{stage.title}"
        )
    return 0


def cmd_last(_args: argparse.Namespace) -> int:
    path = ROOT / "target" / "ci" / "latest.json"
    if not path.exists():
        print("no runs yet: python ci/ci.py run")
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    meta = data.get("meta", {})
    print(f"{meta.get('run_id')}  profile={meta.get('profile')}  commit={str(meta.get('commit'))[:10]}  "
          f"{data.get('status', '?').upper()}")
    for stage in data.get("stages", []):
        print(f"  {stage['status'].upper():<8}{stage['name']:<14}{stage['seconds']:>7.1f}s  {stage['detail']}")
    return 1 if data.get("status") == FAIL else 0


def cmd_hooks(args: argparse.Namespace) -> int:
    hooks = ROOT / ".githooks"
    if args.action == "install":
        if not (hooks / "pre-commit").is_file():
            print("error: .githooks/pre-commit is missing", file=sys.stderr)
            return 2
        for name in ("pre-commit", "pre-push"):
            path = hooks / name
            if path.is_file():
                os.chmod(path, 0o755)
        subprocess.run(["git", "config", "core.hooksPath", ".githooks"], cwd=ROOT, check=True)
        print("hooks installed: pre-commit runs the precommit profile, pre-push runs prepush.")
        print("bypass once with: git commit --no-verify   /   git push --no-verify")
        return 0
    if args.action == "uninstall":
        subprocess.run(["git", "config", "--unset", "core.hooksPath"], cwd=ROOT, check=False)
        print("hooks removed: git runs no pipeline hooks now.")
        return 0
    _code, value = git(ROOT, "config", "--get", "core.hooksPath")
    print(f"core.hooksPath = {value.strip() or '(not set)'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ci.py", description="Local CI for Transferd.")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the stages of a profile, or the stages named with --only")
    group = run.add_mutually_exclusive_group()
    group.add_argument("--profile", choices=PROFILES, help="default: full")
    group.add_argument("--only", type=lambda text: [name for name in text.split(",") if name], metavar="STAGES")
    run.add_argument("--jobs", type=int, default=default_jobs(), help="stages that may run at once")
    run.add_argument("--fail-fast", action="store_true", help="stop starting stages after the first failure")
    run.add_argument("--strict-fmt", action="store_true", help="fail on rustfmt differences (CI only warns)")

    check = sub.add_parser("check", help="preflight checks only")
    check.add_argument("--staged", action="store_true", help="also check what is staged for the next commit")

    sub.add_parser("list", help="show the stages")
    sub.add_parser("last", help="show the last run")
    hooks = sub.add_parser("hooks", help="install, remove or show the git hooks")
    hooks.add_argument("action", choices=["install", "uninstall", "status"])
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0].startswith("-"):
        arguments = ["run", *arguments]
    args = build_parser().parse_args(arguments)
    handlers = {"run": cmd_run, "check": cmd_check, "list": cmd_list, "last": cmd_last, "hooks": cmd_hooks}
    try:
        return handlers[args.command](args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
