"""Opt-in, loopback-only read access for ARP-2040 Studio."""

from __future__ import annotations

import hmac
import json
import os
import secrets
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable, Optional

from transferd_gui.model.snapshot import NodeSnapshot


CONTROL_FILE_NAME = "studio-bridge.json"
STATUS_PATH = "/v1/status"


def project_status(snapshot: NodeSnapshot) -> dict:
    peers = []
    for session in snapshot.sessions:
        routes = [
            {
                "kind": route.kind,
                "up": route.up,
                "rttMs": route.rtt_ms,
                "loss": route.loss,
                "mbps": route.mbps,
                "sentBytes": route.sent_bytes,
                "receivedBytes": route.received_bytes,
            }
            for route in session.routes
        ]
        peers.append(
            {
                "nodeId": session.peer_id,
                "name": session.peer_name,
                "state": session.state,
                "services": list(session.services),
                "routeCount": len(routes),
                "routesUp": sum(1 for route in routes if route["up"]),
                "routes": routes,
            }
        )

    return {
        "takenAt": snapshot.taken_at,
        "identity": {
            "ready": snapshot.identity.ready,
            "name": snapshot.identity.name,
            "nodeId": snapshot.identity.node_id,
        },
        "listener": {
            "active": snapshot.listener.active,
            "port": snapshot.listener.port,
        },
        "relay": {
            "configured": snapshot.relay.configured,
            "state": snapshot.relay.state,
            "registrationsOk": snapshot.relay.registrations_ok,
            "registrationFailures": snapshot.relay.registration_failures,
        },
        "sessionCount": len(snapshot.sessions),
        "readyPeerCount": sum(1 for session in snapshot.sessions if session.state == "ready"),
        "routeCount": sum(len(peer["routes"]) for peer in peers),
        "routesUp": sum(peer["routesUp"] for peer in peers),
        "peers": peers,
    }


class StudioStatusBridge:
    """Serves a small status projection with an ephemeral bearer token on loopback only."""

    def __init__(
        self,
        snapshot: Callable[[], Optional[NodeSnapshot]],
        control_path: Path,
        on_error: Callable[[str], None],
    ) -> None:
        self._snapshot = snapshot
        self._control_path = control_path
        self._on_error = on_error
        self._token = secrets.token_urlsafe(32)
        self._server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._server is not None:
            raise RuntimeError("the Studio status bridge is already running")

        bridge = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "Transferd-Status-Bridge"
            sys_version = ""

            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(3)

            def do_GET(self) -> None:
                server = bridge._server
                if server is None:
                    self._respond(503, {"ok": False, "error": "bridge unavailable"})
                    return
                expected_host = f"127.0.0.1:{server.server_port}"
                if self.headers.get("Host") != expected_host:
                    self._respond(421, {"ok": False, "error": "invalid host"})
                    return
                if self.path != STATUS_PATH:
                    self._respond(404, {"ok": False, "error": "not found"})
                    return
                authorization = self.headers.get("Authorization", "")
                if not hmac.compare_digest(
                    authorization.encode("utf-8"),
                    f"Bearer {bridge._token}".encode("utf-8"),
                ):
                    self._respond(401, {"ok": False, "error": "unauthorized"})
                    return

                snapshot = bridge._snapshot()
                if snapshot is None:
                    self._respond(503, {"ok": False, "error": "status not ready"})
                    return
                try:
                    result = project_status(snapshot)
                    body = json.dumps(
                        {"ok": True, "result": result},
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode("utf-8")
                except (TypeError, ValueError) as exc:
                    bridge._on_error(f"Studio status bridge could not encode a snapshot: {exc}")
                    self._respond(500, {"ok": False, "error": "status unavailable"})
                    return
                self._respond_body(200, body)

            def do_POST(self) -> None:
                self._respond(405, {"ok": False, "error": "method not allowed"}, allow="GET")

            def do_PUT(self) -> None:
                self._respond(405, {"ok": False, "error": "method not allowed"}, allow="GET")

            def do_DELETE(self) -> None:
                self._respond(405, {"ok": False, "error": "method not allowed"}, allow="GET")

            def do_HEAD(self) -> None:
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Allow", "GET")
                self.end_headers()

            def do_OPTIONS(self) -> None:
                self._respond(405, {"ok": False, "error": "method not allowed"}, allow="GET")

            def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
                del message, explain
                self._respond(code, {"ok": False, "error": "invalid request"})

            def _respond(
                self,
                status: int,
                payload: dict,
                *,
                allow: Optional[str] = None,
            ) -> None:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self._respond_body(status, body, allow=allow)

            def _respond_body(
                self,
                status: int,
                body: bytes,
                *,
                allow: Optional[str] = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if allow:
                    self.send_header("Allow", allow)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self._server = server
        control_written = False
        try:
            self._write_control_file(server.server_port)
            control_written = True
            thread = threading.Thread(target=server.serve_forever, name="transferd-studio-status", daemon=True)
            thread.start()
            self._thread = thread
        except (OSError, RuntimeError, TypeError, ValueError):
            self._server = None
            server.server_close()
            if control_written:
                try:
                    self._remove_control_file()
                except (OSError, ValueError) as cleanup_error:
                    self._on_error(f"could not remove the failed Studio bridge control file: {cleanup_error}")
            raise

    def stop(self) -> None:
        server, thread = self._server, self._thread
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("the Studio status bridge did not stop in time")
        self._server = None
        self._thread = None
        self._remove_control_file()

    def _write_control_file(self, port: int) -> None:
        self._control_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".studio-bridge-",
            suffix=".tmp",
            dir=str(self._control_path.parent),
        )
        try:
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(
                    {
                        "version": 1,
                        "host": "127.0.0.1",
                        "port": port,
                        "token": self._token,
                    },
                    stream,
                    separators=(",", ":"),
                )
                stream.write("\n")
            os.replace(temporary, self._control_path)
        except (OSError, TypeError, ValueError):
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError as cleanup_error:
                self._on_error(f"could not remove a temporary Studio bridge control file: {cleanup_error}")
            raise

    def _remove_control_file(self) -> None:
        try:
            contents = json.loads(self._control_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        stored_token = contents.get("token", "") if isinstance(contents, dict) else ""
        if isinstance(stored_token, str) and hmac.compare_digest(
            stored_token.encode("utf-8"),
            self._token.encode("utf-8"),
        ):
            self._control_path.unlink()
