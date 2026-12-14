"""MCP Server exposing Based Clef (`based-clef`) as standard Model Context Protocol tools.

Allows any conversational AI (Claude, Cursor, Continue, Gemini, Antigravity)
to compile user intent into UI blueprints and drive browser or desktop automation
with structured JSON verification, readiness metrics, and non-interactive hold/answer support.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

from . import __version__
from .browser import ProfileLockedError, _check_profile_lock, find_browser_executable
from .core import BackendUnreachableError, Config, _resolve_env_path, _resolve_log_dir
from .intent import compile_intent_fast
from .runtime import _close_driver_compat, build


def _silence_stdout_logging() -> None:
    """Guarantee that Python logging never writes non-JSON-RPC bytes to sys.stdout."""
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "stream", None) is sys.stdout:
            h.stream = sys.stderr
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.WARNING)
        root.addHandler(handler)
    for noisy in ("httpx", "httpcore", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


_silence_stdout_logging()

mcp = MCPServer("based-clef")
_runtime = None
_lock = asyncio.Lock()


def _resolve_browser_headless() -> bool:
    """Default headless=False when DISPLAY/WAYLAND_DISPLAY is present; BASED_CLEF_HEADLESS overrides."""
    raw = os.environ.get("BASED_CLEF_HEADLESS")
    if raw is None:
        raw = os.environ.get("DECISION_HEADLESS")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in ("1", "true", "yes", "on")
    has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return not has_display


async def _mcp_wait_queue_ask(rt: Any, kind: str, prompt: str, secret: bool = False, name: str | None = None) -> dict:
    """MCP non-interactive wait/deny gate delegated to Agent's answer queue & policy."""
    ag = rt.agent
    if ag._prequeued_answers:
        ans_pre = ag._prequeued_answers.pop(0)
        ag.awaiting_input = False
        ag.pending_ask = None
        return ans_pre

    policy = rt.cfg.effective_on_ask()
    if policy == "deny":
        needs_human = kind in ("approve", "value")
        ag.awaiting_input = needs_human
        ag.pending_ask = {"kind": kind, "prompt": prompt, "secret": secret, "name": name} if needs_human else None
        rt.tel.emit(
            "ask",
            f"{kind}: {prompt}",
            ask_kind=kind,
            prompt=prompt,
            awaiting_input=needs_human,
            secret=secret,
            name=name,
        )
        return {"ok": False, "value": None, "save": False, "awaiting_input": needs_human}

    prev = rt.tel.stats.state
    ag.awaiting_input = True
    ag.pending_ask = {"kind": kind, "prompt": prompt, "secret": secret, "name": name}
    rt.tel.set_state("hold")
    rt.tel.emit(
        "ask",
        f"{kind}: {prompt}",
        ask_kind=kind,
        prompt=prompt,
        awaiting_input=True,
        secret=secret,
        name=name,
    )
    try:
        ans = await asyncio.wait_for(ag._answer_queue.get(), timeout=max(0.05, float(rt.cfg.ask_timeout)))
        ag.awaiting_input = False
        ag.pending_ask = None
        return ans
    except asyncio.TimeoutError:
        return {"ok": False, "value": None, "save": False, "awaiting_input": True}
    finally:
        if not ag.awaiting_input:
            rt.tel.stats.state = prev


def _attach_mcp_ask(rt: Any) -> None:
    async def _ask_cb(kind: str, prompt: str, secret: bool = False, name: str | None = None) -> dict:
        return await _mcp_wait_queue_ask(rt, kind, prompt, secret, name)

    rt.agent.ask = _ask_cb


def get_runtime() -> Any:
    global _runtime
    if _runtime is None:
        cfg = Config.from_env()
        cfg.surface = "mcp"
        cfg.interactive = False
        if cfg.driver == "desktop":
            cfg.headless = False
        else:
            cfg.headless = _resolve_browser_headless()
        if not cfg._step_delay_explicit:
            cfg.step_delay = 0.0 if cfg.headless else 0.6
        _runtime = build(cfg)
        _attach_mcp_ask(_runtime)
    return _runtime


