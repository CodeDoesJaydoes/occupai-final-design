"""Authenticated, dependency-free hardware API and local sensor dashboard."""
from __future__ import annotations

import json
import os
import secrets
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .store import APIError, Store


def load_credentials(path):
    if path.exists():
        return json.loads(path.read_text())
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"admin_token": secrets.token_urlsafe(32), "devices": {
        f"node-{n}": {"door_id": f"door-{n}", "token": secrets.token_urlsafe(32)} for n in (1,)
    }}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    return data


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    store: Store
    static_root = Path(__file__).with_name("static")

    def setup(self):
        super().setup()
        self.connection.settimeout(5)
        if isinstance(self.connection, ssl.SSLSocket):
            # Perform the bounded handshake in this connection's worker thread.
            self.connection.do_handshake()

    def log_message(self, *_args):
        # Never log request bodies, bearer tokens or Wi-Fi credentials.
        pass

    def send(self, value, status=200, kind="application/json; charset=utf-8"):
        raw = value if isinstance(value, bytes) else (json.dumps(value, allow_nan=False) + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        if self.headers.get_content_type() != "application/json":
            raise APIError("Content-Type must be application/json.", 415)
        if self.headers.get("Transfer-Encoding"):
            raise APIError("Chunked requests are not supported.")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise APIError("Invalid Content-Length.") from exc
        if not 1 <= length <= 16384:
            raise APIError("JSON bodies must contain 1 to 16384 bytes.", 413)
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError()
            value = json.loads(raw, parse_constant=lambda _v: (_ for _ in ()).throw(ValueError("Nonfinite number")))
        except (ValueError, UnicodeError) as exc:
            raise APIError("Request must contain valid finite JSON.") from exc
        if not isinstance(value, dict):
            raise APIError("Request JSON must be an object.")
        return value

    def do_GET(self):
        try:
            path = urlparse(self.path).path
            assets = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/app.css": ("app.css", "text/css; charset=utf-8")}
            if path in assets:
                filename, kind = assets[path]
                self.send((self.static_root / filename).read_bytes(), kind=kind)
            elif path == "/api/v1/health":
                with self.store.connect() as db:
                    db.execute("SELECT 1").fetchone()
                self.send({"ok": True, "service": "TablePulse doorway backend", "schema_version": 1})
            elif path in ("/api/v1/state", "/api/v1/events", "/api/v1/devices"):
                self.store.authenticate(self.headers.get("Authorization", ""), admin=True)
                state = self.store.state()
                self.send(state if path.endswith("state") else {path.rsplit("/", 1)[1]: state[path.rsplit("/", 1)[1]]})
            elif path == '/api/v1/preview/state':
                self.store.authenticate(self.headers.get('Authorization', ''), admin=True)
                self.send(self.server.preview.snapshot('node-1'))
            else:
                raise APIError("Not found.", 404)
        except APIError as exc:
            self.send({"error": str(exc)}, exc.status)

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            routes = {"/api/v1/events": self.store.ingest, "/api/v1/heartbeat": self.store.heartbeat, "/api/v1/configurations": self.store.configuration}
            if path == '/api/v1/preview':
                identity = self.store.authenticate(self.headers.get('Authorization', ''))
                result = self.server.preview.receive(self.body(), identity)
            elif path.startswith('/api/v1/preview/'):
                self.store.authenticate(self.headers.get('Authorization', ''), admin=True)
                payload = self.body()
                result = self.server.preview.control('node-1', path.rsplit('/', 1)[1], payload.get('seconds', 110))
            elif path == "/api/v1/sensor-mode":
                self.store.authenticate(self.headers.get("Authorization", ""), admin=True)
                from .control import request_resolution
                result = request_resolution(self.store, self.body())
            elif path == '/api/v1/room-reset':
                self.store.authenticate(self.headers.get('Authorization', ''), admin=True)
                result = self.store.reset_room(self.body())
            elif path in ('/api/v1/reviewed-crossings', '/api/v1/manual-crossings'):
                self.store.authenticate(self.headers.get('Authorization', ''), admin=True)
                from .reviewed import add_manual_crossing, confirm_crossing
                record = add_manual_crossing if path.endswith('/manual-crossings') else confirm_crossing
                result = record(self.store, self.body())
            elif path == "/api/v1/reconciliations":
                self.store.authenticate(self.headers.get("Authorization", ""), admin=True)
                result = self.store.reconcile(self.body())
            elif path in routes:
                identity = self.store.authenticate(self.headers.get("Authorization", ""))
                result = routes[path](self.body(), identity)
            else:
                raise APIError("Not found.", 404)
            self.send(result)
        except APIError as exc:
            self.send({"error": str(exc)}, exc.status)
        except TimeoutError:
            self.send({"error": "Request timed out."}, 408)


def create_hardware_server(data_dir, host="127.0.0.1", port=8766, cert=None, key=None, allow_insecure_lan=False, preview=None):
    if host not in ("127.0.0.1", "localhost", "::1") and not cert and not allow_insecure_lan:
        raise ValueError("LAN mode requires TLS or explicit --allow-insecure-lan for isolated bench testing.")
    if bool(cert) != bool(key):
        raise ValueError("Supply both --tls-cert and --tls-key.")
    credentials = load_credentials(data_dir / "credentials.json")
    store = Store(data_dir / "tablepulse.sqlite3", credentials)
    handler = type("ConfiguredHandler", (Handler,), {"store": store})
    server = ThreadingHTTPServer((host, port), handler)
    from .preview import PreviewHub
    server.preview = preview if preview is not None else PreviewHub()
    server.daemon_threads = True
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        # An unfinished ESP32 connection must not block the listener's accept.
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server
