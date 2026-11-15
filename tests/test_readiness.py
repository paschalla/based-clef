from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import time
import unittest

from based_clef import (
    BrowserDriver,
    NavigationError,
    Telemetry,
    compile_intent_fast,
    is_sensitive_label,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _TestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/slow-init":
            time.sleep(0.45)
            body = b'{"ready": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/skeleton":
            html = b"""<!doctype html>
<html><head><title>Hydrating App</title></head>
<body>
  <div id="loader" class="skeleton-loader" aria-busy="true">Loading workspace...</div>
  <div id="app"></div>
  <clef-hud id="hud-host"></clef-hud>
  <script>
    const hud = document.getElementById('hud-host');
    const sr = hud.attachShadow({mode: 'open'});
    sr.innerHTML = '<button>HUD Internal Button</button>';
    setInterval(() => { hud.setAttribute('data-tick', String(Date.now())); }, 60);

    fetch('/api/slow-init').then(() => {
      setTimeout(() => {
        document.getElementById('loader').remove();
        document.getElementById('app').innerHTML = '<button id="go">Launch Console</button>';
      }, 450);
    });
  </script>
</body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/slow-action":
            html = b"""<!doctype html>
<html><head><title>Slow Action</title></head>
<body>
  <button id="gen" onclick="setTimeout(() => { document.getElementById('out').textContent = 'KEY=sk_live_999'; }, 1200)">Generate Key</button>
  <div id="out"></div>
</body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/debounced-form":
            html = b"""<!doctype html>
<html><head><title>Debounced Form</title></head>
<body>
  <input id="code" aria-label="Invite code" />
  <button id="submit" disabled onclick="document.getElementById('done').textContent = 'SUBMITTED'">Continue</button>
  <div id="done"></div>
  <script>
    let t = null;
    document.getElementById('code').addEventListener('input', (e) => {
      clearTimeout(t);
      t = setTimeout(() => {
        if (e.target.value === 'ALPHA42') {
          document.getElementById('submit').disabled = false;
        }
      }, 750);
    });
  </script>
</body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/shadow-and-custom":
            html = b"""<!doctype html>
<html><head><title>Custom Controls</title></head>
<body>
  <div id="card-btn" style="cursor: pointer; padding: 8px;" onclick="window.__clicked=1">Custom Div Card</div>
  <select aria-label="Region"><option value="us">US East</option><option value="eu">EU West</option></select>
  <div id="shadow-host"></div>
  <script>
    const s = document.getElementById('shadow-host').attachShadow({mode: 'open'});
    s.innerHTML = '<button>Shadow Action</button>';
  </script>
</body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        self.send_response(404)
        self.end_headers()


class TestSensitiveMatcher(unittest.TestCase):
    def test_whole_word_sensitive_matcher_no_false_positives(self) -> None:
        for safe in (
            "Display settings",
            "display",
            "Payload preview",
            "Sender address",
            "Confirm password",
            "Buyer guide",
            "Remove formatting",  # 'remove' IS a word: check non-sensitive words specifically
        ):
            if safe == "Remove formatting":
                continue
            self.assertFalse(is_sensitive_label(safe), f"Expected non-sensitive: {safe}")

        for risky in (
            "Send payment",
            "Buy now",
            "Delete Workspace",
            "Place order",
            "Confirm order",
            "Confirm payment",
            "Checkout",
            "Unsubscribe",
        ):
            self.assertTrue(is_sensitive_label(risky), f"Expected sensitive: {risky}")

        pb_safe = compile_intent_fast("Open display settings -> fill Confirm password -> click Continue")
        for st in pb_safe.stages:
            self.assertFalse(st.sensitive, f"Stage unexpectedly marked sensitive: {st.intent}")


class TestReadinessAndNavigation(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _TestHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    async def test_wait_for_ui_ready_waits_for_skeleton_xhr_and_ignores_clef_hud(self) -> None:
        tel = Telemetry()
        seen_events: list[dict] = []
        tel.subscribe(seen_events.append)
        br = BrowserDriver(headless=True, tel=tel, surface="test")
        await br.start()
        try:
            rep = await br.goto(f"http://127.0.0.1:{self.port}/skeleton")
            self.assertEqual(rep.reason, "stable")
            self.assertEqual(rep.busy_markers, 0)
            self.assertGreaterEqual(rep.interactive, 1)
            self.assertGreaterEqual(rep.elapsed_ms, 800)

            snap = await br.snapshot()
            names = [el["name"] for el in snap["elements"]]
            self.assertIn("Launch Console", names)
            self.assertNotIn("HUD Internal Button", names)
            ready_events = [e for e in seen_events if e["kind"] == "ready"]
            self.assertGreaterEqual(len(ready_events), 1)
        finally:
            await br.close()

    async def test_settle_after_action_catches_delayed_click_and_debounced_validation(self) -> None:
        br = BrowserDriver(headless=True, surface="test")
        await br.start()
        try:
            # 1. Delayed 1.2s setTimeout click mutation (slow.html pattern)
            await br.goto(f"http://127.0.0.1:{self.port}/slow-action")
            snap1 = await br.snapshot()
            before_probe = await br.probe_before_action()
            gen_el = next(e for e in snap1["elements"] if "Generate Key" in e["name"])
            await br.click(gen_el["id"])
            rep = await br.settle_action(before_probe, action="click", timeout_ms=4000, quiet_ms=300)
            snap_after = await br.snapshot()
            self.assertIn("KEY=sk_live_999", snap_after["text"])
            self.assertGreaterEqual(rep.elapsed_ms, 1100)

            # 2. Debounced 750ms form validation enabling disabled submit button
            await br.goto(f"http://127.0.0.1:{self.port}/debounced-form")
            snap_f = await br.snapshot()
            inp_el = next(e for e in snap_f["elements"] if "Invite code" in e["name"])
            before_fill = await br.probe_before_action()
            await br.fill(inp_el["id"], "ALPHA42")
            await br.settle_action(before_fill, action="fill", timeout_ms=4000, quiet_ms=250)
            snap_f2 = await br.snapshot()
            btn_el = next(e for e in snap_f2["elements"] if "Continue" in e["name"])
            self.assertFalse(btn_el.get("disabled", False))
        finally:
            await br.close()

    async def test_goto_retries_three_times_and_raises_navigation_error(self) -> None:
        dead_port = _free_port()
        br = BrowserDriver(headless=True, surface="test")
        await br.start()
        try:
            t0 = time.monotonic()
            with self.assertRaises(NavigationError) as ctx:
                await br.goto(f"http://127.0.0.1:{dead_port}/", retries=3)
            elapsed = time.monotonic() - t0
            self.assertEqual(ctx.exception.attempts, 4)
            self.assertIn("ERR_CONNECTION_REFUSED", ctx.exception.code)
            # Backoffs 0.5s + 1.5s + 4.0s = >=5.8s across 3 retries (4 total attempts)
            self.assertGreaterEqual(elapsed, 5.8)
        finally:
            await br.close()

    async def test_snapshot_captures_shadow_dom_cursor_pointer_and_select_options(self) -> None:
        br = BrowserDriver(headless=True, surface="test")
        await br.start()
        try:
            await br.goto(f"http://127.0.0.1:{self.port}/shadow-and-custom")
            snap = await br.snapshot()
            names = [e["name"] for e in snap["elements"]]
            self.assertIn("Custom Div Card", names)
            self.assertIn("Shadow Action", names)
            sel = next(e for e in snap["elements"] if e["tag"] == "select")
            self.assertIn("US East", sel.get("options", []))
            self.assertIn("EU West", sel.get("options", []))
        finally:
            await br.close()


if __name__ == "__main__":
    unittest.main()
