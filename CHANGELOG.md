# Changelog

## Unreleased

- `overlay.peer_remove` unpairs a node: its pairing and key are forgotten, its session closed, and it is taken out of
  access lists, groups and local endpoints. `overlay.peers` says whether each node is paired.
- Fixed: a timed save of the overlay state could put back what a change made at the same moment had altered.
- `relayd`: a proof of work for the challenge just replaced is still accepted. The timer and expiry could replace
  the challenge twice within a second, and every client holding the first was then refused for most of a minute.
- Relay client: the relay admits a restarted node at once. Forwarded datagrams advanced the registration sequence
  number, so it ran ahead of the clock a restarted client starts from, and the relay refused the new registration as
  a replay (until the old one expired) while still delivering to the old address.
- Desktop app: new **Pair a device** screen (Network). It shows a pairing phrase and a QR code that carry a signed invite
  over a wormhole, and joins with a typed phrase or the QR text. The QR holds the phrase and the mailbox address, not the
  invite. See `gui/transferd_gui/pairing.py` and `gui/README.md`.
- `gui/requirements.txt`: added `segno==1.6.6` (draws the QR code).
