"""Per-run structured JSONL trace recorder and `da trace` Rich CLI inspector."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any

from .core import Telemetry, _resolve_log_dir


def _sanitize_run_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip())
    return cleaned[:96] or f"run-{int(time.time() * 1000)}"


def resolve_runs_dir(log_dir: Path | None = None) -> Path:
    base = Path(log_dir).expanduser() if log_dir is not None else _resolve_log_dir()
    runs_dir = base / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    return runs_dir


class TraceRecorder:
    """Subscribes to `Telemetry` and appends structured events to `<LOG_DIR>/runs/<run_id>.jsonl`."""

    def __init__(self, tel: Telemetry, log_dir: Path | None = None) -> None:
        self.tel = tel
        self._explicit_log_dir = log_dir
        self._lock = threading.RLock()
        self.current_run_id: str = ""
        self._last_backend_ev: dict[str, Any] | None = None

    def _runs_dir(self) -> Path:
        return resolve_runs_dir(self._explicit_log_dir)

    def run_path(self, run_id: str) -> Path:
        return self._runs_dir() / f"{_sanitize_run_id(run_id)}.jsonl"

    def _append(self, run_id: str, ev: dict[str, Any]) -> None:
        if not run_id:
            return
        payload = dict(ev)
        payload.setdefault("run_id", run_id)
        try:
            p = self.run_path(run_id)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload, default=str) + "\n")
        except OSError:
            pass

    def on_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("kind", "")
        if kind == "viewport":
            return
        with self._lock:
            if kind == "backend":
                self._last_backend_ev = dict(ev)

            ev_run_id = str(ev.get("run_id") or "").strip()
            stats_run_id = str(getattr(self.tel.stats, "run_id", "") or "").strip()

            if kind == "task":
                phase = ev.get("phase")
                msg_low = str(ev.get("msg", "")).lower()
                is_end = phase == "end" or msg_low.startswith(("complete", "stopped", "failed"))
                if not is_end:
                    rid = ev_run_id or stats_run_id or f"run-{int(time.time() * 1000)}"
                    self.current_run_id = _sanitize_run_id(rid)
                    if self._last_backend_ev and not self.run_path(self.current_run_id).exists():
                        self._append(self.current_run_id, self._last_backend_ev)
                    self._append(self.current_run_id, ev)
                    return
                rid = _sanitize_run_id(ev_run_id or self.current_run_id or stats_run_id)
                self._append(rid, ev)
                return

            rid = ev_run_id or self.current_run_id or stats_run_id
            if rid:
                self.current_run_id = _sanitize_run_id(rid)
                self._append(self.current_run_id, ev)


def install(target: Any, log_dir: Path | None = None) -> TraceRecorder:
    """Attach a `TraceRecorder` to a `Telemetry` or `Runtime` instance (idempotent)."""
    tel: Telemetry = target.tel if hasattr(target, "tel") else target
    existing: TraceRecorder | None = getattr(tel, "_clef_trace_recorder", None)
    if existing is not None:
        if log_dir is not None:
            existing._explicit_log_dir = log_dir
        return existing
    rec = TraceRecorder(tel, log_dir=log_dir)
    tel.subscribe(rec.on_event)
    setattr(tel, "_clef_trace_recorder", rec)
    return rec


def list_runs(log_dir: Path | None = None) -> list[Path]:
    runs_dir = resolve_runs_dir(log_dir)
    files = [p for p in runs_dir.glob("*.jsonl") if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime)
    return files


def resolve_run_file(run_id: str = "last", log_dir: Path | None = None) -> Path | None:
    runs_dir = resolve_runs_dir(log_dir)
    if not run_id or run_id == "last":
        files = list_runs(log_dir)
        return files[-1] if files else None
    exact = runs_dir / f"{_sanitize_run_id(run_id)}.jsonl"
    if exact.exists():
        return exact
    if run_id.endswith(".jsonl") and (runs_dir / run_id).exists():
        return runs_dir / run_id
    matches = [p for p in list_runs(log_dir) if p.stem.startswith(run_id)]
    return matches[-1] if matches else None


def load_run_events(run_id: str = "last", log_dir: Path | None = None) -> tuple[str, list[dict[str, Any]]]:
    path = resolve_run_file(run_id, log_dir=log_dir)
    if path is None or not path.exists():
        return "", []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return path.stem, events


def summarize_run(run_id: str = "last", log_dir: Path | None = None) -> dict[str, Any]:
    resolved_id, events = load_run_events(run_id, log_dir=log_dir)
    if not events:
        return {"run_id": resolved_id or run_id, "found": False, "steps": [], "outcome": "unknown"}

    task_msg = ""
    outcome = "running"
    reason = ""
    error_detail = ""
    block_kind = ""
    evidence = ""
    backend: dict[str, Any] = {}
    last_ready_ms: int | None = None
    ready_samples: list[int] = []
    steps_by_n: dict[int, dict[str, Any]] = {}
    ordered_steps: list[dict[str, Any]] = []
    t_start: float | None = None
    t_end: float | None = None

    for ev in events:
        t_val = ev.get("t")
        if isinstance(t_val, (int, float)):
            if t_start is None:
                t_start = float(t_val)
            t_end = float(t_val)
        kind = ev.get("kind")
        if kind == "backend":
            backend = {
                "system1": ev.get("system1", ""),
                "system2": ev.get("system2", ""),
                "reachable": ev.get("reachable"),
            }
        elif kind == "task":
            phase = ev.get("phase")
            msg = str(ev.get("msg", ""))
            if phase == "start" or (not task_msg and phase != "end"):
                task_msg = msg
            if phase == "end" or ev.get("outcome"):
                raw_out = str(ev.get("outcome") or msg or "done")
                reason = str(ev.get("reason") or "")
                outcome = "awaiting_input" if reason == "awaiting_input" else raw_out
                if ev.get("error") and not error_detail:
                    error_detail = str(ev.get("error"))
                if ev.get("block_kind") and not block_kind:
                    block_kind = str(ev.get("block_kind"))
            elif msg.lower().startswith(("complete", "stopped", "failed")):
                outcome = msg
        elif kind == "blocked":
            block_kind = str(ev.get("block_kind") or block_kind)
            error_detail = str(ev.get("msg") or error_detail)
        elif kind == "error":
            error_detail = str(ev.get("msg") or error_detail)
            if ev.get("block_kind"):
                block_kind = str(ev.get("block_kind"))
        elif kind == "ready":
            ms = ev.get("elapsed_ms")
            if isinstance(ms, (int, float)):
                last_ready_ms = int(ms)
                ready_samples.append(int(ms))
        elif kind == "step":
            n = int(ev.get("n") or (len(ordered_steps) + 1))
            row = {
                "step": n,
                "action": str(ev.get("action") or ""),
                "target": str(ev.get("target") or ""),
                "el_id": ev.get("el_id"),
                "bbox": ev.get("bbox"),
                "effect": "-",
                "ok": None,
                "settle_ms": None,
                "ready_ms": last_ready_ms,
                "conf": ev.get("confidence"),
                "via": str(ev.get("via") or ""),
            }
            steps_by_n[n] = row
            ordered_steps.append(row)
        elif kind == "result":
            n = int(ev.get("n") or 0)
            row = steps_by_n.get(n) or (ordered_steps[-1] if ordered_steps else None)
            if row is not None:
                row["ok"] = bool(ev.get("ok", False))
                eff = ev.get("effect")
                if not eff:
                    eff = "ok" if row["ok"] else "none"
                row["effect"] = str(eff)
                if ev.get("settle_ms") is not None:
                    row["settle_ms"] = ev.get("settle_ms")
        elif kind == "verify":
            evidence = str(ev.get("evidence") or ev.get("msg") or "")
        elif kind == "ask" and ev.get("awaiting_input"):
            if outcome == "running":
                outcome = "awaiting_input"
                reason = str(ev.get("prompt") or ev.get("ask_kind") or "")

    elapsed_s = round(max(0.0, (t_end - t_start)), 2) if (t_start is not None and t_end is not None) else 0.0
    out_summary: dict[str, Any] = {
        "run_id": resolved_id,
        "found": True,
        "task": task_msg,
        "outcome": outcome,
        "reason": reason,
        "error": error_detail,
        "evidence": evidence,
        "backend": backend,
        "elapsed_s": elapsed_s,
        "ready_avg_ms": round(sum(ready_samples) / len(ready_samples), 1) if ready_samples else 0.0,
        "ready_max_ms": max(ready_samples) if ready_samples else 0,
        "steps": ordered_steps,
        "event_count": len(events),
    }
    if block_kind:
        out_summary["block_kind"] = block_kind
    return out_summary


def _render_rich(summary: dict[str, Any], *, summary_only: bool = False, console: Any = None) -> None:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    con = console or Console()
    if not summary.get("found"):
        con.print(f"[red]No trace found for run '{summary.get('run_id')}' in {resolve_runs_dir()}.[/red]")
        return

    outcome = str(summary.get("outcome") or "unknown")
    out_low = outcome.lower()
    if "success" in out_low or "complete" in out_low:
        out_style = "bold green"
    elif "awaiting" in out_low or "hold" in out_low:
        out_style = "bold yellow"
    elif "fail" in out_low or "stop" in out_low or "error" in out_low:
        out_style = "bold red"
    else:
        out_style = "bold cyan"

    backend = summary.get("backend") or {}
    b_str = ""
    if backend.get("system1") or backend.get("system2"):
        b_str = f"  |  S1={backend.get('system1') or '-'}  S2={backend.get('system2') or '-'}"

    hdr_lines = [
        f"[bold]Run:[/bold] {summary['run_id']}  |  [bold]Outcome:[/bold] [{out_style}]{outcome}[/{out_style}]"
        f"  |  [bold]Steps:[/bold] {len(summary['steps'])}  |  [bold]Elapsed:[/bold] {summary['elapsed_s']:.2f}s{b_str}"
    ]
    if summary.get("task"):
        hdr_lines.append(f"[bold]Task:[/bold] {summary['task']}")
    if summary.get("reason"):
        hdr_lines.append(f"[bold]Reason:[/bold] {summary['reason']}")
    if summary.get("error"):
        hdr_lines.append(f"[bold]Error:[/bold] {str(summary['error'])[:240]}")
    if summary.get("evidence"):
        hdr_lines.append(f"[bold]Evidence:[/bold] {summary['evidence'][:240]}")
    hdr_lines.append(
        f"[dim]Readiness avg={summary['ready_avg_ms']}ms max={summary['ready_max_ms']}ms  |  events={summary['event_count']}[/dim]"
    )
    con.print(Panel("\n".join(hdr_lines), title="based-clef // run trace", border_style="cyan"))

    if summary_only:
        return

    tbl = Table(show_header=True, header_style="bold bright_cyan", expand=True)
    tbl.add_column("step", width=6, justify="right")
    tbl.add_column("action", width=10)
    tbl.add_column("target", ratio=1)
    tbl.add_column("effect", width=12)
    tbl.add_column("ready_ms", width=10, justify="right")
    tbl.add_column("conf", width=8, justify="right")
    tbl.add_column("via", width=14)

    for row in summary["steps"]:
        eff = str(row.get("effect") or "-")
        if row.get("ok") is True:
            eff_cell = f"[green]{eff}[/green]"
        elif row.get("ok") is False:
            eff_cell = f"[yellow]{eff}[/yellow]"
        else:
            eff_cell = eff
        ready_cell = "-" if row.get("ready_ms") is None else str(row["ready_ms"])
        conf = row.get("conf")
        conf_cell = "-" if conf is None else f"{float(conf):.2f}"
        tbl.add_row(
            str(row.get("step", "")),
            str(row.get("action", "")).upper(),
            str(row.get("target", ""))[:80],
            eff_cell,
            ready_cell,
            conf_cell,
            str(row.get("via", "")),
        )

    con.print(tbl)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="da trace", description="Inspect Based Clef structured per-run traces.")
    parser.add_argument("run_id", nargs="?", default="last", help="Run ID or 'last' (default: last)")
    parser.add_argument("--follow", "-f", action="store_true", help="Follow live trace updates until task ends")
    parser.add_argument("--summary", "-s", action="store_true", help="Show run outcome summary without step table")
    parser.add_argument("--json", action="store_true", help="Emit summarized run JSON")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if args.json:
        summary = summarize_run(args.run_id)
        print(json.dumps(summary, indent=2, default=str))
        return 0 if summary.get("found") else 1

    if not args.follow:
        summary = summarize_run(args.run_id)
        _render_rich(summary, summary_only=args.summary)
        return 0 if summary.get("found") else 1

    from rich.console import Console

    con = Console()
    path = resolve_run_file(args.run_id)
    if path is None:
        con.print(f"[red]No trace found for '{args.run_id}' in {resolve_runs_dir()}.[/red]")
        return 1

    offset = 0
    try:
        while True:
            text = path.read_text(encoding="utf-8", errors="replace")
            if len(text) > offset:
                chunk = text[offset:]
                offset = len(text)
                for line in chunk.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    k = ev.get("kind", "")
                    msg = ev.get("msg", "")
                    con.print(f"[cyan]{k:>10}[/cyan]  {msg}")
                    if k == "task" and (
                        ev.get("phase") == "end"
                        or str(msg).lower().startswith(("complete", "stopped", "failed"))
                    ):
                        _render_rich(summarize_run(path.stem), summary_only=args.summary, console=con)
                        return 0
            time.sleep(0.2)
    except KeyboardInterrupt:
        _render_rich(summarize_run(path.stem), summary_only=args.summary, console=con)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
