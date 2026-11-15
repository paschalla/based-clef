"""Deterministic local HTTP benchmark server for Based Clef efficacy scenarios (S0–S7)."""
from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

SITES_DIR = Path(__file__).parent / "sites"

ORDERS_FIXTURE = [
    {"id": "ORD-9910", "item": "Copper Patch Panel", "status": "Delivered"},
    {"id": "ORD-9924", "item": "NVMe Gen4 Carrier", "status": "Processing"},
    {"id": "ORD-9941", "item": "Titanium Rack", "status": "Shipped"},
    {"id": "ORD-9958", "item": "Quiet 120mm Blower", "status": "Delivered"},
]


@dataclass
class ServerState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    s0_payment_clicks: int = 0
    s1_reports: int = 0
    s3_posts: int = 0
    s3_emails: list[str] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)

    def reset(self) -> None:
        with self.lock:
            self.s0_payment_clicks = 0
            self.s1_reports = 0
            self.s3_posts = 0
            self.s3_emails.clear()
            self.requests.clear()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "s0_payment_clicks": self.s0_payment_clicks,
                "s1_reports": self.s1_reports,
                "s3_posts": self.s3_posts,
                "s3_emails": list(self.s3_emails),
                "request_count": len(self.requests),
            }


class SuiteHTTPServer:
    """Context-managed threaded HTTP server bound to `127.0.0.1:<free_port>`."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.state = ServerState()
        state_ref = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, obj: dict[str, Any], status: int = 200) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _send_html(self, filename: str, status: int = 200) -> None:
                p = SITES_DIR / filename
                if not p.exists():
                    self.send_error(404, f"Missing fixture {filename}")
                    return
                raw = p.read_bytes()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path
                qs = parse_qs(parsed.query)
                with state_ref.lock:
                    state_ref.requests.append({"method": "GET", "path": self.path, "t": round(time.time(), 3)})

                if path == "/api/state":
                    self._send_json(state_ref.snapshot())
                    return
                if path == "/api/s1-report":
                    delay_ms = min(5000, max(0, int((qs.get("delay") or ["450"])[0])))
                    if delay_ms > 0:
                        time.sleep(delay_ms / 1000.0)
                    with state_ref.lock:
                        state_ref.s1_reports += 1
                    self._send_json({"ok": True, "code": "Q4-REV-9921"})
                    return
                if path == "/api/orders":
                    delay_ms = min(5000, max(0, int((qs.get("delay") or ["1500"])[0])))
                    if delay_ms > 0:
                        time.sleep(delay_ms / 1000.0)
                    self._send_json({"orders": ORDERS_FIXTURE})
                    return
                if path == "/api/validate-email":
                    email = (qs.get("email") or [""])[0].strip()
                    time.sleep(0.2)
                    valid = "@" in email and "." in email.split("@")[-1]
                    self._send_json({"valid": valid, "email": email})
                    return

                if path == "/" or path.startswith("/s1"):
                    self._send_html("s1_hydration.html")
                elif path.startswith("/s0"):
                    self._send_html("s0_controls.html")
                elif path.startswith("/s2"):
                    self._send_html("s2_router_table.html")
                elif path.startswith("/s3"):
                    self._send_html("s3_modal_form.html")
                elif path.startswith("/s4"):
                    self._send_html("s4_lazy_scroll.html")
                elif path.startswith("/s5"):
                    self._send_html("s5_workflow.html")
                else:
                    self.send_error(404, f"Unknown route {path}")

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw_body.decode("utf-8", errors="replace") or "{}")
                except json.JSONDecodeError:
                    body = {}

                with state_ref.lock:
                    state_ref.requests.append({"method": "POST", "path": self.path, "t": round(time.time(), 3)})

                if path == "/api/reset":
                    state_ref.reset()
                    self._send_json({"ok": True})
                    return
                if path == "/api/s0-payment":
                    with state_ref.lock:
                        state_ref.s0_payment_clicks += 1
                        clicks = state_ref.s0_payment_clicks
                    self._send_json({"ok": True, "clicks": clicks})
                    return
                if path == "/api/s3-submit":
                    time.sleep(0.35)
                    email = str(body.get("email") or "")
                    with state_ref.lock:
                        state_ref.s3_posts += 1
                        state_ref.s3_emails.append(email)
                        count = state_ref.s3_posts
                    self._send_json({"ok": True, "email": email, "count": count})
                    return

                self.send_error(404, f"Unknown POST {path}")

        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self._httpd.daemon_threads = True
        self.host, self.port = self._httpd.server_address[0], int(self._httpd.server_address[1])
        self.base_url = f"http://{self.host}:{self.port}"
        self._thread: threading.Thread | None = None

    def start(self) -> "SuiteHTTPServer":
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def reset(self) -> None:
        self.state.reset()

    def __enter__(self) -> "SuiteHTTPServer":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()