async def _collect_final_and_screenshot(rt: Any, run_id: str) -> tuple[dict[str, str], str]:
    snap: dict[str, Any] = {}
    drv = rt.driver
    if getattr(drv, "page", None) is not None and hasattr(drv, "snapshot") and asyncio.iscoroutinefunction(drv.snapshot):
        try:
            snap = await drv.snapshot()
        except Exception:
            snap = {}
    if not snap:
        raw_snap = getattr(rt.tel, "last_snapshot", None)
        if not isinstance(raw_snap, dict):
            raw_snap = getattr(rt.tel, "_last_snapshot", None)
        snap = raw_snap if isinstance(raw_snap, dict) else {}

    final_info = {
        "url": str(snap.get("url", "") or getattr(drv, "_last_url", "") or ""),
        "title": str(snap.get("title", "") or getattr(drv, "_last_title", "") or ""),
        "text_excerpt": str(snap.get("text", "") or "")[:1500],
    }

    shot_str = ""
    safe_rid = run_id or f"mcp-{int(time.time() * 1000)}"
    shots_dir = _resolve_log_dir() / "shots"
    shot_path = shots_dir / f"{safe_rid}.jpg"
    if getattr(drv, "page", None) is not None and hasattr(drv, "save_screenshot") and asyncio.iscoroutinefunction(drv.save_screenshot):
        try:
            saved = await drv.save_screenshot(shot_path, quality=rt.cfg.image_quality)
            if saved:
                shot_str = saved
        except Exception:
            shot_str = ""
    if not shot_str:
        raw_b64 = getattr(rt.tel, "last_frame_b64", None)
        if not isinstance(raw_b64, str):
            raw_b64 = getattr(rt.tel, "_last_frame_b64", None)
        if isinstance(raw_b64, str) and raw_b64:
            try:
                shots_dir.mkdir(parents=True, exist_ok=True)
                shot_path.write_bytes(base64.b64decode(raw_b64))
                shot_str = str(shot_path)
            except Exception:
                shot_str = ""
    return final_info, shot_str


def _format_task_response(
    rt: Any,
    ok: bool,
    *,
    final_info: dict[str, str],
    shot_path: str,
    elapsed_override: float | None = None,
    reason_override: str | None = None,
) -> str:
    ag = rt.agent
    stats = rt.tel.stats
    raw_awaiting = getattr(ag, "awaiting_input", False)
    raw_reason = getattr(ag, "last_reason", "")
    raw_outcome = getattr(ag, "last_outcome", "")
    last_outcome = raw_outcome if isinstance(raw_outcome, str) else ""
    last_reason = (
        reason_override
        or (raw_reason if isinstance(raw_reason, str) and raw_reason else "")
        or ("verified" if ok else "failed")
    )
    awaiting = (raw_awaiting is True) or (last_reason == "awaiting_input")

    if ok:
        status = "success"
    elif awaiting:
        status = "awaiting_input"
    elif last_outcome == "stopped" or last_reason in ("user_stopped", "denied", "stuck"):
        status = "stopped"
    else:
        status = "failed"

    raw_hist = getattr(rt.driver, "ready_history_ms", None)
    hist_ms: list[int] = [int(x) for x in raw_hist] if isinstance(raw_hist, (list, tuple)) else []
    last_ready = getattr(rt.driver, "last_ready", None)
    raw_lr = getattr(last_ready, "reason", "none") if last_ready is not None else "none"
    readiness_obj = {
        "last_reason": raw_lr if isinstance(raw_lr, str) else "none",
        "avg_ms": int(round(sum(hist_ms) / len(hist_ms))) if hist_ms else 0,
        "max_ms": int(max(hist_ms)) if hist_ms else 0,
    }

    raw_trace_attr = getattr(ag, "step_trace", None)
    raw_trace = list(raw_trace_attr) if isinstance(raw_trace_attr, (list, tuple)) else []
    trace_out = [
        {
            "step": t.get("step"),
            "action": t.get("action"),
            "target": t.get("target"),
            "effect": t.get("effect"),
            "url": t.get("url", ""),
            "via": t.get("via", ""),
            "conf": t.get("conf"),
        }
        for t in raw_trace
        if isinstance(t, dict)
    ]

    raw_ver = getattr(ag, "last_verification", None)
    ver_obj = dict(raw_ver) if isinstance(raw_ver, dict) else {"evidence": "", "passes": 0}
    ver_obj.setdefault("evidence", "")
    ver_obj.setdefault("passes", 0)

    raw_backend = rt.backend_summary() if hasattr(rt, "backend_summary") and callable(rt.backend_summary) else {}
    backend_obj = raw_backend if isinstance(raw_backend, dict) else {}
    raw_rid = getattr(ag, "run_id", "")
    raw_srid = getattr(stats, "run_id", "")
    run_id = raw_rid if isinstance(raw_rid, str) and raw_rid else (raw_srid if isinstance(raw_srid, str) else "")
    raw_step = getattr(stats, "step", 0)
    steps_n = int(raw_step) if isinstance(raw_step, (int, float)) else len(trace_out)
    elapsed_val = round(elapsed_override if elapsed_override is not None else float(stats.elapsed()), 2)

    payload: dict[str, Any] = {
        "status": status,
        "reason": last_reason,
        "steps": steps_n,
        "elapsed_s": elapsed_val,
        "final": final_info,
        "verification": ver_obj,
        "readiness": readiness_obj,
        "trace": trace_out,
        "screenshot": shot_path,
        "run_id": run_id,
        "backend": backend_obj,
    }
    raw_err = getattr(ag, "last_error", "")
    if not ok and isinstance(raw_err, str) and raw_err:
        payload["error"] = raw_err
    raw_blk = getattr(ag, "_last_block", None)
    if not ok and isinstance(raw_blk, dict) and raw_blk:
        payload["blocked"] = dict(raw_blk)
    pending_ask = getattr(ag, "pending_ask", None)
    if isinstance(pending_ask, dict) and pending_ask:
        payload["pending_ask"] = pending_ask
    return json.dumps(payload)


