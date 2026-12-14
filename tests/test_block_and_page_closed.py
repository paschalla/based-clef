"""Unit and headless local-HTTP integration tests for driver lifecycle, mid-run page close, and anti-bot block detection."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock

from based_clef import (
    Agent,
    BrowserBlockedError,
    BrowserDriver,
    BrowserNotStartedError,
    BrowserPageClosedError,
    Config,
    Telemetry,
    build,
    detect_block_screen,
)
import decision_agent.cli as da_cli
import decision_agent.mcp_server as da_mcp
from decision_agent import trace as da_trace


class _BlockFixtureHandler(BaseHTTPRequestHandler):
    try_again_clicks: int = 0

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/normal":
            html = b"""<!doctype html>
<html><head><title>Operator Sign In</title></head>
<body>
  <h1>Sign In</h1>
  <label>Email or phone<input id="email" type="email" placeholder="Email or phone"></label>
  <button id="next" type="button">Next</button>
</body></html>"""
            self._send_html(html)
            return

        if self.path == "/v3/signin/rejected":
            html = """<!doctype html>
<html><head><title>Sign in - Google Accounts</title></head>
<body>
  <h1>Couldn’t sign you in</h1>
  <p>This browser or app may not be secure. Try using a different browser.</p>
  <a id="try-again" href="/clicked-try-again">Try again</a>
</body></html>""".encode("utf-8")
            self._send_html(html)
            return

        if self.path == "/clicked-try-again":
            type(self).try_again_clicks += 1
            self._send_html(b"<html><head><title>Should Never Reach</title></head><body>CLICKED</body></html>")
            return

        if self.path == "/cf-interstitial":
            html = b"""<!doctype html>
<html><head><title>Just a moment...</title></head>
<body>
  <div id="challenge-running">Checking your browser...</div>
  <p>Verify you are human by completing the action below.</p>
  <button id="dummy">Continue</button>
</body></html>"""
            self._send_html(html)
            return

        if self.path.startswith("/cdn-cgi/challenge-platform/"):
            html = b"""<!doctype html>
<html><head><title>Turnstile Widget</title></head>
<body><div>Cloudflare Turnstile</div></body></html>"""
            self._send_html(html)
            return

        if self.path == "/cf-login-iframe":
            html = b"""<!doctype html>
<html><head><title>Cloudflare Dashboard | Log in</title></head>
<body>
  <form>
    <label>Email<input id="e" type="email"></label>
    <label>Password<input id="p" type="password"></label>
    <iframe
      title="Widget containing a Cloudflare security challenge"
      src="/cdn-cgi/challenge-platform/h/g/turnstile/if/ov2/av0/0"
      style="width: 300px; height: 65px; border: 0; display: block;"
    ></iframe>
    <button type="submit">Log in</button>
  </form>
</body></html>"""
            self._send_html(html)
            return

        if self.path == "/login-to-rejected":
            html = b"""<!doctype html>
<html><head><title>SSO Portal</title></head>
<body>
  <a id="sso-btn" href="/v3/signin/rejected">Continue to SSO</a>
</body></html>"""
            self._send_html(html)
            return

        if self.path == "/benign-cloudflare-docs":
            html = b"""<!doctype html>
<html><head><title>Cloudflare Clef & OAuth Architecture</title></head>
<body>
  <h1>@cf/cloudflare/clef-flash Integration Guide</h1>
  <p>Configure OAuth 2.0 callback routes and Cloudflare Workers AI tokens.</p>
  <button id="ok">Read Docs</button>
