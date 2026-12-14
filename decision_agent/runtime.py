"""Wire everything together; shared by Web Studio, Rich CLI, Tk HUD, IPC, and MCP surfaces."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import time
from typing import TYPE_CHECKING, Any

import httpx

from .agent import Agent
from .browser import BrowserDriver
from .core import (
    BackendUnreachableError,
    ClefClient,
    Config,
    HeuristicClefClient,
    HeuristicLLMClient,
    LLMClient,
    OpenAIDecisionClient,
    Telemetry,
)
from .intent import Playbook, compile_intent_fast

if TYPE_CHECKING:
    from .desktop import DesktopDriver


def _backend_labels(
    cfg: Config,
    clef: ClefClient | OpenAIDecisionClient | HeuristicClefClient | Any,
    llm: LLMClient | HeuristicLLMClient | Any,
) -> tuple[str, str]:
    if cfg.offline or isinstance(clef, HeuristicClefClient):
        s1 = "heuristic"
    elif isinstance(clef, OpenAIDecisionClient):
        s1 = f"openai:{cfg.openai_base_url.rstrip('/')}/{OpenAIDecisionClient.resolve_model(cfg)}"
    else:
        s1 = f"cloudflare:{cfg.decision_model}"

    if cfg.offline or isinstance(llm, HeuristicLLMClient):
        s2 = "heuristic"
    elif cfg.openai_base_url:
        s2 = f"openai:{cfg.openai_base_url.rstrip('/')}/{cfg.escalation_model}"
    else:
        s2 = f"cloudflare:{cfg.escalation_model}"
    return s1, s2


async def _close_driver_compat(drv: Any, reason: str = "close") -> None:
    try:
        await drv.close(reason=reason)
    except TypeError:
        await drv.close()


async def _probe_openai(http: httpx.AsyncClient, base_url: str, api_key: str, model: str) -> tuple[bool, str]:
    root = base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = await http.get(f"{root}/models", headers=headers, timeout=4.5)
        if r.status_code == 200:
            return True, "ok"
        if r.status_code in (401, 403):
            return False, f"HTTP {r.status_code} unauthorized"
        if r.status_code >= 500:
            return False, f"HTTP {r.status_code}"
        # Some OpenAI-compatible proxies expose only /chat/completions
        r2 = await http.post(
            f"{root}/chat/completions",
            headers=headers,
            json={"model": model, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 1},
            timeout=5.0,
        )
        if r2.status_code < 400:
            return True, "ok"
        return False, f"HTTP {r2.status_code}: {r2.text[:120]}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:140]}"


async def _probe_cloudflare(http: httpx.AsyncClient, cfg: Config) -> tuple[bool, str]:
    url = f"{cfg.base_url.rstrip('/')}/accounts/{cfg.account_id}/ai/models/search?per_page=1"
    headers = {"Authorization": f"Bearer {cfg.api_token}"}
    try:
        r = await http.get(url, headers=headers, timeout=5.0)
        if r.status_code == 200:
            return True, "ok"
        return False, f"HTTP {r.status_code}: {r.text[:120]}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:140]}"


def _make_clients(
    cfg: Config,
    tel: Telemetry,
) -> tuple[ClefClient | OpenAIDecisionClient | HeuristicClefClient, LLMClient | HeuristicLLMClient]:
    if cfg.offline:
        return HeuristicClefClient(cfg, tel), HeuristicLLMClient(cfg, tel)
    if not (cfg.account_id and cfg.api_token) and cfg.openai_base_url:
        return OpenAIDecisionClient(cfg, tel), LLMClient(cfg, tel)
    return ClefClient(cfg, tel), LLMClient(cfg, tel)


@dataclass
class Runtime:
    cfg: Config
    tel: Telemetry
    agent: Agent
    driver: BrowserDriver | DesktopDriver
    clef: ClefClient | OpenAIDecisionClient | HeuristicClefClient
    llm: LLMClient | HeuristicLLMClient
    _run_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _preflight_done: bool = False
    _preflight_at: float = 0.0
    _backend_info: dict[str, Any] = field(default_factory=dict)

    def backend_summary(self) -> dict[str, Any]:
        s1, s2 = _backend_labels(self.cfg, self.clef, self.llm)
        if self._backend_info:
            return dict(self._backend_info)
        return {"system1": s1, "system2": s2, "reachable": True if self.cfg.offline else None}

    async def set_driver(self, driver: str) -> None:
        if not driver:
            return
        same_driver = driver == self.cfg.driver
        same_headless = getattr(self.driver, "headless", None) == self.cfg.headless
        if same_driver and (driver == "desktop" or same_headless):
            return
        await _close_driver_compat(self.driver, reason="switch_driver")
        self.cfg.driver = driver
        self.driver = self.agent.br = _make_driver(self.cfg, self.tel)
        hud_ctrl = getattr(self, "_clef_hud", None)
        if hud_ctrl is not None and hasattr(hud_ctrl, "_ensure_driver_hook"):
            hud_ctrl._ensure_driver_hook()

    def set_offline(self, offline: bool) -> None:
        if offline == self.cfg.offline:
            return
        self.cfg.offline = offline
        self.clef, self.llm = _make_clients(self.cfg, self.tel)
        self.agent.clef = self.clef
        self.agent.llm = self.llm
        self._preflight_done = False

    async def preflight(self, force: bool = False) -> dict[str, Any]:
        """Verify System-1 & System-2 backend reachability before launching any browser."""
        s1, s2 = _backend_labels(self.cfg, self.clef, self.llm)
        now = time.monotonic()
        if (
            self._preflight_done
            and not force
            and self._backend_info.get("reachable") is True
            and (now - self._preflight_at) < 120.0
        ):
            self.tel.emit(
                "backend",
                f"system1={s1} system2={s2} reachable=True (cached)",
                system1=s1,
                system2=s2,
                reachable=True,
            )
            return dict(self._backend_info)

        if self.cfg.offline or isinstance(self.clef, HeuristicClefClient):
            info = {"system1": s1, "system2": s2, "reachable": True, "detail": "offline"}
            self._backend_info = info
            self._preflight_done = True
            self._preflight_at = now
            self.tel.emit("backend", f"system1={s1} system2={s2} reachable=True", system1=s1, system2=s2, reachable=True)
            return dict(info)

        # Skip live network probe when unit tests inject non-httpx mocks
        clef_http = getattr(self.clef, "http", None)
        llm_http = getattr(self.llm, "http", None)
        if not isinstance(clef_http, httpx.AsyncClient):
            info = {"system1": s1, "system2": s2, "reachable": True, "detail": "mock"}
            self._backend_info = info
            self._preflight_done = True
            self._preflight_at = now
            self.tel.emit("backend", f"system1={s1} system2={s2} reachable=True", system1=s1, system2=s2, reachable=True)
            return dict(info)

        checked_oai = False
        if isinstance(self.clef, OpenAIDecisionClient):
            ok1, det1 = await _probe_openai(clef_http, self.cfg.openai_base_url, self.cfg.openai_api_key, self.cfg.rewriter_model)
            checked_oai = True
            if not ok1:
                info = {"system1": s1, "system2": s2, "reachable": False, "detail": det1}
                self._backend_info = info
                self.tel.emit(
                    "backend",
                    f"system1={s1} unreachable: {det1}",
                    system1=s1,
                    system2=s2,
                    reachable=False,
                    error=det1,
                )
                raise BackendUnreachableError(s1, det1)
        elif isinstance(self.clef, ClefClient):
            ok1, det1 = await _probe_cloudflare(clef_http, self.cfg)
            if not ok1:
                info = {"system1": s1, "system2": s2, "reachable": False, "detail": det1}
                self._backend_info = info
                self.tel.emit(
                    "backend",
                    f"system1={s1} unreachable: {det1}",
                    system1=s1,
                    system2=s2,
                    reachable=False,
                    error=det1,
                )
                raise BackendUnreachableError(s1, det1)

        if (
            isinstance(self.llm, LLMClient)
            and isinstance(llm_http, httpx.AsyncClient)
            and self.cfg.openai_base_url
            and not checked_oai
        ):
            ok2, det2 = await _probe_openai(llm_http, self.cfg.openai_base_url, self.cfg.openai_api_key, self.cfg.escalation_model)
            if not ok2:
                info = {"system1": s1, "system2": s2, "reachable": False, "detail": det2}
                self._backend_info = info
                self.tel.emit(
                    "backend",
                    f"system2={s2} unreachable: {det2}",
                    system1=s1,
                    system2=s2,
                    reachable=False,
                    error=det2,
                )
                raise BackendUnreachableError(s2, det2)

        info = {"system1": s1, "system2": s2, "reachable": True, "detail": "ok"}
        self._backend_info = info
        self._preflight_done = True
        self._preflight_at = now
        self.tel.emit("backend", f"system1={s1} system2={s2} reachable=True", system1=s1, system2=s2, reachable=True)
        return dict(info)

    async def ensure_started(self) -> bool:
        if hasattr(self.driver, "is_alive") and callable(self.driver.is_alive):
            has_session = (
                getattr(self.driver, "page", None) is not None
                or getattr(self.driver, "_started_at", None) is not None
                or getattr(self.driver, "context", None) is not None
            )
            if has_session and not self.driver.is_alive():
                await _close_driver_compat(self.driver, reason="relaunch")
            if getattr(self.driver, "page", None) is None:
                await self.driver.start()
                return True
            return False
        if hasattr(self.driver, "page") and self.driver.page is None:
            await self.driver.start()
            return True
        if hasattr(self.driver, "_sct") and self.driver._sct is None:
            await self.driver.start()
            return True
        return False

    async def compile_blueprint(
        self,
        task: str,
        data: dict[str, str] | None = None,
        url: str | None = None,
        inspect_live: bool = False,
    ) -> Playbook:
        snap = None
        if inspect_live:
            await self.ensure_started()
            target_url = url
            if target_url and hasattr(self.driver, "goto"):
                await self.driver.goto(target_url)
            snap = await self.driver.snapshot()
            img_b64 = None
            if self.cfg.vision:
                try:
                    img_b64 = await self.driver.screenshot_b64(self.cfg.image_quality)
                except Exception:
                    img_b64 = None
            self.tel.update_frame(snap, img_b64)
        pb = compile_intent_fast(task, url=url, data=data, snap=snap, driver=self.cfg.driver)
        self.agent.playbook = pb
        self.agent._sync_playbook_stats()
        self.tel.emit(
            "plan",
            f"{len(pb.stages)} intended stages",
            steps=[s.intent for s in pb.stages],
            stages=[s.to_dict() for s in pb.stages],
            playbook=pb.to_dict(),
            missing_keys=pb.missing_keys(data or {}),
        )
        return pb

    async def run_task(
        self,
        task: str,
        data: dict[str, str],
        url: str | None,
        playbook: Playbook | None = None,
    ) -> bool:
        async with self._run_lock:
            self.agent.stop_flag = False
            started = False
            agent_entered = False
            ok = False
            early_reason = "error"
            t0 = time.time()
            try:
                await self.preflight()
                started = await self.ensure_started()
                agent_entered = True
                ok = await self.agent.run(task, data, url, playbook=playbook)
                return ok
            except BackendUnreachableError as e:
                early_reason = f"backend_unreachable:{e.backend}"
                self.agent.last_outcome = "failed"
                self.agent.last_reason = early_reason
                self.agent.last_error = str(e)[:240]
                self.tel.set_state("error")
                self.tel.emit("error", str(e)[:240], reason="backend_unreachable", backend=e.backend)
                return False
            except Exception as e:  # noqa: BLE001
                early_reason = f"startup_error:{type(e).__name__}"
                self.agent.last_outcome = "failed"
                self.agent.last_reason = early_reason
                self.agent.last_error = f"{type(e).__name__}: {str(e)[:200]}"
                self.tel.set_state("error")
                self.tel.emit("error", f"{type(e).__name__}: {str(e)[:200]}")
                return False
            finally:
                if not agent_entered:
                    rid = f"run-{int(t0 * 1000)}"
                    self.agent.run_id = rid
                    self.tel.stats.run_id = rid
                    self.tel.emit("task", task, run_id=rid, phase="start", task=task, url=url or "")
                    self.tel.emit(
                        "task",
                        f"failed: {early_reason}",
                        run_id=rid,
                        phase="end",
                        outcome="failed",
                        reason=early_reason,
                        steps=0,
                        elapsed_s=round(time.time() - t0, 2),
                    )

                if self.cfg.driver != "desktop" and self.cfg.surface != "mcp" and not self.cfg.keep_open:
                    if not self.cfg.headless:
                        if ok and self.cfg.surface == "cli":
                            linger = self.cfg.effective_linger_s()
                            if linger > 0:
                                await asyncio.sleep(linger)
                    elif started and self.cfg.surface not in ("studio", "gui"):
                        await _close_driver_compat(
                            self.driver,
                            reason="complete" if ok else (self.agent.last_reason or "failed"),
                        )

    async def close_clients(self) -> None:
        if hasattr(self.clef, "http") and hasattr(self.clef.http, "aclose"):
            await self.clef.http.aclose()
        if hasattr(self.llm, "http") and hasattr(self.llm.http, "aclose"):
            await self.llm.http.aclose()

    async def shutdown(self, reason: str = "shutdown") -> None:
        await _close_driver_compat(self.driver, reason=reason)
        await self.close_clients()


def wire_highlight(drv, tel: Telemetry) -> None:
    """Route a desktop driver's highlight requests into telemetry so a front-end can draw them."""
    if hasattr(drv, "on_highlight"):
        drv.on_highlight = lambda bbox, name: tel.emit("highlight", name, bbox=list(bbox))