@mcp.tool()
def compile_intent(task: str, url: str | None = None) -> str:
    """Compile a natural language goal or `->` pipeline shorthand into an Action Sequence Playbook JSON.

    Args:
        task: Natural language intent or `->` pipeline steps.
        url: Optional starting URL.
    """
    pb = compile_intent_fast(task, url=url)
    return json.dumps(pb.to_dict(), indent=2)


@mcp.tool()
async def browser_task(
    task: str,
    url: str | None = None,
    data: dict[str, str] | None = None,
    headless: bool | None = None,
    keep_open: bool = False,
    max_steps: int | None = None,
    timeout_s: float = 180.0,
) -> str:
    """Execute a web navigation and interaction task in the browser and return structured JSON telemetry.

    Args:
        task: Natural language description or `->` shorthand (always pass `url` when targeting a specific page).
        url: Starting URL (recommended; auto-extracted from task if omitted).
        data: Optional key-value inputs to fill in forms (e.g. {'email': 'user@domain.com'}).
        headless: Override headless mode (defaults to False when DISPLAY is set, unless BASED_CLEF_HEADLESS=1).
        keep_open: Keep browser session open after completion (MCP reuses the open browser across calls until close_browser()).
        max_steps: Optional step budget override for this task.
        timeout_s: Overall wall-clock timeout in seconds (default 180s).
    """
    async with _lock:
        rt = get_runtime()
        desired_headless = _resolve_browser_headless() if headless is None else bool(headless)
        rt.cfg.headless = desired_headless
        if not rt.cfg._step_delay_explicit:
            rt.cfg.step_delay = 0.0 if desired_headless else 0.6
        rt.cfg.hud = not desired_headless
        rt.cfg.keep_open = bool(keep_open)

        orig_max_steps = rt.cfg.max_steps
        if max_steps is not None and int(max_steps) > 0:
            rt.cfg.max_steps = int(max_steps)

        if rt.cfg.hud and getattr(rt, "_clef_hud", None) is None:
            try:
                from . import hud as _hud
                _hud.install(rt)
            except ImportError:
                pass

        await rt.set_driver("browser")
        t0 = time.monotonic()
        timed_out = False
        try:
            ok = await asyncio.wait_for(rt.run_task(task, data or {}, url), timeout=max(1.0, float(timeout_s)))
        except asyncio.TimeoutError:
            timed_out = True
            ok = False
            rt.agent.stop()
        finally:
            rt.cfg.max_steps = orig_max_steps

        elapsed = time.monotonic() - t0
        run_id = str(getattr(rt.agent, "run_id", "") or getattr(rt.tel.stats, "run_id", "") or "")
        final_info, shot_path = await _collect_final_and_screenshot(rt, run_id)
        return _format_task_response(
            rt,
            bool(ok),
            final_info=final_info,
            shot_path=shot_path,
            elapsed_override=elapsed,
            reason_override=f"timeout:{int(timeout_s)}s" if timed_out else None,
        )


