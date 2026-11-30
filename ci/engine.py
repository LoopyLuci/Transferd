"""The engine of the local pipeline.

It runs stages in dependency order. Stages that use the cargo target directory share one lane, so
they never wait on cargo's lock; every other stage can overlap with them. Each stage writes its own
log, and each run is saved as a JSON report. The engine knows nothing about Rust or Python: ci.py
defines the stages.
"""

from __future__ import annotations

import concurrent.futures as futures
import datetime as dt
import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

PASS, WARN, FAIL, SKIP, BLOCKED = "pass", "warn", "fail", "skip", "blocked"
NOT_FOUND = 127
TIMED_OUT = 124
KEEP_RUNS = 20
TAIL_LINES = 25


class ConfigError(Exception):
    """A stage definition is wrong: a duplicate name, an unknown dependency or a cycle. A bug in ci.py."""


@dataclass(frozen=True)
class Step:
    """One command. `cwd` is relative to the repository root; `env` is added to the run's environment."""

    argv: Tuple[str, ...]
    cwd: str = "."
    env: Tuple[Tuple[str, str], ...] = ()
    timeout: Optional[float] = None


@dataclass(frozen=True)
class Result:
    status: str
    detail: str = ""


@dataclass(frozen=True)
class Stage:
    name: str
    title: str
    body: Callable[["Context"], Result]
    needs: Tuple[str, ...] = ()
    lane: str = ""
    profiles: Tuple[str, ...] = ()
    informational: bool = False


@dataclass
class Record:
    name: str
    title: str
    status: str
    detail: str
    seconds: float
    log: str


