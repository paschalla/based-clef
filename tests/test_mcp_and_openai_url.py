from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

from based_clef import Config, LLMClient, OpenAIDecisionClient, Telemetry, build
import based_clef.mcp_server as bc_mcp
import decision_agent.mcp_server as da_mcp


class _DummyDesktopDriver:
    def __init__(self) -> None:
        self._sct = object()
        self.target_window = "Google Chrome"
        self.closed = False

    async def start(self) -> None:
        pass

    async def close(self, reason: str = "") -> None:
        self.closed = True


class _DummyBrowserDriver:
    def __init__(self, headless: bool = True) -> None:
        self.headless = headless
        self.page = None
        self.closed = False

    async def start(self) -> None:
        pass

    async def close(self, reason: str = "") -> None:
        self.closed = True


def test_based_clef_mcp_reexport() -> None:
    assert bc_mcp.mcp is da_mcp.mcp
    assert bc_mcp.desktop_task is da_mcp.desktop_task
    assert bc_mcp.browser_task is da_mcp.browser_task
    assert bc_mcp.answer_agent is da_mcp.answer_agent
    assert bc_mcp.close_browser is da_mcp.close_browser
    assert bc_mcp.doctor is da_mcp.doctor
    assert bc_mcp.get_run is da_mcp.get_run


def test_mcp_display_and_headless_defaults(monkeypatch) -> None:
    monkeypatch.setenv("BASED_CLEF_OFFLINE", "1")
    monkeypatch.delenv("BASED_CLEF_HEADLESS", raising=False)
    monkeypatch.delenv("DECISION_HEADLESS", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")

    da_mcp._runtime = None
    rt = da_mcp.get_runtime()
    # P1-6: when DISPLAY is set and BASED_CLEF_HEADLESS is unset, browser defaults to visible (headless=False)
    assert rt.cfg.headless is False

    dummy_desktop = _DummyDesktopDriver()

    async def fake_set_driver(driver_name: str) -> None:
        rt.cfg.driver = driver_name
        rt.driver = dummy_desktop if driver_name == "desktop" else _DummyBrowserDriver(rt.cfg.headless)
        rt.agent.br = rt.driver

    monkeypatch.setattr(rt, "set_driver", fake_set_driver)
    monkeypatch.setattr(rt, "run_task", AsyncMock(return_value=True))

    res = json.loads(asyncio.run(da_mcp.desktop_task("Focus terminal", window="WezTerm")))
    assert res["status"] == "success"
    assert rt.cfg.headless is False
    assert rt.cfg.driver == "desktop"
    assert dummy_desktop.target_window == "WezTerm"
    assert os_environ_display() == ":0"

    res_b = json.loads(asyncio.run(da_mcp.browser_task("Open example.com", headless=True)))
    assert res_b["status"] == "success"
    assert rt.cfg.headless is True

    # BASED_CLEF_HEADLESS=1 forces headless even when DISPLAY=:0
    monkeypatch.setenv("BASED_CLEF_HEADLESS", "1")
    res_b2 = json.loads(asyncio.run(da_mcp.browser_task("Open example.com")))
    assert res_b2["status"] == "success"
    assert rt.cfg.headless is True
    da_mcp._runtime = None


def os_environ_display() -> str:
    import os
    return os.environ.get("DISPLAY", "")


def test_openai_base_url_runtime_without_cloudflare(monkeypatch) -> None:
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("BASED_CLEF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("BASED_CLEF_API_TOKEN", raising=False)
    monkeypatch.setenv("BASED_CLEF_ENV", "/nonexistent/env")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://aw:4444/v1/")
    monkeypatch.setenv("OPENAI_API_KEY", "local-key")

    cfg = Config.from_env()
    assert cfg.has_credentials() is True
    client = LLMClient(cfg, Telemetry())
    assert client._url() == "http://aw:4444/v1/chat/completions"
    assert client._headers() == {"Authorization": "Bearer local-key"}

    rt = build(cfg)
    assert isinstance(rt.clef, OpenAIDecisionClient)
    assert rt.llm._url() == "http://aw:4444/v1/chat/completions"
