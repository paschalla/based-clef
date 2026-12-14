"""The decision loop: Intent -> Playbook -> Clef System 1 -> LLM rewrite -> Escalation, with HITL safety."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit
import uuid

import httpx

from .browser import (
    BrowserBlockedError,
    BrowserDriver,
    BrowserNotStartedError,
    BrowserPageClosedError,
)
from .core import (
    APP_NAME,
    LOG_DIR,
    MAX_LOG_BYTES,
    ClefClient,
    Config,
    HeuristicLLMClient,
    LLMClient,
    OpenAIDecisionClient,
    Telemetry,
    _resolve_log_dir,
    is_sensitive_label,
)
from .intent import Playbook, Stage, compile_intent_fast, extract_url_from_intent
from .readiness import NavigationError

ACTIONS = {
    "click": "Click an element",
    "fill": "Type text into a textbox or select an option",
    "press": "Press Enter to submit active input",
    "scroll": "Scroll down for more",
    "wait": "Wait; page still loading",
}
OAUTH_WORDS = (
    "sign in with google",
    "continue with google",
    "sign in with github",
    "continue with github",
    "authorize",
    "oauth",
    "two-factor",
    "verification code",
    "authenticator",
    "passkey",
    "captcha",
    "verify you are human",
)
_VERIFY_QUOTE_RE = re.compile(
    r"\b(?:verify|confirm|check|ensure|expect|see|shows?|display(?:s|ed)?)\b[^.;\n]*?['\"]([^'\"]{2,120})['\"]",
    re.I,
)


def _resolve_secrets_path() -> Path:
    explicit = os.environ.get("BASED_CLEF_SECRETS") or os.environ.get("DECISION_SECRETS")
    if explicit:
        return Path(explicit).expanduser()
    primary = Path("~/.config/based-clef/secrets.env").expanduser()
    legacy = Path("~/.config/decision/secrets.env").expanduser()
    if primary.exists() or not legacy.exists():
        return primary
    return legacy


SECRETS_PATH = _resolve_secrets_path()


def _voice_prompt(text: str) -> None:
    """Publish audible voice prompt to unified MQTT TTS (`voice/say`) without blocking."""
    payload = json.dumps({"source": APP_NAME, "text": text})
    for cmd in (
        ["mosquitto_pub", "-h", "127.0.0.1", "-p", "1883", "-t", "voice/say", "-m", payload],
        ["notify-send", "-u", "normal", APP_NAME, text],
    ):
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass


# ask(kind, prompt, secret, name) -> {"ok": bool, "value": str|None, "save": bool}
#   kind: "approve" | "preview" | "value" | "stuck"
AskFn = Callable[[str, str, bool, str | None], Awaitable[dict]]


def load_secrets(path: Path | None = None) -> dict[str, str]:
    target = path if path is not None else SECRETS_PATH
    if not target.exists():
        return {}
    if target.stat().st_mode & 0o077:
        raise SystemExit(f"{target} is group/world-accessible; run: chmod 600 {target}")
    out = {}
    for line in target.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def save_secrets(new: dict[str, str], path: Path | None = None) -> None:
    target = path if path is not None else SECRETS_PATH
    merged = load_secrets(target) | new
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join(f"{k}={v}\n" for k, v in merged.items()))
    os.chmod(target, 0o600)


def redact_secret(name: str, path: Path | None = None) -> None:
    target = path if path is not None else SECRETS_PATH
    kept = {k: v for k, v in load_secrets(target).items() if k != name}
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join(f"{k}={v}\n" for k, v in kept.items()))


def _compact(
    snap: dict,
    hint: str = "",
    notes: str = "",
    current_stage: str = "",
    history: list[dict[str, Any]] | None = None,
) -> dict:
    els = [
        {k: v for k, v in e.items() if k != "bbox" and (v not in (None, "", False) or k in ("empty",))}
        for e in snap["elements"]
    ]
    st: dict[str, Any] = {
        "url": snap["url"],
        "title": snap["title"],
        "scroll_y/max": snap["scroll"],
        "page_text": snap["text"],
        "elements": els,
    }
    if history:
        st["history"] = list(history[-6:])
    if current_stage:
        st["current_stage"] = current_stage
    if hint:
        st["hint"] = hint
    if notes:
        st["user_notes"] = notes
    return st


def _questions(task: str, snap: dict, stage_context: str = "") -> dict:
    ids = {
        str(e["id"]): f'{e["role"]} "{e["name"]}"' + (f' value="{e["value"]}"' if e["value"] else "")
        for e in snap["elements"]
    }
    criteria = {**ids, "0": "none of these"}
    if len(criteria) < 2:
        criteria["-1"] = "wait / page loading"
    stage_suffix = f" Active stage: {stage_context}." if stage_context else ""
    return {
        "done": {
            "type": "noul",
            "instructions": f"Given the history and current page, is the task fully completed? Task: {task}",
        },
        "target": {
            "type": "choice",
            "criteria": criteria,  # Clef needs >=2 options
            "instructions": (
                f"Which element should be acted on next to make progress? Prefer empty required "
                f"fields before submitting.{stage_suffix} Task: {task}"
            ),
        },
        "action": {
            "type": "choice",
            "criteria": ACTIONS,
            "instructions": "What kind of action should be taken next?",
        },
        "sensitive": {
            "type": "noul",
            "instructions": (
                "Would the most likely next click be irreversible or sensitive "
                "(a payment, purchase, deletion, sending a message, or confirming an order)? "
                "Logging in or navigating is NOT sensitive."
            ),
        },
    }


def _gate(res: dict) -> tuple[float, bool, dict]:
    a = res["answers"]
    conf = min(a["target"].get("confidence", 0), a["action"].get("confidence", 0))
    done = a["done"].get("noul", 0.0)
    return conf, done >= 0.85, {
        "target": a["target"].get("choice"),
        "action": a["action"].get("choice"),
        "done_p": done,
        "sensitive_p": a.get("sensitive", {}).get("noul", 0.0),
        "stage_done_p": a.get("stage_done", {}).get("noul", 0.0),
        "confidence": conf,
    }


def _json_from(text: str) -> dict:
    cleaned = re.sub(r":\s*,", ": false,", text)
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    for chunk in re.findall(r"\{[^{}]*\}", cleaned):
        try:
            return json.loads(chunk)
        except json.JSONDecodeError:
            continue
    m = re.search(r"\{.*\}", cleaned, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    return {}


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") or "value"


def detect_block_screen(snap: dict[str, Any] | None) -> dict[str, str] | None:
    """Detect Cloudflare Turnstile, Google/SSO OAuth automated-browser rejection, or CAPTCHA walls."""
    if not isinstance(snap, dict):
        return None
    raw_url = str(snap.get("url") or "")
    raw_title = str(snap.get("title") or "")
    raw_text = str(snap.get("full_text") or snap.get("text") or "")
    raw_signals = snap.get("block_signals")

    url_low = raw_url.lower()
    title_norm = raw_title.replace("\u2019", "'").strip().lower()
    text_norm = raw_text.replace("\u2019", "'").lower()
    signals = {str(x) for x in raw_signals} if isinstance(raw_signals, (list, tuple, set)) else set()
    try:
        host = (urlsplit(url_low).hostname or "").lower()
    except Exception:
        host = ""

    if (
        "/signin/rejected" in url_low
        or "this browser or app may not be secure" in text_norm
        or ("couldn't sign you in" in text_norm and "try using a different browser" in text_norm)
    ):
        return {
            "kind": "oauth_rejected",
            "summary": "Automated browser rejected by OAuth/SSO sign-in ('This browser or app may not be secure')",
            "url": raw_url,
            "title": raw_title,
        }

    if (
        host == "challenges.cloudflare.com"
        or "/cdn-cgi/challenge-platform/" in url_low
        or "cf_turnstile_iframe" in signals
        or "cf_challenge_dom" in signals
        or title_norm in ("just a moment...", "attention required! | cloudflare")
        or "verify you are human by completing the action below" in text_norm
        or ("sorry, you have been blocked" in text_norm and "cloudflare" in text_norm)
    ):
        return {
            "kind": "turnstile",
            "summary": "Blocked by Cloudflare Turnstile / anti-bot challenge",
            "url": raw_url,
            "title": raw_title,
        }

    if (
        "captcha_challenge_iframe" in signals
        or ("access to this page has been denied" in text_norm and "automation" in text_norm)
        or "browser is being controlled by automated" in text_norm
    ):
        return {
            "kind": "bot_challenge",
            "summary": "Blocked by anti-bot / CAPTCHA challenge",
            "url": raw_url,
            "title": raw_title,
        }

    return None


def _driver_is_dead(br: Any) -> bool:
    fn = getattr(br, "is_alive", None)
    if callable(fn):
        try:
            return fn() is False
        except Exception:
            return True
    return False


def _raise_driver_dead(br: Any, detail: str = "") -> None:
    req = getattr(br, "_require_page", None)
    if callable(req):
        req()
    last_url = str(getattr(br, "_last_url", "") or "")
    last_title = str(getattr(br, "_last_title", "") or "")
    started_at = getattr(br, "_started_at", None)
    lived_s = max(0.0, time.time() - started_at) if isinstance(started_at, (int, float)) else 0.0
    if started_at is not None or getattr(br, "_closed_mid_run", False):
        raise BrowserPageClosedError(last_url=last_url, last_title=last_title, lived_s=lived_s, detail=detail)
    raise BrowserNotStartedError("BrowserDriver.start() has not been called")


def _is_transient_step_error(exc: BaseException) -> bool:
    if isinstance(exc, (NavigationError, BrowserBlockedError, BrowserPageClosedError, BrowserNotStartedError)):
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (429, 500, 502, 503, 504)
    if isinstance(exc, httpx.TransportError):
        return True
    msg = str(exc)
    return (
        "Execution context was destroyed" in msg
        or "TargetClosed" in type(exc).__name__
        or "target closed" in msg.lower()
        or "Page crashed" in msg
        or "Cannot find context" in msg
    )


class Agent:
    def __init__(
        self,
        cfg: Config,
        tel: Telemetry,
        clef: ClefClient | OpenAIDecisionClient | Any,
        llm: LLMClient | HeuristicLLMClient | Any,
        browser: BrowserDriver | Any,
    ) -> None:
        self.cfg, self.tel, self.clef, self.llm, self.br = cfg, tel, clef, llm, browser
        self.stop_flag = False
        self.train_log = _resolve_log_dir() / "training.jsonl"
        self.ask: AskFn | None = None
        self.held = False
        self._gate_ev = asyncio.Event()
        self._gate_ev.set()
        self._step_task: asyncio.Task | None = None
        self.notes: list[tuple[str, bool]] = []  # (text, remember)
        self.data: dict[str, str] = {}
        self.new_secrets: dict[str, str] = {}
        self.on_saved: Callable[[list[str]], None] | None = None
        self.last_action: str | None = None
        self.last_target: str | None = None
        self.last_effect: bool | None = None
        self.playbook: Playbook | None = None
        self.run_id: str = ""
        self.history: list[dict[str, Any]] = []
        self.step_trace: list[dict[str, Any]] = []
        self.last_outcome: str = ""
        self.last_reason: str = ""
        self.last_error: str = ""
        self._last_block: dict[str, str] | None = None
        self.last_verification: dict[str, Any] = {"passes": 0, "evidence": ""}
        self.awaiting_input: bool = False
        self.pending_ask: dict[str, Any] | None = None
        self._answer_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._prequeued_answers: list[dict[str, Any]] = []
        self._prequeued_data: dict[str, str] = {}
        self._executed_sensitive_sigs: set[tuple[str, str, str]] = set()
        self._executed_submit_sigs: set[tuple[str, str]] = set()
        self._noninteractive_stuck_escalated: bool = False

    def stop(self) -> None:
        self.stop_flag = True
        self.hold(False)

    def hold(self, on: bool) -> None:
        """Silent interrupt: cancel the current step so nothing in flight can act."""
        self.held = on
        if on:
            self._gate_ev.clear()
            self.tel.stats.state = "hold"
            self.tel.stats.state_since = time.time()
            if self._step_task and not self._step_task.done():
                self._step_task.cancel()
        else:
            self._gate_ev.set()

    def submit_answer(self, answer: str | bool, save: bool = False) -> dict[str, Any]:
        """Deliver an out-of-band answer (from MCP `answer_agent`, IPC, or Studio) to a waiting `_ask`."""
        if isinstance(answer, bool):
            payload = {"ok": answer, "value": None, "save": save}
        else:
            txt = str(answer).strip()
            low = txt.lower()
            kind = (self.pending_ask or {}).get("kind", "")
            if kind in ("approve", "preview"):
                if low in ("n", "no", "deny", "stop", "cancel", "false", "0"):
                    payload = {"ok": False, "value": None, "save": False}
                elif low in ("y", "yes", "ok", "allow", "proceed", "true", "1", ""):
                    payload = {"ok": True, "value": None, "save": False}
                else:
                    payload = {"ok": True, "value": txt, "save": False}
            else:
                if low in ("deny", "cancel", "stop"):
                    payload = {"ok": False, "value": None, "save": False}
                else:
                    payload = {"ok": bool(txt), "value": txt or None, "save": save}
        self._answer_queue.put_nowait(payload)
        # Support sequential MCP callers where browser_task already returned awaiting_input
        if self._step_task is None or self._step_task.done():
            p_ask = self.pending_ask or {}
            if p_ask.get("kind") == "value" and p_ask.get("name") and payload.get("ok") and payload.get("value"):
                key = str(p_ask["name"])
                val = str(payload["value"])
                self._prequeued_data[key] = val
                if save:
                    save_secrets({key: val})
            else:
                self._prequeued_answers.append(payload)
            self.awaiting_input = False
            self.pending_ask = None
        return payload

    def add_note(self, text: str, remember: bool = True) -> None:
        self.notes.append((text, remember))
        self.tel.emit("note", ("remembered: " if remember else "next step: ") + text)
        if self.awaiting_input and (self.pending_ask or {}).get("kind") in ("stuck", "preview"):
            self._answer_queue.put_nowait({"ok": True, "value": text, "save": False})

    def _notes_text(self) -> str:
        return " | ".join(t for t, _ in self.notes)

    def _drop_oneshot_notes(self) -> None:
        self.notes = [(t, keep) for t, keep in self.notes if keep]

    def _sync_playbook_stats(self) -> None:
        s = self.tel.stats
        if not self.playbook:
            s.stage_index, s.stage_total, s.stage_label = 0, 0, ""
            return
        idx, total, label = self.playbook.active_index_and_total()
        s.stage_index, s.stage_total, s.stage_label = idx, total, label

    async def _ask(self, kind: str, prompt: str, secret: bool = False, name: str | None = None) -> dict:
        if self.cfg.voice_prompt:
            _voice_prompt(f"Based Clef needs input: {prompt}")

        # 1. Explicit interactive UI callback attached (TTY CLI, Tk GUI, Studio, or unit test mock)
        if self.ask is not None:
            prev = self.tel.stats.state
            self.tel.stats.state = "waiting"
            self.tel.emit(
                "ask",
                f"{kind}: {prompt}",
                ask_kind=kind,
                prompt=prompt,
                awaiting_input=False,
                secret=secret,
                name=name,
            )
            try:
                return await self.ask(kind, prompt, secret, name)
            finally:
                self.tel.stats.state = prev

        # 2. Non-interactive execution (MCP, daemon, or subprocess with closed stdin)
        if self._prequeued_answers:
            ans_pre = self._prequeued_answers.pop(0)
            self.awaiting_input = False
            self.pending_ask = None
            return ans_pre

        policy = self.cfg.effective_on_ask()
        if policy == "deny":
            # In headless non-interactive mode, sensitive/OAuth/value gates immediately enter awaiting_input
            # without blocking for 120s and NEVER execute the gated action.
            needs_human = kind in ("approve", "value")
            self.awaiting_input = needs_human
            self.pending_ask = {"kind": kind, "prompt": prompt, "secret": secret, "name": name} if needs_human else None
            self.tel.emit(
                "ask",
                f"{kind}: {prompt}",
                ask_kind=kind,
                prompt=prompt,
                awaiting_input=needs_human,
                secret=secret,
                name=name,
            )
            return {
                "ok": False,
                "value": None,
                "save": False,
                "awaiting_input": needs_human,
            }

        # policy in ("wait", "hint"): hold browser open and poll answer queue up to ask_timeout
        prev = self.tel.stats.state
        self.awaiting_input = True
        self.pending_ask = {"kind": kind, "prompt": prompt, "secret": secret, "name": name}
        self.tel.set_state("hold")
        self.tel.emit(
            "ask",
            f"{kind}: {prompt}",
            ask_kind=kind,
            prompt=prompt,
            awaiting_input=True,
            secret=secret,
            name=name,
        )
        try:
            ans = await asyncio.wait_for(self._answer_queue.get(), timeout=max(0.05, self.cfg.ask_timeout))
            self.awaiting_input = False
            self.pending_ask = None
            return ans
        except asyncio.TimeoutError:
            return {"ok": False, "value": None, "save": False, "awaiting_input": True}
        finally:
            if not self.awaiting_input:
                self.tel.stats.state = prev

    def _check_blocked(self, snap: dict[str, Any] | None) -> None:
        blk = detect_block_screen(snap)
        if not blk:
            return
        self._last_block = blk
        self.tel.emit(
            "blocked",
            blk["summary"],
            block_kind=blk["kind"],
            url=blk["url"],
            title=blk["title"],
        )
        raise BrowserBlockedError(
            blk["kind"],
            blk["summary"],
            url=blk["url"],
            title=blk["title"],
        )

    async def _hud_delay(self, el: dict | None) -> None:
        if el is None or not el.get("bbox"):
            return
        if self.cfg.hud:
            await asyncio.sleep(max(0.38, float(self.cfg.highlight_delay or 0.0)))

    async def run(
        self,
        task: str,
        data: dict[str, str] | None = None,
        url: str | None = None,
        playbook: Playbook | None = None,
        save_playbook_path: str | Path | None = None,
    ) -> bool:
        self.playbook = playbook
        effective_task = task or (playbook.goal if playbook else "")
        self.data = {
            **load_secrets(),
            **self._prequeued_data,
            **(playbook.extracted_data if playbook else {}),
            **(data or {}),
        }
        self._prequeued_data.clear()
        self.new_secrets.clear()
        self.history.clear()
        self.step_trace.clear()
        self._executed_sensitive_sigs.clear()
        self._executed_submit_sigs.clear()
        self._noninteractive_stuck_escalated = False
        self.awaiting_input = False
        self.pending_ask = None
        while not self._answer_queue.empty():
            try:
                self._answer_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

        run_id = uuid.uuid4().hex[:12]
        self.run_id = run_id
        if hasattr(self.br, "run_id"):
            try:
                self.br.run_id = run_id
            except Exception:
                pass

        s = self.tel.stats
        s.task, s.step, s.started, s.run_id = effective_task, 0, time.time(), run_id
        self.last_outcome = ""
        self.last_reason = ""
        self.last_error = ""
        self._last_block = None
        self.last_verification = {"passes": 0, "evidence": ""}
        self.tel.emit("task", effective_task, run_id=run_id, phase="start")

        step = 0
        noeffect = 0
        outcome = "failed"
        reason = "unterminated"
        end_msg = "failed: unterminated"
        extra_end_fields: dict[str, Any] = {}

        try:
            start_url = url or (playbook.start_url if playbook else None) or extract_url_from_intent(effective_task)
            if start_url and hasattr(self.br, "goto"):
                await self.br.goto(start_url)

            await self._plan(effective_task, start_url=start_url)

            if self.cfg.mode == "preview" and self.playbook:
                summary = " -> ".join(f"[{st.id}] {st.intent}" for st in self.playbook.stages[:6])
                r = await self._ask("preview", f"Blueprint ready ({len(self.playbook.stages)} stages): {summary}. Execute?")
                if not r["ok"]:
                    outcome = "stopped"
                    reason = "awaiting_input" if r.get("awaiting_input") else "preview_cancelled"
                    end_msg = f"stopped: {reason}"
                    self.tel.set_state("hold" if reason == "awaiting_input" else "idle")
                    return False
                if r.get("value"):
                    self.add_note(str(r["value"]), remember=True)

            while step < self.cfg.max_steps:
                await self._gate_ev.wait()
                if self.stop_flag:
                    outcome = "stopped"
                    reason = "user_stopped"
                    end_msg = "stopped"
                    self.tel.set_state("idle")
                    return False

                self._step_task = asyncio.ensure_future(self._step_with_retry(effective_task, step + 1))
                await asyncio.wait({self._step_task})
                if self._step_task.cancelled():
                    continue
                result = self._step_task.result()
                step += 1

                if result == "done":
                    verified, evidence, passes = await self._verify_done(effective_task)
                    if not verified:
                        noeffect += 1
                        continue
                    self.last_verification = {"passes": passes, "evidence": evidence}
                    if self.playbook:
                        self.playbook.mark_all_done()
                        self._sync_playbook_stats()
                        self.tel.emit(
                            "stage",
                            f"all {len(self.playbook.stages)} stages complete",
                            stages=[st.to_dict() for st in self.playbook.stages],
                        )
                        out_pb = save_playbook_path or self.cfg.save_playbook
                        if out_pb:
                            saved_p = self.playbook.save(out_pb)
                            self.tel.emit("playbook", f"saved verified playbook to {saved_p}", path=str(saved_p))
                    outcome = "complete"
                    reason = "verified"
                    end_msg = f"complete in {step} steps, {s.elapsed():.1f}s"
                    self.tel.set_state("done")
                    self._persist_secrets()
                    return True

                if result == "awaiting_input":
                    outcome = "stopped"
                    reason = "awaiting_input"
                    end_msg = "stopped: awaiting_input"
                    self.tel.set_state("hold")
                    return False

                if result == "denied":
                    outcome = "stopped"
                    reason = "denied"
                    end_msg = "stopped: action denied"
                    self.tel.set_state("idle")
                    return False

                noeffect = noeffect + 1 if result == "noeffect" else 0
                if noeffect >= 2:
                    if self.ask is None and not self._noninteractive_stuck_escalated and not self.cfg.offline:
                        self._noninteractive_stuck_escalated = True
                        try:
                            snap_now = await self.br.snapshot()
                            rec_hint = await self._stuck_escalate_hint(effective_task, snap_now)
                            if rec_hint:
                                self.add_note(rec_hint, remember=False)
                                noeffect = 0
                                continue
                        except Exception:
                            pass
                    r = await self._ask("stuck", "No progress after two tries. Type a hint to retry, or Deny to stop.")
                    if not r["ok"]:
                        outcome = "stopped"
                        reason = "awaiting_input" if r.get("awaiting_input") else "stuck"
                        end_msg = f"stopped: {reason}"
                        self.tel.set_state("hold" if reason == "awaiting_input" else "idle")
                        return False
                    if r.get("value"):
                        self.add_note(str(r["value"]), remember=True)
                    noeffect = 0

            outcome = "failed"
            reason = "step_budget"
            self.last_error = f"step budget {self.cfg.max_steps} exhausted"
            end_msg = f"failed: {self.last_error}"
            extra_end_fields = {"error": self.last_error}
            self.tel.set_state("error")
            self.tel.emit("error", self.last_error, reason="step_budget")
            return False

        except BrowserBlockedError as exc:
            outcome = "failed"
            reason = f"blocked:{exc.kind}"
            self.last_error = str(exc)
            end_msg = f"failed:{reason} ({exc.summary})"
            extra_end_fields = {
                "block_kind": exc.kind,
                "url": exc.url,
                "title": exc.title,
                "error": self.last_error,
            }
            self.tel.set_state("error")
            self.tel.emit(
                "error",
                self.last_error,
                reason=reason,
                block_kind=exc.kind,
                url=exc.url,
                title=exc.title,
            )
            return False
        except BrowserPageClosedError as exc:
            outcome = "failed"
            if self._last_block:
                blk = self._last_block
                reason = f"blocked:{blk['kind']}"
                self.last_error = f"{blk['summary']} (window closed: {exc})"
                end_msg = f"failed:{reason} ({blk['summary']}; window closed)"
                extra_end_fields = {
                    "block_kind": blk["kind"],
                    "url": blk.get("url") or exc.last_url,
                    "title": blk.get("title") or exc.last_title,
                    "lived_s": exc.lived_s,
                    "error": self.last_error,
                }
            else:
                reason = "page_closed"
                self.last_error = str(exc)
                end_msg = f"failed:page_closed ({exc})"
                extra_end_fields = {
                    "url": exc.last_url,
                    "title": exc.last_title,
                    "lived_s": exc.lived_s,
                    "error": self.last_error,
                }
            self.tel.set_state("error")
            self.tel.emit(
                "error",
                self.last_error,
                reason=reason,
                url=extra_end_fields.get("url", ""),
                title=extra_end_fields.get("title", ""),
            )
            return False
        except BrowserNotStartedError as exc:
            outcome = "failed"
            reason = "driver_not_started"
            self.last_error = str(exc)
            end_msg = f"failed:driver_not_started ({exc})"
            extra_end_fields = {"error": self.last_error}
            self.tel.set_state("error")
            self.tel.emit("error", self.last_error, reason="driver_not_started")
            return False
        except NavigationError as exc:
            outcome = "failed"
            reason = "navigation"
            self.last_error = str(exc)
            end_msg = f"failed:navigation ({exc.code} after {exc.attempts} attempts)"
            extra_end_fields = {"url": exc.url, "code": exc.code, "attempts": exc.attempts, "error": self.last_error}
            self.tel.set_state("error")
            self.tel.emit(
                "error",
                str(exc),
                reason="navigation",
                url=exc.url,
                code=exc.code,
                attempts=exc.attempts,
            )
            return False
        except Exception as exc:  # noqa: BLE001
            outcome = "failed"
            reason = f"error:{type(exc).__name__}"
            self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            end_msg = f"failed:{type(exc).__name__}: {str(exc)[:140]}"
            extra_end_fields = {"error": self.last_error}
            self.tel.set_state("error")
            self.tel.emit("error", self.last_error, reason=reason)
            return False
        finally:
            self.last_outcome = outcome
            self.last_reason = reason
            s.last_outcome = outcome
            s.last_reason = reason
            self.tel.emit(
                "task",
                end_msg,
                run_id=run_id,
                phase="end",
                outcome=outcome,
                reason=reason,
                steps=step,
                elapsed_s=round(s.elapsed(), 2),
                **extra_end_fields,
            )

    async def _step_with_retry(self, task: str, step: int) -> str:
        backoffs = (0.4, 1.2)
        for attempt in range(len(backoffs) + 1):
            try:
                return await self._step(task, step)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt < len(backoffs) and not _driver_is_dead(self.br) and _is_transient_step_error(exc):
                    self.tel.emit(
                        "warn",
                        f"transient step #{step} error (retry {attempt + 1}/{len(backoffs)}): {type(exc).__name__}",
                    )
                    await asyncio.sleep(backoffs[attempt])
                    if hasattr(self.br, "settle") and asyncio.iscoroutinefunction(self.br.settle):
                        try:
                            await self.br.settle()
                        except Exception:
                            pass
                    continue
                raise
        raise RuntimeError("Unreachable step retry loop")

    def _required_verify_literals(self, task: str) -> list[str]:
        literals: list[str] = []
        if self.playbook:
            for st in self.playbook.stages:
                if st.kind == "verify" and st.target_hint.strip():
                    literals.append(st.target_hint.strip())
        for m in _VERIFY_QUOTE_RE.finditer(task or ""):
            lit = m.group(1).strip()
            if lit and lit not in literals:
                literals.append(lit)
        return literals

    async def _verify_done(self, task: str) -> tuple[bool, str, int]:
        """Post-condition gate before accepting `done` (P1-2)."""
        if hasattr(self.br, "wait_ready") and asyncio.iscoroutinefunction(self.br.wait_ready):
            try:
                await self.br.wait_ready(timeout_ms=5000, quiet_ms=300, allow_empty=True)
            except Exception:
                pass

        snap2 = await self.br.snapshot()
        img2 = None
        if self.cfg.vision and hasattr(self.br, "screenshot_b64") and asyncio.iscoroutinefunction(self.br.screenshot_b64):
            try:
                img2 = await self.br.screenshot_b64(self.cfg.image_quality)
            except Exception:
                img2 = None
        self.tel.update_frame(snap2, img2)
        self._check_blocked(snap2)

        full_text = str(snap2.get("full_text") or snap2.get("text") or "")
        low_full = full_text.lower()

        # 1. Check explicit verify-stage / quoted-verification predicates against 4000-char page text
        req_literals = self._required_verify_literals(task)
        for lit in req_literals:
            if lit.lower() not in low_full:
                msg = f"missing expected text '{lit}' on {snap2.get('url', '')}"
                self.tel.emit("verify", msg, passes=0, evidence=msg)
                self.add_note(f"Task is NOT complete yet: expected '{lit}' is not visible on the page.", remember=False)
                return False, msg, 0

        # 2. Second `done` confirmation pass
        stage_ctx = self.playbook.prompt_context() if self.playbook else ""
        res2 = await self.clef.decide(
            _compact(snap2, "", self._notes_text(), current_stage=stage_ctx, history=self.history),
            _questions(task, snap2, stage_context=stage_ctx),
            images_b64=[img2] if img2 else None,
        )
        _conf2, done2, _d2 = _gate(res2)
        if not done2:
            msg = f"second done pass returned done_p={_d2.get('done_p', 0.0):.2f} (<0.85)"
            self.tel.emit("verify", msg, passes=1, evidence=msg)
            return False, msg, 1

        # 3. Pending action stages check: if real LLM is active and action stages remain pending, confirm once
        if self.playbook and not self.cfg.offline and isinstance(self.llm, LLMClient):
            pending_actions = [
                st for st in self.playbook.stages
                if st.status in ("pending", "active") and st.kind in ("fill", "click", "press", "scroll", "navigate")
            ]
            if pending_actions:
                prompt = (
                    f"Task: {task}\n"
                    f"Action history: {json.dumps(self.history[-6:])}\n"
                    f"Pending planned stages: {[st.intent for st in pending_actions]}\n"
                    f"Current URL: {snap2.get('url', '')}\n"
                    f"Current Title: {snap2.get('title', '')}\n"
                    f"Page Text (<=4000 chars): {full_text[:4000]}\n\n"
                    "Has the user's task genuinely been completed on the current page? "
                    'Reply ONLY JSON: {"done": true|false, "evidence": "short quote or reason"}'
                )
                try:
                    raw = await self.llm.complete(self.cfg.escalation_model, [{"role": "user", "content": prompt}], max_tokens=150)
                    verdict = _json_from(raw)
                    if verdict and verdict.get("done") is False:
                        ev = str(verdict.get("evidence") or "escalation LLM rejected premature done")
                        self.tel.emit("verify", ev, passes=1, evidence=ev)
                        self.add_note(f"Continue remaining step: {pending_actions[0].intent}", remember=False)
                        return False, ev, 1
                    if verdict.get("evidence"):
                        ev_ok = str(verdict["evidence"])[:300]
                        self.tel.emit("verify", ev_ok, passes=2, evidence=ev_ok)
                        return True, ev_ok, 2
                except Exception:
                    pass

        matched_snip = ""
        if req_literals:
            matched_snip = f"verified '{req_literals[0]}' in page; "
        excerpt = full_text[:240]
        evidence = f"{matched_snip}{snap2.get('title', '')} @ {snap2.get('url', '')}: {excerpt}".strip()
        self.tel.emit("verify", evidence[:300], passes=2, evidence=evidence[:500])
        return True, evidence[:500], 2

    async def _stuck_escalate_hint(self, task: str, snap: dict) -> str:
        els = "\n".join(f'{e["id"]}: {e["role"]} "{e["name"]}" disabled={e.get("disabled")}' for e in snap.get("elements", [])[:40])
        prompt = (
            f"Task: {task}\nHistory: {json.dumps(self.history[-6:])}\n"
            f"Page: {snap.get('title', '')} ({snap.get('url', '')})\n"
            f"Text: {(snap.get('text') or '')[:600]}\nElements:\n{els}\n"
            "The last two actions made no progress. In 1 concise sentence, give a concrete alternative element #id or action."
        )
        return (await self.llm.complete(self.cfg.escalation_model, [{"role": "user", "content": prompt}], max_tokens=120)).strip()

    async def _plan(self, task: str, start_url: str | None = None) -> Playbook:
        """Compile intent + initial screen state into an explicit, live-tracked `Playbook`."""
        self.tel.set_state("planning")
        if hasattr(self.br, "wait_ready") and asyncio.iscoroutinefunction(self.br.wait_ready):
            try:
                await self.br.wait_ready(timeout_ms=10000, quiet_ms=350, min_interactive=1, allow_empty=False)
            except Exception:
                pass
        snap = await self.br.snapshot()
        self.tel.update_frame(snap)
        self.tel.emit(
            "initial",
            f'{snap["title"]} @ {snap["url"]}',
            task=task,
            title=snap["title"],
            url=snap["url"],
            elements=len(snap["elements"]),
        )
        self._check_blocked(snap)

        had_explicit_playbook = self.playbook is not None
        if self.playbook is None:
            pb = compile_intent_fast(task, url=start_url, data=self.data, snap=snap, driver=self.cfg.driver)
            for k, v in pb.extracted_data.items():
                self.data.setdefault(k, v)
        else:
            pb = self.playbook

        if start_url:
            pb.mark_navigated(start_url)

        if self.cfg.plan_first and not self.cfg.offline and not had_explicit_playbook:
            els = "\n".join(f'{e["role"]} "{e["name"]}"' for e in snap["elements"][:40])
            prompt = (
                f"Task: {task}\nData keys: {list(self.data)}\nCurrent screen: {snap['title']} ({snap['url']})\n"
                f"Visible elements:\n{els}\n"
                "Decompose this goal into short, concrete UI action stages in order (max 8). "
                "Reply ONLY a JSON object: "
                '{"stages": [{"intent": "...", "kind": "fill|click|press|scroll|verify", "target_hint": "...", "sensitive": false}]}'
            )
            try:
                out = await self.llm.complete(self.cfg.escalation_model, [{"role": "user", "content": prompt}], max_tokens=320)
                parsed = _json_from(out)
                raw_stages = parsed.get("stages") or parsed.get("steps") or []
                if raw_stages and isinstance(raw_stages, list):
                    llm_stages: list[Stage] = []
                    for idx, item in enumerate(raw_stages[:10], 1):
                        if isinstance(item, dict):
                            llm_stages.append(Stage.from_dict(item, idx))
                        elif isinstance(item, str) and item.strip():
                            llm_stages.append(Stage(id=idx, intent=str(item)[:140]))
                    if llm_stages:
                        pb.stages = llm_stages
                        pb.ensure_active()
            except Exception as e:  # noqa: BLE001
                self.tel.emit("warn", f"planner unavailable: {type(e).__name__}: {str(e)[:100]}")

        self.playbook = pb
        self._sync_playbook_stats()
        step_texts = [st.intent for st in pb.stages]
        self.tel.emit(
            "plan",
            f"{len(pb.stages)} intended stages",
            steps=step_texts,
            stages=[st.to_dict() for st in pb.stages],
            playbook=pb.to_dict(),
            missing_keys=pb.missing_keys(self.data),
        )
        return pb

    async def _orient(self, task: str, snap: dict) -> dict[str, Any]:
        """Pre-flight orientation: 'Where am I right now and what is in front of me?'"""
        self.tel.set_state("orienting")
        title = snap.get("title", "Unknown")
        url = snap.get("url", "")
        n_els = len(snap.get("elements", []))

        is_target_lost = False
        target_win = getattr(self.br, "target_window", None)
        if isinstance(target_win, str) and target_win and target_win.lower() not in title.lower():
            is_target_lost = True
            self.tel.emit("warn", f"window drift detected: expected '{target_win}', active is '{title}'")

        healing_context = ""
        if self.last_effect is False and self.last_action:
            healing_context = (
                f"Previous action '{self.last_action}' on '{self.last_target or 'target'}' "
                "had no visible effect. State did not change. Select an alternative element or approach."
            )
            self.tel.emit("heal", healing_context)

        orient_summary = f"{title[:45]} ({n_els} els)" + (" [DRIFT]" if is_target_lost else "")
        self.tel.emit("orient", orient_summary, title=title, url=url, elements=n_els, drift=is_target_lost)
        return {
            "title": title,
            "url": url,
            "elements": n_els,
            "drift": is_target_lost,
            "healing_context": healing_context,
        }

    @staticmethod
    def _diff_effect(before_snap: dict, after_snap: dict) -> str:
        if after_snap.get("url") != before_snap.get("url"):
            return "url"
        if after_snap.get("title") != before_snap.get("title"):
            return "title"
        b_dom = (before_snap.get("scroll"), before_snap.get("text", ""), json.dumps(before_snap.get("elements", []), sort_keys=True))
        a_dom = (after_snap.get("scroll"), after_snap.get("text", ""), json.dumps(after_snap.get("elements", []), sort_keys=True))
        if a_dom != b_dom:
            return "dom"
        return "none"

    async def _step(self, task: str, step: int) -> str:
        s = self.tel.stats
        s.step = step
        self.tel.set_state("observing")
        snap = await self.br.snapshot()
        img_b64 = None
        if self.cfg.vision:
            try:
                img_b64 = await self.br.screenshot_b64(self.cfg.image_quality)
            except Exception as e:
                self.tel.emit("warn", f"screenshot failed: {e}")
        self.tel.update_frame(snap, img_b64)
        self.tel.emit("observe", f'{len(snap["elements"])} elements @ {snap["url"][:60]}' + (" [img]" if img_b64 else ""))
        self._check_blocked(snap)

        orient = await self._orient(task, snap)
        if orient.get("drift") and hasattr(self.br, "_focus_target_window"):
            await self.br.settle()
            snap = await self.br.snapshot()
            self.tel.update_frame(snap)
            self._check_blocked(snap)

        decision, via = await self._decide(task, snap, img_b64, healing_hint=orient.get("healing_context", ""))
        if decision.get("done"):
            return "done"

        el = self._resolve_el(snap, decision.get("target"))
        active_stage = self.playbook.ensure_active() if self.playbook else None
        action_name = str(decision.get("action") or "wait")
        target_label = el["name"] if el else decision.get("target")

        # Duplicate guard: never repeat an identical click on a sensitive button or an already-effective submit
        # on the exact same DOM signature without fresh state change.
        el_name_low = (el.get("name", "") if el else "").strip().lower()
        dom_sig = f"{snap.get('url','')}|{(snap.get('text') or '')[:200]}"
        sens_sig = (dom_sig, action_name, el_name_low)
        if action_name == "click" and el is not None:
            if sens_sig in self._executed_sensitive_sigs:
                self.tel.emit("warn", f'blocked duplicate sensitive action on "{el["name"]}"')
                return "noeffect"
            is_submit_btn = el.get("type") == "submit" or any(w in el_name_low for w in ("submit", "create", "register", "send"))
            if is_submit_btn and (dom_sig, el_name_low) in self._executed_submit_sigs:
                self.tel.emit("warn", f'blocked duplicate submit click on "{el["name"]}"')
                return "noeffect"
            if el.get("disabled"):
                # Wait briefly for async validation if model selected a still-disabled button
                if hasattr(self.br, "wait_ready") and asyncio.iscoroutinefunction(self.br.wait_ready):
                    await asyncio.sleep(0.5)
                    snap_re = await self.br.snapshot()
                    self._check_blocked(snap_re)
                    el_re = self._resolve_el(snap_re, el.get("name") or el.get("id"))
                    if el_re and not el_re.get("disabled"):
                        snap = snap_re
                        el = el_re
                    else:
                        self.tel.emit("warn", f'target "{el["name"]}" is still disabled; waiting')
                        return "noeffect"

        if self.cfg.mode == "step":
            conf_val = decision.get("confidence")
            conf_txt = f"{conf_val:.2f}" if isinstance(conf_val, (int, float)) else "-"
            r = await self._ask(
                "approve",
                f'Step #{step}: {action_name} -> "{target_label}" (conf={conf_txt}). Execute?',
            )
            if not r["ok"]:
                return "awaiting_input" if r.get("awaiting_input") else "denied"

        is_sens = action_name == "click" and await self._is_sensitive(decision, el, active_stage)
        if is_sens:
            r = await self._ask("approve", f'Sensitive action: click "{el["name"] if el else "?"}". Allow?')
            if not r["ok"]:
                return "awaiting_input" if r.get("awaiting_input") else "denied"
        if action_name == "click" and self._is_oauth_gate(el, snap):
            r = await self._ask("approve", f'OAuth or credential check: "{el["name"] if el else snap.get("title", "auth")}". Proceed?')
            if not r["ok"]:
                return "awaiting_input" if r.get("awaiting_input") else "denied"

        before_probe: dict[str, Any] = {}
        if hasattr(self.br, "probe_before_action") and asyncio.iscoroutinefunction(self.br.probe_before_action):
            try:
                before_probe = await self.br.probe_before_action()
            except Exception:
                before_probe = {}

        self.tel.emit(
            "step",
            f"#{step} {action_name} -> {target_label}",
            n=step,
            action=action_name,
            target=target_label,
            el_id=el["id"] if el else None,
            bbox=el.get("bbox") if el else None,
            via=via,
            confidence=decision.get("confidence"),
        )
        await self._hud_delay(el)

        self.last_action = action_name
        self.last_target = str(target_label) if target_label is not None else None

        t_settle0 = time.monotonic()
        ok = await self._act(decision, task, snap)
        if not ok and self.awaiting_input:
            return "awaiting_input"
        if _driver_is_dead(self.br):
            _raise_driver_dead(self.br)

        settle_rep = None
        if hasattr(self.br, "settle_action") and asyncio.iscoroutinefunction(self.br.settle_action):
            settle_rep = await self.br.settle_action(before_probe, action=action_name)
        else:
            await self.br.settle()
        if _driver_is_dead(self.br):
            _raise_driver_dead(self.br)

        obs_pause = self.cfg.effective_step_delay()
        if obs_pause > 0:
            await asyncio.sleep(obs_pause)
        if _driver_is_dead(self.br):
            _raise_driver_dead(self.br)

        after = await self.br.snapshot()
        effect_kind = self._diff_effect(snap, after) if ok else "none"

        # P1-2: if settle timed out / saw no change on a real action, wait once more (up to 4s) and re-diff
        if ok and effect_kind == "none" and action_name != "wait":
            if hasattr(self.br, "settle_action") and asyncio.iscoroutinefunction(self.br.settle_action):
                settle_rep = await self.br.settle_action(before_probe, action=action_name, timeout_ms=4000, quiet_ms=350)
                if _driver_is_dead(self.br):
                    _raise_driver_dead(self.br)
                after = await self.br.snapshot()
                effect_kind = self._diff_effect(snap, after)

        settle_ms = settle_rep.elapsed_ms if settle_rep is not None else int((time.monotonic() - t_settle0) * 1000)

        after_img = None
        if self.cfg.vision:
            try:
                after_img = await self.br.screenshot_b64(self.cfg.image_quality)
            except Exception:
                after_img = None
        self.tel.update_frame(after, after_img)
        self._check_blocked(after)

        changed = ok and (effect_kind != "none" or action_name == "wait")
        self.last_effect = bool(changed)
        if is_sens and ok:
            self._executed_sensitive_sigs.add(sens_sig)
        if action_name == "click" and el is not None and changed:
            if el.get("type") == "submit" or any(w in el_name_low for w in ("submit", "create", "register", "send")):
                self._executed_submit_sigs.add((f"{after.get('url','')}|{(after.get('text') or '')[:200]}", el_name_low))
                self._executed_submit_sigs.add((dom_sig, el_name_low))

        hist_item = {
            "step": step,
            "action": action_name,
            "target": str(target_label or ""),
            "effect": effect_kind if ok else "none",
            "url": after.get("url", ""),
        }
        self.history.append(hist_item)
        self.step_trace.append({
            **hist_item,
            "via": via,
            "conf": decision.get("confidence"),
            "settle_ms": settle_ms,
        })

        self.tel.emit(
            "result",
            f"effect:{effect_kind}" if (ok and effect_kind != "none") else ("waited" if (ok and action_name == "wait") else "no visible effect"),
            n=step,
            ok=bool(changed),
            effect=effect_kind if ok else "none",
            settle_ms=settle_ms,
        )
        self._log_example(task, snap, decision, via, bool(changed))

        if ok and effect_kind != "none" and self.playbook:
            completed = self.playbook.record_effect(
                action=action_name,
                target_name=str(target_label or ""),
                step_num=step,
                confidence=decision.get("confidence"),
                via=via,
                stage_done_p=float(decision.get("stage_done_p") or 0.0),
            )
            self._sync_playbook_stats()
            if completed:
                self.tel.emit(
                    "stage",
                    f"stage {completed.id}/{len(self.playbook.stages)} verified: {completed.intent}",
                    stage_id=completed.id,
                    stages=[st.to_dict() for st in self.playbook.stages],
                )

        if not changed:
            self.tel.emit("warn", f"action had no visible effect ({decision})")
            return "noeffect"
        return "ok"

    @staticmethod
    def _resolve_el(snap: dict, target: object) -> dict | None:
        if target in (None, "None", "null", "", "0", "-1"):
            return None
        t_str = str(target).strip()
        for e in snap.get("elements", []):
            if str(e["id"]) == t_str:
                return e
        t_low = t_str.lower()
        for e in snap.get("elements", []):
            if e.get("name", "").strip().lower() == t_low:
                return e
        return None

    async def _is_sensitive(self, d: dict, el: dict | None, active_stage: Stage | None = None) -> bool:
        name = el["name"] if el else ""
        stage_sens = bool(
            active_stage
            and active_stage.sensitive
            and active_stage.target_hint
            and active_stage.target_hint.lower() in name.lower()
        )
        return (
            d.get("sensitive_p", 0.0) >= self.cfg.sensitive_threshold
            or is_sensitive_label(name)
            or stage_sens
        )

    def _is_oauth_gate(self, el: dict | None, snap: dict) -> bool:
        if not el:
            return False
        name = el.get("name", "").lower()
        return any(w in name for w in OAUTH_WORDS)

    async def _decide(self, task: str, snap: dict, img_b64: str | None = None, healing_hint: str = "") -> tuple[dict, str]:
        hint = healing_hint or ""
        images = [img_b64] if img_b64 else None
        stage_ctx = self.playbook.prompt_context() if self.playbook else ""
        for attempt in range(1, self.cfg.max_attempts + 1):
            self.tel.stats.attempt = attempt
            res = await self.clef.decide(
                _compact(snap, hint, self._notes_text(), current_stage=stage_ctx, history=self.history),
                _questions(task, snap, stage_context=stage_ctx),
                images_b64=images,
            )
            conf, done, d = _gate(res)
            if done:
                self._drop_oneshot_notes()
                return {"done": True, "confidence": conf}, "clef"
            if conf >= self.cfg.threshold:
                self.tel.emit("gate", f"attempt {attempt} PASS conf={conf:.2f} -> {d}")
                self._drop_oneshot_notes()
                return d, f"clef#{attempt}"
            self.tel.emit("gate", f"attempt {attempt} low conf={conf:.2f} (<{self.cfg.threshold}) -> {d}")
            if attempt < self.cfg.max_attempts:
                hint = await self._rewrite(task, snap, d, hint, stage_ctx=stage_ctx)
        out = await self._llm_decide(task, snap, healing_hint=healing_hint, stage_ctx=stage_ctx)
        self._drop_oneshot_notes()
        return out, "llm"

    async def _rewrite(self, task: str, snap: dict, guess: dict, prev: str, stage_ctx: str = "") -> str:
        self.tel.set_state("rewriting", self.cfg.rewriter_model)
        els = "\n".join(
            f'{e["id"]}: {e["role"]} "{e["name"]}" value="{e["value"]}" empty={e["empty"]} disabled={e.get("disabled")}'
            for e in snap["elements"]
        )
        stage_line = f"Current playbook stage: {stage_ctx}\n" if stage_ctx else ""
        hist_line = f"Recent history: {json.dumps(self.history[-4:])}\n" if self.history else ""
        prompt = (
            f"Task: {task}\n{stage_line}{hist_line}Page: {snap['title']} ({snap['url']})\nElements:\n{els}\n"
            f"A classifier was unsure; its guess: {guess}. Previous hint: {prev or 'none'}\n"
            f"User notes: {self._notes_text() or 'none'}\n"
            "In <=2 short sentences, state the single best next step and why (which empty field is next, "
            "or whether it is time to submit). Be concrete and reference element ids."
        )
        return (await self.llm.complete(self.cfg.rewriter_model, [{"role": "user", "content": prompt}], max_tokens=120)).strip()

    async def _llm_decide(self, task: str, snap: dict, healing_hint: str = "", stage_ctx: str = "") -> dict:
        self.tel.emit("escalate", f"LLM decides ({self.cfg.escalation_model})")
        els = "\n".join(
            f'{e["id"]}: {e["role"]} "{e["name"]}" value="{e["value"]}" disabled={e.get("disabled")}'
            for e in snap["elements"]
        )
        healing_block = f"\nFailure / Healing Note: {healing_hint}\n" if healing_hint else ""
        stage_line = f"Active stage: {stage_ctx}\n" if stage_ctx else ""
        hist_line = f"History: {json.dumps(self.history[-6:])}\n" if self.history else ""
        prompt = (
            f"Task: {task}\n{stage_line}{hist_line}Data keys: {list(self.data)}\nUser notes: {self._notes_text() or 'none'}\n"
            f"Page: {snap['title']} ({snap['url']})\nText: {snap['text'][:800]}\n"
            f"{healing_block}"
            f"Elements:\n{els}\n"
            "Reply ONLY a single JSON object (no markdown, no other text): "
            '{"done": false, "action": "click|fill|press|scroll|wait", "target": <id or null>, "sensitive": false}'
        )
        out = await self.llm.complete(self.cfg.escalation_model, [{"role": "user", "content": prompt}], max_tokens=200)
        try:
            j = _json_from(out)
        except json.JSONDecodeError:
            j = {}
        if j.get("done"):
            return {"done": True}
        raw_t = j.get("target")
        target = None if raw_t in (None, "None", "null", "") else str(raw_t)
        return {
            "target": target,
            "action": j.get("action", "wait"),
            "done_p": 0.0,
            "sensitive_p": 1.0 if j.get("sensitive") else 0.0,
        }

    async def _act(self, d: dict, task: str, snap: dict) -> bool:
        self.tel.set_state("acting")
        action, target = d.get("action"), d.get("target")
        try:
            if action in ("goto", "navigate", "page.goto") or (
                isinstance(target, str) and target.startswith(("http://", "https://", "file://"))
            ):
                if hasattr(self.br, "goto") and isinstance(target, str) and target:
                    self.tel.emit("act", f"goto {target}")
                    await self.br.goto(target)
                    return True
                return False
            if action == "scroll":
                await self.br.scroll()
                return True
            if action == "press":
                el = self._resolve_el(snap, target)
                el_id = int(el["id"]) if el else None
                key = "Enter"
                self.tel.emit("act", f"press {key}" + (f" on #{el_id}" if el_id else ""))
                if hasattr(self.br, "press"):
                    try:
                        await self.br.press(key, el_id)
                    except TypeError:
                        await self.br.press(key)
                    return True
                return False
            if action == "wait" or target in (None, "None", "null", "", "0", "-1"):
                await asyncio.sleep(0.6)
                return action == "wait" or target in ("0", "-1")
            el = self._resolve_el(snap, target)
            if action == "fill":
                if el is None:
                    self.tel.emit("warn", f"fill target not found: {target}")
                    return False
                return await self._fill(task, el)
            if el and el.get("tag") in ("input", "textarea", "select") and el.get("type") not in ("checkbox", "radio", "submit", "button"):
                return await self._fill(task, el)
            el_id = int(el["id"]) if el else (int(target) if str(target).isdigit() and int(target) > 0 else None)
            if el_id is None:
                self.tel.emit("warn", f"invalid click target: {target}")
                return False
            self.tel.emit("act", f'click #{el_id} "{el["name"] if el else "?"}"')
            await self.br.click(el_id)
            return True
        except (NavigationError, BrowserBlockedError, BrowserPageClosedError, BrowserNotStartedError):
            raise
        except Exception as e:  # noqa: BLE001
            if _driver_is_dead(self.br):
                _raise_driver_dead(self.br, str(e)[:120])
            self.tel.emit("error", f"act failed: {type(e).__name__}: {str(e)[:120]}")
            return False

    async def _fill(self, task: str, el: dict) -> bool:
        text = await self._text_for(task, el)
        if text is None:
            return False
        self.tel.emit("act", f'fill #{el["id"]} "{el["name"]}"')
        await self.br.fill(int(el["id"]), text)
        return True

    async def _text_for(self, task: str, el: dict) -> str | None:
        name = (el["name"] + " " + el.get("type", "")).lower()
        if self.playbook:
            cur = self.playbook.ensure_active()
            if cur and cur.value_key and cur.value_key in self.data and cur.value_key.lower() in name:
                return self.data[cur.value_key]
        for k, v in self.data.items():
            if k.lower() in name:
                return v
        key = _slug(el["name"])
        if key in self.data:
            return self.data[key]
        if "search" in name or el.get("type") == "search":
            m = re.search(r"['\"]([^'\"]+)['\"]", task)
            if m:
                return m.group(1)
        secret = el.get("type") == "password" or "password" in name or "secret" in name or "token" in name
        r = await self._ask("value", f'Value needed for "{el["name"]}"', secret=secret, name=key)
        if not r["ok"] or r.get("value") is None:
            return None
        self.data[key] = r["value"]
        if r.get("save", True):
            self.new_secrets[key] = r["value"]
        return r["value"]

    def _persist_secrets(self) -> None:
        if not self.new_secrets:
            return
        save_secrets(self.new_secrets)
        names = sorted(self.new_secrets)
        self.new_secrets.clear()
        self.tel.emit("secrets", f"saved to {SECRETS_PATH}: {', '.join(names)}")
        if self.on_saved:
            self.on_saved(names)

    def _log_example(self, task, snap, decision, via, ok) -> None:
        try:
            state = _compact(snap)
            state.pop("images", None)
            state.pop("image", None)
            self.train_log.parent.mkdir(parents=True, exist_ok=True)
            if self.train_log.exists() and self.train_log.stat().st_size > MAX_LOG_BYTES:
                self.train_log.replace(self.train_log.with_suffix(".jsonl.1"))
            with self.train_log.open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps({
                        "t": time.time(),
                        "task": task,
                        "state": state,
                        "decision": decision,
                        "via": via,
                        "reward": 1 if ok else 0,
                    }) + "\n"
                )
        except OSError:
            pass
