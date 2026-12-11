"""Serveur principal ANERA (HTTP + WebSocket LAN + Médias Range + Frontend PWA) — sans forfait internet."""

from __future__ import annotations
import json
import mimetypes
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

# Permet l'exécution directe : python3 server/server.py
_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from server.config.settings import FRONTEND_DIR, HOST, MAX_UPLOAD_BYTES, PORT, ensure_directories, get_local_lan_ips
from server.database import db
from server.options.accueil import routes as accueil_routes
from server.options.auth import routes as auth_routes
from server.options.explorer import routes as explorer_routes
from server.options.media.storage import resolve_media_path
from server.options.messages import routes as messages_routes
from server.options.notifications import routes as notif_routes
from server.options.profil import routes as profil_routes
from server.options.publier import routes as publier_routes
from server.realtime.ws_hub import HUB, perform_handshake_and_loop
from server.security import auth_tokens

ROUTE_HANDLERS = (
    auth_routes.handle,
    accueil_routes.handle,
    explorer_routes.handle,
    publier_routes.handle,
    messages_routes.handle,
    profil_routes.handle,
    notif_routes.handle,
)


class AneraRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > MAX_UPLOAD_BYTES * 2:
            raise ValueError("Requête trop volumineuse")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def _current_user_id(self, query: dict[str, list[str]]) -> str | None:
        auth_header = self.headers.get("Authorization", "")
        token = None
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        elif "token" in query:
            token = query["token"][0]
        return auth_tokens.verify_token(token)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        # Mise à niveau WebSocket LAN (/ws?token=...)
        if path == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            uid = self._current_user_id(query)
            if not uid:
                self._send_json(401, {"error": "Token WebSocket invalide"})
                return
            perform_handshake_and_loop(self, uid)
            return

        if path == "/api/network/info":
            ips = get_local_lan_ips()
            actual_port = getattr(self.server, "server_port", PORT)
            urls = [f"http://{ip}:{actual_port}/app.html" for ip in ips]
            self._send_json(200, {"ips": ips, "port": actual_port, "urls": urls, "onlineCount": len(HUB.online_user_ids())})
            return

        if path.startswith("/api/"):
            self._dispatch_api("GET", path, query)
            return

        if path.startswith("/media/"):
            self._serve_media(path)
            return

        self._serve_frontend(path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        self._dispatch_api("POST", unquote(parsed.path), parse_qs(parsed.query))

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        self._dispatch_api("PUT", unquote(parsed.path), parse_qs(parsed.query))

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        self._dispatch_api("DELETE", unquote(parsed.path), parse_qs(parsed.query))

    def _dispatch_api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        try:
            body = self._read_json_body() if method in ("POST", "PUT", "DELETE") else {}
        except ValueError as exc:
            self._send_json(413, {"error": str(exc)})
            return
        except Exception:
            self._send_json(400, {"error": "JSON invalide"})
            return

        user_id = self._current_user_id(query)
        for handler in ROUTE_HANDLERS:
            result = handler(method, path, body, query, user_id)
            if result is not None:
                status, payload = result
                self._send_json(status, payload)
                return

        self._send_json(404, {"error": f"Route inconnue : {path}"})

    def _serve_media(self, path: str) -> None:
        file_path = resolve_media_path(path)
        if not file_path:
            self._send_json(404, {"error": "Média introuvable"})
            return

        size = file_path.stat().st_size
        mime, _ = mimetypes.guess_type(str(file_path))
        mime = mime or "application/octet-stream"

        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            try:
                spec = range_header[6:].split(",")[0].strip()
                start_s, end_s = spec.split("-", 1)
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else size - 1
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                chunk_len = end - start + 1
                with file_path.open("rb") as f:
                    f.seek(start)
                    data = f.read(chunk_len)
                self.send_response(206)
                self.send_header("Content-Type", mime)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(len(data)))
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(data)
                return
            except Exception:
                pass

        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=604800")
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _serve_frontend(self, path: str) -> None:
        rel = "app.html" if path in ("", "/") else path.lstrip("/")
        target = (FRONTEND_DIR / rel).resolve()
        try:
            target.relative_to(FRONTEND_DIR.resolve())
        except ValueError:
            self._send_json(403, {"error": "Accès interdit"})
            return

        if not target.is_file():
            target = (FRONTEND_DIR / "app.html").resolve()

        data = target.read_bytes()
        mime, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".json":
            mime = "application/manifest+json; charset=utf-8"
        elif target.suffix == ".js":
            mime = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            mime = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            mime = "text/html; charset=utf-8"
        else:
            mime = mime or "application/octet-stream"

        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        if target.name == "sw.js":
            self.send_header("Service-Worker-Allowed", "/")
        self.end_headers()
        self.wfile.write(data)


def run_server(host: str = HOST, port: int = PORT) -> ThreadingHTTPServer:
    ensure_directories()
    db.get_conn()
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, port), AneraRequestHandler)
    return server


if __name__ == "__main__":
    srv = run_server()
    ips = get_local_lan_ips()
    print("=== Serveur ANERA (Sans forfait internet · Réseau local / Wi-Fi) ===")
    print(f"Écoute sur {HOST}:{PORT}")
    for ip in ips:
        print(f"  -> Smartphone / Navigateur : http://{ip}:{PORT}/app.html")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt du serveur ANERA.")
        srv.server_close()
