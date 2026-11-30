"""Tests of the stage definitions, the profiles, the git hooks, the run lock, and the finding summaries.

The parity tests keep the local stages in step with .github/workflows/core-ci.yml: when a command changes
there, these tests fail until the local stage is changed too.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ci as pipeline_cli  # noqa: E402
from ci import CI_RUSTFLAGS, PROFILES, RunLock, build_stages, fingerprint, findings_result  # noqa: E402
from checks import Finding  # noqa: E402
from engine import FAIL, PASS, WARN, Context, Pipeline  # noqa: E402

ROOT = pipeline_cli.ROOT


def names(profile):
    return {stage.name for stage in Pipeline(build_stages()).select(profile=profile)}


class Stages(unittest.TestCase):
    def test_the_stage_definitions_form_a_valid_pipeline(self):
        Pipeline(build_stages())  # raises on duplicates, unknown dependencies or cycles

    def test_every_profile_selects_something(self):
        for profile in PROFILES:
            self.assertTrue(names(profile), profile)

    def test_precommit_runs_only_the_fast_checks(self):
        self.assertEqual(names("precommit"), {"preflight", "selftest"})

    def test_prepush_runs_the_workflow_checks_for_rust_and_python_without_the_slow_ones(self):
        selected = names("prepush")
        self.assertTrue({"preflight", "fmt", "clippy", "test", "interop-bins", "python", "selftest"} <= selected)
        self.assertFalse({"gui", "typescript", "relay-build", "audit", "fuzz"} & selected)

    def test_full_covers_the_workflow_the_app_and_the_audit(self):
        selected = names("full")
        required = {"preflight", "fmt", "clippy", "test", "interop-bins", "relay-build", "python", "typescript",
                    "gui", "audit", "core-sync", "selftest"}
        self.assertTrue(required <= selected, required - selected)
        self.assertNotIn("fuzz", selected)

    def test_nightly_adds_the_fuzz_smoke_to_full(self):
        self.assertTrue(names("full") < names("nightly"))
        self.assertIn("fuzz", names("nightly"))

    def test_the_cargo_stages_share_one_lane(self):
        lanes = {stage.name: stage.lane for stage in build_stages()}
        for name in ("fmt", "clippy", "test", "interop-bins", "relay-build", "fuzz"):
            self.assertEqual(lanes[name], "cargo", name)
        self.assertEqual(lanes["python"], "")

    def test_the_rust_stages_deny_warnings_as_the_workflow_does(self):
        self.assertEqual(CI_RUSTFLAGS, (("RUSTFLAGS", "-D warnings"),))

    def test_fmt_only_warns_unless_strict(self):
        fmt = next(s for s in build_stages() if s.name == "fmt")
        strict = next(s for s in build_stages(strict_fmt=True) if s.name == "fmt")
        self.assertTrue(fmt.informational)
        self.assertFalse(strict.informational)


class WorkflowParity(unittest.TestCase):
    """The local clippy and test commands are the ones the GitHub workflow runs."""

    def setUp(self):
        self.workflow = (ROOT / ".github" / "workflows" / "core-ci.yml").read_text(encoding="utf-8")

    def test_clippy_is_the_same_command(self):
        self.assertIn("cargo clippy --workspace --all-features -- -D warnings", self.workflow)

    def test_tests_are_the_same_command(self):
        self.assertIn("cargo test --workspace --all-features", self.workflow)

    def test_the_relay_build_is_the_same_command(self):
        self.assertIn("cargo build --release -p relayd -p transferd-relay -p transferd-cat", self.workflow)

    def test_the_interop_binaries_are_built_as_the_workflow_builds_them(self):
        self.assertIn("cargo build -p transferd-overlay --example interop_peer", self.workflow)
        self.assertIn("cargo build -p relayd --bin relayd", self.workflow)


class Hooks(unittest.TestCase):
    def read(self, name):
        return (ROOT / ".githooks" / name).read_bytes().decode("utf-8")

    def test_pre_commit_runs_the_precommit_profile(self):
        self.assertIn("ci/ci.py run --profile precommit", self.read("pre-commit"))

    def test_pre_push_runs_the_prepush_profile(self):
        self.assertIn("ci/ci.py run --profile prepush", self.read("pre-push"))

    def test_hooks_use_lf_line_endings_so_sh_can_run_them(self):
        for name in ("pre-commit", "pre-push"):
            self.assertNotIn("\r", self.read(name), name)


class Findings(unittest.TestCase):
    def context(self, tmp):
        return Context(Path(tmp), Path(tmp) / "run", "test", dict(os.environ))

    def test_errors_fail_the_stage_and_point_at_its_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self.context(tmp)
            result = findings_result(ctx, "preflight", [Finding("error", "x is bad", "fix it")])
            self.assertEqual(result.status, FAIL)
            self.assertIn("logs/preflight.log", result.detail)
            self.assertIn("fix: fix it", ctx.logfile("preflight").read_text(encoding="utf-8"))

    def test_warnings_pass_with_a_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = findings_result(self.context(tmp), "preflight", [Finding("warning", "soft")])
            self.assertEqual(result.status, WARN)

    def test_no_findings_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(findings_result(self.context(tmp), "preflight", []).status, PASS)


class Locking(unittest.TestCase):
    def test_a_second_run_is_refused_while_the_first_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.lock"
            with RunLock(path):
                with self.assertRaisesRegex(RuntimeError, "another run is in progress"):
                    with RunLock(path):
                        pass
            self.assertFalse(path.exists())

    def test_a_stale_lock_is_taken_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.lock"
            path.write_text("1 old\n", encoding="utf-8")
            old = time.time() - 7 * 3600
            os.utime(path, (old, old))
            with RunLock(path):
                self.assertTrue(path.exists())


class Fingerprints(unittest.TestCase):
    def test_a_fingerprint_changes_when_the_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock.json"
            path.write_text("one", encoding="utf-8")
            first = fingerprint(path, "3.11")
            self.assertEqual(first, fingerprint(path, "3.11"))
            path.write_text("two", encoding="utf-8")
            self.assertNotEqual(first, fingerprint(path, "3.11"))
            self.assertNotEqual(first, fingerprint(path, "3.12"))


if __name__ == "__main__":
    unittest.main()
