"""Element highlight and status banner for the X11 desktop driver.

Renders four thin always-on-top click-through bars around the active element, an action label pill,
and an optional full-width completion/hold banner driven by §4 Telemetry events. Must run on Tk thread.
"""
from __future__ import annotations

import time
import tkinter as tk


class Highlight:
    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self.bars: list[tk.Toplevel] = []
        self.label_win: tk.Toplevel | None = None
        self.label_widget: tk.Label | None = None
        self.banner_win: tk.Toplevel | None = None
        self.banner_widget: tk.Label | None = None
        self.t0 = 0.0
        self.decay = 0.0
        self.job: str | None = None
        self.banner_job: str | None = None

    def _make(self) -> None:
        if self.bars:
            return
        for _ in range(4):
            w = tk.Toplevel(self.root)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.withdraw()
            self.bars.append(w)
        lw = tk.Toplevel(self.root)
        lw.overrideredirect(True)
        lw.attributes("-topmost", True)
        lw.withdraw()
        lbl = tk.Label(
            lw,
            text="",
            bg="#ff33cc",
            fg="#090d16",
            font=("monospace", 9, "bold"),
            padx=6,
            pady=2,
        )
        lbl.pack()
        self.label_win = lw
        self.label_widget = lbl

    def _make_banner(self) -> None:
        if self.banner_win is not None:
            return
        bw = tk.Toplevel(self.root)
        bw.overrideredirect(True)
        bw.attributes("-topmost", True)
        bw.withdraw()
        bl = tk.Label(
            bw,
            text="",
            bg="#065f46",
            fg="#f8fafc",
            font=("monospace", 10, "bold"),
            padx=16,
            pady=8,
            anchor="center",
        )
        bl.pack(fill="both", expand=True)
        self.banner_win = bw
        self.banner_widget = bl

    def show(
        self,
        bbox: tuple[int, int, int, int],
        color: str,
        thickness: int,
        decay: float,
        label: str = "",
    ) -> None:
        self.hide()
        if decay <= 0:
            return
        self._make()
        pad, t = 3, max(1, int(thickness))
        x, y, w, h = bbox[0] - pad, bbox[1] - pad, max(8, bbox[2] + 2 * pad), max(8, bbox[3] + 2 * pad)
        for bar, (rx, ry, rw, rh) in zip(
            self.bars,
            ((x, y, w, t), (x, y + h - t, w, t), (x, y, t, h), (x + w - t, y, t, h)),
        ):
            bar.configure(bg=color)
            bar.geometry(f"{rw}x{rh}+{rx}+{ry}")
            bar.attributes("-alpha", 1.0)
            bar.deiconify()

        if label and self.label_win is not None and self.label_widget is not None:
            self.label_widget.configure(text=label[:56], bg=color)
            self.label_win.update_idletasks()
            ly = max(4, y - 26) if y >= 30 else (y + h + 4)
            lx = max(4, x)
            self.label_win.geometry(f"+{lx}+{ly}")
            self.label_win.attributes("-alpha", 1.0)
            self.label_win.deiconify()

        self.t0, self.decay = time.time(), decay
        self._fade()

    def _fade(self) -> None:
        a = 1.0 - (time.time() - self.t0) / self.decay
        if a <= 0:
            self.hide()
            return
        for b in self.bars:
            b.attributes("-alpha", a)
        if self.label_win is not None:
            self.label_win.attributes("-alpha", a)
        self.job = self.root.after(40, self._fade)

    def show_banner(self, text: str, kind: str = "success", duration: float = 4.0) -> None:
        self.hide_banner()
        if not text:
            return
        self._make_banner()
        assert self.banner_win is not None and self.banner_widget is not None
        palette = {
            "success": "#065f46",
            "hold": "#92400e",
            "error": "#7f1d1d",
        }
        bg = palette.get(kind, "#1e293b")
        self.banner_widget.configure(text=text[:180], bg=bg)
        sw = max(640, int(self.root.winfo_screenwidth()))
        sh = max(480, int(self.root.winfo_screenheight()))
        bh = 40
        self.banner_win.geometry(f"{sw}x{bh}+0+{sh - bh}")
        self.banner_win.attributes("-alpha", 0.94)
        self.banner_win.deiconify()
        if duration > 0:
            self.banner_job = self.root.after(int(duration * 1000), self.hide_banner)

    def hide_banner(self) -> None:
        if self.banner_job:
            self.root.after_cancel(self.banner_job)
            self.banner_job = None
        if self.banner_win is not None:
            self.banner_win.withdraw()

    def hide(self) -> None:
        if self.job:
            self.root.after_cancel(self.job)
            self.job = None
        for b in self.bars:
            b.withdraw()
        if self.label_win is not None:
            self.label_win.withdraw()
