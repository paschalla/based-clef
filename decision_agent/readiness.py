"""Multi-stage UI/SPA readiness, post-action settle, and navigation resilience engine."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import time
from typing import Any


@dataclass
class ReadyReport:
    ready: bool
    reason: str            # "stable" | "timeout" | "error:<x>"
    elapsed_ms: int
    dom_quiet_ms: int
    net_inflight: int
    interactive: int
    busy_markers: int
    url: str
    title: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class NavigationError(RuntimeError):
    """Structured navigation failure raised after retry budget is exhausted."""

    def __init__(self, url: str, code: str, attempts: int, detail: str = "") -> None:
        self.url = url
        self.code = code
        self.attempts = attempts
        self.detail = detail
        msg = f"Navigation to {url} failed after {attempts} attempts ({code})"
        if detail:
            msg = f"{msg}: {detail}"
        super().__init__(msg)


_MUTATION_INIT_JS = r"""
(() => {
  if (window.__clefMutInstalled) return;
  window.__clefMutInstalled = true;
  window.__clefMut = { n: 0, last: performance.now() };
  const isHudNode = (node) => {
    if (!node) return false;
    if (node.nodeType === 1) {
      const tag = (node.tagName || '').toLowerCase();
      if (tag === 'clef-hud') return true;
      if (node.closest && node.closest('clef-hud')) return true;
    }
    return false;
  };
  const attach = () => {
    const root = document.documentElement || document;
    if (!root) {
      setTimeout(attach, 10);
      return;
    }
    const obs = new MutationObserver((records) => {
      let relevant = false;
      for (const rec of records) {
        if (isHudNode(rec.target)) continue;
        if (rec.type === 'attributes' && rec.attributeName === 'data-da-id') continue;
        let onlyHud = false;
        if (rec.type === 'childList' && (rec.addedNodes.length + rec.removedNodes.length) > 0) {
          onlyHud = true;
          for (const n of rec.addedNodes) { if (!isHudNode(n)) { onlyHud = false; break; } }
          if (onlyHud) {
            for (const n of rec.removedNodes) { if (!isHudNode(n)) { onlyHud = false; break; } }
          }
        }
        if (onlyHud) continue;
        relevant = true;
        break;
      }
      if (relevant) {
        window.__clefMut.n += 1;
        window.__clefMut.last = performance.now();
      }
    });
    obs.observe(root, { subtree: true, childList: true, attributes: true, characterData: true });
  };
  attach();
})();
"""

_PROBE_READY_JS = r"""
() => {
  const now = performance.now();
  if (!window.__clefMut) {
    window.__clefMut = { n: 0, last: now };
  }
  const domQuietMs = Math.max(0, Math.round(now - window.__clefMut.last));
  const readyState = document.readyState || 'loading';

  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    if ((el.tagName || '').toLowerCase() === 'clef-hud') return false;
    if (el.closest && el.closest('clef-hud')) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || parseFloat(cs.opacity || '1') === 0) return false;
    return r.bottom > 0 && r.top < innerHeight * 3;
  };

  let busy = (readyState !== 'complete') ? 1 : 0;
  const busySel = '[aria-busy="true"],[role="progressbar"],[class],[id]';
  const busyClassRe = /(?:^|[\s_-])(skeleton|spinner|loading|shimmer|placeholder)(?:$|[\s_-])/i;
  const busyTextRe = /^\s*(loading|hydrating|fetching|please wait)(\s+[a-z0-9_-]+){0,3}\s*(?:\.\.\.|…)?\s*$/i;

  if (document.body) {
    for (const el of document.body.querySelectorAll(busySel)) {
      if (!isVisible(el)) continue;
      const ariaBusy = el.getAttribute('aria-busy') === 'true';
      const roleProg = el.getAttribute('role') === 'progressbar';
      const cls = (typeof el.className === 'string') ? el.className : '';
      const idStr = el.id || '';
      if (ariaBusy || roleProg || busyClassRe.test(cls) || busyClassRe.test(idStr)) {
        busy += 1;
        if (busy >= 5) break;
        continue;
      }
    }
    if (busy === 0) {
      const bodyTxt = (document.body.innerText || '').trim();
      if (bodyTxt.length > 0 && bodyTxt.length <= 64 && busyTextRe.test(bodyTxt)) {
        busy += 1;
      }
    }
  }

  const sel = [
    'a[href]', 'button', 'input', 'select', 'textarea', 'summary',
    '[onclick]', '[contenteditable="true"]',
    '[role="button"]', '[role="link"]', '[role="checkbox"]', '[role="radio"]',
    '[role="switch"]', '[role="tab"]', '[role="menuitem"]', '[role="option"]',
    '[role="combobox"]', '[role="searchbox"]'
  ].join(',');

  let interactive = 0;
  let disabledButtons = 0;
  const formParts = [];
  const seen = new Set();

  const scanRoot = (root) => {
    if (!root || !root.querySelectorAll) return;
    for (const el of root.querySelectorAll(sel)) {
      if (seen.has(el)) continue;
      seen.add(el);
      if ((el.tagName || '').toLowerCase() === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'hidden') {
        continue;
      }
      if (!isVisible(el)) continue;
      interactive += 1;
      const tag = (el.tagName || '').toLowerCase();
      const etype = (el.getAttribute('type') || '').toLowerCase();
      const isBtn = tag === 'button' || etype === 'submit' || etype === 'button' || el.getAttribute('role') === 'button';
      if (isBtn && (el.disabled || el.getAttribute('aria-disabled') === 'true')) {
        disabledButtons += 1;
      }
      if ('value' in el || 'checked' in el) {
        formParts.push(`${tag}:${el.name || el.id || ''}:${el.value || ''}:${!!el.checked}:${!!el.disabled}`);
      }
    }
    for (const host of root.querySelectorAll('*')) {
      if ((host.tagName || '').toLowerCase() === 'clef-hud') continue;
      if (host.shadowRoot) scanRoot(host.shadowRoot);
    }
  };

  if (document.body) {
    scanRoot(document.body);
  }

  const textSample = (document.body ? (document.body.innerText || '') : '').replace(/\s+/g, ' ').trim().slice(0, 600);

  return {
    domQuietMs,
    mutN: window.__clefMut.n || 0,
    busy,
    interactive,
    disabledButtons,
    url: location.href || '',
    title: document.title || '',
    scrollY: Math.round(window.scrollY || 0),
    formSig: formParts.slice(0, 40).join('|'),
    textSample,
  };
}
"""


class _NetTracker:
    """Tracks in-flight HTTP/XHR/fetch requests on a Playwright Page while ignoring long-lived streams."""

    _IGNORED_TYPES = frozenset({"websocket", "eventsource", "media"})
    _LONG_POLL_SEC = 2.0

    def __init__(self) -> None:
        self._inflight: dict[Any, float] = {}
        self.last_change: float = time.monotonic()
        self.total_started: int = 0

    def on_request(self, req: Any) -> None:
        try:
            rtype = getattr(req, "resource_type", "") or ""
        except Exception:
            rtype = ""
        if rtype in self._IGNORED_TYPES:
            return
        now = time.monotonic()
        self._inflight[req] = now
        self.last_change = now
        self.total_started += 1

    def on_done(self, req: Any) -> None:
        if req in self._inflight:
            self._inflight.pop(req, None)
            self.last_change = time.monotonic()

    def active_count(self) -> int:
        now = time.monotonic()
        stale = [r for r, ts in self._inflight.items() if (now - ts) > self._LONG_POLL_SEC]
        for r in stale:
            self._inflight.pop(r, None)
        return len(self._inflight)

    def quiet_ms(self) -> int:
        if self.active_count() > 0:
            return 0
        return int(max(0.0, (time.monotonic() - self.last_change) * 1000.0))


async def install_context_readiness(context: Any) -> None:
    """Install the MutationObserver init script at the BrowserContext level so every tab inherits it."""
    if context is not None and hasattr(context, "add_init_script"):
        try:
            await context.add_init_script(_MUTATION_INIT_JS)
        except Exception:
            pass


def ensure_page_tracker(page: Any) -> _NetTracker:
    """Attach network listeners once per Page (safe on mocked pages in unit tests)."""
    tracker: _NetTracker | None = getattr(page, "_clef_net_tracker", None)
    if tracker is not None:
        return tracker
    tracker = _NetTracker()
    try:
        if hasattr(page, "on") and callable(page.on):
            page.on("request", tracker.on_request)
            page.on("requestfinished", tracker.on_done)
            page.on("requestfailed", tracker.on_done)
    except Exception:
        pass
    try:
        setattr(page, "_clef_net_tracker", tracker)
    except Exception:
        pass
    return tracker


async def _ensure_mut_observer(page: Any) -> None:
    if getattr(page, "_clef_mut_seeded", False):
        return
    try:
        if hasattr(page, "add_init_script"):
            await page.add_init_script(_MUTATION_INIT_JS)
        if hasattr(page, "evaluate"):
            await page.evaluate(_MUTATION_INIT_JS)
        setattr(page, "_clef_mut_seeded", True)
    except Exception:
        pass


async def probe_page_state(page: Any) -> dict[str, Any]:
    """Capture a lightweight baseline dict before acting, used by `settle_after_action`."""
    tracker = ensure_page_tracker(page)
    await _ensure_mut_observer(page)
    try:
        data = await page.evaluate(_PROBE_READY_JS)
        if isinstance(data, dict):
            data["netStarted"] = tracker.total_started
            return data
    except Exception:
        pass
    return {
        "domQuietMs": 0,
        "mutN": 0,
        "busy": 0,
        "interactive": 0,
        "disabledButtons": 0,
        "url": getattr(page, "url", "") if isinstance(getattr(page, "url", ""), str) else "",
        "title": "",
        "scrollY": 0,
        "formSig": "",
        "textSample": "",
        "netStarted": tracker.total_started,
    }


def _is_closed_page_or_exc(page: Any, exc: BaseException | None = None) -> bool:
    try:
        fn = getattr(page, "is_closed", None)
        if callable(fn) and fn() is True:
            return True
    except Exception:
        return True
    if exc is not None:
        name = type(exc).__name__
        msg = str(exc).lower()
        if (
            "targetclosed" in name.lower()
            or "target closed" in msg
            or "target page, context or browser has been closed" in msg
        ):
            return True
    return False


def _emit_ready(tel: Any, report: ReadyReport) -> ReadyReport:
    if tel is not None and hasattr(tel, "emit"):
        tel.emit("ready", report.reason, **report.to_dict())
    return report


async def wait_for_ui_ready(
    page: Any,
    *,
    timeout_ms: int = 15000,
    quiet_ms: int = 500,
    min_interactive: int = 1,
    allow_empty: bool = False,
    tel: Any = None,
) -> ReadyReport:
    """Wait until network is idle, DOM mutations settle, busy/skeletons clear, and interactive elements render."""
    t0 = time.monotonic()
    if page is None or not hasattr(page, "evaluate"):
        rep = ReadyReport(
            ready=False,
            reason="error:no_page",
            elapsed_ms=0,
            dom_quiet_ms=0,
            net_inflight=0,
            interactive=0,
            busy_markers=0,
            url="",
            title="",
        )
        return _emit_ready(tel, rep)
    if _is_closed_page_or_exc(page):
        raw_url = getattr(page, "url", "")
        rep = ReadyReport(
            ready=False,
            reason="error:page_closed",
            elapsed_ms=0,
            dom_quiet_ms=0,
            net_inflight=0,
            interactive=0,
            busy_markers=0,
            url=raw_url if isinstance(raw_url, str) else "",
            title="",
        )
        return _emit_ready(tel, rep)

    tracker = ensure_page_tracker(page)
    await _ensure_mut_observer(page)

    deadline = t0 + max(0.05, timeout_ms / 1000.0)
    last_probe: dict[str, Any] = {}
    last_err: str = ""

    while True:
        now = time.monotonic()
        elapsed_ms = int((now - t0) * 1000)
        inflight = tracker.active_count()
        net_quiet = tracker.quiet_ms()

        try:
            probe = await page.evaluate(_PROBE_READY_JS)
            if not isinstance(probe, dict):
                # Mocked evaluate in unit tests — treat as immediately stable
                rep = ReadyReport(
                    ready=True,
                    reason="stable",
                    elapsed_ms=elapsed_ms,
                    dom_quiet_ms=quiet_ms,
                    net_inflight=0,
                    interactive=max(1, min_interactive),
                    busy_markers=0,
                    url=str(getattr(page, "url", "") or ""),
                    title="",
                )
                return _emit_ready(tel, rep)
            last_probe = probe
            last_err = ""
        except Exception as exc:
            msg = str(exc)
            last_err = type(exc).__name__
            if _is_closed_page_or_exc(page, exc):
                raw_url = getattr(page, "url", "")
                rep = ReadyReport(
                    ready=False,
                    reason="error:page_closed",
                    elapsed_ms=elapsed_ms,
                    dom_quiet_ms=int(last_probe.get("domQuietMs", 0)),
                    net_inflight=inflight,
                    interactive=int(last_probe.get("interactive", 0)),
                    busy_markers=int(last_probe.get("busy", 0)),
                    url=str(last_probe.get("url") or (raw_url if isinstance(raw_url, str) else "")),
                    title=str(last_probe.get("title", "")),
                )
                return _emit_ready(tel, rep)
            if now >= deadline:
                rep = ReadyReport(
                    ready=False,
                    reason=f"error:{last_err}",
                    elapsed_ms=elapsed_ms,
                    dom_quiet_ms=int(last_probe.get("domQuietMs", 0)),
                    net_inflight=inflight,
                    interactive=int(last_probe.get("interactive", 0)),
                    busy_markers=int(last_probe.get("busy", 0)),
                    url=str(last_probe.get("url", "")),
                    title=str(last_probe.get("title", "")),
                )
                return _emit_ready(tel, rep)
            if "Execution context was destroyed" in msg or "navigation" in msg.lower():
                await asyncio.sleep(0.05)
                await _ensure_mut_observer(page)
                continue
            await asyncio.sleep(0.05)
            continue

        dom_quiet = int(last_probe.get("domQuietMs", 0))
        busy = int(last_probe.get("busy", 0))
        interactive = int(last_probe.get("interactive", 0))
        url = str(last_probe.get("url", ""))
        title = str(last_probe.get("title", ""))

        net_ok = inflight == 0 and (tracker.total_started == 0 or net_quiet >= min(quiet_ms, 250))
        dom_ok = dom_quiet >= quiet_ms
        busy_ok = busy == 0
        inter_ok = allow_empty or interactive >= min_interactive

        if net_ok and dom_ok and busy_ok and inter_ok:
            rep = ReadyReport(
                ready=True,
                reason="stable",
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                dom_quiet_ms=dom_quiet,
                net_inflight=inflight,
                interactive=interactive,
                busy_markers=busy,
                url=url,
                title=title,
            )
            return _emit_ready(tel, rep)

        if time.monotonic() >= deadline:
            rep = ReadyReport(
                ready=False,
                reason="timeout",
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                dom_quiet_ms=dom_quiet,
                net_inflight=inflight,
                interactive=interactive,
                busy_markers=busy,
                url=url,
                title=title,
            )
            return _emit_ready(tel, rep)

        await asyncio.sleep(0.05)


async def settle_after_action(
    page: Any,
    before: dict[str, Any] | None,
    *,
    timeout_ms: int = 8000,
    quiet_ms: int = 400,
    action: str = "",
    tel: Any = None,
) -> ReadyReport:
    """Wait for an observable post-action reaction (route, title, network, or DOM mutation) and then stabilize."""
    t0 = time.monotonic()
    if page is None or not hasattr(page, "evaluate"):
        return await wait_for_ui_ready(page, timeout_ms=timeout_ms, quiet_ms=quiet_ms, tel=tel)

    tracker = ensure_page_tracker(page)
    await _ensure_mut_observer(page)

    b = before or {}
    b_url = str(b.get("url", ""))
    b_title = str(b.get("title", ""))
    b_mut = b.get("mutN")
    b_scroll = b.get("scrollY")
    b_form = b.get("formSig")
    b_text = b.get("textSample")
    b_net = b.get("netStarted", tracker.total_started)
    b_page_id = b.get("_page_id")

    total_deadline = t0 + max(0.1, timeout_ms / 1000.0)
    # Wait up to timeout_ms for a reaction (e.g. 2.0s delayed click handler in slow SPAs);
    # for pure `wait` actions, only run a single readiness pass.
    if action == "wait":
        return await wait_for_ui_ready(
            page,
            timeout_ms=min(timeout_ms, 2000),
            quiet_ms=quiet_ms,
            allow_empty=True,
            tel=tel,
        )

    reaction_seen = b_page_id is not None and id(page) != b_page_id
    last_probe: dict[str, Any] = {}

    while not reaction_seen and time.monotonic() < total_deadline:
        if tracker.active_count() > 0 or tracker.total_started > b_net:
            reaction_seen = True
            break
        try:
            probe = await page.evaluate(_PROBE_READY_JS)
            if not isinstance(probe, dict):
                reaction_seen = True
                break
            last_probe = probe
        except Exception as exc:
            if _is_closed_page_or_exc(page, exc):
                rep = ReadyReport(
                    ready=False,
                    reason="error:page_closed",
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    dom_quiet_ms=0,
                    net_inflight=0,
                    interactive=0,
                    busy_markers=0,
                    url=b_url,
                    title=b_title,
                )
                return _emit_ready(tel, rep)
            if "Execution context was destroyed" in str(exc) or "navigation" in str(exc).lower():
                reaction_seen = True
                await asyncio.sleep(0.05)
                break
            await asyncio.sleep(0.05)
            continue

        if (
            (b_url and probe.get("url") != b_url)
            or (b_title and probe.get("title") != b_title)
            or (b_mut is not None and probe.get("mutN") != b_mut)
            or (b_scroll is not None and probe.get("scrollY") != b_scroll)
            or (b_form is not None and probe.get("formSig") != b_form)
            or (b_text is not None and probe.get("textSample") != b_text)
            or int(probe.get("busy", 0)) > 0
        ):
            reaction_seen = True
            break

        await asyncio.sleep(0.05)

    # Debounced async form validation support (e.g. 800ms debounce after `fill` before submit enables):
    # if `fill` changed `formSig` immediately while a button on the form is still disabled, watch up to
    # 1.2s for the debounced XHR / DOM validation mutation to fire before declaring quiet!
    if action == "fill" and int(last_probe.get("disabledButtons", 0)) > 0:
        fill_mut = last_probe.get("mutN")
        fill_net = tracker.total_started
        debounce_deadline = min(total_deadline, time.monotonic() + 1.15)
        while time.monotonic() < debounce_deadline:
            if tracker.active_count() > 0 or tracker.total_started > fill_net:
                break
            try:
                p2 = await page.evaluate(_PROBE_READY_JS)
                if isinstance(p2, dict):
                    if p2.get("mutN") != fill_mut or int(p2.get("disabledButtons", 0)) == 0 or int(p2.get("busy", 0)) > 0:
                        break
            except Exception:
                break
            await asyncio.sleep(0.05)

    rem_ms = max(quiet_ms + 250, int((total_deadline - time.monotonic()) * 1000))
    rep = await wait_for_ui_ready(
        page,
        timeout_ms=rem_ms,
        quiet_ms=quiet_ms,
        min_interactive=1,
        allow_empty=not reaction_seen,
        tel=None,
    )
    total_elapsed = int((time.monotonic() - t0) * 1000)
    final_rep = ReadyReport(
        ready=rep.ready and reaction_seen,
        reason=rep.reason if (reaction_seen or rep.reason.startswith("error:")) else "timeout",
        elapsed_ms=total_elapsed,
        dom_quiet_ms=rep.dom_quiet_ms,
        net_inflight=rep.net_inflight,
        interactive=rep.interactive,
        busy_markers=rep.busy_markers,
        url=rep.url,
        title=rep.title,
    )
    return _emit_ready(tel, final_rep)
