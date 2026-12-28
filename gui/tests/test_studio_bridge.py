"""The opt-in Studio bridge is local, authenticated and read-only."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from support import make_settings, wait_until
from transferd_gui.backend.service import TransferdService
from transferd_gui.backend.studio_bridge import CONTROL_FILE_NAME, project_status
from transferd_gui.model.snapshot import (
    DebugSnapshot,
    IdentitySnapshot,
    ListenerSnapshot,
    NodeSnapshot,
    RelaySnapshot,
    RouteSnapshot,
    SessionSnapshot,
    TransferRecord,
)


def _service(tmp_path):
    settings_path = tmp_path / "anchor" / "settings.json"
    settings = make_settings(tmp_path / "app", studio_status_bridge=True)
    return TransferdService(settings_path, settings), settings_path.parent / CONTROL_FILE_NAME


def test_status_projection_matches_studio_contract_and_omits_private_fields():
    route = RouteSnapshot(
        key="peer/1",
        peer_id="peer-id",
        link_id=1,
        kind="wifi",
        up=True,
        closed=False,
        label="private-route-address",
        rtt_ms=4.5,
        loss=0.01,
        mbps=12.0,
        sent_bytes=100,
        received_bytes=200,
    )
    snapshot = NodeSnapshot(
        taken_at=123.0,
        identity=IdentitySnapshot(
            ready=True,
            name="transfer-node",
            node_id="node-id",
            fingerprint="private-fingerprint",
            ed25519_public="private-public-key",
            relay_token="private-relay-token",
        ),
        listener=ListenerSnapshot(active=True, port=4471, detail="private listener detail"),
        relay=RelaySnapshot(
            configured=True,
            address="private-relay.example:7000",
            state="registered",
            detail="private relay detail",
        ),
        sessions=(
            SessionSnapshot(
                peer_id="peer-id",
                peer_name="Wearable",
                state="ready",
                version=1,
                services=("file", "stream"),
                routes=(route,),
                established_at=120.0,
            ),
        ),
        transfers=(
            TransferRecord(
                when=122.0,
                direction="sent",
                peer_id="peer-id",
                service="file",
                name="private-file.txt",
                size=10,
                status="done",
            ),
        ),
        debug=DebugSnapshot(device_id="private-device-id"),
    )

    projected = project_status(snapshot)
    assert projected["sessionCount"] == 1
    assert projected["readyPeerCount"] == 1
    assert projected["routesUp"] == 1
    assert projected["peers"][0]["routes"][0] == {
        "kind": "wifi",
        "up": True,
        "rttMs": 4.5,
        "loss": 0.01,
        "mbps": 12.0,
        "sentBytes": 100,
        "receivedBytes": 200,
    }
    encoded = json.dumps(projected)
    for private_value in (
        "private-fingerprint",
        "private-public-key",
        "private-relay-token",
        "private-route-address",
        "private-file.txt",
        "private-device-id",
    ):
        assert private_value not in encoded


def test_bridge_requires_token_and_projects_status_without_secrets_or_control(tmp_path):
    service, control_path = _service(tmp_path)
    service.start()
    try:
        assert wait_until(lambda: control_path.exists() and service.latest() is not None, timeout=10)
        control = json.loads(control_path.read_text(encoding="utf-8"))
        url = f"http://{control['host']}:{control['port']}/v1/status"

        with urllib.request.urlopen(
            urllib.request.Request(url, headers={"Authorization": f"Bearer {control['token']}"}),
            timeout=3,
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
            assert response.headers["Cache-Control"] == "no-store"
            assert response.headers.get("Access-Control-Allow-Origin") is None
        assert payload["ok"] is True
        result = payload["result"]
        assert result["identity"]["ready"] is True
        assert result["identity"]["nodeId"]
        assert "relay_token" not in json.dumps(payload)
        assert "ed25519_public" not in json.dumps(payload)
        assert "transfers" not in result
        assert "debug" not in result

        for headers in ({}, {"Authorization": "Bearer wrong-token"}):
            try:
                urllib.request.urlopen(
                    urllib.request.Request(url, headers=headers),
                    timeout=3,
                )
            except urllib.error.HTTPError as error:
                assert error.code == 401
            else:
                raise AssertionError("request without the bridge token unexpectedly succeeded")

        wrong_host = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {control['token']}",
                "Host": f"localhost:{control['port']}",
            },
        )
        try:
            urllib.request.urlopen(wrong_host, timeout=3)
        except urllib.error.HTTPError as error:
            assert error.code == 421
        else:
            raise AssertionError("request with an untrusted Host header unexpectedly succeeded")
    finally:
        service.stop()

    assert not control_path.exists()


def test_bridge_refuses_mutating_methods_and_uses_private_control_file(tmp_path):
    service, control_path = _service(tmp_path)
    service.start()
    try:
        assert wait_until(lambda: control_path.exists() and service.latest() is not None, timeout=10)
        control = json.loads(control_path.read_text(encoding="utf-8"))
        url = f"http://{control['host']}:{control['port']}/v1/status"
        request = urllib.request.Request(
            url,
            data=b"{}",
            headers={"Authorization": f"Bearer {control['token']}"},
            method="POST",
        )
        try:
            urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as error:
            assert error.code == 405
            assert error.headers["Allow"] == "GET"
        else:
            raise AssertionError("POST unexpectedly succeeded")
        if os.name != "nt":
            assert control_path.stat().st_mode & 0o777 == 0o600
    finally:
        service.stop()


def test_bridge_can_be_enabled_and_disabled_while_node_is_running(tmp_path):
    settings_path = tmp_path / "anchor" / "settings.json"
    settings = make_settings(tmp_path / "app")
    service = TransferdService(settings_path, settings)
    control_path = settings_path.parent / CONTROL_FILE_NAME
    service.start()
    try:
        assert not control_path.exists()
        service.change_settings({"studio_status_bridge": True})
        assert wait_until(control_path.exists, timeout=3)
        service.change_settings({"studio_status_bridge": False})
        assert wait_until(lambda: not control_path.exists(), timeout=3)
    finally:
        service.stop()
