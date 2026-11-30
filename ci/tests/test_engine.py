"""Tests of the engine: order, lanes, keep-going, fail-fast, failures in a stage, processes, and reports."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import engine  # noqa: E402
from engine import (  # noqa: E402
    BLOCKED,
    FAIL,
    PASS,
    SKIP,
    WARN,
    ConfigError,
    Context,
    Pipeline,
    Result,
    Stage,
    Step,
    overall,
    run_steps,
    save_report,
)


def ok(_ctx):
    return Result(PASS, "fine")


def bad(_ctx):
    return Result(FAIL, "broken")


class Workspace:
    """A temporary repository root and run folder for one test."""

    def __enter__(self):
        self._dir = tempfile.TemporaryDirectory()
        base = Path(self._dir.name)
        self.root = base / "repo"
        self.root.mkdir()
        self.run_dir = base / "runs" / "1"
        return Context(self.root, self.run_dir, "test", dict(os.environ))

    def __exit__(self, *exc):
        self._dir.cleanup()


def quiet(_line):
    pass


class PipelineShape(unittest.TestCase):
    def test_duplicate_stage_names_are_refused(self):
        with self.assertRaisesRegex(ConfigError, "defined twice"):
            Pipeline([Stage("a", "", ok), Stage("a", "", ok)])

    def test_unknown_dependency_is_refused(self):
        with self.assertRaisesRegex(ConfigError, "not defined"):
            Pipeline([Stage("a", "", ok, needs=("missing",))])

    def test_a_cycle_is_refused_with_its_path(self):
        with self.assertRaisesRegex(ConfigError, "a -> b -> a"):
            Pipeline([Stage("a", "", ok, needs=("b",)), Stage("b", "", ok, needs=("a",))])

    def test_selecting_a_profile_also_selects_what_it_needs(self):
        pipeline = Pipeline(
            [
                Stage("base", "", ok, profiles=()),
                Stage("mid", "", ok, needs=("base",), profiles=()),
                Stage("top", "", ok, needs=("mid",), profiles=("p",)),
                Stage("other", "", ok, profiles=("p",)),
            ]
        )
        names = [s.name for s in pipeline.select(profile="p")]
        self.assertEqual(names, ["base", "mid", "top", "other"])

    def test_naming_stages_selects_their_dependencies(self):
        pipeline = Pipeline([Stage("base", "", ok), Stage("top", "", ok, needs=("base",)), Stage("x", "", ok)])
        self.assertEqual([s.name for s in pipeline.select(only=["top"])], ["base", "top"])

    def test_unknown_names_and_empty_profiles_are_refused(self):
        pipeline = Pipeline([Stage("a", "", ok, profiles=("p",))])
        with self.assertRaisesRegex(ConfigError, "unknown stage"):
            pipeline.select(only=["nope"])
        with self.assertRaisesRegex(ConfigError, "no stage belongs"):
            pipeline.select(profile="empty")


class PipelineRuns(unittest.TestCase):
    def test_a_stage_runs_after_what_it_needs(self):
        order = []
        lock = threading.Lock()

        def record(name):
            def body(_ctx):
                with lock:
                    order.append(name)
                return Result(PASS)

            return body

        pipeline = Pipeline(
            [
                Stage("first", "", record("first")),
                Stage("second", "", record("second"), needs=("first",)),
                Stage("third", "", record("third"), needs=("second",)),
            ]
        )
        with Workspace() as ctx:
            pipeline.run(pipeline.select(profile=None, only=["third"]), ctx, jobs=4, fail_fast=False, emit=quiet)
        self.assertEqual(order, ["first", "second", "third"])

    def test_failure_blocks_dependents_but_independent_stages_still_run(self):
        pipeline = Pipeline(
            [
                Stage("broken", "", bad),
                Stage("after", "", ok, needs=("broken",)),
                Stage("unrelated", "", ok),
            ]
        )
        with Workspace() as ctx:
            records = pipeline.run(pipeline.select(only=["after", "unrelated"]), ctx, jobs=1, fail_fast=False, emit=quiet)
        status = {r.name: r.status for r in records}
        self.assertEqual(status["after"], BLOCKED)
        self.assertEqual(status["unrelated"], PASS)

    def test_fail_fast_stops_stages_that_have_not_started(self):
        pipeline = Pipeline([Stage("broken", "", bad), Stage("later", "", ok)])
        with Workspace() as ctx:
            records = pipeline.run(pipeline.select(only=["broken", "later"]), ctx, jobs=1, fail_fast=True, emit=quiet)
        status = {r.name: r.status for r in records}
        self.assertEqual(status, {"broken": FAIL, "later": BLOCKED})

    def test_a_skipped_dependency_skips_its_dependents(self):
        pipeline = Pipeline([Stage("absent", "", lambda _c: Result(SKIP, "no tool")), Stage("user", "", ok, needs=("absent",))])
        with Workspace() as ctx:
            records = pipeline.run(pipeline.select(only=["user"]), ctx, jobs=2, fail_fast=False, emit=quiet)
        self.assertEqual({r.name: r.status for r in records}, {"absent": SKIP, "user": SKIP})

    def test_an_informational_failure_is_a_warning_and_does_not_fail_the_run(self):
        pipeline = Pipeline([Stage("fmt", "", bad, informational=True)])
        with Workspace() as ctx:
            records = pipeline.run(pipeline.select(only=["fmt"]), ctx, jobs=1, fail_fast=False, emit=quiet)
        self.assertEqual(records[0].status, WARN)
        self.assertEqual(overall(records), WARN)

    def test_a_stage_that_raises_fails_alone(self):
        def explode(_ctx):
            raise RuntimeError("boom")

        pipeline = Pipeline([Stage("explode", "", explode), Stage("fine", "", ok)])
        with Workspace() as ctx:
            records = pipeline.run(pipeline.select(only=["explode", "fine"]), ctx, jobs=2, fail_fast=False, emit=quiet)
        status = {r.name: r for r in records}
        self.assertEqual(status["explode"].status, FAIL)
        self.assertIn("boom", status["explode"].detail)
        self.assertEqual(status["fine"].status, PASS)

    def test_stages_in_one_lane_never_overlap_and_other_stages_do(self):
        active = {"lane": 0, "lane_max": 0, "all": 0, "all_max": 0}
        guard = threading.Lock()

        def body(lane):
            def run(_ctx):
                with guard:
                    active["all"] += 1
                    active["all_max"] = max(active["all_max"], active["all"])
                    if lane:
                        active["lane"] += 1
                        active["lane_max"] = max(active["lane_max"], active["lane"])
                time.sleep(0.15)
                with guard:
                    active["all"] -= 1
                    if lane:
                        active["lane"] -= 1
                return Result(PASS)

            return run

        pipeline = Pipeline(
            [
                Stage("c1", "", body(True), lane="cargo"),
                Stage("c2", "", body(True), lane="cargo"),
                Stage("c3", "", body(True), lane="cargo"),
                Stage("n1", "", body(False)),
                Stage("n2", "", body(False)),
            ]
        )
        with Workspace() as ctx:
            pipeline.run(pipeline.select(only=["c1", "c2", "c3", "n1", "n2"]), ctx, jobs=4, fail_fast=False, emit=quiet)
        self.assertEqual(active["lane_max"], 1)
        self.assertGreaterEqual(active["all_max"], 2)


class Processes(unittest.TestCase):
    def test_output_goes_to_the_stage_log(self):
        with Workspace() as ctx:
            code = ctx.run("probe", Step((sys.executable, "-c", "print('hello from the step')")))
            self.assertEqual(code, 0)
            self.assertIn("hello from the step", ctx.logfile("probe").read_text(encoding="utf-8"))

    def test_a_missing_program_is_reported_not_raised(self):
        with Workspace() as ctx:
            code = ctx.run("probe", Step(("definitely-not-a-real-program-xyz",)))
            self.assertEqual(code, engine.NOT_FOUND)
            result = run_steps(ctx, "probe", [Step(("definitely-not-a-real-program-xyz",))])
            self.assertEqual(result.status, FAIL)
            self.assertIn("not found", result.detail)

    def test_an_exit_code_fails_the_stage_and_names_the_log(self):
        with Workspace() as ctx:
            result = run_steps(ctx, "probe", [Step((sys.executable, "-c", "import sys; sys.exit(3)"))])
            self.assertEqual(result.status, FAIL)
            self.assertIn("exit code 3", result.detail)
            self.assertIn("logs/probe.log", result.detail)

    def test_a_step_past_its_timeout_is_stopped(self):
        with Workspace() as ctx:
            code = ctx.run("probe", Step((sys.executable, "-c", "import time; time.sleep(10)"), timeout=0.5))
            self.assertEqual(code, engine.TIMED_OUT)

    def test_the_steps_of_a_stage_stop_at_the_first_failure(self):
        steps = [Step((sys.executable, "-c", "import sys; sys.exit(0)")),
                 Step((sys.executable, "-c", "import sys; sys.exit(1)")),
                 Step((sys.executable, "-c", "print('never reached')"))]
        with Workspace() as ctx:
            run_steps(ctx, "probe", steps)
            self.assertNotIn("never reached", ctx.logfile("probe").read_text(encoding="utf-8"))


class Reports(unittest.TestCase):
    def test_overall_status_is_fail_if_anything_failed_or_was_blocked(self):
        def rec(status):
            return engine.Record("s", "", status, "", 0.0, "")

        self.assertEqual(overall([rec(PASS), rec(BLOCKED)]), FAIL)
        self.assertEqual(overall([rec(PASS), rec(WARN)]), WARN)
        self.assertEqual(overall([rec(PASS), rec(SKIP)]), PASS)

    def test_a_report_is_written_and_copied_to_latest(self):
        with Workspace() as ctx:
            record = engine.Record("s", "t", PASS, "ok", 1.5, "logs/s.log")
            path = save_report(ctx.root, ctx.run_dir, {"run_id": "1"}, [record])
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["status"], PASS)
            self.assertEqual(data["stages"][0]["name"], "s")
            latest = json.loads((ctx.root / "target" / "ci" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(latest["meta"]["run_id"], "1")

    def test_old_runs_are_pruned_and_the_newest_is_kept(self):
        original = engine.KEEP_RUNS
        engine.KEEP_RUNS = 3
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                runs = root / "target" / "ci" / "runs"
                for index in range(5):
                    (runs / f"2026010{index}-000000-abc").mkdir(parents=True)
                newest = runs / "20260109-000000-abc"
                newest.mkdir(parents=True)
                save_report(root, newest, {}, [])
                remaining = sorted(d.name for d in runs.iterdir())
                self.assertEqual(len(remaining), 3)
                self.assertIn(newest.name, remaining)
        finally:
            engine.KEEP_RUNS = original


if __name__ == "__main__":
    unittest.main()
