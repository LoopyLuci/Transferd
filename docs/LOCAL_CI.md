# Local CI

The local pipeline runs on the computer you work on the checks that `.github/workflows/core-ci.yml` runs, plus
the desktop app's tests, the preflight checks, and the pipeline's own tests. GitHub stays the record: the workflow runs
on the project's self-hosted Linux runner. The local pipeline is the fast loop, and it runs the same commands the
workflow runs.

It is a single script, `ci/ci.py`, with the Python standard library only (Python 3.11 or newer). Nothing is
installed for it except the per-stage environments it makes under `target/ci`.

## Quick start

```bash
python ci/ci.py check              # preflight checks only
python ci/ci.py check --staged     # preflight, plus what is staged for the next commit
python ci/ci.py run --profile prepush
python ci/ci.py                    # the full profile
python ci/ci.py run --only clippy,test    # named stages, with the stages they need
python ci/ci.py last               # summary of the last run
python ci/ci.py list               # stages, profiles and dependencies
```

## Profiles

| Profile    | When                  | Runs                                                                                         |
|------------|-----------------------|----------------------------------------------------------------------------------------------|
| `precommit`| each commit (hook)    | preflight, the pipeline's own tests. A few seconds.                                          |
| `prepush`  | each push (hook)      | preflight, fmt, clippy, tests, interop binaries, Python tests, the pipeline's own tests.    |
| `full`     | by hand, nightly      | everything in `prepush`, plus relay release build, TypeScript, the desktop app, cargo audit, core-sync. |
| `nightly`  | by hand, nightly      | `full`, plus the fuzz smoke test (needs the nightly toolchain and `cargo-fuzz`).             |

## Stages

| Stage        | Lane  | Needs             | What it does                                                                      |
|--------------|-------|-------------------|-----------------------------------------------------------------------------------|
| preflight    |       |                   | Tools, `Cargo.lock` against the manifests, line endings, hooks; staged changes with `--staged`. |
| fmt          | cargo | preflight         | `cargo fmt --check`. Informational, as in CI, until the sweep lands; `--strict-fmt` fails on it. |
| clippy       | cargo | preflight         | `cargo clippy --workspace --all-features -- -D warnings`.                         |
| test         | cargo | clippy            | `cargo test --workspace --all-features`.                                          |
| interop-bins | cargo | test              | Builds `interop_peer` and `relayd`, which the interop tests need.                 |
| relay-build  | cargo | test              | `cargo build --release` for the relay binaries.                                   |
| python       |       | interop-bins      | `python/tests` in its own venv under `target/ci`, with interop.                   |
| typescript   |       | interop-bins      | `npm ci` (only when the lockfile changes), then `npm test`, with interop.         |
| gui          |       | interop-bins      | The desktop app's tests and pyflakes, in `gui/.venv`.                             |
| audit        |       | preflight         | `cargo audit` with the repo's `.cargo/audit.toml`.                                |
| core-sync    |       | preflight         | `scripts/sync-core.sh --check` against the TransferDaemon checkout beside this one. |
| selftest     |       |                   | The pipeline's own unit tests in `ci/tests`.                                      |
| fuzz         | cargo | test              | `cargo +nightly fuzz run fuzz_relay_protocol`, 120 seconds.                       |

Stages in the same **lane** never run together. Every stage that uses cargo is in the `cargo` lane, because cargo
serializes on the target directory anyway; running them one at a time avoids the wait. The other stages overlap with
them, so the Python, TypeScript, GUI and audit stages run while cargo is still working.

A stage that is **skipped** says why: a missing tool, or a missing checkout. A stage whose needed stage **failed** is
**blocked**. A stage that **warns** does not fail the run.

## Preflight

These run first, and they fail the run when they find a problem:

