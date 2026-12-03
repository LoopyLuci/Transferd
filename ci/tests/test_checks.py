"""Tests of the preflight checks, fed with text and fake command results. Two use a real git repository."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks import (  # noqa: E402
    clean_git_env,
    eol_findings,
    git_bash,
    hooks_findings,
    is_script,
    lockfile_findings,
    parse_eol,
    secret_findings,
    staged_findings,
    tool_findings,
)

# Built from pieces so that this file holds no complete credential header or token.
KEY_HEADER = "-----BEGIN " + "RSA PRIVATE KEY-----"
GITHUB_TOKEN = "ghp_" + "a" * 36


def messages(findings):
    return [f.message for f in findings]


class EndOfLine(unittest.TestCase):
    def test_the_eol_listing_is_parsed_into_index_and_working_tree(self):
        out = "i/lf       w/lf       attr/text eol=lf\tCargo.toml\ni/crlf     w/crlf     attr/\tscripts/old.sh\n"
        self.assertEqual(parse_eol(out), [("Cargo.toml", "lf", "lf"), ("scripts/old.sh", "crlf", "crlf")])

    def test_committed_crlf_is_an_error_except_for_windows_scripts(self):
        entries = [("a.py", "crlf", "lf"), ("b.ps1", "crlf", "crlf"), ("ok.rs", "lf", "lf")]
        found = eol_findings(entries)
        self.assertEqual(len(found), 1)
        self.assertIn("a.py is committed with CRLF", found[0].message)

    def test_a_shell_script_or_hook_with_crlf_on_disk_is_an_error(self):
        entries = [("scripts/x.sh", "lf", "crlf"), (".githooks/pre-commit", "lf", "crlf"), ("README.md", "lf", "crlf")]
        found = eol_findings(entries)
        self.assertEqual(len(found), 2)
        self.assertTrue(all("sh cannot run" in f.message for f in found))

    def test_is_script_covers_shell_files_and_hooks_only(self):
        self.assertTrue(is_script("scripts/a.sh"))
        self.assertTrue(is_script(".githooks/pre-push"))
        self.assertFalse(is_script("crates/a.rs"))


class Secrets(unittest.TestCase):
    def diff(self, *lines):
        return "\n".join(["+++ b/config/settings.txt", "@@ -0,0 +1 @@", *lines]) + "\n"

    def test_a_private_key_header_added_to_a_file_is_an_error(self):
        found = secret_findings(self.diff("+" + KEY_HEADER))
        self.assertEqual(len(found), 1)
        self.assertIn("private key added to config/settings.txt", found[0].message)

    def test_removed_lines_are_not_scanned(self):
        self.assertEqual(secret_findings("+++ b/x.txt\n-" + KEY_HEADER + "\n"), [])

    def test_a_marked_line_is_exempt_as_a_test_fixture(self):
        diff = "+++ b/tests/fixture.py\n+" + KEY_HEADER + "  # ci:allow-secret\n"
        self.assertEqual(secret_findings(diff), [])

    def test_a_github_token_is_an_error(self):
        self.assertEqual(len(secret_findings(self.diff("+token = " + GITHUB_TOKEN))), 1)

    def test_an_ordinary_line_is_clean(self):
        self.assertEqual(secret_findings(self.diff("+def f(): return 1")), [])


class Tools(unittest.TestCase):
    ALL = {"cargo", "rustc", "git", "node", "cargo-audit"}

    def which(self, missing=()):
        present = self.ALL - set(missing)
        return lambda name: f"/usr/bin/{name}" if name in present else None

    def run_tools(self, missing=(), components="clippy-x86_64-pc-windows-msvc\nrustfmt-x86_64-pc-windows-msvc\n", node=22):
        return tool_findings(
            which=self.which(missing),
            components=lambda: components,
            node_major=lambda _node: node,
        )

    def test_everything_present_has_no_findings(self):
        self.assertEqual(self.run_tools(), [])

    def test_missing_cargo_is_an_error(self):
        found = self.run_tools(missing=("cargo",))
        self.assertTrue(any(f.level == "error" and "cargo is not on PATH" in f.message for f in found))

    def test_missing_clippy_is_an_error_and_missing_rustfmt_is_a_warning(self):
        found = self.run_tools(components="rustfmt-x86_64-pc-windows-msvc\n")
        self.assertTrue(any(f.level == "error" and "clippy" in f.message for f in found))
        found = self.run_tools(components="clippy-x86_64-pc-windows-msvc\n")
        self.assertTrue(any(f.level == "warning" and "rustfmt" in f.message for f in found))

    def test_an_old_node_and_a_missing_cargo_audit_are_warnings(self):
        found = self.run_tools(node=18, missing=("cargo-audit",))
        self.assertTrue(any(f.level == "warning" and "older than 20" in f.message for f in found))
        self.assertTrue(any(f.level == "warning" and "cargo-audit" in f.message for f in found))
        self.assertFalse(any(f.level == "error" for f in found))


class Lockfile(unittest.TestCase):
    def fake_run(self, code, stderr=""):
        return lambda *a, **k: subprocess.CompletedProcess(args=a, returncode=code, stdout="", stderr=stderr)

    def repo_with_lock(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "Cargo.lock").write_text("version = 4\n", encoding="utf-8")
        return root

    def test_a_lock_that_matches_the_manifests_passes(self):
        self.assertEqual(lockfile_findings(self.repo_with_lock(), run=self.fake_run(0)), [])

    def test_a_stale_lock_is_an_error_with_the_reason(self):
        found = lockfile_findings(self.repo_with_lock(), run=self.fake_run(101, "error: the lock file needs to be updated"))
        self.assertEqual(len(found), 1)
        self.assertIn("does not match the manifests", found[0].message)
        self.assertIn("needs to be updated", found[0].message)

    def test_a_missing_lock_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = lockfile_findings(Path(tmp), run=self.fake_run(0))
        self.assertIn("Cargo.lock is missing", found[0].message)

    def test_a_missing_cargo_is_left_to_the_tool_check(self):
        def not_found(*a, **k):
            raise FileNotFoundError("cargo")

        self.assertEqual(lockfile_findings(self.repo_with_lock(), run=not_found), [])


class Hooks(unittest.TestCase):
    def test_a_configured_hooks_path_passes(self):
        with mock.patch("checks.git", return_value=(0, ".githooks\n")):
            self.assertEqual(hooks_findings(Path(".")), [])

    def test_unset_hooks_are_a_warning_with_the_command(self):
        with mock.patch("checks.git", return_value=(1, "")):
            found = hooks_findings(Path("."))
        self.assertEqual(found[0].level, "warning")
        self.assertIn("hooks install", found[0].fix)


class GitBash(unittest.TestCase):
    def install(self, *, git_under_mingw=True, bash_at_root=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name) / "Git"
        git_dir = base / "mingw64" / "bin" if git_under_mingw else base / "cmd"
        git_dir.mkdir(parents=True)
        (git_dir / "git.exe").write_bytes(b"")
        if bash_at_root:
            (base / "bin").mkdir()
            (base / "bin" / "bash.exe").write_bytes(b"")
        return base, str(git_dir / "git.exe")

    def test_the_bash_of_the_git_that_is_found_is_used(self):
        base, git_exe = self.install(git_under_mingw=True)
        found = git_bash(which=lambda name: git_exe, windows=True)
        self.assertEqual(Path(found).resolve(), (base / "bin" / "bash.exe").resolve())

    def test_without_a_git_there_is_no_bash(self):
        self.assertIsNone(git_bash(which=lambda name: None, windows=True))

    def test_off_windows_bash_comes_from_the_path(self):
        self.assertEqual(git_bash(which=lambda name: "/usr/bin/bash", windows=False), "/usr/bin/bash")


@unittest.skipUnless(shutil.which("git"), "git is needed for the staged-change checks")
class StagedChanges(unittest.TestCase):
    def repo(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=clean_git_env())
        return root

    def test_a_staged_key_and_trailing_whitespace_are_found(self):
        root = self.repo()
        (root / "keys.txt").write_text(KEY_HEADER + "\n", encoding="utf-8")
        (root / "notes.txt").write_text("trailing   \n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=clean_git_env())
        found = messages(staged_findings(root))
        self.assertTrue(any("private key added to keys.txt" in m for m in found), found)
        self.assertTrue(any("staged changes have problems" in m for m in found), found)

    def test_a_large_staged_file_is_an_error(self):
        root = self.repo()
        (root / "big.bin").write_bytes(b"x" * 2048)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=clean_git_env())
        found = staged_findings(root, limit=1024)
        self.assertTrue(any("big.bin" in m and "staged" in m for m in messages(found)))

    def test_a_clean_stage_has_no_findings(self):
        root = self.repo()
        (root / "ok.txt").write_text("plain text\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=clean_git_env())
        self.assertEqual(staged_findings(root), [])


if __name__ == "__main__":
    unittest.main()