@mcp.tool()
async def desktop_task(
    task: str,
    data: dict[str, str] | None = None,
    window: str | None = None,
    max_steps: int | None = None,
    timeout_s: float = 180.0,
) -> str:
    """Execute a native Linux desktop application automation task (X11 / AT-SPI) and return structured JSON.

    Args:
        task: Natural language description of what to do on the desktop.
        data: Optional key-value inputs for text entry.
        window: Target X11 window substring (strongly recommended so desktop driver focuses the right app).
        max_steps: Optional step budget override.
        timeout_s: Overall wall-clock timeout in seconds (default 180s).
    """
    async with _lock:
        rt = get_runtime()
        rt.cfg.headless = False
        if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            os.environ["DISPLAY"] = ":0"
        if window:
            rt.cfg.target_window = window
        orig_max_steps = rt.cfg.max_steps
        if max_steps is not None and int(max_steps) > 0:
            rt.cfg.max_steps = int(max_steps)

        await rt.set_driver("desktop")
        if window and hasattr(rt.driver, "target_window"):
            rt.driver.target_window = window

        t0 = time.monotonic()
        timed_out = False
        try:
            ok = await asyncio.wait_for(rt.run_task(task, data or {}, None), timeout=max(1.0, float(timeout_s)))
        except asyncio.TimeoutError:
            timed_out = True
            ok = False
            rt.agent.stop()
        finally:
            rt.cfg.max_steps = orig_max_steps

        elapsed = time.monotonic() - t0
        run_id = str(getattr(rt.agent, "run_id", "") or getattr(rt.tel.stats, "run_id", "") or "")
        final_info, shot_path = await _collect_final_and_screenshot(rt, run_id)
        return _format_task_response(
            rt,
            bool(ok),
            final_info=final_info,
            shot_path=shot_path,
            elapsed_override=elapsed,
            reason_override=f"timeout:{int(timeout_s)}s" if timed_out else None,
        )


@mcp.tool()
def answer_agent(answer: str, save: bool = False) -> str:
    """Deliver an approval ('yes'/'no'), missing field value, or recovery hint to an `awaiting_input` agent.

    Works both concurrently while `browser_task` is waiting in `hold` state and sequentially
    immediately after `browser_task` returns `status == "awaiting_input"`.
    """
    rt = get_runtime()
    was_waiting = bool(getattr(rt.agent, "awaiting_input", False))
    pending = getattr(rt.agent, "pending_ask", None)
    payload = rt.agent.submit_answer(answer, save=save)
    return json.dumps({
        "ok": True,
        "was_awaiting_input": was_waiting,
        "answered_ask": pending,
        "delivered": {"ok": payload.get("ok"), "save": payload.get("save", False)},
    })


@mcp.tool()
async def close_browser() -> str:
    """Explicitly close the persistent MCP browser window/context when a multi-step session is finished."""
    rt = get_runtime()
    had_browser = rt.cfg.driver != "desktop" and (
        getattr(rt.driver, "page", None) is not None or getattr(rt.driver, "context", None) is not None
    )
    if rt.cfg.driver != "desktop":
        await _close_driver_compat(rt.driver, reason="mcp_close_browser")
    return json.dumps({"closed": bool(had_browser), "driver": rt.cfg.driver})