- `git`, `cargo`, `rustc` are on PATH; Python is 3.11 or newer; the `clippy` component is installed.
- `Cargo.lock` matches the manifests (`cargo metadata --locked`).
- No file is committed with CRLF line endings (except `.ps1` and `.bat`), and no shell script or hook has CRLF on disk.
- With `--staged` (the commit hook): no whitespace errors or conflict markers, no private keys or known token formats
  added (`ci:allow-secret` on a line exempts a test fixture), and no staged file larger than 5 MB.

These warn: Node.js missing or older than 20, `cargo-audit` missing, `rustfmt` missing, git hooks not installed.

## Git hooks

```bash
python ci/ci.py hooks install      # sets core.hooksPath to .githooks in this repository
python ci/ci.py hooks status
python ci/ci.py hooks uninstall
```

`pre-commit` runs the `precommit` profile and `pre-push` runs `prepush`. Either one can be skipped once with
`git commit --no-verify` or `git push --no-verify`. The hooks use the first of `python3`, `python` or `py -3` that is
Python 3.11 or newer.

## Nightly automation

`ci/install-nightly.ps1` registers a daily Windows scheduled task for the `full` profile. It is not registered
until you run it:

```powershell
pwsh -File ci\install-nightly.ps1 -At 03:00
pwsh -File ci\install-nightly.ps1 -Remove
```

## Reports and logs

Everything a run writes is under `target\ci`, which git ignores with `target/`:

- `runs/<run-id>/report.json`: the profile, commit, branch, dirty flag, timings and each stage's status and detail.
- `runs/<run-id>/logs/<stage>.log`: the full output of each stage, with every command it ran.
- `latest.json`: a copy of the newest report. `python ci/ci.py last` prints it.
- `run.lock`: held while a run is going. A second run refuses to start while it is there; a lock older than six hours
  is taken over. Delete the file if no run is going.
- `venv-python/`: the Python environment for the Python stage. It is reinstalled only when `python/pyproject.toml` or
  the Python version changes; the stamp is in `.ci-stamp`.

The newest 20 runs are kept.

## Design notes

- **One cargo lane.** Stages that use cargo run one at a time, in declaration order, and everything else runs beside
  them. `--jobs` caps how many stages run at once (default 4).
- **The workflow's flags.** The Rust stages set `RUSTFLAGS=-D warnings`, as the workflow does. The first build after
  switching to this pipeline therefore recompiles the workspace, and a plain `cargo build` without the flag rebuilds
  it again. This is deliberate: it keeps the local result the same as CI's.
- **Stamped installs.** The Python venv and the TypeScript `node_modules` are reinstalled only when their inputs change.
- **Dependencies on selection.** `--only` runs the named stages and everything they need.
- **Crash isolation.** A stage that raises fails alone, and the rest of the run goes on. A step that hangs is stopped at
  its timeout.
- **Fail fast, or keep going.** The default keeps going: independent stages still run after a failure. `--fail-fast`
  stops starting new stages after the first failure.

## What it does not cover

- **Linux only in CI.** The workflow builds the relay and runs the fuzz target on the self-hosted Linux runner. It does
  not build for Windows or macOS until runners exist for them. The local pipeline runs on this computer only. Linux-only code (the `cfg(target_os = "linux")` eventfd path in `ring-channel`)
  is compiled only on Linux, so a local Windows run does not compile it. The workflow does.
- **The fuzz smoke test** runs only when the nightly toolchain and `cargo-fuzz` are installed; otherwise it is skipped
  with the reason.
- **The desktop app on a display.** Its tests run offscreen, as `gui/README.md` describes.
- **The older runners.** `scripts/test-core.ps1` and `scripts/test-core.sh` are the earlier sequential runners. They
  stay as they are; this pipeline does their job with preflight, parallel stages, hooks and reports.

## Changing the pipeline

Stages are defined in `build_stages()` in `ci/ci.py`; the engine is `ci/engine.py`; the checks are `ci/checks.py`.
After a change, run the pipeline's own tests:

```bash
python ci/ci.py run --only selftest
```

`ci/tests/test_pipeline.py` also checks that the local clippy, test and relay-build commands still match the workflow.
If the workflow's commands change, those tests fail until the local stages change with them.
