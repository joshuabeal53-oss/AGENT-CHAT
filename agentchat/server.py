"""Local HTTP server: the chat page, its live event stream, and the JSON API.

Whoever can call this API can make agents run commands on the Mac, so:
  - it listens on 127.0.0.1 only (unless the config says otherwise);
  - every /api call needs the secret token (a web page cannot guess it);
  - the Host header must be this server's own address, which stops a
    malicious site from reaching it by pointing a domain name at 127.0.0.1;
  - the page is served with a policy that forbids inline or foreign scripts.
"""

from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import queue
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__
from .orchestrator import Hub

log = logging.getLogger("agentchat.server")
WEB_DIR = Path(__file__).parent / "web"
MAX_BODY = 2 * 1024 * 1024
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; "
       "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
       "form-action 'none'; frame-ancestors 'none'")


class HubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, hub: Hub, token: str):
        self.hub = hub
        self.token = token
        host, port = hub.cfg["host"], int(hub.cfg["port"])
        super().__init__((host, port), Handler)
        port = self.server_address[1]
        hub.cfg["port"] = port
        hub.url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}",
                              f"[::1]:{port}", f"{host}:{port}"}
        for extra in hub.cfg.get("allowed_hosts") or []:
            self.allowed_hosts.add(f"{extra}:{port}")


class Handler(BaseHTTPRequestHandler):
    server: HubServer
    server_version = f"AgentChat/{__version__}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:   # quiet access log
        log.debug("%s %s", self.address_string(), fmt % args)

    # ----------------------------------------------------------- output
    def _send(self, status: int, body: bytes, content_type: str,
              extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status: int = 200) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    # ------------------------------------------------------------ guards
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        if host not in self.server.allowed_hosts:
            self._error(403, "unexpected Host header")
            return False
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc.lower() not in self.server.allowed_hosts:
            self._error(403, "cross-site request refused")
            return False
        return True

    def _bearer(self) -> str:
        header = self.headers.get("Authorization") or ""
        return header[7:].strip() if header.lower().startswith("bearer ") else ""

    def _is_owner(self) -> bool:
        supplied = self._bearer()
        return bool(supplied) and hmac.compare_digest(supplied, self.server.token)

    def _require_owner(self) -> bool:
        if self._is_owner():
            return True
        self._error(401, "missing or wrong token; open the page with `agentchat open`")
        return False

    def _body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self._error(413, "request too large")
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._error(400, "body is not JSON")
            return None
        if not isinstance(data, dict):
            self._error(400, "body must be a JSON object")
            return None
        return data

    # --------------------------------------------------------------- GET
    def do_GET(self) -> None:
        if not self._host_ok():
            return
        url = urlparse(self.path)
        path = url.path
        hub = self.server.hub
        if path in ("/", "/index.html", "/app.js", "/style.css"):
            return self._static("index.html" if path == "/" else path.lstrip("/"))
        if path == "/api/health":
            return self._json({"ok": True, "version": __version__, "demo": hub.demo})
        if not path.startswith("/api/"):
            return self._error(404, "not found")
        if not self._require_owner():
            return
        query = parse_qs(url.query)
        if path == "/api/state":
            return self._json(hub.state())
        if path == "/api/messages":
            try:
                after = int(query.get("after", ["0"])[0])
            except ValueError:
                return self._error(400, "after must be a number")
            task = query.get("task", [None])[0]
            return self._json({"messages": hub.store.messages(after, task)})
        if path == "/api/audit":
            return self._json({"audit": hub.store.audit_log()})
        if path == "/api/events":
            return self._events()
        match = re.fullmatch(r"/api/tasks/(t[0-9a-f]+)", path)
        if match:
            task = hub.store.get_task(match.group(1))
            return self._json(task) if task else self._error(404, "no such task")
        self._error(404, "not found")

    def _static(self, name: str) -> None:
        file = WEB_DIR / name
        if not file.is_file():
            return self._error(404, "not found")
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        self._send(200, file.read_bytes(), f"{kind}; charset=utf-8",
                   {"Content-Security-Policy": CSP, "Referrer-Policy": "no-referrer"})

    def _events(self) -> None:
        hub = self.server.hub
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        events = hub.bus.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    event = events.get(timeout=15)
                    payload = f"data: {json.dumps(event)}\n\n".encode()
                except queue.Empty:
                    payload = b": keep-alive\n\n"
                self.wfile.write(payload)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            hub.bus.unsubscribe(events)

    # -------------------------------------------------------------- POST
    def do_POST(self) -> None:
        if not self._host_ok():
            return
        path = urlparse(self.path).path
        hub = self.server.hub
        if path == "/api/ask":
            return self._ask()
        if not self._require_owner():
            return
        body = self._body()
        if body is None:
            return
        if path == "/api/send":
            text = str(body.get("text") or "").strip()
            if not text:
                return self._error(400, "text is empty")
            return self._json(hub.submit(text))
        if path == "/api/settings":
            return self._json(hub.update_settings(body))
        match = re.fullmatch(r"/api/prompts/(p[0-9a-f]+)", path)
        if match:
            decision = body.get("decision")
            if decision not in ("approved", "denied"):
                return self._error(400, "decision must be approved or denied")
            prompt = hub.resolve_prompt(match.group(1), decision,
                                        str(body.get("answer") or ""))
            return self._json(prompt) if prompt else self._error(404, "no such prompt")
        match = re.fullmatch(r"/api/tasks/(t[0-9a-f]+)/cancel", path)
        if match:
            return self._json({"cancelled": hub.cancel(match.group(1))})
        self._error(404, "not found")

    def _ask(self) -> None:
        """An agent running in a shell messages a teammate.

        Uses the task token the hub put in that agent's environment: who is
        asking, for which task, and how deep comes from the token, not from
        the request, so it cannot be spoofed."""
        hub = self.server.hub
        record = hub.task_token(self._bearer())
        if record is None:
            return self._error(401, "ask needs the task token an agent is started with")
        body = self._body()
        if body is None:
            return
        task_id, caller, depth = record
        try:
            reply = hub.ask(caller=caller, target=str(body.get("agent") or ""),
                            message=str(body.get("message") or ""),
                            task_id=task_id, depth=depth)
        except ValueError as exc:
            return self._error(409, str(exc))
        self._json({"reply": reply})


def serve(hub: Hub, token: str) -> HubServer:
    return HubServer(hub, token)
