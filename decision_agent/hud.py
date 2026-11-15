"""In-page closed Shadow-DOM HUD (`<clef-hud>`) for transparent browser observability.

Driven strictly by `Telemetry` events (§4 contract) and `BrowserDriver.page_hooks`.
"""
from __future__ import annotations

import asyncio
from collections import deque
import json
import time
from typing import Any

from . import trace as _trace

_HUD_INIT_JS = r"""
(() => {
  if (typeof window.__clefHudUpdate === 'function' && document.querySelector('clef-hud')) {
    return;
  }

  let state = {
    intent: '',
    runId: '',
    step: 0,
    maxSteps: 25,
    stageLabel: '',
    readyText: 'Initializing viewport…',
    readyOk: false,
    system1: '-',
    system2: '-',
    confidence: null,
    traces: [],
    ring: null,
    banner: null,
    decayMs: 1200,
  };

  let host = null;
  let els = null;
  let fadeTimer = null;

  const CSS = `
    :host {
      all: initial;
      position: fixed !important;
      inset: 0 !important;
      width: 0 !important;
      height: 0 !important;
      overflow: visible !important;
      pointer-events: none !important;
      z-index: 2147483647 !important;
    }
    *, *::before, *::after {
      box-sizing: border-box !important;
      pointer-events: none !important;
      user-select: none !important;
    }
    .clef-card {
      position: fixed;
      top: 14px;
      right: 14px;
      width: 332px;
      background: rgba(10, 14, 23, 0.90);
      border: 1px solid rgba(56, 189, 248, 0.45);
      border-radius: 10px;
      padding: 9px 11px;
      color: #e2e8f0;
      font: 11.5px/1.38 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
      backdrop-filter: blur(4px);
    }
    .clef-hdr {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 4px;
      font-weight: 700;
      color: #38bdf8;
      letter-spacing: 0.02em;
    }
    .clef-badge {
      font-size: 10px;
      padding: 1px 6px;
      border-radius: 999px;
      background: rgba(56, 189, 248, 0.16);
      color: #7dd3fc;
      border: 1px solid rgba(56, 189, 248, 0.35);
      max-width: 175px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .clef-intent {
      color: #f8fafc;
      font-weight: 600;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      margin-bottom: 3px;
    }
    .clef-stage {
      color: #94a3b8;
      font-size: 10.5px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      margin-bottom: 4px;
    }
    .clef-ready {
      font-size: 10.5px;
      padding: 2px 6px;
      border-radius: 4px;
      margin-bottom: 5px;
      background: rgba(245, 158, 11, 0.16);
      color: #fcd34d;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .clef-ready.ok {
      background: rgba(16, 185, 129, 0.16);
      color: #6ee7b7;
    }
    .clef-conf-wrap {
      display: flex;
      align-items: center;
      gap: 6px;
      margin-bottom: 5px;
      font-size: 10px;
      color: #cbd5e1;
    }
    .clef-conf-bar {
      flex: 1;
      height: 5px;
      background: rgba(148, 163, 184, 0.22);
      border-radius: 3px;
      overflow: hidden;
    }
    .clef-conf-fill {
      height: 100%;
      width: 0%;
      background: linear-gradient(90deg, #ff2bd6, #38bdf8, #34d399);
      transition: width 120ms ease-out;
    }
    .clef-traces {
      border-top: 1px solid rgba(148, 163, 184, 0.18);
      padding-top: 4px;
      font-size: 10px;
      color: #cbd5e1;
    }
    .clef-trace-line {
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      line-height: 1.35;
    }
    .clef-ring {
      position: fixed;
      display: none;
      border: 5px solid #ff2bd6;
      border-radius: 4px;
      box-shadow: 0 0 0 1px #00f0ff, 0 0 14px rgba(255, 43, 214, 0.75);
      opacity: 1;
      transition: opacity 220ms linear;
    }
    .clef-ring-label {
      position: fixed;
      display: none;
      background: #ff2bd6;
      color: #090d16;
      font: 700 11px/1.2 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      padding: 3px 7px;
      border-radius: 4px;
      white-space: nowrap;
      box-shadow: 0 3px 10px rgba(0, 0, 0, 0.45);
    }
    .clef-banner {
      position: fixed;
      left: 0;
      right: 0;
      bottom: 0;
      display: none;
      padding: 10px 18px;
      font: 700 12.5px/1.35 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      color: #f8fafc;
      text-align: center;
      box-shadow: 0 -4px 18px rgba(0, 0, 0, 0.45);
      border-top: 2px solid rgba(255, 255, 255, 0.35);
    }
    .clef-banner.success {
      background: rgba(6, 95, 70, 0.96);
      border-top-color: #34d399;
    }
    .clef-banner.hold {
      background: rgba(146, 64, 14, 0.96);
      border-top-color: #fbbf24;
    }
    .clef-banner.error {
      background: rgba(127, 29, 29, 0.96);
      border-top-color: #f87171;
    }
  `;

  function ensureMounted() {
    const parent = document.documentElement || document.body;
    if (!parent) return false;
    if (host && host.isConnected && els) return true;

    const stale = document.querySelectorAll('clef-hud');
    stale.forEach((n) => { if (n !== host) n.remove(); });

    if (!host) {
      host = document.createElement('clef-hud');
      host.setAttribute('aria-hidden', 'true');
      const shadow = host.attachShadow({ mode: 'closed' });
      const style = document.createElement('style');
      style.textContent = CSS;

      const card = document.createElement('div');
      card.className = 'clef-card';
      card.innerHTML = `
        <div class="clef-hdr">
          <span class="clef-step">based-clef · 0/25</span>
          <span class="clef-badge">-</span>
        </div>
        <div class="clef-intent">Idle</div>
        <div class="clef-stage">Stage: awaiting task</div>
        <div class="clef-ready">Waiting for SPA route/hydration…</div>
        <div class="clef-conf-wrap">
          <span class="clef-conf-lbl">conf -</span>
          <div class="clef-conf-bar"><div class="clef-conf-fill"></div></div>
        </div>
        <div class="clef-traces"></div>
      `;

      const ring = document.createElement('div');
      ring.className = 'clef-ring';
      const ringLabel = document.createElement('div');
      ringLabel.className = 'clef-ring-label';
      const banner = document.createElement('div');
      banner.className = 'clef-banner';

      shadow.append(style, ring, ringLabel, card, banner);
      els = {
        card,
        step: card.querySelector('.clef-step'),
        badge: card.querySelector('.clef-badge'),
        intent: card.querySelector('.clef-intent'),
        stage: card.querySelector('.clef-stage'),
        ready: card.querySelector('.clef-ready'),
        confLbl: card.querySelector('.clef-conf-lbl'),
        confFill: card.querySelector('.clef-conf-fill'),
        traces: card.querySelector('.clef-traces'),
        ring,
        ringLabel,
        banner,
      };
    }

    if (!host.isConnected) {
      parent.appendChild(host);
    }
    return true;
  }

  function render() {
    if (!ensureMounted() || !els) return;
    els.step.textContent = `based-clef · ${state.step || 0}/${state.maxSteps || 25}`;
    const s1 = (state.system1 || '-').split('/').pop();
    els.badge.textContent = s1;
    els.intent.textContent = state.intent || 'Ready';
    els.stage.textContent = state.stageLabel ? `Stage: ${state.stageLabel}` : 'Stage: autonomous';
    els.ready.textContent = state.readyText || 'Ready';
    if (state.readyOk) {
      els.ready.classList.add('ok');
    } else {
      els.ready.classList.remove('ok');
    }

    if (typeof state.confidence === 'number') {
      const pct = Math.max(0, Math.min(100, Math.round(state.confidence * 100)));
      els.confLbl.textContent = `conf ${(state.confidence).toFixed(2)}`;
      els.confFill.style.width = `${pct}%`;
    } else {
      els.confLbl.textContent = 'conf -';
      els.confFill.style.width = '0%';
    }

    els.traces.innerHTML = '';
    for (const line of (state.traces || []).slice(-3)) {
      const d = document.createElement('div');
      d.className = 'clef-trace-line';
      d.textContent = line;
      els.traces.appendChild(d);
    }

    if (fadeTimer) {
      clearTimeout(fadeTimer);
      fadeTimer = null;
    }

    if (state.ring && Array.isArray(state.ring.bbox) && state.ring.bbox.length === 4) {
      const [bx, by, bw, bh] = state.ring.bbox.map(Number);
      const pad = 5;
      els.ring.style.left = `${Math.round(bx - pad)}px`;
      els.ring.style.top = `${Math.round(by - pad)}px`;
      els.ring.style.width = `${Math.max(10, Math.round(bw + pad * 2))}px`;
      els.ring.style.height = `${Math.max(10, Math.round(bh + pad * 2))}px`;
      els.ring.style.display = 'block';

      els.ringLabel.textContent = state.ring.label || 'ACT';
      const lblTop = by >= 30 ? Math.round(by - 28) : Math.round(by + bh + 8);
      els.ringLabel.style.left = `${Math.max(4, Math.round(bx - pad))}px`;
      els.ringLabel.style.top = `${Math.max(4, lblTop)}px`;
      els.ringLabel.style.display = 'block';

      if (state.ring.fading) {
        els.ring.style.opacity = '0';
        els.ringLabel.style.opacity = '0';
        const waitMs = Math.max(150, Number(state.decayMs || 900));
        fadeTimer = setTimeout(() => {
          if (els && state.ring && state.ring.fading) {
            els.ring.style.display = 'none';
            els.ringLabel.style.display = 'none';
          }
        }, waitMs);
      } else {
        els.ring.style.transition = 'none';
        els.ring.style.opacity = '1';
        els.ringLabel.style.opacity = '1';
      }
    } else {
      els.ring.style.display = 'none';
      els.ringLabel.style.display = 'none';
    }

    if (state.banner && state.banner.text) {
      els.banner.className = `clef-banner ${state.banner.kind || 'success'}`;
      els.banner.textContent = state.banner.text;
      els.banner.style.display = 'block';
    } else {
      els.banner.style.display = 'none';
    }
  }

  Object.defineProperty(window, '__clefHudUpdate', {
    value: (patch) => {
      if (patch && typeof patch === 'object') {
        state = Object.assign({}, state, patch);
      }
      render();
      return true;
    },
    configurable: true,
    enumerable: false,
  });

  Object.defineProperty(window, '__clefHudState', {
    value: () => ({
      mounted: !!(host && host.isConnected),
      shadowClosed: !!(host && host.shadowRoot === null),
      step: state.step,
      readyText: state.readyText,
      readyOk: state.readyOk,
      hasRing: !!(els && els.ring.style.display === 'block' && parseFloat(els.ring.style.opacity || '1') > 0.5),
      ringBbox: state.ring ? state.ring.bbox : null,
      ringLabel: state.ring ? state.ring.label : null,
      hasBanner: !!(els && els.banner.style.display === 'block'),
      bannerKind: state.banner ? state.banner.kind : null,
      bannerText: state.banner ? state.banner.text : null,
    }),
    configurable: true,
    enumerable: false,
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => render(), { once: true });
  } else {
    render();
  }
})();
"""


