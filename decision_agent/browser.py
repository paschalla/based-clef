"""Playwright browser driver: deterministic screen parsing, readiness barriers, persistent context, and attribution."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any, Awaitable, Callable

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

from .core import _resolve_log_dir
from .readiness import (
    NavigationError,
    ReadyReport,
    ensure_page_tracker,
    install_context_readiness,
    probe_page_state,
    settle_after_action,
    wait_for_ui_ready,
)


class ProfileLockedError(RuntimeError):
    """Raised when the persistent Chrome profile is already locked by another browser instance."""


# Collect visible, interactive elements (excluding <clef-hud>) and tag them with data-da-id.
_SNAPSHOT_JS = r"""
(max) => {
  const sel = [
    'a[href]', 'button', 'input', 'select', 'textarea', 'summary',
    '[onclick]', '[contenteditable="true"]',
    '[role="button"]', '[role="link"]', '[role="checkbox"]', '[role="radio"]',
    '[role="switch"]', '[role="tab"]', '[role="menuitem"]', '[role="option"]',
    '[role="combobox"]', '[role="searchbox"]',
    '[tabindex]:not([tabindex="-1"])'
  ].join(',');

  const isHud = (el) => {
    if (!el) return false;
    if ((el.tagName || '').toLowerCase() === 'clef-hud') return true;
    return !!(el.closest && el.closest('clef-hud'));
  };

  const clearIds = (root) => {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('[data-da-id]').forEach(e => e.removeAttribute('data-da-id'));
    root.querySelectorAll('*').forEach(e => {
      if (!isHud(e) && e.shadowRoot) clearIds(e.shadowRoot);
    });
  };
  clearIds(document);

  const candidates = [];
  const seen = new Set();

  const pushCandidate = (el) => {
    if (!el || seen.has(el) || isHud(el)) return;
    const tag = (el.tagName || '').toLowerCase();
    const etype = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && etype === 'hidden') return;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    if (r.width < 2 || r.height < 2 || cs.visibility === 'hidden' || cs.display === 'none' || parseFloat(cs.opacity || '1') === 0) return;
    if (r.bottom < 0 || r.top > innerHeight * 3) return;
    seen.add(el);
    const role = el.getAttribute('role') || (el.hasAttribute('onclick') || cs.cursor === 'pointer' ? (tag === 'a' ? 'link' : (tag === 'input' || tag === 'select' || tag === 'textarea' ? tag : 'button')) : tag);
    const isInput = tag === 'input' || tag === 'button' || tag === 'select' || tag === 'textarea' || role === 'button' || role === 'searchbox';
    const in_view = r.top < innerHeight && r.bottom > 0 && r.left < innerWidth && r.right > 0;
    const prio = (in_view ? 0 : 2) + (isInput ? 0 : 1);
    candidates.push({el, r, tag, role, in_view, prio});
  };

  const scanRoot = (root) => {
    if (!root || !root.querySelectorAll) return;
    for (const el of root.querySelectorAll(sel)) {
      pushCandidate(el);
    }
    // Catch compact custom clickable rows/cards styled with cursor:pointer
    for (const el of root.querySelectorAll('div,span,li,tr,td,article,section')) {
      if (seen.has(el) || isHud(el)) continue;
      if (el.children && el.children.length > 6) continue;
      const cs = getComputedStyle(el);
      if (cs.cursor !== 'pointer') continue;
      const r = el.getBoundingClientRect();
      if (r.width < 8 || r.height < 8 || r.width > 900 || r.height > 180) continue;
      let hasCapturedChild = false;
      for (const sub of el.querySelectorAll(sel)) {
        if (seen.has(sub)) { hasCapturedChild = true; break; }
      }
      if (hasCapturedChild) continue;
      const txt = (el.innerText || el.getAttribute('aria-label') || '').trim();
      if (!txt || txt.length > 120) continue;
      pushCandidate(el);
    }
    for (const host of root.querySelectorAll('*')) {
      if (!isHud(host) && host.shadowRoot) scanRoot(host.shadowRoot);
    }
  };

  scanRoot(document);
  candidates.sort((a, b) => a.prio - b.prio);

  const out = [];
  let disabledButtons = 0;
  for (let i = 0; i < Math.min(candidates.length, max); i++) {
    const {el, r, tag, role, in_view} = candidates[i];
    const id = i + 1;
    el.setAttribute('data-da-id', id);
    const label = (el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute('aria-label')
      || el.getAttribute('placeholder') || el.innerText || el.value || el.getAttribute('title') || el.getAttribute('name') || '';
    const type = el.getAttribute('type') || '';
    const rawVal = ('value' in el && el.value !== undefined && el.value !== null) ? String(el.value) : '';
    const value = (tag === 'input' && type.toLowerCase() === 'password') ? (rawVal ? '***' : '') : rawVal;
    const isDisabled = !!(el.disabled || el.getAttribute('aria-disabled') === 'true');
    if (isDisabled && (tag === 'button' || role === 'button' || type === 'submit')) {
      disabledButtons += 1;
    }
    const item = {
      id, tag, role, type,
      name: label.trim().replace(/\s+/g,' ').slice(0,80),
      value: value.slice(0,40),
      empty: ('value' in el) ? !rawVal : null,
      required: !!el.required,
      disabled: isDisabled,
      checked: el.checked ?? null,
      in_view,
      bbox: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)]
    };
    if (tag === 'select' && el.options) {
      item.options = Array.from(el.options).slice(0, 15).map(o => (o.text || o.value || '').trim()).filter(Boolean).join(', ');
    }
    out.push(item);
  }

  let rawBodyText = '';
  if (document.body) {
    rawBodyText = (document.body.innerText || '').replace(/\s+/g, ' ').trim();
  }
  const text = rawBodyText.slice(0, 1500);
  const full_text = rawBodyText.slice(0, 4000);

  return {
    elements: out,
    text,
    full_text,
    url: location.href,
    title: document.title,
    scroll: [Math.round(scrollY), Math.round(Math.max(0, document.documentElement.scrollHeight - innerHeight))],
    viewport: [innerWidth, innerHeight],
    disabled_buttons: disabledButtons,
    _mut_n: (window.__clefMut && window.__clefMut.n) || 0
  };
}
"""


def find_browser_executable(explicit_path: str = "") -> tuple[str | None, str | None]:
    """Return `(channel, executable_path)` for cross-platform Chrome/Chromium launch."""
    env_path = explicit_path or os.environ.get("BASED_CLEF_BROWSER_PATH") or os.environ.get("DECISION_BROWSER_PATH") or ""
    if env_path and Path(env_path).exists():
        return None, env_path

    if sys.platform.startswith("linux") and Path("/opt/google/chrome/chrome").exists():
        return "chrome", None
    if sys.platform == "darwin" and Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").exists():
        return "chrome", None

    for bin_name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(bin_name)
        if found:
            resolved = str(Path(found).resolve())
            if resolved == "/opt/google/chrome/chrome":
                return "chrome", None
            return None, found

    return None, None


def _parent_cmdline() -> str:
    ppid = os.getppid()
    try:
        raw = Path(f"/proc/{ppid}/cmdline").read_bytes()
        parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
        cmd = " ".join(parts)
        cmd = re.sub(r"(?i)(token|key|password|secret)=\S+", r"\1=REDACTED", cmd)
        return cmd[:200]
    except OSError:
        return ""


def _append_launch_record(payload: dict[str, Any]) -> None:
    try:
        log_dir = _resolve_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "launches.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, default=str) + "\n")
    except OSError:
        pass


def _check_profile_lock(profile_dir: Path) -> None:
    """Detect active Chrome SingletonLock without ever deleting lock files."""
    lock_link = profile_dir / "SingletonLock"
    if not lock_link.is_symlink():
        return
    try:
        target = os.readlink(lock_link)  # format: "<hostname>-<pid>"
    except OSError:
        return
    if "-" not in target:
        return
    host_part, pid_part = target.rsplit("-", 1)
    if not pid_part.isdigit():
        return
    pid = int(pid_part)
    local_hosts = {os.uname().nodename, os.uname().nodename.split(".")[0]}
    if host_part in local_hosts and pid != os.getpid():
        try:
            os.kill(pid, 0)
            raise ProfileLockedError(
                f"Persistent browser profile '{profile_dir}' is locked by running process PID {pid}. "
                "Close that Chrome window, pass --headless, or set BASED_CLEF_USER_DATA_DIR to another path."
            )
        except ProcessLookupError:
            # Stale symlink from an exited Chrome; Playwright/Chrome handles its own recovery safely.
            return
        except PermissionError as exc:
            raise ProfileLockedError(
                f"Persistent browser profile '{profile_dir}' is locked by PID {pid}."
            ) from exc


def _extract_nav_error_code(exc: BaseException) -> str:
    msg = str(exc)
    m = re.search(r"(net::ERR_[A-Z0-9_]+|ERR_[A-Z0-9_]+)", msg)
    if m:
        return m.group(1)
    if "Timeout" in type(exc).__name__ or "timeout" in msg.lower():
        return "TIMEOUT"
    return type(exc).__name__


class BrowserDriver:
    def __init__(
        self,
        headless: bool = False,
        max_elements: int = 80,
        highlight: bool = False,
        highlight_delay: float = 0.3,
        highlight_color: str = "#ff33cc",
        browser_path: str = "",
        user_data_dir: str | None = None,
        tel: Any = None,
        surface: str = "cli",
    ) -> None:
        self.headless, self.max_elements = headless, max_elements
        self.highlight, self.highlight_delay = highlight, highlight_delay
        self.highlight_color = highlight_color
        self.browser_path = browser_path
        self.user_data_dir = user_data_dir
        self.tel = tel
        self.surface = surface
        self.run_id: str = ""
        self.page_hooks: list[Callable[[Page], Awaitable[None]]] = []
        self._pw = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self._started_at: float | None = None
        self._profile_label: str = "ephemeral"
        self.last_ready: ReadyReport | None = None
        self.ready_history_ms: list[int] = []

    def is_alive(self) -> bool:
        if self.page is None:
            return False
        try:
            if hasattr(self.page, "is_closed") and callable(self.page.is_closed) and self.page.is_closed():
                return False
            if self.browser is not None and hasattr(self.browser, "is_connected") and callable(self.browser.is_connected):
                if not self.browser.is_connected():
                    return False
        except Exception:
            return False
        return True

    async def _run_page_hooks(self, page: Page) -> None:
        ensure_page_tracker(page)
        for hook in list(self.page_hooks):
            try:
                res = hook(page)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    def _attach_page_lifecycle(self, page: Page, *, is_popup: bool = False) -> None:
        ensure_page_tracker(page)

        def _on_close(*_args: Any) -> None:
            if self.context and getattr(self.context, "pages", None):
                open_pages = [p for p in self.context.pages if not p.is_closed()]
                self.page = open_pages[-1] if open_pages else None
            elif self.page is page:
                self.page = None

        try:
            page.on("close", _on_close)
        except Exception:
            pass

        if is_popup:
            self.page = page

            async def _init_popup() -> None:
                await self._run_page_hooks(page)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=3000)
                except Exception:
                    pass
                url_now = getattr(page, "url", "") or "about:blank"
                if self.tel is not None:
                    self.tel.emit("tab_opened", url_now, url=url_now)
                rep = await wait_for_ui_ready(page, timeout_ms=10000, quiet_ms=400, allow_empty=True, tel=self.tel)
                self._record_ready(rep)

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(_init_popup())
            except RuntimeError:
                pass

    def _on_new_page(self, new_page: Page) -> None:
        self._attach_page_lifecycle(new_page, is_popup=True)

    def _record_ready(self, rep: ReadyReport) -> None:
        self.last_ready = rep
        self.ready_history_ms.append(rep.elapsed_ms)
        if len(self.ready_history_ms) > 100:
            self.ready_history_ms = self.ready_history_ms[-100:]

    def _resolved_profile_dir(self) -> Path | None:
        if self.headless:
            return None
        raw = self.user_data_dir
        if raw is None:
            return None
        val = raw.strip()
        if not val or val.lower() in ("none", "ephemeral", "false", "0"):
            return None
        return Path(val).expanduser()

    async def start(self, initial_url: str = "") -> None:
        self._pw = await async_playwright().start()
        channel, exe = find_browser_executable(self.browser_path)
        profile_dir = self._resolved_profile_dir()
        viewport = {"width": 1280, "height": 900}

        try:
            if profile_dir is not None:
                profile_dir.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(profile_dir, 0o700)
                except OSError:
                    pass
                _check_profile_lock(profile_dir)
                launch_kw: dict[str, Any] = {
                    "user_data_dir": str(profile_dir),
                    "headless": self.headless,
                    "viewport": viewport,
                    "ignore_https_errors": True,
                }
                if channel:
                    launch_kw["channel"] = channel
                elif exe:
                    launch_kw["executable_path"] = exe
                try:
                    self.context = await self._pw.chromium.launch_persistent_context(**launch_kw)
                except Exception as exc:
                    if "ProcessSingleton" in str(exc) or "SingletonLock" in str(exc) or "profile is already in use" in str(exc).lower():
                        raise ProfileLockedError(
                            f"Persistent browser profile '{profile_dir}' is already in use by another Chrome instance."
                        ) from exc
                    raise
                self.browser = self.context.browser
                self._profile_label = str(profile_dir)
                await install_context_readiness(self.context)
                self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            else:
                if channel:
                    self.browser = await self._pw.chromium.launch(channel=channel, headless=self.headless)
                elif exe:
                    self.browser = await self._pw.chromium.launch(executable_path=exe, headless=self.headless)
                else:
                    try:
                        self.browser = await self._pw.chromium.launch(headless=self.headless)
                    except Exception as exc:
                        raise RuntimeError(
                            "No Chrome or Chromium binary found. Install Google Chrome / Chromium or run: "
                            "`playwright install chromium`"
                        ) from exc
                self._profile_label = "ephemeral"
                self.context = await self.browser.new_context(viewport=viewport, ignore_https_errors=True)
                await install_context_readiness(self.context)
                self.page = await self.context.new_page()
        except Exception:
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
                self._pw = None
            raise

        self.context.on("page", self._on_new_page)
        self._attach_page_lifecycle(self.page, is_popup=False)
        await self._run_page_hooks(self.page)

        self._started_at = time.time()
        surface = os.environ.get("BASED_CLEF_SURFACE") or ("test" if "PYTEST_CURRENT_TEST" in os.environ else self.surface)
        rec = {
            "t": round(self._started_at, 3),
            "event": "launch",
            "run_id": self.run_id,
            "surface": surface,
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "parent_cmd": _parent_cmdline(),
            "headless": self.headless,
            "profile": self._profile_label,
            "url": initial_url or "",
        }
        _append_launch_record(rec)
        if self.tel is not None:
            self.tel.emit("launch", f"browser started ({surface}, headless={self.headless})", **rec)

    async def close(self, reason: str = "shutdown") -> None:
        was_started = self._started_at is not None or self.context is not None or self.browser is not None
        lived_s = round(max(0.0, time.time() - self._started_at), 3) if self._started_at else 0.0
        try:
            if self.context is not None:
                try:
                    await self.context.close()
                except Exception:
                    pass
            if self.browser is not None:
                try:
                    await self.browser.close()
                except Exception:
                    pass
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
        finally:
            self.page = self.browser = self.context = self._pw = None
            self._started_at = None
            if was_started:
                rec = {
                    "t": round(time.time(), 3),
                    "event": "close",
                    "run_id": self.run_id,
                    "reason": reason,
                    "lived_s": lived_s,
                }
                _append_launch_record(rec)
                if self.tel is not None:
                    self.tel.emit("close", f"browser closed ({reason}, {lived_s:.2f}s)", **rec)

    async def goto(self, url: str, *, timeout_ms: int = 15000, quiet_ms: int = 500, retries: int = 3) -> ReadyReport:
        assert self.page is not None, "BrowserDriver not started"
        all_backoffs = (0.5, 1.5, 4.0)
        backoffs = all_backoffs[: max(0, retries)]
        last_exc: Exception | None = None
        last_code = "UNKNOWN"
        attempts = 0

        for idx in range(len(backoffs) + 1):
            attempts = idx + 1
            try:
                await self.page.goto(url, wait_until="commit", timeout=timeout_ms)
                await self._run_page_hooks(self.page)
                rep = await wait_for_ui_ready(
                    self.page,
                    timeout_ms=timeout_ms,
                    quiet_ms=quiet_ms,
                    min_interactive=1,
                    allow_empty=False,
                    tel=self.tel,
                )
                self._record_ready(rep)
                return rep
            except Exception as exc:
                last_exc = exc
                last_code = _extract_nav_error_code(exc)
                if self.tel is not None:
                    self.tel.emit(
                        "warn",
                        f"goto attempt {attempts}/{len(backoffs) + 1} failed ({last_code}): {url}",
                        url=url,
                        code=last_code,
                        attempt=attempts,
                    )
                if idx < len(backoffs):
                    await asyncio.sleep(backoffs[idx])

        err = NavigationError(
            url=url,
            code=last_code,
            attempts=attempts,
            detail=f"after {len(backoffs)} retries ({str(last_exc)[:140] if last_exc else ''})",
        )
        raise err from last_exc

    async def wait_ready(
        self,
        *,
        timeout_ms: int = 15000,
        quiet_ms: int = 500,
        min_interactive: int = 1,
        allow_empty: bool = False,
    ) -> ReadyReport:
        rep = await wait_for_ui_ready(
            self.page,
            timeout_ms=timeout_ms,
            quiet_ms=quiet_ms,
            min_interactive=min_interactive,
            allow_empty=allow_empty,
            tel=self.tel,
        )
        self._record_ready(rep)
        return rep

    async def probe_before_action(self) -> dict[str, Any]:
        if self.page is None:
            return {}
        st = await probe_page_state(self.page)
        st["_page_id"] = id(self.page)
        return st

    async def settle_action(
        self,
        before: dict[str, Any] | None,
        *,
        action: str = "",
        timeout_ms: int = 8000,
        quiet_ms: int = 400,
    ) -> ReadyReport:
        # Give popup/new-tab event handlers a brief yield if a click opened target=_blank
        await asyncio.sleep(0.03)
        rep = await settle_after_action(
            self.page,
            before,
            timeout_ms=timeout_ms,
            quiet_ms=quiet_ms,
            action=action,
            tel=self.tel,
        )
        self._record_ready(rep)
        return rep

    async def snapshot(self) -> dict[str, Any]:
        assert self.page is not None, "BrowserDriver not started"
        for attempt in range(3):
            try:
                return await self.page.evaluate(_SNAPSHOT_JS, self.max_elements)
            except Exception as exc:
                msg = str(exc)
                transient = (
                    "Execution context was destroyed" in msg
                    or "TargetClosed" in type(exc).__name__
                    or "target closed" in msg.lower()
                    or "Cannot find context" in msg
                )
                if transient and attempt < 2:
                    await self.settle()
                    if self.context and getattr(self.context, "pages", None) and self.page.is_closed():
                        open_pages = [p for p in self.context.pages if not p.is_closed()]
                        if open_pages:
                            self.page = open_pages[-1]
                    continue
                raise
        raise RuntimeError("Unreachable snapshot loop")

    async def screenshot_b64(self, quality: int = 60) -> str:
        assert self.page is not None, "BrowserDriver not started"
        q = max(1, min(100, quality))
        data = await self.page.screenshot(type="jpeg", quality=q)
        return base64.b64encode(data).decode("ascii").strip()

    async def save_screenshot(self, path: Path, quality: int = 70) -> str:
        assert self.page is not None, "BrowserDriver not started"
        path.parent.mkdir(parents=True, exist_ok=True)
        q = max(1, min(100, quality))
        data = await self.page.screenshot(type="jpeg", quality=q)
        path.write_bytes(data)
        return str(path)

    # -- actions ----------------------------------------------------------
    def _loc(self, el_id: int):
        assert self.page is not None, "BrowserDriver not started"
        return self.page.locator(f'[data-da-id="{el_id}"]')

    async def highlight_element(self, el_id: int) -> None:
        if self.headless or not self.highlight or self.highlight_delay <= 0 or not self.page:
            return
        try:
            loc = self._loc(el_id)
            color = self.highlight_color or "#ff33cc"
            await loc.evaluate(
                r"""
                (el, color) => {
                    const prevOutline = el.style.outline;
                    const prevShadow = el.style.boxShadow;
                    el.style.outline = `3px solid ${color}`;
                    el.style.boxShadow = `0 0 12px ${color}`;
                    setTimeout(() => {
                        el.style.outline = prevOutline;
                        el.style.boxShadow = prevShadow;
                    }, 850);
                }
                """,
                color,
            )
            await asyncio.sleep(self.highlight_delay)
        except Exception:
            pass

    async def click(self, el_id: int) -> None:
        await self.highlight_element(el_id)
        loc = self._loc(el_id)
        try:
            await loc.click(timeout=5000)
        except Exception:
            await loc.click(timeout=5000, force=True)

    async def fill(self, el_id: int, text: str) -> None:
        await self.highlight_element(el_id)
        loc = self._loc(el_id)
        try:
            tag = await loc.evaluate("el => el.tagName ? el.tagName.toLowerCase() : ''")
        except Exception:
            tag = ""
        if tag == "select":
            try:
                await loc.select_option(label=text, timeout=3000)
                return
            except Exception:
                await loc.select_option(value=text, timeout=3000)
                return
        await loc.fill(text, timeout=5000)

    async def press(self, key: str = "Enter", el_id: int | None = None) -> None:
        assert self.page is not None, "BrowserDriver not started"
        if el_id is not None:
            await self.highlight_element(el_id)
            await self._loc(el_id).press(key, timeout=4000)
        else:
            await self.page.keyboard.press(key)

    async def scroll(self, dy: int = 600) -> None:
        assert self.page is not None, "BrowserDriver not started"
        try:
            vp = getattr(self.page, "viewport_size", None)
            if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
                await self.page.mouse.move(int(vp["width"]) // 2, int(vp["height"]) // 2)
        except Exception:
            pass
        await self.page.mouse.wheel(0, dy)
        # Fallback for custom overflow containers or non-wheeled windows
        try:
            await self.page.evaluate(
                """(dy) => {
                  const sc = document.scrollingElement || document.documentElement;
                  if (sc && sc.scrollHeight > sc.clientHeight) { return; }
                  for (const el of document.querySelectorAll('main,section,div,ul')) {
                    const cs = getComputedStyle(el);
                    if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') && el.scrollHeight > el.clientHeight + 4) {
                      el.scrollTop += dy;
                      return;
                    }
                  }
                }""",
                dy,
            )
        except Exception:
            pass

    async def settle(self) -> None:
        if self.page is None:
            return
        try:
            rep = await wait_for_ui_ready(
                self.page,
                timeout_ms=5000,
                quiet_ms=300,
                min_interactive=1,
                allow_empty=True,
                tel=self.tel,
            )
            self._record_ready(rep)
        except Exception:
            try:
                await self.page.wait_for_load_state("domcontentloaded", timeout=3000)
            except Exception:
                pass
            if hasattr(self.page, "wait_for_timeout"):
                await self.page.wait_for_timeout(250)
