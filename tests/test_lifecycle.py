from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import sys
import threading
import unittest
from unittest.mock import AsyncMock

from based_clef import (
    BackendUnreachableError,
    BrowserDriver,
    Config,
    OpenAIDecisionClient,
    Telemetry,
    build,
)
import decision_agent.mcp_server as da_mcp


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LifecycleHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v1/models":
            body = b'{"data": [{"id": "local-vlm"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/pay":
            html = b"""<!doctype html>
<html><head><title>Checkout</title></head>
<body>
  <button id="pay-btn" onclick="document.getElementById('status').textContent = 'PAYMENT_SENT'">Send payment</button>
  <div id="status">READY</div>
</body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/tab1":
            html = b"""<!doctype html>
<html><head><title>Tab One</title></head>
<body>
  <a id="open-tab" href="/tab2" target="_blank">Open Portal Tab</a>
</body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/tab2":
            html = b"""<!doctype html>
<html><head><title>Tab Two</title></head>
<body>
  <h1>PORTAL_TAB_READY</h1>
  <button id="confirm-portal">Acknowledge</button>
</body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/verify-app":
            html = b"""<!doctype html>
<html><head><title>Token Generator</title></head>
<body>
  <button id="gen" onclick="document.getElementById('out').textContent = 'API_KEY_READY'">Generate Token</button>
  <div id="out">IDLE</div>
