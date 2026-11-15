"""Core: config, telemetry (100-line ring + JSONL log), Clef, OpenAI System-1, streaming-LLM, and offline clients."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, AsyncIterator, Callable
import urllib.request

import httpx


# ===== config =====

APP_NAME = "based-clef"

SENSITIVE_WORD_RE = re.compile(
    r"\b(?:pay|payment|buy|purchase|delete|remove|send|checkout|transfer|unsubscribe)\b"
    r"|\b(?:submit|place)\s+order\b"
    r"|\bconfirm\s+(?:order|payment|purchase|deletion|transfer)\b"
    r"|\bcancel\s+subscription\b",
    re.I,
)


def is_sensitive_label(text: str) -> bool:
    """Whole-word sensitive matcher (avoids substring false positives like display/sender/Confirm password)."""
    return bool(SENSITIVE_WORD_RE.search(text or ""))


class BackendUnreachableError(RuntimeError):
    """Raised during preflight before launching a browser when the configured inference backend cannot be reached."""

    def __init__(self, backend: str, detail: str) -> None:
        self.backend = backend
        self.detail = detail
        super().__init__(f"Backend '{backend}' unreachable: {detail}")


def _resolve_env_path() -> Path:
    explicit = os.environ.get("BASED_CLEF_ENV") or os.environ.get("DECISION_ENV")
    if explicit:
        return Path(explicit).expanduser()
    primary = Path("~/.config/based-clef/env").expanduser()
    legacy = Path("~/.config/decision/env").expanduser()
    if primary.exists() or not legacy.exists():
        return primary
    return legacy


def _resolve_log_dir() -> Path:
    explicit = os.environ.get("BASED_CLEF_LOG_DIR") or os.environ.get("DECISION_LOG_DIR")
    if explicit:
        return Path(explicit).expanduser()
    primary = Path("~/.local/state/based-clef").expanduser()
    legacy = Path("~/.local/state/decision-agent").expanduser()
    if primary.exists() or not legacy.exists():
        return primary
    return legacy


ENV_PATH = _resolve_env_path()
LOG_DIR = _resolve_log_dir()


def load_env(path: Path | None = None) -> None:
    """Load KEY=value lines into os.environ (existing env wins)."""
    explicit = os.environ.get("BASED_CLEF_ENV") or os.environ.get("DECISION_ENV")
    if path is not None:
        candidates = [path]
    elif explicit:
        candidates = [Path(explicit).expanduser()]
    else:
        candidates = [
            _resolve_env_path(),
            Path("~/.config/decision/env").expanduser(),
        ]
    seen: set[Path] = set()
    for p in candidates:
        if p is None or p in seen or not p.exists():
            continue
        seen.add(p)
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


def _env_get(primary: str, legacy: str, default: Any = None) -> Any:
    if primary in os.environ:
        return os.environ[primary]
    if legacy in os.environ:
        return os.environ[legacy]
    return default


def _env_has(primary: str, legacy: str) -> bool:
    return primary in os.environ or legacy in os.environ


def _make_http_client(timeout: float | httpx.Timeout) -> httpx.AsyncClient:
    """Construct httpx.AsyncClient while tolerating IPv6 literals in NO_PROXY."""
    try:
        return httpx.AsyncClient(timeout=timeout)
    except httpx.InvalidURL:
        proxies = urllib.request.getproxies()
        verify: bool | str = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE") or True
        mounts: dict[str, httpx.AsyncBaseTransport | None] = {}
        for scheme in ("http", "https"):
            if proxies.get(scheme):
                mounts[f"{scheme}://"] = httpx.AsyncHTTPTransport(proxy=proxies[scheme], verify=verify)
        raw_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
        for host in raw_no_proxy.split(","):
            h = host.strip()
            if not h or ":" in h:
                continue
            mounts[f"all://*{h}" if h.startswith(".") else f"all://{h}"] = None
        return httpx.AsyncClient(timeout=timeout, trust_env=False, verify=verify, mounts=mounts)


@dataclass
class Config:
    account_id: str = ""
    api_token: str = ""
    base_url: str = "https://api.cloudflare.com/client/v4"
    decision_model: str = "@cf/cloudflare/clef-flash"
    rewriter_model: str = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
    escalation_model: str = "@cf/meta/llama-4-scout-17b-16e-instruct"
    threshold: float = 0.70          # gate on Clef `confidence`
    max_attempts: int = 3            # Clef attempts per step before LLM decides
    max_steps: int = 25              # total step budget per task
    sensitive_threshold: float = 0.5 # Clef yes/no 'irreversible/sensitive?' gate
    ask_timeout: float = 120.0       # seconds before an unanswered prompt times out
    max_elements: int = 80           # element list cap (keeps state under Clef context)
    log_lines: int = 100             # ring buffer length for UI + on-disk tail
    headless: bool = False
    driver: str = "browser"          # browser | desktop
    vision: bool = True
    max_images: int = 1
    image_quality: int = 60
    highlight: bool = False
    highlight_delay: float = 0.3
    step_delay: float = -1.0         # -1 sentinel -> 0.0 headless, 0.6 visible (observability pause only)
    highlight_decay: float = 1.5     # seconds the target outline takes to fade (0 = no outline)
    highlight_color: str = "#ff33cc"
    highlight_thickness: int = 4
    plan_first: bool = True          # compile an intended trajectory / playbook before step 1
    voice_prompt: bool = False
    target_window: str = "Google Chrome"
    mode: str = "autopilot"          # autopilot | preview | step
    offline: bool = False            # deterministic local heuristic engine (no API token needed)
    browser_path: str = ""           # optional explicit Chrome/Chromium binary path
    save_playbook: str = ""          # optional path to export verified playbook JSON
    openai_base_url: str = ""        # optional OpenAI-compatible VLM/LLM base URL (e.g. http://aw:4444/v1)
    openai_api_key: str = ""         # optional API key for openai_base_url
    interactive: bool | None = None  # None -> auto (stdin.isatty() for CLI, False for MCP)
    on_ask: str = ""                 # "" -> auto ("wait" when visible + non-interactive, "deny" when headless)
    user_data_dir: str | None = None # None -> "~/.config/based-clef/chrome_profile" when visible, ephemeral headless
    linger_s: float | None = None    # None -> 4.0s when visible, 0.0s when headless
    keep_open: bool = False          # never auto-close browser window when True
    hud: bool | None = None          # None -> default on when not headless
    surface: str = "cli"             # cli | mcp | studio | ipc | gui | test

    def __post_init__(self) -> None:
        self._step_delay_explicit = self.step_delay >= 0.0
        if self.step_delay < 0.0:
            self.step_delay = 0.0 if self.headless else 0.6

    def effective_step_delay(self) -> float:
        if getattr(self, "_step_delay_explicit", False):
            return max(0.0, float(self.step_delay))
        return 0.0 if self.headless else 0.6

    def effective_linger_s(self) -> float:
        if self.linger_s is not None:
            return max(0.0, float(self.linger_s))
        return 0.0 if self.headless else 4.0

    def effective_on_ask(self) -> str:
        if self.on_ask in ("wait", "deny", "hint"):
            return self.on_ask
        return "deny" if self.headless else "wait"

    def resolved_user_data_dir(self) -> str | None:
        if self.headless:
            return None
        if self.user_data_dir is not None:
            val = self.user_data_dir.strip()
            if not val or val.lower() in ("none", "ephemeral", "false", "0"):
                return None
            return str(Path(val).expanduser())
        return str(Path("~/.config/based-clef/chrome_profile").expanduser())

    @classmethod
    def from_env(cls) -> "Config":
        load_env()
        c = cls(
            account_id=str(_env_get("BASED_CLEF_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID", "")),
            api_token=str(_env_get("BASED_CLEF_API_TOKEN", "CLOUDFLARE_API_TOKEN", "")),
        )
        c.base_url = str(_env_get("BASED_CLEF_BASE_URL", "DECISION_BASE_URL", c.base_url))
        c.decision_model = str(_env_get("BASED_CLEF_MODEL", "DECISION_MODEL", c.decision_model))
        c.rewriter_model = str(_env_get("BASED_CLEF_REWRITER", "DECISION_REWRITER", c.rewriter_model))
        c.escalation_model = str(_env_get("BASED_CLEF_ESCALATION", "DECISION_ESCALATION", c.escalation_model))
        c.threshold = float(_env_get("BASED_CLEF_THRESHOLD", "DECISION_THRESHOLD", c.threshold))
        c.max_attempts = int(_env_get("BASED_CLEF_MAX_ATTEMPTS", "DECISION_MAX_ATTEMPTS", c.max_attempts))
        c.max_steps = int(_env_get("BASED_CLEF_MAX_STEPS", "DECISION_MAX_STEPS", c.max_steps))
        c.ask_timeout = float(_env_get("BASED_CLEF_ASK_TIMEOUT", "DECISION_ASK_TIMEOUT", c.ask_timeout))
        if _env_has("BASED_CLEF_HEADLESS", "DECISION_HEADLESS"):
            c.headless = str(_env_get("BASED_CLEF_HEADLESS", "DECISION_HEADLESS", "")).lower() in ("1", "true", "yes", "on")
            if not c._step_delay_explicit:
                c.step_delay = 0.0 if c.headless else 0.6
        if _env_has("BASED_CLEF_DRIVER", "DECISION_DRIVER"):
            c.driver = str(_env_get("BASED_CLEF_DRIVER", "DECISION_DRIVER", c.driver))
        if _env_has("BASED_CLEF_VISION", "DECISION_VISION"):
            c.vision = str(_env_get("BASED_CLEF_VISION", "DECISION_VISION", "")).lower() in ("1", "true", "yes")
        if _env_has("BASED_CLEF_MAX_IMAGES", "DECISION_MAX_IMAGES"):
            c.max_images = int(_env_get("BASED_CLEF_MAX_IMAGES", "DECISION_MAX_IMAGES", c.max_images))
        if _env_has("BASED_CLEF_IMAGE_QUALITY", "DECISION_IMAGE_QUALITY"):
            c.image_quality = int(_env_get("BASED_CLEF_IMAGE_QUALITY", "DECISION_IMAGE_QUALITY", c.image_quality))
        if _env_has("BASED_CLEF_HIGHLIGHT", "DECISION_HIGHLIGHT"):
            c.highlight = str(_env_get("BASED_CLEF_HIGHLIGHT", "DECISION_HIGHLIGHT", "")).lower() in ("1", "true", "yes")
        if _env_has("BASED_CLEF_HIGHLIGHT_DELAY", "DECISION_HIGHLIGHT_DELAY"):
            c.highlight_delay = float(_env_get("BASED_CLEF_HIGHLIGHT_DELAY", "DECISION_HIGHLIGHT_DELAY", c.highlight_delay))
        if _env_has("BASED_CLEF_STEP_DELAY", "DECISION_STEP_DELAY"):
            c.step_delay = float(_env_get("BASED_CLEF_STEP_DELAY", "DECISION_STEP_DELAY", c.step_delay))
            c._step_delay_explicit = True
        if _env_has("BASED_CLEF_HIGHLIGHT_DECAY", "DECISION_HIGHLIGHT_DECAY"):
            c.highlight_decay = float(_env_get("BASED_CLEF_HIGHLIGHT_DECAY", "DECISION_HIGHLIGHT_DECAY", c.highlight_decay))
        if _env_has("BASED_CLEF_PLAN", "DECISION_PLAN"):
            c.plan_first = str(_env_get("BASED_CLEF_PLAN", "DECISION_PLAN", "")).lower() in ("1", "true", "yes")
        if _env_has("BASED_CLEF_VOICE_PROMPT", "DECISION_VOICE_PROMPT"):
            c.voice_prompt = str(_env_get("BASED_CLEF_VOICE_PROMPT", "DECISION_VOICE_PROMPT", "")).lower() in ("1", "true", "yes")
        if _env_has("BASED_CLEF_MODE", "DECISION_MODE"):
            c.mode = str(_env_get("BASED_CLEF_MODE", "DECISION_MODE", c.mode))
        if _env_has("BASED_CLEF_OFFLINE", "DECISION_OFFLINE"):
            c.offline = str(_env_get("BASED_CLEF_OFFLINE", "DECISION_OFFLINE", "")).lower() in ("1", "true", "yes")
        if _env_has("BASED_CLEF_BROWSER_PATH", "DECISION_BROWSER_PATH"):
            c.browser_path = str(_env_get("BASED_CLEF_BROWSER_PATH", "DECISION_BROWSER_PATH", ""))
        if _env_has("BASED_CLEF_OPENAI_BASE_URL", "OPENAI_BASE_URL"):
            c.openai_base_url = str(_env_get("BASED_CLEF_OPENAI_BASE_URL", "OPENAI_BASE_URL", ""))
        if _env_has("BASED_CLEF_OPENAI_API_KEY", "OPENAI_API_KEY"):
            c.openai_api_key = str(_env_get("BASED_CLEF_OPENAI_API_KEY", "OPENAI_API_KEY", ""))
        if _env_has("BASED_CLEF_USER_DATA_DIR", "DECISION_USER_DATA_DIR"):
            c.user_data_dir = str(_env_get("BASED_CLEF_USER_DATA_DIR", "DECISION_USER_DATA_DIR", ""))
        if _env_has("BASED_CLEF_ON_ASK", "DECISION_ON_ASK"):
            c.on_ask = str(_env_get("BASED_CLEF_ON_ASK", "DECISION_ON_ASK", "")).strip().lower()
        if _env_has("BASED_CLEF_LINGER", "DECISION_LINGER"):
            c.linger_s = float(_env_get("BASED_CLEF_LINGER", "DECISION_LINGER", 4.0))
        if _env_has("BASED_CLEF_KEEP_OPEN", "DECISION_KEEP_OPEN"):
            c.keep_open = str(_env_get("BASED_CLEF_KEEP_OPEN", "DECISION_KEEP_OPEN", "")).lower() in ("1", "true", "yes", "on")
        if _env_has("BASED_CLEF_HUD", "DECISION_HUD"):
            c.hud = str(_env_get("BASED_CLEF_HUD", "DECISION_HUD", "")).lower() in ("1", "true", "yes", "on")
        return c

    def has_credentials(self) -> bool:
        return bool((self.account_id and self.api_token) or self.openai_base_url)

    def require(self) -> None:
        if self.offline:
            return
        if not self.has_credentials():
            raise SystemExit(
                f"Missing CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN or OPENAI_BASE_URL (looked in {_resolve_env_path()}).\n"
                "Run `bclef init` to configure credentials, set OPENAI_BASE_URL, or pass `--offline` for local sandbox mode."
            )


# ===== events =====

MAX_LOG_BYTES = 2_000_000  # rotate jsonl at ~2 MB, keep one backup


@dataclass
class Stats:
    state: str = "idle"            # idle|planning|observing|orienting|deciding|rewriting|llm|acting|waiting|hold|done|error
    model: str = "-"
    task: str = ""
    step: int = 0
    attempt: int = 0
    last_latency_ms: float = 0.0
    last_confidence: float | None = None
    p_target: float | None = None
    p_action: float | None = None
    p_done: float | None = None
    p_sensitive: float | None = None
    stage_index: int = 0
    stage_total: int = 0
    stage_label: str = ""
    clef_calls: int = 0
    llm_calls: int = 0
    in_tokens: int = 0
    out_tokens: int = 0
    stream_tps: float = 0.0        # live tokens/sec of the active LLM stream
    stream_chars: int = 0
    started: float = field(default_factory=time.time)
    state_since: float = field(default_factory=time.time)
    run_id: str = ""
    last_outcome: str = ""
    last_reason: str = ""

    def elapsed(self) -> float:
        return time.time() - self.started


class Telemetry:
    def __init__(self, max_lines: int = 100, log_path: Path | None = None) -> None:
        self.lines: deque[str] = deque(maxlen=max_lines)
        self.stats = Stats()
        self._subs: list[Callable[[dict], None]] = []
        self._lock = threading.RLock()
        self.log_path = log_path or (_resolve_log_dir() / "events.jsonl")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._stream_start = 0.0
        self._stream_tokens = 0
        self.last_frame_b64: str = ""
        self.last_snapshot: dict[str, Any] = {}

    def subscribe(self, fn: Callable[[dict], None]) -> None:
        self._subs.append(fn)

    def unsubscribe(self, fn: Callable[[dict], None]) -> None:
        if fn in self._subs:
            self._subs.remove(fn)

    def update_frame(self, snap: dict[str, Any], frame_b64: str | None = None) -> None:
        with self._lock:
            self.last_snapshot = snap
            if frame_b64 is not None:
                self.last_frame_b64 = frame_b64
        ev = {
            "t": round(time.time(), 3),
            "kind": "viewport",
            "msg": snap.get("title", ""),
            "url": snap.get("url", ""),
            "title": snap.get("title", ""),
            "elements": snap.get("elements", []),
            "has_frame": bool(frame_b64 or self.last_frame_b64),
        }
        for fn in list(self._subs):
            try:
                fn(ev)
            except Exception:
                pass

    def emit(self, kind: str, msg: str = "", **data) -> None:
        ev = {"t": round(time.time(), 3), "kind": kind, "msg": msg, **data}
        with self._lock:
            ts = time.strftime("%H:%M:%S", time.localtime(ev["t"]))
            self.lines.append(f"{ts} {kind:<8} {msg}".rstrip())
            self._write(ev)
        for fn in list(self._subs):
            try:
                fn(ev)
            except Exception:
                pass

    def _write(self, ev: dict) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size > MAX_LOG_BYTES:
                self.log_path.replace(self.log_path.with_suffix(".jsonl.1"))
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(ev, default=str) + "\n")
        except OSError:
            pass

    def set_state(self, state: str, model: str | None = None) -> None:
        with self._lock:
            self.stats.state = state
            self.stats.state_since = time.time()
            if model:
                self.stats.model = model
        self.emit("state", state + (f" [{model}]" if model else ""))

    def clef_done(
        self,
        latency_ms: float,
        confidence: float | None,
        in_tokens: int,
        answers: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            s = self.stats
            s.clef_calls += 1
            s.last_latency_ms = latency_ms
            s.last_confidence = confidence
            s.in_tokens += in_tokens
            if answers:
                if "target" in answers:
                    s.p_target = answers["target"].get("confidence")
                if "action" in answers:
                    s.p_action = answers["action"].get("confidence")
                if "done" in answers:
                    s.p_done = answers["done"].get("noul")
                if "sensitive" in answers:
                    s.p_sensitive = answers["sensitive"].get("noul")
        self.emit(
            "clef",
            f"{latency_ms:.0f} ms conf={confidence if confidence is None else round(confidence, 3)} in={in_tokens}tok",
            latency_ms=round(latency_ms, 1),
            confidence=confidence,
            p_target=self.stats.p_target,
            p_action=self.stats.p_action,
            p_done=self.stats.p_done,
            p_sensitive=self.stats.p_sensitive,
        )

    def stream_begin(self) -> None:
        with self._lock:
            self._stream_start = time.time()
            self._stream_tokens = 0
            self.stats.stream_tps = 0.0
            self.stats.stream_chars = 0
            self.stats.llm_calls += 1

    def stream_chunk(self, text: str) -> None:
        text = str(text)
        with self._lock:
            self._stream_tokens += 1
            self.stats.out_tokens += 1
            self.stats.stream_chars += len(text)
            dt = time.time() - self._stream_start
            self.stats.stream_tps = self._stream_tokens / dt if dt > 0.05 else 0.0
        self.emit("stream", text.replace("\n", "⏎"), tps=round(self.stats.stream_tps, 1))

    def stream_end(self) -> None:
        with self._lock:
            tps = self.stats.stream_tps
        self.emit("llm", f"stream done {self._stream_tokens} chunks @ {tps:.1f}/s")

    def tail(self, n: int | None = None) -> list[str]:
        with self._lock:
            ls = list(self.lines)
        return ls[-n:] if n else ls


# ===== clients =====


class ClefClient:
    """Jev-compatible decision client. Swap `base_url`/model to self-host later."""

    def __init__(self, cfg: Config, tel: Telemetry, http: httpx.AsyncClient | None = None) -> None:
        self.cfg, self.tel = cfg, tel
        self.http = http or _make_http_client(timeout=60)

    def _url(self) -> str:
        return f"{self.cfg.base_url}/accounts/{self.cfg.account_id}/ai/run/{self.cfg.decision_model}"

    async def decide(self, state: Any, questions: dict, images_b64: list[str] | None = None) -> dict:
        model_sel = self.cfg.decision_model.rsplit("/", 1)[-1]
        req_body: dict = {"model": model_sel, "state": state, "questions": questions}
        if images_b64:
            cap = min(len(images_b64), 4, self.cfg.max_images)
            formatted = []
            for img in images_b64[:cap]:
                if not img.startswith("data:"):
                    img = f"data:image/jpeg;base64,{img}"
                formatted.append(img)
            if formatted:
                req_body["images"] = formatted
        self.tel.set_state("deciding", self.cfg.decision_model)

        backoffs = (0.5, 1.5)
        r = None
        ms = 0.0
        for attempt in range(len(backoffs) + 1):
            t0 = time.perf_counter()
            try:
                r = await self.http.post(
                    self._url(),
                    json=req_body,
                    headers={"Authorization": f"Bearer {self.cfg.api_token}"},
                )
                ms = (time.perf_counter() - t0) * 1000
            except httpx.TransportError as exc:
                if attempt < len(backoffs):
                    self.tel.emit("warn", f"clef transport retry {attempt + 1}: {type(exc).__name__}")
                    await asyncio.sleep(backoffs[attempt])
                    continue
                raise

            if r.status_code == 422:
                self.tel.emit(
                    "error",
                    f"clef HTTP 422: {r.text[:200]}",
                    status_code=422,
                    offending_questions=json.dumps(questions, default=str)[:800],
                )
                r.raise_for_status()
            if r.status_code in (429, 500, 502, 503, 504) and attempt < len(backoffs):
                self.tel.emit("warn", f"clef HTTP {r.status_code} retry {attempt + 1}")
                await asyncio.sleep(backoffs[attempt])
                continue
            if r.status_code >= 400:
                self.tel.emit("error", f"clef HTTP {r.status_code}: {r.text[:200]}", status_code=r.status_code)
                r.raise_for_status()
            break

        assert r is not None
        resp_body = r.json()
        res = resp_body.get("result", resp_body)
        answers = res.get("answers", {})
        conf = min((a.get("confidence") for a in answers.values() if a.get("confidence") is not None), default=None)
        self.tel.clef_done(ms, conf, res.get("usage", {}).get("input_tokens", 0), answers=answers)
        return res


class LLMClient:
    """Streaming chat via Workers AI or any OpenAI-compatible endpoint (`OPENAI_BASE_URL`)."""

    def __init__(self, cfg: Config, tel: Telemetry, http: httpx.AsyncClient | None = None) -> None:
        self.cfg, self.tel = cfg, tel
        self.http = http or _make_http_client(timeout=httpx.Timeout(120, connect=10))

    def _url(self) -> str:
        if self.cfg.openai_base_url:
            return f"{self.cfg.openai_base_url.rstrip('/')}/chat/completions"
        return f"{self.cfg.base_url}/accounts/{self.cfg.account_id}/ai/v1/chat/completions"

    def _headers(self) -> dict[str, str]:
        token = self.cfg.openai_api_key if self.cfg.openai_base_url else self.cfg.api_token
        if not token and self.cfg.api_token:
            token = self.cfg.api_token
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def stream(self, model: str, messages: list[dict], **kw) -> AsyncIterator[str]:
        body = {"model": model, "messages": messages, "stream": True, **kw}
        self.tel.set_state("llm", model)
        self.tel.stream_begin()
        try:
            async with self.http.stream("POST", self._url(), json=body, headers=self._headers()) as r:
                if r.status_code >= 400:
                    txt = (await r.aread()).decode(errors="replace")[:300]
                    self.tel.emit("error", f"llm HTTP {r.status_code}: {txt}")
                    r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        j = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    delta = ""
                    if "choices" in j and j["choices"]:
                        delta = (j["choices"][0].get("delta") or {}).get("content") or ""
                    elif "response" in j:
                        delta = j["response"] or ""
                    if delta:
                        delta = str(delta)
                        self.tel.stream_chunk(delta)
                        yield delta
        finally:
            self.tel.stream_end()

    async def complete(self, model: str, messages: list[dict], **kw) -> str:
        return "".join([c async for c in self.stream(model, messages, **kw)])


def _parse_json_object(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r":\s*,", ": false,", raw or "")
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    m2 = re.search(r"\{.*\}", cleaned, re.S)
    if m2:
        try:
            return json.loads(m2.group(0))
        except json.JSONDecodeError:
            pass
    return {}


class OpenAIDecisionClient:
    """Honest System-1 decision client backed by an OpenAI-compatible chat/VLM endpoint (`OPENAI_BASE_URL`)."""

    def __init__(self, cfg: Config, tel: Telemetry, http: httpx.AsyncClient | None = None) -> None:
        self.cfg, self.tel = cfg, tel
        self.http = http or _make_http_client(timeout=httpx.Timeout(60, connect=8))

    def _url(self) -> str:
        return f"{self.cfg.openai_base_url.rstrip('/')}/chat/completions"

    def _headers(self) -> dict[str, str]:
        tok = self.cfg.openai_api_key or self.cfg.api_token
        return {"Authorization": f"Bearer {tok}"} if tok else {}

    def _model_name(self) -> str:
        # If decision_model was left at Cloudflare's default @cf/cloudflare/clef*, use escalation_model unless also @cf/
        dm = self.cfg.decision_model
        if dm.startswith("@cf/cloudflare/clef"):
            if not self.cfg.escalation_model.startswith("@cf/"):
                return self.cfg.escalation_model
        return dm

    async def decide(self, state: Any, questions: dict, images_b64: list[str] | None = None) -> dict:
        model = self._model_name()
        self.tel.set_state("deciding", f"openai:{model}")
        t0 = time.perf_counter()

        # Generic 1-shot `bclef ask` support
        if not isinstance(state, dict) or "elements" not in state:
            prompt = (
                f"State:\n{json.dumps(state, default=str)[:3000]}\n\n"
                f"Questions:\n{json.dumps(questions, default=str)[:2000]}\n\n"
                "Reply ONLY valid JSON mapping each question key to either "
                '{"choice": "<option_key>", "confidence": 0.0-1.0} (for choice) or '
                '{"noul": 0.0-1.0, "confidence": 0.0-1.0} (for noul/yes-no).'
            )
            r = await self.http.post(
                self._url(),
                json={"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.0, "max_tokens": 256},
                headers=self._headers(),
            )
            ms = (time.perf_counter() - t0) * 1000
            r.raise_for_status()
            content = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "{}"
            parsed = _parse_json_object(content)
            answers: dict[str, Any] = {}
            for qk, qv in questions.items():
                ans = parsed.get(qk) if isinstance(parsed.get(qk), dict) else {}
                if qv.get("type") == "choice":
                    opts = list((qv.get("criteria") or {"0": "none"}).keys())
                    ch = str(ans.get("choice", opts[0]))
                    if ch not in opts:
                        ch = opts[0]
                    answers[qk] = {"choice": ch, "confidence": float(ans.get("confidence", 0.8))}
                else:
                    answers[qk] = {"noul": float(ans.get("noul", 0.5)), "confidence": float(ans.get("confidence", 0.8))}
            self.tel.clef_done(ms, 0.8, len(prompt) // 4, answers=answers)
            return {"answers": answers}

        prompt_text = (
            "You are System-1 UI decision model Based Clef.\n"
            f"State JSON:\n{json.dumps(state, default=str)[:5000]}\n\n"
            f"Questions:\n{json.dumps(questions, default=str)[:2500]}\n\n"
            "Return ONLY a strict JSON object with keys:\n"
            '{"done_p": <0.0..1.0>, "target": "<element id string or 0>", "target_conf": <0.0..1.0>, '
            '"action": "click|fill|press|scroll|wait", "action_conf": <0.0..1.0>, "sensitive_p": <0.0..1.0>}'
        )
        content_payload: Any = prompt_text
        if images_b64 and self.cfg.vision:
            img = images_b64[0]
            if not img.startswith("data:"):
                img = f"data:image/jpeg;base64,{img}"
            content_payload = [
                {"type": "text", "text": prompt_text},
                {"type": "image_url", "image_url": {"url": img}},
            ]

        r = await self.http.post(
            self._url(),
            json={"model": model, "messages": [{"role": "user", "content": content_payload}], "temperature": 0.0, "max_tokens": 220},
            headers=self._headers(),
        )
        if r.status_code == 400 and isinstance(content_payload, list):
            # Retry text-only if local OpenAI-compatible model does not accept image_url blocks
            r = await self.http.post(
                self._url(),
                json={"model": model, "messages": [{"role": "user", "content": prompt_text}], "temperature": 0.0, "max_tokens": 220},
                headers=self._headers(),
            )
        ms = (time.perf_counter() - t0) * 1000
        if r.status_code >= 400:
            self.tel.emit("error", f"openai-s1 HTTP {r.status_code}: {r.text[:200]}")
            r.raise_for_status()
        body = r.json()
        raw_msg = ((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "{}"
        j = _parse_json_object(raw_msg)

        valid_targets = set(((questions.get("target") or {}).get("criteria") or {"0": "none"}).keys())
        tgt = str(j.get("target", "0"))
        if tgt not in valid_targets:
            tgt = "0"
        act = str(j.get("action", "wait"))
        if act not in ("click", "fill", "press", "scroll", "wait"):
            act = "wait"
        t_conf = max(0.0, min(1.0, float(j.get("target_conf", 0.75))))
        a_conf = max(0.0, min(1.0, float(j.get("action_conf", 0.75))))
        done_p = max(0.0, min(1.0, float(j.get("done_p", 0.0))))
        sens_p = max(0.0, min(1.0, float(j.get("sensitive_p", 0.0))))

        answers = {
            "done": {"noul": done_p, "confidence": 0.9},
            "target": {"choice": tgt, "confidence": t_conf},
            "action": {"choice": act, "confidence": a_conf},
            "sensitive": {"noul": sens_p, "confidence": 0.9},
        }
        in_tok = int((body.get("usage") or {}).get("prompt_tokens") or (len(prompt_text) // 4))
        conf = min(t_conf, a_conf)
        self.tel.clef_done(ms, conf, in_tok, answers=answers)
        return {"answers": answers, "usage": {"input_tokens": in_tok}}


# ===== deterministic offline / sandbox clients (zero API keys needed) =====


class _NoopHttp:
    async def aclose(self) -> None:
        return None


class HeuristicClefClient:
    """Deterministic System 1 simulator ONLY for explicit `--offline` demos, CI verification, and sandbox previews."""

    def __init__(self, cfg: Config, tel: Telemetry) -> None:
        self.cfg, self.tel = cfg, tel
        self.http = _NoopHttp()

    async def decide(self, state: Any, questions: dict, images_b64: list[str] | None = None) -> dict:
        self.tel.set_state("deciding", "offline/clef-heuristic")
        t0 = time.perf_counter()

        if not isinstance(state, dict) or "elements" not in state:
            answers: dict[str, Any] = {}
            for qk, qv in questions.items():
                if qv.get("type") == "choice":
                    first_key = next(iter(qv.get("criteria", {"0": "none"})))
                    answers[qk] = {"choice": first_key, "confidence": 0.88}
                else:
                    answers[qk] = {"noul": 0.5, "confidence": 0.85}
            ms = max(4.0, (time.perf_counter() - t0) * 1000)
            self.tel.clef_done(ms, 0.88, len(str(state)) // 4, answers=answers)
            return {"answers": answers}

        els: list[dict[str, Any]] = state.get("elements", [])
        page_text = (state.get("page_text") or "").lower()
        task_text = str(questions.get("done", {}).get("instructions") or json.dumps(questions)).lower()
        stage_text = str(state.get("current_stage") or "").lower()
        notes_text = str(state.get("user_notes") or "").lower()
        hint_text = str(state.get("hint") or "").lower()
        directive = f"{notes_text} {stage_text} {hint_text} {task_text}"

        done_p = 0.04
        if any(
            phrase in page_text
            for phrase in (
                "you are now logged in",
                "welcome back!",
                "key generated:",
                "task complete",
                "report generated:",
                "confirmation #",
                "payment_sent",
                "submitted",
            )
        ):
            if "log out" not in directive:
                done_p = 0.96
        elif "all " in stage_text and "planned stages completed" in stage_text:
            done_p = 0.94
        elif re.search(r":\s*(?:verify|confirm|check|ensure|expect|see)\b", stage_text):
            m_ver = re.search(r"\(target hint:\s*([^)]+)\)", stage_text) or re.search(r"['\"]([^'\"]+)['\"]", stage_text)
            if m_ver and m_ver.group(1).strip().lower() in page_text:
                done_p = 0.96
        else:
            m_qver = re.search(
                r"\b(?:verify|confirm|check|ensure|expect|see|shows?)\b[^.;\n]*?['\"]([^'\"]{2,120})['\"]",
                task_text,
            )
            if m_qver and m_qver.group(1).strip().lower() in page_text and not stage_text:
                done_p = 0.96

        explicit_id = None
        m_id = re.search(r"#(\d+)\b", f"{notes_text} {hint_text}")
        if m_id:
            cand_id = int(m_id.group(1))
            explicit_id = next((e for e in els if int(e["id"]) == cand_id), None)

        chosen_el: dict[str, Any] | None = explicit_id
        chosen_action = "wait"

        if done_p >= 0.85:
            chosen_el = None
            chosen_action = "wait"
        elif chosen_el is not None:
            is_textbox = chosen_el.get("tag") in ("input", "textarea", "select") and chosen_el.get("type") not in (
                "submit", "button", "checkbox", "radio"
            )
            chosen_action = "fill" if is_textbox else "click"
        else:
            best_inp = None
            best_inp_score = -1
            for e in els:
                if e.get("disabled"):
                    continue
                tag = e.get("tag")
                etype = e.get("type")
                if tag == "select":
                    cur_val = str(e.get("value") or "").lower()
                    raw_opts = e.get("options")
                    if isinstance(raw_opts, list):
                        opts = [str(o).strip().lower() for o in raw_opts if str(o).strip()]
                    else:
                        opts = [o.strip().lower() for o in str(raw_opts or "").split(",") if o.strip()]
                    wanted_opt = next((o for o in opts if o != cur_val and (o in stage_text or o in task_text)), None)
                    if wanted_opt:
                        nm = (e.get("name", "") + " " + wanted_opt).lower()
                        tokens = [w for w in re.split(r"\W+", nm) if len(w) >= 3]
                        score = 4 + sum(3 for w in tokens if w in stage_text) + sum(1 for w in tokens if w in task_text)
                        if score > best_inp_score:
                            best_inp_score = score
                            best_inp = e
                elif tag in ("input", "textarea") and e.get("empty") is True and etype not in ("submit", "button", "checkbox", "radio", "hidden"):
                    nm = (e.get("name", "") + " " + str(etype or "")).lower()
                    tokens = [w for w in re.split(r"\W+", nm) if len(w) >= 3]
                    score = sum(4 for w in tokens if w in stage_text) + sum(2 for w in tokens if w in task_text)
                    if e.get("required"):
                        score += 2
                    if score > best_inp_score:
                        best_inp_score = score
                        best_inp = e

            clickables = [
                e for e in els
                if not e.get("disabled")
                and (
                    e.get("tag") in ("button", "a")
                    or e.get("role") in ("button", "link", "tab")
                    or e.get("type") in ("submit", "button")
                )
            ]
            best_btn = None
            best_btn_score = -1
            for e in clickables:
                nm = e.get("name", "").lower()
                if not nm or nm in ("forgot password?", "log out"):
                    score = 0
                else:
                    words = [w for w in re.split(r"\W+", nm) if len(w) >= 3]
                    score = sum(4 for w in words if w in stage_text) + sum(2 for w in words if w in task_text)
                    if e.get("type") == "submit" or any(k in nm for k in ("sign in", "log in", "submit", "continue")):
                        score += 1
                if score > best_btn_score:
                    best_btn_score = score
                    best_btn = e

            if best_inp is not None and (best_inp_score > 0 and best_inp_score >= best_btn_score):
                chosen_el = best_inp
                chosen_action = "fill"
            elif best_btn is not None and best_btn_score > 0:
                chosen_el = best_btn
                chosen_action = "click"
            elif best_inp is not None:
                chosen_el = best_inp
                chosen_action = "fill"
            elif best_btn is not None:
                chosen_el = best_btn
                chosen_action = "click"

        target_choice = str(chosen_el["id"]) if chosen_el else "0"
        el_name = chosen_el.get("name", "") if chosen_el else ""
        sens_p = 0.92 if (chosen_action == "click" and is_sensitive_label(el_name)) else 0.03
        conf = 0.94 if (chosen_el or done_p >= 0.85) else 0.76

        answers = {
            "done": {"noul": done_p, "confidence": 0.95},
            "target": {"choice": target_choice, "confidence": conf},
            "action": {"choice": chosen_action, "confidence": conf},
            "sensitive": {"noul": sens_p, "confidence": 0.94},
        }
        if "stage_done" in questions:
            answers["stage_done"] = {"noul": 0.0, "confidence": 0.90}

        ms = max(6.0, (time.perf_counter() - t0) * 1000)
        in_tok = max(32, len(json.dumps(state)) // 4)
        self.tel.clef_done(ms, conf, in_tok, answers=answers)
        return {"answers": answers, "usage": {"input_tokens": in_tok}}


class HeuristicLLMClient:
    """Offline companion for HeuristicClefClient so `--offline` requires zero network calls."""

    def __init__(self, cfg: Config, tel: Telemetry) -> None:
        self.cfg, self.tel = cfg, tel
        self.http = _NoopHttp()

    async def complete(self, model: str, messages: list[dict], **kw) -> str:
        self.tel.set_state("llm", "offline/heuristic-planner")
        return "{}"