@mcp.tool()
async def doctor() -> str:
    """Check Based Clef MCP readiness: backend reachability, Chrome binary, DISPLAY, profile lock, and versions."""
    rt = get_runtime()
    env_file = _resolve_env_path()
    env_mode_ok = (not env_file.exists()) or ((env_file.stat().st_mode & 0o077) == 0)
    channel, exe = find_browser_executable(rt.cfg.browser_path)
    display = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or ""
    profile_dir = Path(rt.cfg.user_data_dir or "~/.config/based-clef/chrome_profile").expanduser()
    profile_locked = False
    lock_detail = "unlocked"
    try:
        _check_profile_lock(profile_dir)
    except ProfileLockedError as exc:
        profile_locked = True
        lock_detail = str(exc)

    try:
        backend_info = await rt.preflight(force=True)
        reachable = bool(backend_info.get("reachable", False))
        backend_err = ""
    except BackendUnreachableError as exc:
        backend_info = rt.backend_summary()
        reachable = False
        backend_err = str(exc)

    return json.dumps({
        "ok": reachable and bool(channel or exe) and not profile_locked,
        "version": __version__,
        "python": sys.version.split()[0],
        "display": display,
        "default_headless": _resolve_browser_headless(),
        "browser": channel or exe or "missing",
        "browser_found": bool(channel or exe),
        "profile_dir": str(profile_dir),
        "profile_locked": profile_locked,
        "profile_status": lock_detail,
        "env_file": str(env_file),
        "env_permissions_0600": env_mode_ok,
        "backend": backend_info,
        "backend_reachable": reachable,
        "backend_error": backend_err,
    })


@mcp.tool()
def get_run(run_id: str = "last") -> str:
    """Retrieve the structured JSONL trace and summary for a run (`run_id` or `'last'`)."""
    try:
        from . import trace as _trace
        summary = _trace.summarize_run(run_id)
        resolved_id, events = _trace.load_run_events(run_id)
        return json.dumps({"run_id": resolved_id, "summary": summary, "events": events}, default=str)
    except ImportError:
        pass

    ev_path = _resolve_log_dir() / "events.jsonl"
    if not ev_path.exists():
        return json.dumps({"found": False, "run_id": run_id, "events": []})
    all_evs = []
    for line in ev_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            try:
                all_evs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    target_rid = run_id
    if run_id == "last":
        for e in reversed(all_evs):
            if e.get("run_id"):
                target_rid = str(e["run_id"])
                break
    matched = [e for e in all_evs if str(e.get("run_id", "")) == target_rid]
    return json.dumps({"found": bool(matched), "run_id": target_rid, "events": matched}, default=str)


@mcp.tool()
def hold_agent(on: bool) -> str:
    """Toggle silent hold on the running agent. True pauses in-flight actions; False resumes."""
    rt = get_runtime()
    rt.agent.hold(on)
    return json.dumps({"held": bool(on)})


@mcp.tool()
def send_agent_hint(hint: str, remember: bool = True) -> str:
    """Send real-time guidance or user context to Based Clef.

    Args:
        hint: Guidance text (e.g. 'Choose the second account in the list').
        remember: Whether to retain this hint for the rest of the task.
    """
    rt = get_runtime()
    rt.agent.add_note(hint, remember=remember)
    return json.dumps({"ok": True, "hint": hint, "remember": remember})


@mcp.tool()
def agent_status() -> str:
    """Return live telemetry, stage progress, awaiting_input state, and probability gate metrics as JSON."""
    rt = get_runtime()
    s = rt.tel.stats
    return json.dumps({
        "state": s.state,
        "task": s.task,
        "run_id": s.run_id,
        "step": s.step,
        "stage": f"{s.stage_index}/{s.stage_total}",
        "stage_label": s.stage_label,
        "confidence": s.last_confidence,
        "latency_ms": round(s.last_latency_ms, 1),
        "awaiting_input": bool(rt.agent.awaiting_input),
        "pending_ask": rt.agent.pending_ask,
    })


def run_server() -> None:
    """Run the MCP server over stdio transport."""
    _silence_stdout_logging()
    mcp.run()


if __name__ == "__main__":
    run_server()
