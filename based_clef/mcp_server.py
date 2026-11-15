"""MCP server entrypoint under canonical `based_clef` namespace."""
from __future__ import annotations

from decision_agent.mcp_server import (
    agent_status,
    answer_agent,
    browser_task,
    close_browser,
    compile_intent,
    desktop_task,
    doctor,
    get_run,
    get_runtime,
    hold_agent,
    mcp,
    run_server,
    send_agent_hint,
)

__all__ = [
    "agent_status",
    "answer_agent",
    "browser_task",
    "close_browser",
    "compile_intent",
    "desktop_task",
    "doctor",
    "get_run",
    "get_runtime",
    "hold_agent",
    "mcp",
    "run_server",
    "send_agent_hint",
]

if __name__ == "__main__":
    run_server()
