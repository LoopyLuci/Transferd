"""Pairing a device: the text a QR code carries, and the QR matrix for it.

Pairing rides on the wormhole. The computer that shows the pairing makes a signed invite and offers it as a wormhole text,
so the phrase (`4217-ember-tundra-lattice`) is all the other device needs, plus the mailbox both reach. The QR code carries
both, so scanning replaces typing the phrase and the mailbox address:

    transferd-pair:1?c=4217-ember-tundra-lattice&m=wss%3A%2F%2F192.168.1.5%3A7700%23ab12...

The invite itself is never put in a QR code: it holds post-quantum keys and signatures and is several kilobytes long.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List
from urllib.parse import parse_qs, quote, urlsplit

import segno

from transferd_gui.wormhole.codes import Code, parse
from transferd_gui.wormhole.errors import CodeError

SCHEME = "transferd-pair"
VERSION = "1"
INVITE_PREFIX = "tdov2:"


class PairingError(ValueError):
    """The text is not a pairing phrase or a pairing QR payload."""


@dataclass(frozen=True)
class PairTarget:
    """What a scan or a typed phrase gives: the wormhole code, and the mailbox list that came with it (may be empty)."""

    code: Code
    mailbox: str = ""


def make_payload(code: str, mailbox: str = "") -> str:
    """The text for the QR code. `mailbox` is the share line (`wss://host:port#fingerprint`), or empty on one computer."""
    text = f"{SCHEME}:{VERSION}?c={quote(code, safe='-')}"
    if mailbox:
        text += f"&m={quote(mailbox, safe='')}"
    return text


def parse_payload(text: str) -> PairTarget:
    """Read a pairing QR payload or a bare phrase. Raises `PairingError` naming what is wrong."""
    if not isinstance(text, str) or not text.strip():
        raise PairingError("type the pairing phrase, or scan the QR code")
    text = text.strip()
    mailbox = ""
    if text.lower().startswith(f"{SCHEME}:"):
        parts = urlsplit(text)
        if parts.path != VERSION:
            raise PairingError(f"this pairing code is version {parts.path or '?'}, and this app reads version {VERSION}")
        query = parse_qs(parts.query, keep_blank_values=False)
        found = query.get("c", [])
        if len(found) != 1:
            raise PairingError("the pairing code has no phrase in it")
        phrase = found[0]
        mailbox = (query.get("m", [""])[0]).strip()
    else:
        phrase = text
    try:
        return PairTarget(parse(phrase), mailbox)
    except CodeError as exc:
        raise PairingError(str(exc)) from exc


def looks_like_invite(text: str) -> bool:
    return text.strip().startswith(INVITE_PREFIX)


def qr_matrix(text: str) -> List[List[bool]]:
    """The QR modules for `text`, row by row, True for a dark module, without the quiet zone."""
    code = segno.make(text, error="m", micro=False)
    return [[bool(cell) for cell in row] for row in code.matrix]