class HudController:
    """Manages closed-Shadow-DOM `<clef-hud>` injection and live Telemetry projection."""

    def __init__(self, rt: Any) -> None:
        self.rt = rt
        self._trace_lines: deque[str] = deque(maxlen=3)
        self._step_labels: dict[int, str] = {}
        self._seen_contexts: set[int] = set()
        self._attached_drivers: set[int] = set()
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self.state: dict[str, Any] = {
            "intent": "",
            "runId": "",
            "step": 0,
            "maxSteps": getattr(rt.cfg, "max_steps", 25),
            "stageLabel": "",
            "readyText": "Waiting for SPA route/hydration…",
            "readyOk": False,
            "system1": getattr(rt.cfg, "decision_model", "-"),
            "system2": getattr(rt.cfg, "escalation_model", "-"),
            "confidence": None,
            "traces": [],
            "ring": None,
            "banner": None,
            "decayMs": int(max(0.2, float(getattr(rt.cfg, "highlight_decay", 1.2))) * 1000),
        }
        self._ensure_driver_hook()
        rt.tel.subscribe(self._on_event)

    def _is_enabled(self) -> bool:
        hud_flag = getattr(self.rt.cfg, "hud", None)
        if hud_flag is not None:
            return bool(hud_flag)
        return not bool(getattr(self.rt.cfg, "headless", False))

    def _ensure_driver_hook(self) -> None:
        drv = getattr(self.rt, "driver", None)
        if drv is None or not hasattr(drv, "page_hooks"):
            return
        did = id(drv)
        if did in self._attached_drivers:
            return
        self._attached_drivers.add(did)
        drv.page_hooks.append(self.inject_page)
        # Ensure pre-actuation delay >= 350ms when HUD is active so target ring is visible before click
        if self._is_enabled() and hasattr(drv, "highlight_delay"):
            if float(getattr(drv, "highlight_delay", 0.0)) < 0.36:
                drv.highlight_delay = 0.36
        if self._is_enabled() and float(getattr(self.rt.cfg, "highlight_delay", 0.0)) < 0.36:
            self.rt.cfg.highlight_delay = 0.36

    async def inject_page(self, page: Any) -> None:
        if not self._is_enabled() or page is None:
            return
        drv = getattr(self.rt, "driver", None)
        ctx = getattr(drv, "context", None) if drv is not None else None
        if ctx is not None and id(ctx) not in self._seen_contexts and hasattr(ctx, "add_init_script"):
            self._seen_contexts.add(id(ctx))
            try:
                await ctx.add_init_script(_HUD_INIT_JS)
            except Exception:
                pass
        elif hasattr(page, "add_init_script"):
            try:
                await page.add_init_script(_HUD_INIT_JS)
            except Exception:
                pass
        try:
            await page.evaluate(_HUD_INIT_JS)
            await page.evaluate("(st) => window.__clefHudUpdate && window.__clefHudUpdate(st)", dict(self.state))
        except Exception:
            pass

    async def _push_now(self, snapshot: dict[str, Any]) -> None:
        if not self._is_enabled():
            return
        drv = getattr(self.rt, "driver", None)
        page = getattr(drv, "page", None) if drv is not None else None
        if page is None:
            return
        try:
            if hasattr(page, "is_closed") and callable(page.is_closed) and page.is_closed():
                return
            await page.evaluate(_HUD_INIT_JS)
            await page.evaluate("(st) => window.__clefHudUpdate && window.__clefHudUpdate(st)", snapshot)
        except Exception:
            pass

    def _schedule_push(self) -> None:
        self._ensure_driver_hook()
        if not self._is_enabled():
            return
        snap = json.loads(json.dumps(self.state, default=str))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        t = loop.create_task(self._push_now(snap))
        self._pending_tasks.add(t)
        t.add_done_callback(self._pending_tasks.discard)

    async def flush(self) -> None:
        """Await any pending in-page HUD DOM updates."""
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)

    def _on_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("kind", "")
        if kind == "viewport":
            return

        stats = self.rt.tel.stats
        self.state["maxSteps"] = getattr(self.rt.cfg, "max_steps", 25)
        self.state["decayMs"] = int(max(0.2, float(getattr(self.rt.cfg, "highlight_decay", 1.2))) * 1000)
        if stats.stage_label:
            self.state["stageLabel"] = f"{stats.stage_index}/{stats.stage_total} {stats.stage_label}".strip()

        if kind == "backend":
            self.state["system1"] = str(ev.get("system1") or self.state["system1"])
            self.state["system2"] = str(ev.get("system2") or self.state["system2"])
        elif kind == "task":
            phase = ev.get("phase")
            msg = str(ev.get("msg") or "")
            msg_low = msg.lower()
            outcome = str(ev.get("outcome") or "").lower()
            is_end = phase == "end" or bool(outcome) or msg_low.startswith(("complete", "stopped", "failed"))
            if not is_end:
                self._trace_lines.clear()
                self._step_labels.clear()
                self.state.update(
                    {
                        "intent": msg,
                        "runId": str(ev.get("run_id") or stats.run_id or ""),
                        "step": 0,
                        "readyText": "Waiting for SPA route/hydration…",
                        "readyOk": False,
                        "ring": None,
                        "banner": None,
                        "traces": [],
                    }
                )
            else:
                out_label = outcome or msg or "complete"
                reason = str(ev.get("reason") or "")
                evidence = str(self.state.get("_last_evidence") or "")
                if "success" in out_label or out_label.startswith("complete"):
                    b_kind = "success"
                    prefix = "TASK COMPLETE"
                elif "await" in out_label or "hold" in out_label or "await" in reason.lower():
                    b_kind = "hold"
                    prefix = "AWAITING HUMAN INPUT"
                else:
                    b_kind = "error"
                    prefix = f"TASK {out_label.upper()}"
                detail = evidence or reason or msg
                self.state["ring"] = None
                self.state["banner"] = {
                    "kind": b_kind,
                    "text": f"{prefix} — {detail[:180]}" if detail else prefix,
                    "ts": round(time.time(), 3),
                }
        elif kind == "ready":
            reason = str(ev.get("reason") or "stable")
            interactive = int(ev.get("interactive") or 0)
            net = int(ev.get("net_inflight") or 0)
            dom_q = int(ev.get("dom_quiet_ms") or 0)
            elapsed = int(ev.get("elapsed_ms") or 0)
            busy = int(ev.get("busy_markers") or 0)
            if reason == "stable" and busy == 0:
                self.state["readyOk"] = True
                self.state["readyText"] = f"Ready: {interactive} controls ({elapsed} ms)"
            else:
                self.state["readyOk"] = False
                self.state["readyText"] = f"Waiting for SPA route/hydration… (net {net}, dom {dom_q} ms)"
        elif kind == "clef":
            if ev.get("confidence") is not None:
                self.state["confidence"] = float(ev["confidence"])
        elif kind == "step":
            n = int(ev.get("n") or stats.step or 1)
            action = str(ev.get("action") or "act").upper()
            target = str(ev.get("target") or "").strip()
            if ev.get("confidence") is not None:
                self.state["confidence"] = float(ev["confidence"])
            self.state["step"] = n
            lbl = f'{action} "{target[:42]}"' if target else action
            self._step_labels[n] = lbl
            bbox = ev.get("bbox")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                self.state["ring"] = {
                    "bbox": [int(v) for v in bbox],
                    "label": lbl,
                    "fading": False,
                }
            self._trace_lines.append(f"#{n} {lbl} …")
            self.state["traces"] = list(self._trace_lines)
        elif kind == "result":
            n = int(ev.get("n") or self.state.get("step") or 0)
            ok = bool(ev.get("ok", False))
            effect = str(ev.get("effect") or ("ok" if ok else "none"))
            lbl = self._step_labels.get(n, f"STEP {n}")
            mark = "✓" if ok else "⚠"
            line = f"#{n} {lbl} → {mark} {effect}"
            if self._trace_lines and self._trace_lines[-1].startswith(f"#{n} "):
                self._trace_lines[-1] = line
            else:
                self._trace_lines.append(line)
            self.state["traces"] = list(self._trace_lines)
            if self.state.get("ring"):
                ring_copy = dict(self.state["ring"])
                ring_copy["fading"] = True
                self.state["ring"] = ring_copy
        elif kind == "verify":
            ev_txt = str(ev.get("evidence") or ev.get("msg") or "")
            self.state["_last_evidence"] = ev_txt
        elif kind == "ask":
            if ev.get("awaiting_input", True):
                prompt = str(ev.get("prompt") or ev.get("msg") or "Approval required")
                self.state["banner"] = {
                    "kind": "hold",
                    "text": f"HOLD ({ev.get('ask_kind', 'ask')}) — {prompt[:180]}",
                    "ts": round(time.time(), 3),
                }
        else:
            return

        self._schedule_push()


def install(rt: Any) -> HudController:
    """Install both the structured trace recorder and the in-page Shadow-DOM HUD on `rt`."""
    _trace.install(rt)
    existing: HudController | None = getattr(rt, "_clef_hud", None)
    if existing is not None:
        existing._ensure_driver_hook()
        return existing
    ctrl = HudController(rt)
    setattr(rt, "_clef_hud", ctrl)
    return ctrl
