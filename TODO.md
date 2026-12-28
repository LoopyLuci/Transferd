# TODO

Open items for the pairing work.

- [x] Phone half of pairing (done in ModelMistress, its pull requests 18 and 19): scan or type the phrase, join the mailbox, confirm, connect. Goes in the ModelMistress
      Android app (Transferd has no mobile app).
- [ ] Scan the QR code with a real phone camera.
- [ ] Check the Pair screen on a real display. The sandbox had no fonts, so only the layout and the QR were seen.
- [ ] Run the relay tests: set `TRANSFERD_RELAYD` to a built `relayd.exe`.
- [ ] Test a network mailbox beyond loopback (another computer, real certificate pin).
- [ ] Run `cargo clippy --workspace --all-features -- -D warnings` and build the relay binaries
      (`scripts/test-core.ps1` does both).