</body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/v1/chat/completions":
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            content = json.dumps({
                "done_p": 0.05,
                "target": "1",
                "target_conf": 0.93,
                "action": "click",
                "action_conf": 0.95,
                "sensitive_p": 0.02,
            })
            resp = json.dumps({
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 20},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return
        self.send_response(404)
        self.end_headers()


class TestLifecycleAndMCP(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _LifecycleHTTPHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    async def test_post_condition_done_gate_rejects_premature_done_and_checks_literals(self) -> None:
        cfg = Config(headless=True, offline=True, step_delay=0.0, vision=False)
        rt = build(cfg)
        calls = 0

        async def scripted_decide(state, questions, images_b64=None):
            nonlocal calls
            calls += 1
            text_now = state.get("page_text", "") if isinstance(state, dict) else ""
            # Step 1: falsely claim done BEFORE 'API_KEY_READY' is on page!
            if calls == 1:
                return {
                    "answers": {
                        "done": {"noul": 0.95},
                        "target": {"choice": "0", "confidence": 0.92},
                        "action": {"choice": "wait", "confidence": 0.92},
                        "sensitive": {"noul": 0.01},
                    }
                }
            # Step 2: click #1 ("Generate Token")
            if "API_KEY_READY" not in text_now:
                return {
                    "answers": {
                        "done": {"noul": 0.05},
                        "target": {"choice": "1", "confidence": 0.95},
                        "action": {"choice": "click", "confidence": 0.95},
                        "sensitive": {"noul": 0.02},
                    }
                }
            # Step 3 + 2x verify pass: legitimately done once API_KEY_READY is visible
            return {
                "answers": {
                    "done": {"noul": 0.96},
                    "target": {"choice": "0", "confidence": 0.95},
                    "action": {"choice": "wait", "confidence": 0.95},
                    "sensitive": {"noul": 0.01},
                }
            }

        rt.clef.decide = scripted_decide  # type: ignore[method-assign]
        try:
            ok = await rt.run_task(
                "Click 'Generate Token' and verify 'API_KEY_READY'",
                {},
                f"http://127.0.0.1:{self.port}/verify-app",
            )
            self.assertTrue(ok)
            self.assertEqual(rt.agent.last_verification["passes"], 2)
            self.assertIn("API_KEY_READY", rt.agent.last_verification["evidence"])
            # Call 1 was rejected by literal check; call 2 clicked; calls 3 & 4 passed 2x done!
            self.assertGreaterEqual(calls, 4)
        finally:
            await rt.shutdown()

    async def test_noninteractive_sensitive_gate_and_concurrent_wait_answer(self) -> None:
        # 1. Policy 'deny' (headless default): must NOT click "Send payment", returns awaiting_input
        cfg_deny = Config(headless=True, offline=True, interactive=False, on_ask="deny", step_delay=0.0, vision=False)
        rt_deny = build(cfg_deny)
        try:
            await rt_deny.ensure_started()
            ok = await rt_deny.agent.run("Click 'Send payment'", {}, f"http://127.0.0.1:{self.port}/pay")
            self.assertFalse(ok)
            self.assertTrue(rt_deny.agent.awaiting_input)
            self.assertEqual(rt_deny.agent.last_reason, "awaiting_input")
            snap = await rt_deny.driver.snapshot()
            self.assertNotIn("PAYMENT_SENT", snap["text"])
        finally:
            await rt_deny.shutdown()

        # 2. Policy 'wait': holds until submit_answer("yes") arrives concurrently, then completes!
        cfg_wait = Config(headless=True, offline=True, interactive=False, on_ask="wait", ask_timeout=5.0, step_delay=0.0, vision=False)
        rt_wait = build(cfg_wait)
        try:
            async def approve_when_waiting() -> None:
                for _ in range(50):
                    if rt_wait.agent.awaiting_input:
                        rt_wait.agent.submit_answer("yes")
                        return
                    await asyncio.sleep(0.05)

            approver = asyncio.create_task(approve_when_waiting())
            ok2 = await rt_wait.run_task("Click 'Send payment'", {}, f"http://127.0.0.1:{self.port}/pay")
            await approver
            self.assertTrue(ok2)
        finally:
            await rt_wait.shutdown()

    async def test_tab_following_relaunch_and_launches_jsonl(self) -> None:
        tel = Telemetry()
        seen: list[dict] = []
        tel.subscribe(seen.append)
        cfg = Config(headless=True, offline=True, surface="test")
        rt = build(cfg)
        rt.tel.subscribe(seen.append)
        try:
            await rt.ensure_started()
            assert isinstance(rt.driver, BrowserDriver)
            await rt.driver.goto(f"http://127.0.0.1:{self.port}/tab1")
            snap1 = await rt.driver.snapshot()
            link_el = next(e for e in snap1["elements"] if "Open Portal Tab" in e["name"])
            before = await rt.driver.probe_before_action()
            await rt.driver.click(link_el["id"])
            await rt.driver.settle_action(before, action="click", timeout_ms=5000, quiet_ms=250)
            # Wait briefly for popup init task
            for _ in range(30):
                if rt.driver.page and "/tab2" in (rt.driver.page.url or ""):
                    break
                await asyncio.sleep(0.05)
            snap2 = await rt.driver.snapshot()
            self.assertIn("/tab2", snap2["url"])
            self.assertIn("PORTAL_TAB_READY", snap2["text"])
            self.assertTrue(any(e["kind"] == "tab_opened" for e in seen))

            # Simulate user closing the browser window; ensure_started must relaunch cleanly
            await rt.driver.context.close()  # type: ignore[union-attr]
            relaunched = await rt.ensure_started()
            self.assertTrue(relaunched)
            self.assertTrue(rt.driver.is_alive())
        finally:
            await rt.shutdown(reason="test_done")

        log_dir = Path(os.environ["BASED_CLEF_LOG_DIR"])
        launches_file = log_dir / "launches.jsonl"
        self.assertTrue(launches_file.exists())
        records = [json.loads(line) for line in launches_file.read_text().splitlines() if line.strip()]
        events = [r["event"] for r in records]
        self.assertIn("launch", events)
        self.assertIn("close", events)

    async def test_preflight_blocks_unreachable_backend_without_launching_browser_and_openai_client(self) -> None:
        dead_port = _free_port()
        cfg_dead = Config(
            headless=True,
            offline=False,
            openai_base_url=f"http://127.0.0.1:{dead_port}/v1",
            openai_api_key="k",
        )
        rt_dead = build(cfg_dead)
        rt_dead.driver.start = AsyncMock()  # type: ignore[method-assign]
        evs: list[dict] = []
        rt_dead.tel.subscribe(evs.append)
        try:
            with self.assertRaises(BackendUnreachableError):
                await rt_dead.preflight(force=True)
            ok = await rt_dead.run_task("Open page", {}, "https://example.com")
            self.assertFalse(ok)
            rt_dead.driver.start.assert_not_awaited()
            self.assertTrue(rt_dead.agent.last_reason.startswith("backend_unreachable:"))
            end_tasks = [e for e in evs if e["kind"] == "task" and e.get("phase") == "end"]
            self.assertEqual(len(end_tasks), 1)
        finally:
            await rt_dead.close_clients()

        # Live local OpenAIDecisionClient roundtrip against mock /v1/models + /v1/chat/completions
        cfg_oai = Config(
            headless=True,
            offline=False,
            openai_base_url=f"http://127.0.0.1:{self.port}/v1",
            openai_api_key="test-key",
            rewriter_model="local-vlm",
            escalation_model="local-vlm",
        )
        rt_oai = build(cfg_oai)
        self.assertIsInstance(rt_oai.clef, OpenAIDecisionClient)
        try:
            pf = await rt_oai.preflight(force=True)
            self.assertTrue(pf["reachable"])
            res = await rt_oai.clef.decide(
                {"url": "http://example.com", "elements": [{"id": 1, "tag": "button", "name": "Go"}]},
                {
                    "done": {"type": "noul", "instructions": "done?"},
                    "target": {"type": "choice", "instructions": "target?", "criteria": {"1": "Go", "0": "none"}},
                    "action": {"type": "choice", "instructions": "action?", "criteria": {"click": "click", "wait": "wait"}},
                },
            )
            self.assertEqual(res["answers"]["target"]["choice"], "1")
            self.assertEqual(res["answers"]["action"]["choice"], "click")
        finally:
            await rt_oai.close_clients()

    async def test_mcp_tools_json_contract_and_stdout_purity(self) -> None:
        old_env = {k: os.environ.get(k) for k in ("BASED_CLEF_OFFLINE", "BASED_CLEF_HEADLESS")}
        os.environ["BASED_CLEF_OFFLINE"] = "1"
        os.environ["BASED_CLEF_HEADLESS"] = "1"
        da_mcp._runtime = None

        buf_out = io.StringIO()
        real_stdout = sys.stdout
        sys.stdout = buf_out
        try:
            doc = json.loads(await da_mcp.doctor())
            self.assertTrue(doc["backend_reachable"])
            self.assertIn("profile_locked", doc)

            res_raw = await da_mcp.browser_task(
                "Click 'Generate Token' -> verify 'API_KEY_READY'",
                url=f"http://127.0.0.1:{self.port}/verify-app",
                headless=True,
            )
            res = json.loads(res_raw)
            self.assertEqual(res["status"], "success")
            self.assertIn("/verify-app", res["final"]["url"])
            self.assertIn("API_KEY_READY", res["final"]["text_excerpt"])
            self.assertEqual(res["verification"]["passes"], 2)
            self.assertTrue(res["run_id"])
            self.assertTrue(Path(res["screenshot"]).exists())

            run_data = json.loads(da_mcp.get_run(res["run_id"]))
            self.assertTrue(run_data.get("summary", {}).get("found") or run_data.get("found"))
            self.assertEqual(run_data.get("run_id"), res["run_id"])
            self.assertIsInstance(run_data["events"], list)
            self.assertTrue(all(isinstance(ev, dict) for ev in run_data["events"]))
            self.assertGreaterEqual(len(run_data["events"]), 2)

            # Verify Telemetry.last_snapshot + last_frame_b64 fallback when driver.page is None (desktop_task)
            rt_now = da_mcp.get_runtime()
            await da_mcp.close_browser()
            tiny_jpg_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            rt_now.tel.update_frame({"url": "x11://WezTerm", "title": "WezTerm", "text": "DESKTOP_READY", "elements": []}, tiny_jpg_b64)
            desk_final, desk_shot = await da_mcp._collect_final_and_screenshot(rt_now, "desk-fallback-test")
            self.assertEqual(desk_final["title"], "WezTerm")
            self.assertEqual(desk_final["text_excerpt"], "DESKTOP_READY")
            self.assertTrue(Path(desk_shot).exists())
        finally:
            sys.stdout = real_stdout
            if da_mcp._runtime is not None:
                await da_mcp._runtime.shutdown()
                da_mcp._runtime = None
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(buf_out.getvalue(), "", "MCP tool execution must write zero bytes to stdout!")


if __name__ == "__main__":
    unittest.main()
