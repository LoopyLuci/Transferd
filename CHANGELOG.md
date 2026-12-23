# Changelog

## Unreleased

- Desktop app: new **Pair a device** screen (Network). It shows a pairing phrase and a QR code that carry a signed invite
  over a wormhole, and joins with a typed phrase or the QR text. The QR holds the phrase and the mailbox address, not the
  invite. See `gui/transferd_gui/pairing.py` and `gui/README.md`.
- `gui/requirements.txt`: added `segno==1.6.6` (draws the QR code).
