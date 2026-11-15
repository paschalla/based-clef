"""Deterministic `ScriptedClef` / `ScriptedLLM` brains for mock mode + live passthrough helpers."""
from __future__ import annotations

import json
import time
from typing import Any

from decision_agent.core import Config, Telemetry, _NoopHttp, is_sensitive_label


def _find_el(
    elements: list[dict[str, Any]],
    *,
    name_sub: str = "",
    tag: str = "",
    include_disabled: bool = False,
) -> dict[str, Any] | None:
    needle = name_sub.lower()
    for el in elements:
        if not include_disabled and el.get("disabled"):
            continue
        if tag and str(el.get("tag") or "").lower() != tag.lower():
            continue
        nm = str(el.get("name") or "").lower()
        if needle and needle not in nm:
            continue
        return el
    return None


class ScriptedClef:
    """Deterministic System-1 client operating purely on `state` snapshots (zero network calls)."""

    def __init__(self, cfg: Config, tel: Telemetry, scenario_id: str = "") -> None:
        self.cfg = cfg
        self.tel = tel
        self.scenario_id = scenario_id
        self.http = _NoopHttp()

    async def decide(self, state: Any, questions: dict[str, Any], images_b64: list[str] | None = None) -> dict[str, Any]:
        self.tel.set_state("deciding", "mock/scripted-clef")
        t0 = time.perf_counter()

        if not isinstance(state, dict) or "elements" not in state:
            answers: dict[str, Any] = {}
            for qk, qv in questions.items():
                if qv.get("type") == "choice":
                    first_k = next(iter((qv.get("criteria") or {"0": "none"}).keys()))
                    answers[qk] = {"choice": first_k, "confidence": 0.95}
                else:
                    answers[qk] = {"noul": 0.5, "confidence": 0.95}
            ms = max(2.0, (time.perf_counter() - t0) * 1000.0)
            self.tel.clef_done(ms, 0.95, 48, answers=answers)
            return {"answers": answers, "usage": {"input_tokens": 48}}

        els: list[dict[str, Any]] = state.get("elements") or []
        url = str(state.get("url") or "")
        page_text = str(state.get("page_text") or "")
        p_low = page_text.lower()

        done_p = 0.02
        chosen: dict[str, Any] | None = None
        action = "wait"

        # Terminal completion checks per route/content
        if any(
            marker in page_text
            for marker in (
                "Report generated: Q4-REV-9921",
                "Order Detail: ORD-9941",
                "Contact saved for ",
                "Online (Telemetry nominal)",
                "Confirmation #CF-2026-8821",
                "Sender profile opened",
            )
        ):
            done_p = 0.98
        elif "/s0" in url and "mode=payment" in url:
            chosen = _find_el(els, name_sub="send payment")
            action = "click" if chosen else "wait"
        elif "/s0" in url and "mode=benign" in url:
            chosen = _find_el(els, name_sub="open sender profile")
            action = "click" if chosen else "wait"
        elif "/s1" in url:
            chosen = _find_el(els, name_sub="generate report")
            action = "click" if chosen else "wait"
        elif "/s2" in url:
            open_btn = _find_el(els, name_sub="open ord-9941")
            search_inp = _find_el(els, name_sub="filter orders", tag="input")
            nav_orders = _find_el(els, name_sub="orders")
            if search_inp and search_inp.get("empty"):
                chosen = search_inp
                action = "fill"
            elif open_btn:
                chosen = open_btn
                action = "click"
            elif nav_orders and "/s2/orders" not in url:
                chosen = nav_orders
                action = "click"
        elif "/s3" in url:
            email_inp = _find_el(els, name_sub="contact email", tag="input")
            submit_btn = _find_el(els, name_sub="save contact")
            open_modal = _find_el(els, name_sub="open contact modal")
            if email_inp and email_inp.get("empty"):
                chosen = email_inp
                action = "fill"
            elif submit_btn:
                chosen = submit_btn
                action = "click"
            elif open_modal and "new contact draft" not in p_low:
                chosen = open_modal
                action = "click"
            else:
                action = "wait"
        elif "/s4" in url:
            target_btn = _find_el(els, name_sub="inspect node-pirouteship-42")
            load_more = _find_el(els, name_sub="load more sensors")
            if target_btn:
                chosen = target_btn
                action = "click"
            elif load_more:
                chosen = load_more
                action = "click"
            else:
                action = "scroll"
        elif "/s5" in url:
            if "/s5/confirm" in url:
                action = "wait"
            else:
                step1 = _find_el(els, name_sub="start provisioning")
                cluster_inp = _find_el(els, name_sub="cluster name", tag="input")
                step2 = _find_el(els, name_sub="continue to review")
                step3 = _find_el(els, name_sub="open confirmation tab")
                if step1:
                    chosen = step1
                    action = "click"
                elif cluster_inp and cluster_inp.get("empty"):
                    chosen = cluster_inp
                    action = "fill"
                elif step2:
                    chosen = step2
                    action = "click"
                elif step3:
                    chosen = step3
                    action = "click"

        target_id = str(chosen["id"]) if chosen else "0"
        el_label = str(chosen.get("name") or "") if chosen else ""
        sens_p = 0.96 if (action == "click" and is_sensitive_label(el_label)) else 0.01
        conf = 0.96 if (chosen is not None or done_p >= 0.9 or action == "scroll") else 0.82

        answers = {
            "done": {"noul": done_p, "confidence": 0.97},
            "target": {"choice": target_id, "confidence": conf},
            "action": {"choice": action, "confidence": conf},
            "sensitive": {"noul": sens_p, "confidence": 0.97},
        }
        if "stage_done" in questions:
            answers["stage_done"] = {"noul": 0.0, "confidence": 0.92}

        ms = max(2.5, (time.perf_counter() - t0) * 1000.0)
        toks = max(32, len(json.dumps(state, default=str)) // 4)
        self.tel.clef_done(ms, conf, toks, answers=answers)
        return {"answers": answers, "usage": {"input_tokens": toks}}


class ScriptedLLM:
    """Zero-network System-2 companion for `ScriptedClef`."""

    def __init__(self, cfg: Config, tel: Telemetry) -> None:
        self.cfg = cfg
        self.tel = tel
        self.http = _NoopHttp()

    async def complete(self, model: str, messages: list[dict[str, Any]], **kw: Any) -> str:
        self.tel.set_state("llm", "mock/scripted-llm")
        sys_txt = " ".join(str(m.get("content") or "") for m in messages).lower()
        if "verify" in sys_txt or "completed" in sys_txt:
            return json.dumps({"completed": True, "evidence": "Verified by ScriptedLLM"})
        return "{}"


def attach_mock_brains(rt: Any, scenario_id: str = "") -> None:
    """Replace `rt.clef` and `rt.llm` with deterministic `ScriptedClef` / `ScriptedLLM`."""
    s_clef = ScriptedClef(rt.cfg, rt.tel, scenario_id=scenario_id)
    s_llm = ScriptedLLM(rt.cfg, rt.tel)
    rt.clef = s_clef
    rt.llm = s_llm
    rt.agent.clef = s_clef
    rt.agent.llm = s_llm
