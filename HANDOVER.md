# Handover

## State

- Updated 2026-12-27. The desktop pairing screen (pull request 12), two relay restart fixes (pull request 13) and
  `overlay.peer_remove` (pull request 14) are on `main`. TransferDaemon carries the core changes (its pull requests 18
  and 19).
- Run a relay built from this code or later: an older one can refuse a restarted client for about a minute.
- The desktop app has a **Pair a device** screen. One device shows a phrase and a QR code; the other types the phrase or
  pastes the QR text, presses Pair, and connects. It is built on the wormhole and `make_invite`/`dial_invite`.
- The QR carries `transferd-pair:1?c=<phrase>&m=<mailbox>`. The invite is too large for a QR code (post-quantum keys).
- Both devices must reach the same mailbox. There is no public default mailbox.
- The uncommitted Studio status bridge in `X:\Projects\Transferd` is not part of this branch and nothing here uses it.

## Run the tests

Core (from the repo root):

```powershell
cargo test --workspace --all-features
```

GUI (from `gui`, with a Python 3.12 venv; Python 3.14 was not tried):

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pytest tests -q
.venv\Scripts\python.exe -m pyflakes transferd_gui tests run.py
```

Last result: core tests pass; GUI 384 passed and 3 skipped before the screen-count fix, and that file passes after it.
A full GUI run takes about 3 minutes. A timeout in a wormhole test appeared once while cargo was building at the same time.

## Open decisions for the user

- Whether pairing should add a default or discovered mailbox, so that no mailbox needs setting up first.

See `TODO.md` for the open work.