def _make_driver(cfg: Config, tel: Telemetry | None = None) -> BrowserDriver | DesktopDriver:
    if cfg.driver == "desktop":
        from .desktop import DesktopDriver
        drv = DesktopDriver(
            highlight=cfg.highlight,
            highlight_delay=cfg.highlight_delay,
            max_elements=cfg.max_elements,
            target_window=getattr(cfg, "target_window", "Google Chrome"),
        )
    else:
        drv = BrowserDriver(
            cfg.headless,
            cfg.max_elements,
            highlight=cfg.highlight,
            highlight_delay=cfg.highlight_delay,
            highlight_color=cfg.highlight_color,
            browser_path=cfg.browser_path,
            user_data_dir=cfg.resolved_user_data_dir(),
            tel=tel,
            surface=cfg.surface,
        )
    if tel is not None:
        wire_highlight(drv, tel)
    return drv


def build(cfg: Config | None = None) -> Runtime:
    cfg = cfg or Config.from_env()
    cfg.require()
    if cfg.hud is None:
        cfg.hud = not cfg.headless
    tel = Telemetry(cfg.log_lines)
    clef, llm = _make_clients(cfg, tel)
    drv = _make_driver(cfg, tel)
    rt = Runtime(cfg, tel, Agent(cfg, tel, clef, llm, drv), drv, clef, llm)
    try:
        from . import trace as _trace
        _trace.install(rt)
    except ImportError:
        pass
    if cfg.hud:
        try:
            from . import hud as _hud
            _hud.install(rt)
        except ImportError:
            pass
    return rt


def stats_line(tel: Telemetry) -> str:
    s = tel.stats
    conf = "-" if s.last_confidence is None else f"{s.last_confidence:.2f}"
    stage = f" [{s.stage_index}/{s.stage_total}]" if s.stage_total else ""
    return (
        f"{s.state.upper():<10}{stage} model={s.model.rsplit('/', 1)[-1]:<16} step={s.step} try={s.attempt} "
        f"t={s.elapsed():5.1f}s  clef={s.last_latency_ms:4.0f}ms conf={conf}  "
        f"calls clef/llm={s.clef_calls}/{s.llm_calls}  tok in/out={s.in_tokens}/{s.out_tokens}  "
        f"stream={s.stream_tps:5.1f} tok/s"
    )
