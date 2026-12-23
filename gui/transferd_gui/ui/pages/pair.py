"""Pair a device: show a phrase and a QR code on one device, type or scan them on the other.

The pairing offers a signed invite as a wormhole text (see `transferd_gui.pairing`). The other device joins with the
phrase, accepts the offer, and connects to the inviter. Nothing is trusted before the user presses Pair on the joining
side, and the invite is checked (signature, expiry, key fingerprint) before anything is dialled.
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton

from transferd.errors import InviteError
from transferd.invite import accept_invite

from transferd_gui.backend.wormhole import WormholeService
from transferd_gui.model.settings import SettingsError
from transferd_gui.pairing import PairingError, looks_like_invite, make_payload, parse_payload
from transferd_gui.ui.pages.base import Page
from transferd_gui.ui.qrwidget import QrWidget
from transferd_gui.ui.widgets import ActionRow, Card, Notice
from transferd_gui.wormhole.session import ReceiveResult, Receiver, Sender

PAIR_TTL_S = 300


class PairPage(Page):
    key = "pair"
    title = "Pair a device"
    explainer = (
        "Show a phrase and a QR code on this computer, then type the phrase or scan the code on the other device. "
        "The other device asks you to confirm, checks this computer's signed invite, and connects. "
        "Both devices must reach the same mailbox."
    )

    def build(self) -> None:
        self.wormhole = WormholeService(self.service)
        self._sender: Optional[Sender] = None
        self._send_future: Any = None
        self._send_gen = 0
        self._receiver: Optional[Receiver] = None
        self._receive_future: Any = None
        self._receive_gen = 0
        self._pending_mailbox = ""

        show = Card("Pair another device with this computer")
        self.show_button = QPushButton("Show pairing phrase and QR code")
        self.show_button.setObjectName("primary")
        self.show_button.clicked.connect(self._show)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel)
        self.copy_button = QPushButton("Copy phrase")
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self._copy_phrase)
        show.body.addWidget(ActionRow(self.show_button, self.copy_button, self.cancel_button))
        self.phrase_label = QLabel("")
        font = QFont(self.phrase_label.font())
        font.setPointSize(font.pointSize() + 6)
        font.setBold(True)
        self.phrase_label.setFont(font)
        self.phrase_label.setTextInteractionFlags(self.phrase_label.textInteractionFlags().TextSelectableByMouse)
        show.body.addWidget(self.phrase_label)
        self.qr = QrWidget(260)
        show.body.addWidget(self.qr)
        self.show_notice = Notice("", "muted")
        show.body.addWidget(self.show_notice)
        self.content.addWidget(show)

        join = Card("Pair this computer with another device")
        self.phrase_input = QLineEdit()
        self.phrase_input.setPlaceholderText("4217-ember-tundra-lattice, or the text a QR code holds")
        self.join_button = QPushButton("Look up")
        self.join_button.clicked.connect(self._look_up)
        self.confirm_button = QPushButton("Pair")
        self.confirm_button.setObjectName("primary")
        self.confirm_button.setEnabled(False)
        self.confirm_button.clicked.connect(lambda: self._answer(True))
        self.decline_button = QPushButton("Decline")
        self.decline_button.setEnabled(False)
        self.decline_button.clicked.connect(lambda: self._answer(False))
        self.use_mailbox_button = QPushButton("Use this mailbox")
        self.use_mailbox_button.setVisible(False)
        self.use_mailbox_button.clicked.connect(self._use_mailbox)
        join.body.addWidget(self.phrase_input)
        join.body.addWidget(ActionRow(self.join_button, self.confirm_button, self.decline_button, self.use_mailbox_button))
        self.join_notice = Notice("", "muted")
        join.body.addWidget(self.join_notice)
        self.content.addWidget(join)

    # ----- showing -------------------------------------------------------------------------------

    def apply(self, snapshot) -> None:
        busy = self._send_future is not None
        self.show_button.setEnabled(self.service.running and snapshot.identity.ready and not busy)

    def _mailbox_for_qr(self) -> str:
        return self.service.settings.wormhole_mailbox.strip() or self.service.mailbox_host.share_line()

    def _show(self) -> None:
        if self._send_future is not None:
            return
        problem = self.wormhole.problem()
        if problem:
            self.show_notice.set_text(problem, "error")
            return
        self._send_gen += 1
        gen = self._send_gen
        self.show_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.show_notice.set_text("Making an invite...", "muted")
        self._send_future = self.service.run(self._start(), "start pairing", self.bridge.on_ui(lambda ok, r: self._started(gen, ok, r)))
        if self._send_future is None:
            self._reset("The node is not running.", "error")

    async def _start(self) -> Sender:
        made = await self.service.node.make_invite(PAIR_TTL_S)
        return await self.wormhole.start_send("text", made.text)

    def _started(self, gen: int, ok: bool, result: Any) -> None:
        if gen != self._send_gen:
            if ok:
                self.service.run(self.wormhole.abandon(result), "stop pairing")
            return
        if not ok:
            self._reset(f"Could not start pairing: {result}", "error")
            return
        self._sender = result
        code = str(result.code)
        self.phrase_label.setText(code)
        self.qr.set_text(make_payload(code, self._mailbox_for_qr()))
        self.copy_button.setEnabled(True)
        self.show_notice.set_text("Waiting for the other device. The phrase works once.", "muted")
        self._send_future = self.service.run(
            self.wormhole.run_send(result), "pair", self.bridge.on_ui(lambda ok2, value: self._finished(gen, ok2, value))
        )

    def _finished(self, gen: int, ok: bool, result: Any) -> None:
        if gen != self._send_gen:
            return
        if not ok:
            self._reset(str(result), "error")
        elif result.declined:
            self._reset("The other device declined.", "muted")
        else:
            self._reset("Paired. The other device now connects to this computer; look for it under Peers.", "ok")

    def _cancel(self) -> None:
        if self._send_future is None:
            return
        self._send_gen += 1
        self._send_future.cancel()
        self._reset("Cancelled. The phrase no longer works.", "muted")

    def _reset(self, text: str, tone: str) -> None:
        self._sender = None
        self._send_future = None
        self.phrase_label.setText("")
        self.qr.clear()
        self.copy_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.show_button.setEnabled(self.service.running)
        self.show_notice.set_text(text, tone)

    def _copy_phrase(self) -> None:
        if self._sender is not None:
            QGuiApplication.clipboard().setText(str(self._sender.code))

    # ----- joining -------------------------------------------------------------------------------

    def join_with(self, text: str) -> None:
        """Fill the box and look up. The scanner of a later version calls this with what the QR code held."""
        self.phrase_input.setText(text)
        self._look_up()

    def _look_up(self) -> None:
        if self._receive_future is not None or self._receiver is not None:
            self.join_notice.set_text("A pairing is already in progress. Decline it first.", "error")
            return
        try:
            target = parse_payload(self.phrase_input.text())
        except PairingError as exc:
            self.join_notice.set_text(str(exc), "error")
            return
        self._pending_mailbox = ""
        self.use_mailbox_button.setVisible(False)
        listed = self.service.settings.wormhole_mailbox
        if target.mailbox and target.mailbox not in listed:
            self._pending_mailbox = target.mailbox
            self.use_mailbox_button.setVisible(True)
            if not listed.strip():
                self.join_notice.set_text(
                    "The code names a mailbox this computer does not use yet. Press 'Use this mailbox', then look up again.", "error"
                )
                return
        self._receive_gen += 1
        gen = self._receive_gen
        self.join_button.setEnabled(False)
        self.join_notice.set_text("Looking up the phrase...", "muted")
        self._receive_future = self.service.run(
            self.wormhole.open_receive(str(target.code)),
            "look up a pairing phrase",
            self.bridge.on_ui(lambda ok, r: self._looked_up(gen, ok, r)),
        )
        if self._receive_future is None:
            self._join_reset("The node is not running.", "error")

    def _use_mailbox(self) -> None:
        current = self.service.settings.wormhole_mailbox.strip()
        value = f"{self._pending_mailbox},{current}" if current else self._pending_mailbox
        try:
            self.service.change_settings({"wormhole_mailbox": value})
        except SettingsError as exc:
            self.join_notice.set_text(f"Could not save the mailbox: {'; '.join(exc.problems)}", "error")
            return
        self.use_mailbox_button.setVisible(False)
        self.join_notice.set_text("Mailbox added in Settings. Look up the phrase again.", "ok")

    def _looked_up(self, gen: int, ok: bool, result: Any) -> None:
        if gen != self._receive_gen:
            if ok:
                self.service.run(self.wormhole.abandon(result), "stop pairing")
            return
        self._receive_future = None
        if not ok:
            self._join_reset(str(result), "error")
            return
        self._receiver = result
        self.confirm_button.setEnabled(True)
        self.decline_button.setEnabled(True)
        self.join_notice.set_text(
            "Another device offers to pair. Press Pair only if you started this on that device.", "muted"
        )

    def _answer(self, accept: bool) -> None:
        if self._receiver is None or self._receive_future is not None:
            return
        gen = self._receive_gen
        self.confirm_button.setEnabled(False)
        self.decline_button.setEnabled(False)
        self.join_notice.set_text("Pairing..." if accept else "Declining...", "muted")
        self._receive_future = self.service.run(
            self.wormhole.finish_receive(self._receiver, accept, "" if accept else "the receiving user declined"),
            "pair",
            self.bridge.on_ui(lambda ok, r: self._received(gen, ok, r)),
        )
        if self._receive_future is None:
            self._join_reset("The node is not running.", "error")

    def _received(self, gen: int, ok: bool, result: Any) -> None:
        if gen != self._receive_gen:
            return
        self._receive_future = None
        if not ok:
            self._join_reset(str(result), "error")
            return
        outcome: ReceiveResult = result
        if outcome.kind == "declined":
            self._join_reset("Declined.", "muted")
            return
        text = (outcome.text or "").strip() if outcome.kind == "text" else ""
        if not looks_like_invite(text):
            self._join_reset("The other device did not send an invite, so nothing was connected.", "error")
            return
        try:
            accept_invite(text)
        except InviteError as exc:
            self._join_reset(f"The invite is not valid: {exc}", "error")
            return
        self.join_notice.set_text("The invite checks out. Connecting...", "muted")
        self._receiver = None
        self._receive_future = self.service.run(
            self.service.node.dial_invite(text), "connect to the paired device", self.bridge.on_ui(lambda ok2, r: self._dialled(gen, ok2, r))
        )

    def _dialled(self, gen: int, ok: bool, result: Any) -> None:
        if gen != self._receive_gen:
            return
        if ok:
            self._join_reset(f"Paired with {str(result)[:12]}.", "ok")
        else:
            self._join_reset(f"The invite was good but connecting failed: {result}", "error")

    def _join_reset(self, text: str, tone: str) -> None:
        self._receiver = None
        self._receive_future = None
        self.join_button.setEnabled(True)
        self.confirm_button.setEnabled(False)
        self.decline_button.setEnabled(False)
        self.join_notice.set_text(text, tone)