</body></html>"""
            self._send_html(html)
            return

        self.send_response(404)
        self.end_headers()

    def _send_html(self, html: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)


class TestBlockDetectorPure(unittest.TestCase):
    def test_detect_block_screen_variants_and_benign_pages(self) -> None:
        # 1. Exact Google OAuth /v3/signin/rejected
        blk_oauth = detect_block_screen({
            "url": "https://accounts.google.com/v3/signin/rejected?chl=1",
            "title": "Sign in - Google Accounts",
            "text": "Couldn’t sign you in This browser or app may not be secure. Try again",
            "block_signals": [],
        })
        self.assertIsNotNone(blk_oauth)
        assert blk_oauth is not None
        self.assertEqual(blk_oauth["kind"], "oauth_rejected")

        # 2. Cloudflare Turnstile via cross-origin iframe signal even when body text is normal login form
        blk_iframe = detect_block_screen({
            "url": "https://dash.cloudflare.com/login",
            "title": "Log in | Cloudflare",
            "text": "Log in to Cloudflare Email Password Log in",
            "block_signals": ["cf_turnstile_iframe"],
        })
        self.assertIsNotNone(blk_iframe)
        assert blk_iframe is not None
        self.assertEqual(blk_iframe["kind"], "turnstile")

        # 3. Cloudflare full-page Attention Required
        blk_attn = detect_block_screen({
            "url": "https://dash.cloudflare.com/",
            "title": "Attention Required! | Cloudflare",
            "text": "Sorry, you have been blocked",
            "block_signals": [],
        })
        self.assertIsNotNone(blk_attn)
        assert blk_attn is not None
        self.assertEqual(blk_attn["kind"], "turnstile")

        # 4. Generic CAPTCHA challenge iframe
        blk_cap = detect_block_screen({
            "url": "https://portal.example.com/login",
            "title": "Sign in",
            "text": "Sign in",
            "block_signals": ["captcha_challenge_iframe"],
        })
        self.assertIsNotNone(blk_cap)
        assert blk_cap is not None
        self.assertEqual(blk_cap["kind"], "bot_challenge")

        # 5. Benign pages mentioning Cloudflare, Turnstile docs, or OAuth must NOT false-positive
        for benign in (
            {
                "url": "file:///demo/portal.html",
                "title": "Cloud Developer Sandbox — API Console",
                "text": "Filtered catalog for clef-flash — @cf/cloudflare/clef-flash ready (~200ms).",
                "block_signals": [],
            },
            {
                "url": "https://developers.cloudflare.com/workers-ai/",
                "title": "Workers AI | Cloudflare Docs",
                "text": "Sign in with OAuth or Cloudflare API token to run models.",
                "block_signals": [],
            },
            {
                "url": "https://accounts.google.com/v3/signin/identifier",
                "title": "Sign in - Google Accounts",
                "text": "Sign in Use your Google Account Email or phone Next",
                "block_signals": [],
            },
        ):
            self.assertIsNone(detect_block_screen(benign), f"Unexpected false positive on {benign['url']}")


class TestDriverNotStartedVsPageClosedAndBlocks(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _BlockFixtureHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_log_dir = os.environ.get("BASED_CLEF_LOG_DIR")
        os.environ["BASED_CLEF_LOG_DIR"] = self._tmp.name
        _BlockFixtureHandler.try_again_clicks = 0

    def tearDown(self) -> None:
        if self._prev_log_dir is None:
            os.environ.pop("BASED_CLEF_LOG_DIR", None)
        else:
            os.environ["BASED_CLEF_LOG_DIR"] = self._prev_log_dir
        self._tmp.cleanup()

    async def test_unstarted_driver_raises_browser_not_started_error(self) -> None:
        br = BrowserDriver(headless=True)
        for coro_fn in (
            lambda: br.snapshot(),
            lambda: br.goto("http://example.com"),
            lambda: br.screenshot_b64(),
            lambda: br.press("Enter"),
            lambda: br.scroll(200),
        ):
            with self.subTest(coro=coro_fn):
                with self.assertRaises(BrowserNotStartedError):
                    await coro_fn()
        with self.assertRaises(BrowserNotStartedError):
            br._loc(1)

        # Agent.run against an unstarted BrowserDriver reports driver_not_started (not AssertionError)
        cfg = Config(headless=True, offline=True, step_delay=0.0, vision=False)
        tel = Telemetry()
        rt = build(cfg)
        try:
            ok = await rt.agent.run("Check page", {}, f"http://127.0.0.1:{self.port}/normal")
            self.assertFalse(ok)
            self.assertEqual(rt.agent.last_reason, "driver_not_started")
        finally:
            await rt.shutdown()

    async def test_started_driver_after_page_close_raises_page_closed_and_emits_error_page_closed(self) -> None:
        tel = Telemetry()
        events: list[dict] = []
        tel.subscribe(events.append)
        br = BrowserDriver(headless=True, tel=tel, surface="test")
        await br.start()
        try:
            target_url = f"http://127.0.0.1:{self.port}/normal"
            await br.goto(target_url)
            snap = await br.snapshot()
            self.assertEqual(snap["title"], "Operator Sign In")

            assert br.page is not None
            await br.page.close()
            await asyncio.sleep(0.05)

            self.assertFalse(br.is_alive())
            with self.assertRaises(BrowserPageClosedError) as ctx:
                await br.snapshot()
            self.assertIn("/normal", ctx.exception.last_url)
            self.assertEqual(ctx.exception.last_title, "Operator Sign In")
            self.assertGreaterEqual(ctx.exception.lived_s, 0.0)
            self.assertNotIn("BrowserDriver not started", str(ctx.exception))

            with self.assertRaises(BrowserPageClosedError):
                await br.fill(1, "user@example.com")

            rep_w = await br.wait_ready(timeout_ms=500, quiet_ms=100)
            self.assertEqual(rep_w.reason, "error:page_closed")
            self.assertIn("/normal", rep_w.url)

            rep_s = await br.settle_action({}, action="fill", timeout_ms=500, quiet_ms=100)
            self.assertEqual(rep_s.reason, "error:page_closed")
            self.assertFalse(any(e.get("kind") == "ready" and e.get("msg") == "error:no_page" for e in events))
        finally:
            await br.close()

    async def test_mid_step_window_close_during_fill_fails_fast_without_false_not_started(self) -> None:
        # Replays Step #2 of run 3f1fba8e4357: window closes during fill while step_delay=0.6s is active.
        cfg = Config(headless=True, offline=True, step_delay=0.6, vision=False)
        rt = build(cfg)
        events: list[dict] = []
        rt.tel.subscribe(events.append)
        try:
            await rt.ensure_started()
            assert isinstance(rt.driver, BrowserDriver)
            await rt.driver.goto(f"http://127.0.0.1:{self.port}/normal")

            async def decide_fill_email(_state, _questions, images_b64=None):
                return {
                    "answers": {
                        "done": {"noul": 0.01},
                        "target": {"choice": "1", "confidence": 0.96},
                        "action": {"choice": "fill", "confidence": 0.96},
                        "sensitive": {"noul": 0.01},
                    }
                }

            rt.clef.decide = decide_fill_email  # type: ignore[method-assign]
            real_page = rt.driver.page
            assert real_page is not None

            async def close_during_fill(_el_id: int, _text: str) -> None:
                await real_page.close()
                raise RuntimeError("Target page, context or browser has been closed")

            rt.driver.fill = close_during_fill  # type: ignore[method-assign]

            t0 = time.monotonic()
            ok = await rt.agent.run("Sign in", {"email": "andy@paschalla.dev"}, None)
            elapsed = time.monotonic() - t0

            self.assertFalse(ok)
            self.assertEqual(rt.agent.last_outcome, "failed")
            self.assertEqual(rt.agent.last_reason, "page_closed")
            # Must abort BEFORE the 0.6s obs_pause and WITHOUT step retries
            self.assertLess(elapsed, 0.5)
            self.assertFalse(any("BrowserDriver not started" in json.dumps(e) for e in events))
            self.assertFalse(any(e.get("kind") == "ready" and e.get("msg") == "error:no_page" for e in events))

            summary = da_trace.summarize_run(rt.agent.run_id)
            self.assertEqual(summary["reason"], "page_closed")
            self.assertIn("Browser page/window closed", summary["error"])
        finally:
            await rt.shutdown()

    async def test_oauth_rejected_turnstile_and_cli_mcp_trace_reporting(self) -> None:
        # 1. Google OAuth /v3/signin/rejected: must NOT click 'Try again' and must report blocked:oauth_rejected
        cfg = Config(headless=True, offline=True, step_delay=0.0, vision=False, interactive=False)
        rt = build(cfg)
        rt.clef.decide = AsyncMock()  # type: ignore[method-assign]
        stderr_buf = io.StringIO()
        real_stderr = os_sys_stderr = da_cli.sys.stderr
        da_cli.sys.stderr = stderr_buf
        try:
            ok = await da_cli._plain(
                rt,
                "Sign in with email",
                {"email": "andy@paschalla.dev"},
                f"http://127.0.0.1:{self.port}/v3/signin/rejected",
            )
            self.assertFalse(ok)
            self.assertEqual(_BlockFixtureHandler.try_again_clicks, 0)
            rt.clef.decide.assert_not_awaited()
            self.assertEqual(rt.agent.last_reason, "blocked:oauth_rejected")
            self.assertIn("Task failed (blocked:oauth_rejected)", stderr_buf.getvalue())

            summary = da_trace.summarize_run(rt.agent.run_id)
            self.assertEqual(summary["outcome"], "failed")
            self.assertEqual(summary["reason"], "blocked:oauth_rejected")
            self.assertEqual(summary.get("block_kind"), "oauth_rejected")
        finally:
            da_cli.sys.stderr = os_sys_stderr

        # 2. Cloudflare Turnstile iframe on login page via MCP browser_task
        prev_offline = os.environ.get("BASED_CLEF_OFFLINE")
        prev_headless = os.environ.get("BASED_CLEF_HEADLESS")
        os.environ["BASED_CLEF_OFFLINE"] = "1"
        os.environ["BASED_CLEF_HEADLESS"] = "1"
        da_mcp._runtime = None
        try:
            raw_json = await da_mcp.browser_task(
                "Log in to Cloudflare dashboard",
                url=f"http://127.0.0.1:{self.port}/cf-login-iframe",
                data={"email": "andy@paschalla.dev", "password": "secret"},
                headless=True,
            )
            payload = json.loads(raw_json)
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["reason"], "blocked:turnstile")
            self.assertIn("Turnstile", payload.get("error", ""))
            self.assertEqual(payload.get("blocked", {}).get("kind"), "turnstile")

            # 3. Cloudflare full-page interstitial ("Just a moment...")
            raw_json2 = await da_mcp.browser_task(
                "Open dashboard",
                url=f"http://127.0.0.1:{self.port}/cf-interstitial",
                headless=True,
            )
            payload2 = json.loads(raw_json2)
            self.assertEqual(payload2["status"], "failed")
            self.assertEqual(payload2["reason"], "blocked:turnstile")

            # 4. Post-action navigation onto /v3/signin/rejected caught immediately after Step #1
            raw_json3 = await da_mcp.browser_task(
                "Click 'Continue to SSO'",
                url=f"http://127.0.0.1:{self.port}/login-to-rejected",
                headless=True,
            )
            payload3 = json.loads(raw_json3)
            self.assertEqual(payload3["status"], "failed")
            self.assertEqual(payload3["reason"], "blocked:oauth_rejected")
            self.assertEqual(_BlockFixtureHandler.try_again_clicks, 0)

            # 5. Benign page mentioning Cloudflare & OAuth is NOT blocked
            rt_benign = da_mcp.get_runtime()
            await rt_benign.ensure_started()
            await rt_benign.driver.goto(f"http://127.0.0.1:{self.port}/benign-cloudflare-docs")
            snap_b = await rt_benign.driver.snapshot()
            self.assertEqual(snap_b.get("block_signals"), [])
            self.assertIsNone(detect_block_screen(snap_b))
        finally:
            if da_mcp._runtime is not None:
                await da_mcp._runtime.shutdown()
                da_mcp._runtime = None
            if prev_offline is None:
                os.environ.pop("BASED_CLEF_OFFLINE", None)
            else:
                os.environ["BASED_CLEF_OFFLINE"] = prev_offline
            if prev_headless is None:
                os.environ.pop("BASED_CLEF_HEADLESS", None)
            else:
                os.environ["BASED_CLEF_HEADLESS"] = prev_headless

    async def test_block_preserved_if_window_closes_after_block_recorded(self) -> None:
        cfg = Config(headless=True, offline=True, step_delay=0.0, vision=False)
        rt = build(cfg)
        try:
            await rt.ensure_started()
            assert isinstance(rt.driver, BrowserDriver)
            await rt.driver.goto(f"http://127.0.0.1:{self.port}/normal")

            async def close_after_prior_block(_task: str, _step: int) -> str:
                rt.agent._last_block = {
                    "kind": "turnstile",
                    "summary": "Blocked by Cloudflare Turnstile / anti-bot challenge",
                    "url": "https://dash.cloudflare.com/login",
                    "title": "Just a moment...",
                }
                assert rt.driver.page is not None
                await rt.driver.page.close()
                await rt.driver.snapshot()
                return "ok"

            rt.agent._step = close_after_prior_block  # type: ignore[method-assign]
            ok = await rt.agent.run("Open dashboard", {}, None)
            self.assertFalse(ok)
            self.assertEqual(rt.agent.last_reason, "blocked:turnstile")
            self.assertIn("window closed", rt.agent.last_error)
        finally:
            await rt.shutdown()


if __name__ == "__main__":
    unittest.main()
