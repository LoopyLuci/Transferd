"""Pairing: the QR payload and phrase reading, the QR matrix, and the Pair screen end to end with two real windows."""

from __future__ import annotations

import pytest

from support import free_port
from test_wormhole_screen import MailboxHost, build_window, dispose, pump  # the same two-window rig the wormhole uses
from transferd_gui.pairing import PairingError, looks_like_invite, make_payload, parse_payload, qr_matrix
from transferd_gui.wormhole.codes import generate

PHRASE = "4217-absurd-aftermath-acme"
MAILBOX = "wss://192.168.1.5:7700#ab12cd34"


def test_payload_round_trips_the_phrase_and_the_mailbox():
    target = parse_payload(make_payload(PHRASE, MAILBOX))
    assert str(target.code) == PHRASE
    assert target.mailbox == MAILBOX


def test_a_payload_without_a_mailbox_and_a_bare_phrase_both_read():
    assert parse_payload(make_payload(PHRASE)).mailbox == ""
    bare = parse_payload("  4217 Absurd_aftermath acme ")
    assert str(bare.code) == PHRASE and bare.mailbox == ""


@pytest.mark.parametrize(
    "text",
    ["", "   ", "hello", "transferd-pair:2?c=" + PHRASE, "transferd-pair:1?m=x", "transferd-pair:1?c=4217-absurd-absurd-acme"],
)
def test_bad_payloads_are_refused_with_a_reason(text):
    with pytest.raises(PairingError):
        parse_payload(text)


def test_a_real_code_survives_the_payload():
    code = str(generate(65535))
    assert str(parse_payload(make_payload(code, MAILBOX)).code) == code


def test_qr_matrix_is_square_and_has_dark_modules():
    rows = qr_matrix(make_payload(PHRASE, MAILBOX))
    assert len(rows) == len(rows[0]) >= 21
    assert any(any(row) for row in rows)


def test_invites_are_recognised_by_their_prefix():
    assert looks_like_invite("tdov2:abc") and not looks_like_invite("hello")


def ready(service) -> int:
    snapshot = service.latest()
    return len(snapshot.ready_peers()) if snapshot is not None else 0


@pytest.fixture
def pair(qapp, tmp_path):
    mailbox = MailboxHost()
    mailbox.start()
    port = free_port()
    shower, service_a = build_window(
        qapp, tmp_path / "a", wormhole_mailbox=mailbox.url, allow_incoming=True, listen_port=port, advertised_address=f"127.0.0.1:{port}"
    )
    joiner, service_b = build_window(qapp, tmp_path / "b", wormhole_mailbox=mailbox.url)
    for service in (service_a, service_b):
        service.start()
    yield shower, joiner, service_a, service_b
    for service in (service_a, service_b):
        service.stop()
    dispose(qapp, shower)
    dispose(qapp, joiner)
    mailbox.stop()


def test_the_pair_screen_pairs_two_windows_with_the_phrase_and_the_qr_payload(qapp, pair):
    shower, joiner, service_a, service_b = pair
    showing, joining = shower.page("pair"), joiner.page("pair")
    assert pump(qapp, lambda: showing.show_button.isEnabled())

    showing.show_button.click()
    assert pump(qapp, lambda: showing.phrase_label.text() != "")
    phrase = showing.phrase_label.text()
    assert showing.qr.has_code and showing.qr.module_count >= 21

    joining.phrase_input.setText(make_payload(phrase))
    joining.join_button.click()
    assert pump(qapp, lambda: joining.confirm_button.isEnabled())
    joining.confirm_button.click()

    assert pump(qapp, lambda: joining.join_notice.text().startswith("Paired with"))
    assert pump(qapp, lambda: showing.show_notice.text().startswith("Paired."))
    assert pump(qapp, lambda: ready(service_a) == 1 and ready(service_b) == 1)
    assert showing.qr.has_code is False


def test_declining_does_not_connect_and_clears_the_phrase(qapp, pair):
    shower, joiner, service_a, service_b = pair
    showing, joining = shower.page("pair"), joiner.page("pair")
    assert pump(qapp, lambda: showing.show_button.isEnabled())
    showing.show_button.click()
    assert pump(qapp, lambda: showing.phrase_label.text() != "")
    joining.phrase_input.setText(showing.phrase_label.text())
    joining.join_button.click()
    assert pump(qapp, lambda: joining.decline_button.isEnabled())
    joining.decline_button.click()
    assert pump(qapp, lambda: joining.join_notice.text() == "Declined.")
    assert pump(qapp, lambda: showing.show_notice.text().startswith("The other device declined"))
    assert ready(service_b) == 0


def test_a_phrase_that_does_not_parse_says_why(qapp, tmp_path):
    window, service = build_window(qapp, tmp_path)
    try:
        page = window.page("pair")
        page.phrase_input.setText("not a phrase")
        page.join_button.click()
        assert "a number and 3 words" in page.join_notice.text()
    finally:
        dispose(qapp, window)


def test_a_qr_naming_an_unknown_mailbox_offers_to_use_it(qapp, tmp_path):
    window, service = build_window(qapp, tmp_path)
    try:
        page = window.page("pair")
        page.phrase_input.setText(make_payload(PHRASE, "wss://mailbox.example.net:4470"))
        page.join_button.click()
        assert page.use_mailbox_button.isHidden() is False
        page.use_mailbox_button.click()
        assert service.settings.wormhole_mailbox == "wss://mailbox.example.net:4470"
    finally:
        dispose(qapp, window)
