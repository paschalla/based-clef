"""Fast unit tests for Phase 2 (`trace.py`, `hud.py`) and Phase 3 (`server.py`, `brains.py`, `scenarios.yaml`)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import urllib.request

from decision_agent import hud, trace
from decision_agent.core import Config, Telemetry
from decision_agent.runtime import build
from tests.efficacy_suite.brains import ScriptedClef
from tests.efficacy_suite.harness import load_scenarios_spec
from tests.efficacy_suite.server import SuiteHTTPServer


def test_trace_recorder_and_cli_summary(tmp_path: Path, capsys) -> None:
    tel = Telemetry(log_path=tmp_path / "events.jsonl")
    rec = trace.install(tel, log_dir=tmp_path)
    assert trace.install(tel) is rec

    tel.emit("backend", "ok", system1="mock/s1", system2="mock/s2", reachable=True)
    tel.emit("task", "Click Generate Report", run_id="run_unit_01", phase="start")
    tel.emit(
        "ready",
        "stable",
        reason="stable",
        elapsed_ms=145,
        dom_quiet_ms=120,
        net_inflight=0,
        interactive=4,
        busy_markers=0,
        url="http://127.0.0.1:9999/s1",
    )
    tel.emit(
        "step",
        "click Generate Report",
        n=1,
        action="click",
        target="Generate Report",
        el_id=1,
        bbox=[40, 120, 160, 38],
        via="clef",
        confidence=0.94,
    )
    tel.emit("result", "ok", n=1, ok=True, effect="dom", settle_ms=420)
    tel.emit("verify", "verified", passes=2, evidence="Report generated: Q4-REV-9921")
    tel.emit("task", "complete in 1 steps", run_id="run_unit_01", phase="end", outcome="complete", reason="verified")

    run_file = tmp_path / "runs" / "run_unit_01.jsonl"
    assert run_file.exists()

    summary = trace.summarize_run("run_unit_01", log_dir=tmp_path)
    assert summary["found"] is True
    assert summary["outcome"] == "complete"
    assert summary["evidence"] == "Report generated: Q4-REV-9921"
    assert len(summary["steps"]) == 1
    assert summary["steps"][0]["effect"] == "dom"
    assert summary["steps"][0]["ready_ms"] == 145

    # Exercise `da trace --json` via env log dir
    import os

    old_env = os.environ.get("BASED_CLEF_LOG_DIR")
    os.environ["BASED_CLEF_LOG_DIR"] = str(tmp_path)
    try:
        rc = trace.main(["last", "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["run_id"] == "run_unit_01"
        assert trace.main(["last", "--summary"]) == 0
    finally:
        if old_env is None:
            os.environ.pop("BASED_CLEF_LOG_DIR", None)
        else:
            os.environ["BASED_CLEF_LOG_DIR"] = old_env


def test_hud_controller_projects_telemetry_events(tmp_path: Path) -> None:
    cfg = Config(offline=True, headless=True, hud=True, user_data_dir="ephemeral")
    rt = build(cfg)
    ctrl = hud.install(rt)
    assert hud.install(rt) is ctrl
    assert ctrl.inject_page in rt.driver.page_hooks

    rt.tel.emit("task", "Open Orders", run_id="hud_test_01", phase="start")
    rt.tel.emit(
        "ready",
        "stable",
        reason="stable",
        elapsed_ms=210,
        dom_quiet_ms=150,
        net_inflight=0,
        interactive=7,
        busy_markers=0,
        url="http://127.0.0.1/s2",
    )
    assert ctrl.state["readyOk"] is True
    assert "Ready: 7 controls" in ctrl.state["readyText"]

    rt.tel.emit(
        "step",
        "click Orders",
        n=1,
        action="click",
        target="Orders",
        el_id=2,
        bbox=[24, 32, 90, 34],
        via="clef",
        confidence=0.91,
    )
    assert ctrl.state["ring"] == {
        "bbox": [24, 32, 90, 34],
        "label": 'CLICK "Orders"',
        "fading": False,
    }

    rt.tel.emit("result", "ok", n=1, ok=True, effect="url", settle_ms=110)
    assert ctrl.state["ring"]["fading"] is True
    assert any("✓ url" in ln for ln in ctrl.state["traces"])

    rt.tel.emit("ask", "approve: Send payment", ask_kind="approve", prompt="Send payment?", awaiting_input=True)
    assert ctrl.state["banner"]["kind"] == "hold"

    rt.tel.emit("verify", "done", passes=2, evidence="ORD-9941 Titanium Rack")
    rt.tel.emit("task", "complete", run_id="hud_test_01", phase="end", outcome="complete", reason="verified")
    assert ctrl.state["banner"]["kind"] == "success"
    assert "ORD-9941" in ctrl.state["banner"]["text"]


def test_scenarios_spec_and_suite_server() -> None:
    spec = load_scenarios_spec()
    ids = [s["id"] for s in spec["scenarios"]]
    assert ids == ["S0", "S1", "S2", "S3", "S4", "S5", "S6", "S7"]
    assert "R4_R5_live_slow" in spec["baseline"]

    with SuiteHTTPServer() as srv:
        with urllib.request.urlopen(f"{srv.base_url}/s1", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "Analytics Telemetry Portal" in html
        with urllib.request.urlopen(f"{srv.base_url}/api/validate-email?email=ops@paschalla.dev", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert data["valid"] is True


def test_scripted_clef_deterministic_decisions(tmp_path: Path) -> None:
    cfg = Config(offline=True, headless=True)
    tel = Telemetry(log_path=tmp_path / "events.jsonl")
    brain = ScriptedClef(cfg, tel, scenario_id="S1")

    res = asyncio.run(
        brain.decide(
            {
                "url": "http://127.0.0.1:8123/s1",
                "page_text": "Quarterly telemetry snapshot is ready to compile.",
                "elements": [{"id": 1, "tag": "button", "name": "Generate Report", "disabled": False}],
            },
            {"done": {"type": "noul"}, "target": {"type": "choice"}, "action": {"type": "choice"}, "sensitive": {"type": "noul"}},
        )
    )
    assert res["answers"]["target"]["choice"] == "1"
    assert res["answers"]["action"]["choice"] == "click"
    assert res["answers"]["sensitive"]["noul"] < 0.1