class Context:
    """What a stage body receives: the repository, this run's folder, the profile and the environment."""

    def __init__(self, root: Path, run_dir: Path, profile: str, env: Dict[str, str]) -> None:
        self.root = root
        self.run_dir = run_dir
        self.profile = profile
        self.env = env
        (run_dir / "logs").mkdir(parents=True, exist_ok=True)

    @staticmethod
    def log_name(stage: str) -> str:
        return f"logs/{stage}.log"

    def logfile(self, stage: str) -> Path:
        return self.run_dir / self.log_name(stage)

    def note(self, stage: str, text: str) -> None:
        with open(self.logfile(stage), "a", encoding="utf-8", errors="replace") as log:
            log.write(text.rstrip() + "\n")

    def exe(self, relative: str) -> Path:
        """A file built into the repository, with the platform's executable suffix."""
        return self.root / (relative + (".exe" if os.name == "nt" else ""))

    def run(self, stage: str, step: Step) -> int:
        """Run one step with its output appended to the stage's log. Returns the exit code."""
        env = dict(self.env)
        env.update(dict(step.env))
        resolved = shutil.which(step.argv[0], path=env.get("PATH"))
        with open(self.logfile(stage), "a", encoding="utf-8", errors="replace") as log:
            log.write(f"\n$ {subprocess.list2cmdline(list(step.argv))}\n  in {step.cwd}\n")
            log.flush()
            if resolved is None:
                log.write(f"  not found on PATH: {step.argv[0]}\n")
                return NOT_FOUND
            try:
                done = subprocess.run(
                    [resolved, *step.argv[1:]],
                    cwd=self.root / step.cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=step.timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                log.write(f"  timed out after {step.timeout:g} s\n")
                return TIMED_OUT
        return done.returncode


def run_steps(ctx: Context, stage: str, steps: Sequence[Step], ok_detail: str = "") -> Result:
    """Run the steps in order. The first one that fails ends the stage with a pointer to its log."""
    for step in steps:
        code = ctx.run(stage, step)
        if code != 0:
            if code == NOT_FOUND:
                why = "not found"
            elif code == TIMED_OUT:
                why = "timed out"
            else:
                why = f"exit code {code}"
            name = " ".join([os.path.basename(step.argv[0]), *step.argv[1:2]])
            return Result(FAIL, f"{name}: {why} (log: {Context.log_name(stage)})")
    return Result(PASS, ok_detail)


class Pipeline:
    def __init__(self, stages: Sequence[Stage]) -> None:
        self.by_name: Dict[str, Stage] = {}
        for stage in stages:
            if stage.name in self.by_name:
                raise ConfigError(f"stage {stage.name} is defined twice")
            self.by_name[stage.name] = stage
        for stage in stages:
            for dep in stage.needs:
                if dep not in self.by_name:
                    raise ConfigError(f"stage {stage.name} needs {dep}, which is not defined")
        self._check_acyclic()

    def _check_acyclic(self) -> None:
        state: Dict[str, int] = {}

        def visit(name: str, path: List[str]) -> None:
            if state.get(name) == 2:
                return
            if state.get(name) == 1:
                raise ConfigError("dependency cycle: " + " -> ".join(path + [name]))
            state[name] = 1
            for dep in self.by_name[name].needs:
                visit(dep, path + [name])
            state[name] = 2

        for name in self.by_name:
            visit(name, [])

    def select(self, *, profile: Optional[str] = None, only: Sequence[str] = ()) -> List[Stage]:
        """The stages to run: those named, or those in a profile, plus everything they need. Declaration order."""
        if only:
            unknown = [name for name in only if name not in self.by_name]
            if unknown:
                raise ConfigError("unknown stage: " + ", ".join(unknown))
            wanted = set(only)
        elif profile:
            wanted = {name for name, stage in self.by_name.items() if profile in stage.profiles}
            if not wanted:
                raise ConfigError(f"no stage belongs to the profile {profile}")
        else:
            raise ConfigError("choose a profile or name the stages to run")
        pending = list(wanted)
        while pending:
            for dep in self.by_name[pending.pop()].needs:
                if dep not in wanted:
                    wanted.add(dep)
                    pending.append(dep)
        return [stage for name, stage in self.by_name.items() if name in wanted]

    def run(
        self,
        selected: Sequence[Stage],
        ctx: Context,
        *,
        jobs: int,
        fail_fast: bool,
        emit: Callable[[str], None] = print,
    ) -> List[Record]:
        names = [stage.name for stage in selected]
        jobs = max(1, jobs)
        lanes: Dict[str, threading.Lock] = {}
        for stage in selected:
            if stage.lane and stage.lane not in lanes:
                lanes[stage.lane] = threading.Lock()
        results: Dict[str, Record] = {}
        pending = list(names)
        running: Dict[futures.Future, str] = {}
        stop = threading.Event()
        print_lock = threading.Lock()

        def say(line: str) -> None:
            with print_lock:
                emit(line)

        def execute(stage: Stage) -> Record:
            lane = lanes.get(stage.lane)
            if lane is not None:
                lane.acquire()
            try:
                say(f"  start  {stage.name}")
                began = time.monotonic()
                try:
                    result = stage.body(ctx)
                except Exception as exc:  # a broken stage fails by itself; the rest of the run goes on
                    result = Result(FAIL, f"internal error: {exc!r}")
                seconds = time.monotonic() - began
            finally:
                if lane is not None:
                    lane.release()
            status = result.status
            if stage.informational and status == FAIL:
                status = WARN
            record = Record(stage.name, stage.title, status, result.detail, seconds, Context.log_name(stage.name))
            say(format_line(record))
            if status == FAIL:
                for line in tail(ctx.logfile(stage.name), TAIL_LINES):
                    say("        | " + line)
            return record

        with futures.ThreadPoolExecutor(max_workers=max(1, jobs), thread_name_prefix="ci") as pool:
            while pending or running:
                progressed = True
                while progressed:
                    progressed = False
                    for name in list(pending):
                        stage = self.by_name[name]
                        if any(dep not in results for dep in stage.needs):
                            continue
                        failed = [d for d in stage.needs if results[d].status in (FAIL, BLOCKED)]
                        skipped = [d for d in stage.needs if results[d].status == SKIP]
                        if failed or skipped or stop.is_set():
                            if failed or skipped:
                                status = BLOCKED if failed else SKIP
                                detail = f"needs {', '.join(failed or skipped)}"
                            else:
                                status, detail = BLOCKED, "not started: an earlier stage failed"
                            pending.remove(name)
                            progressed = True
                            record = Record(name, stage.title, status, detail, 0.0, "")
                            results[name] = record
                            say(format_line(record))
                            continue
                        if len(running) >= jobs:
                            continue  # ready, but every job slot is busy; it starts when one frees up
                        pending.remove(name)
                        progressed = True
                        running[pool.submit(execute, stage)] = name
                if not running:
                    break
                done, _ = futures.wait(list(running), return_when=futures.FIRST_COMPLETED)
                for future in done:
                    name = running.pop(future)
                    record = future.result()
                    results[name] = record
                    if fail_fast and record.status == FAIL:
                        stop.set()
        return [results[name] for name in names]


def format_line(record: Record) -> str:
    seconds = f"{record.seconds:6.1f}s" if record.seconds else "       "
    return f"  {record.status.upper():<8}{record.name:<14}{seconds}  {record.detail}"


def tail(path: Path, count: int) -> List[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[-count:]


def overall(records: Sequence[Record]) -> str:
    if any(r.status in (FAIL, BLOCKED) for r in records):
        return FAIL
    if any(r.status == WARN for r in records):
        return WARN
    return PASS


def save_report(root: Path, run_dir: Path, meta: dict, records: Sequence[Record]) -> Path:
    """Write the run's report, copy it to target/ci/latest.json, and keep only the newest KEEP_RUNS runs."""
    report = {"meta": meta, "status": overall(records), "stages": [asdict(r) for r in records]}
    text = json.dumps(report, indent=2)
    report_path = run_dir / "report.json"
    report_path.write_text(text, encoding="utf-8")
    latest = root / "target" / "ci" / "latest.json"
    latest.parent.mkdir(parents=True, exist_ok=True)
    latest.write_text(text, encoding="utf-8")
    runs = sorted((d for d in run_dir.parent.iterdir() if d.is_dir()), key=lambda d: d.name)
    for old in runs[: max(0, len(runs) - KEEP_RUNS)]:
        if old != run_dir:
            shutil.rmtree(old, ignore_errors=True)
    return report_path


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")
