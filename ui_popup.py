from collections.abc import Callable
from contextlib import contextmanager
from ctypes import WinDLL, byref, c_long
from ctypes import wintypes as w
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
from queue import SimpleQueue
from threading import Thread
import tkinter as tk
from tkinter import ttk
from typing import Literal

from PIL import Image, ImageDraw, ImageTk
import pystray

from config import JournalSettings
from journal import (FocusState, TodoItem, append_focus_step, append_todo, apply_focus_analysis, complete_focus,
                     complete_todo, defer_focus, drop_focus, read_focus_state, set_focus, toggle_focus_step,
                     toggle_focus_step_waiting, toggle_todo_lightweight)
from ledger import amount_text
from llm_client import FocusAnalysis, Grade, Question
from screen_capture import native


log = logging.getLogger(__name__)
BrowseAction = Literal["continue", "finish", "mute", "dismiss"]
LongAwayAction = Literal["review", "fallback", "dismiss"]
PanelAction = tuple[str | Callable[[], str], Callable[[], None]]
FocusDecision = Literal["adopt", "defer", "drop"]
TITLE = "工作记账助手"
PANEL_BG, PANEL_GREEN, PANEL_MUTED, PANEL_CARD = "#f4f8f6", "#174b41", "#4b655b", "#ffffff"
PANEL_INK = "#132621"
PANEL_GREEN_HOVER = "#205f52"
PANEL_TINT = "#e9f2ee"
PANEL_TINT_HOVER = "#d8e9e1"
PANEL_BORDER = "#d4e3dc"
PANEL_BORDER_STRONG = "#95b9ac"
PANEL_SUBTITLE = "#d0e7dd"
PANEL_ERROR = "#a13525"
PANEL_FONT = ("Microsoft YaHei UI", 10)
FOCUS_COLORS = {"现在做": PANEL_GREEN, "建议延后": "#78602d", "可砍掉": PANEL_ERROR}
FOCUS_WRITE_ERROR = "焦点已变化，或笔记写入失败。"
SPI_GETWORKAREA = 0x0030
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SW_SHOWNOACTIVATE = 4
GA_ROOT = 2
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040


@dataclass(frozen=True)
class FocusRefinement:
    feedback: str
    kept_steps: tuple[str, ...]
    discarded_steps: tuple[str, ...]


@dataclass
class _FocusRow:
    frame: tk.Frame
    entry: tk.Entry
    kept: bool = True


def _show_noactivate_topmost(window: tk.Toplevel) -> None:
    window.update_idletasks()
    try:
        user = WinDLL("user32", use_last_error=True)
        get_ancestor = native(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        get_long = native(user, "GetWindowLongW", c_long, w.HWND, w.INT)
        set_long = native(user, "SetWindowLongW", c_long, w.HWND, w.INT, c_long)
        set_pos = native(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND, w.INT, w.INT, w.INT, w.INT, w.UINT)
        show_window = native(user, "ShowWindow", w.BOOL, w.HWND, w.INT)
        hwnd = get_ancestor(window.winfo_id(), GA_ROOT) or window.winfo_id()
        ex_style = get_long(hwnd, GWL_EXSTYLE)
        set_long(hwnd, GWL_EXSTYLE, ex_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST)
        set_pos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW)
        show_window(hwnd, SW_SHOWNOACTIVATE)
    except OSError:
        window.attributes("-topmost", True)
        window.deiconify()


def _bind_anchor_drag(window: tk.Toplevel, *widgets: tk.Widget) -> None:
    origin = (0, 0)

    def start(event) -> None:
        nonlocal origin
        origin = (event.x_root - window.winfo_x(), event.y_root - window.winfo_y())

    def drag(event) -> None:
        x, y = max(0, event.x_root - origin[0]), max(0, event.y_root - origin[1])
        window.geometry(f"+{x}+{y}")

    for widget in widgets:
        widget.bind("<ButtonPress-1>", start)
        widget.bind("<B1-Motion>", drag)


def _app_icon_image() -> Image.Image:
    canvas = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    painter = ImageDraw.Draw(canvas)
    painter.rounded_rectangle((8, 8, 119, 119), radius=26, fill=PANEL_GREEN)
    painter.line([(34, 66), (54, 86), (94, 42)], fill=PANEL_CARD, width=12, joint="curve")
    return canvas.resize((64, 64), Image.Resampling.LANCZOS)


def _bind_hover(widget: tk.Widget, *, bg: str, hover_bg: str, fg: str | None = None,
                hover_fg: str | None = None, border: str | None = None, hover_border: str | None = None,
                shell: tk.Frame | None = None, active: Callable[[], bool] | None = None) -> None:
    def apply(entering: bool) -> None:
        if str(widget.cget("state")) == "disabled":
            return
        if active is not None and active():
            return
        opts: dict[str, str] = {"bg": hover_bg if entering else bg}
        if fg is not None and hover_fg is not None:
            opts["fg"] = hover_fg if entering else fg
        if border is not None and hover_border is not None:
            current_border = hover_border if entering else border
            opts["highlightbackground"] = current_border
            if shell is not None:
                shell.configure(bg=current_border)
        widget.configure(**opts)

    widget.bind("<Enter>", lambda _e: apply(True), add="+")
    widget.bind("<Leave>", lambda _e: apply(False), add="+")


def _framed_button(parent: tk.Widget, text: str, command: Callable[[], None], *, bg: str = PANEL_CARD,
                   fg: str = PANEL_GREEN, hover_bg: str = PANEL_TINT, hover_fg: str | None = None,
                   active_bg: str = PANEL_TINT_HOVER, border: str = PANEL_BORDER,
                   hover_border: str = PANEL_BORDER_STRONG, font=PANEL_FONT, padx: int = 12, pady: int = 6,
                   anchor: str = "center", justify: str = "center", wraplength: int = 0,
                   active: Callable[[], bool] | None = None) -> tuple[tk.Frame, tk.Button]:
    shell = tk.Frame(parent, bg=border, padx=1, pady=1)
    effective_hover_fg = fg if hover_fg is None else hover_fg
    btn = tk.Button(
        shell,
        text=text,
        command=command,
        bg=bg,
        fg=fg,
        activebackground=active_bg,
        activeforeground=effective_hover_fg,
        disabledforeground=PANEL_MUTED,
        font=font,
        anchor=anchor,
        justify=justify,
        wraplength=wraplength,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        highlightbackground=border,
        padx=padx,
        pady=pady,
        takefocus=True,
        cursor="hand2",
    )
    btn.pack(fill="both", expand=True)
    _bind_hover(btn, bg=bg, hover_bg=hover_bg, fg=fg, hover_fg=effective_hover_fg,
                border=border, hover_border=hover_border, shell=shell, active=active)
    return shell, btn


def _dialog_button(parent: tk.Frame, text: str, command: Callable[[], None], *, primary: bool = False,
                   subtle: bool = False, bold: bool = False, padx: int = 12, pady: int = 6) -> tk.Button:
    if primary:
        bg, fg, hover_bg, active_bg = PANEL_GREEN, PANEL_CARD, PANEL_GREEN_HOVER, "#133d35"
        hover_fg, border, hover_border = PANEL_CARD, PANEL_GREEN, PANEL_GREEN_HOVER
    elif subtle:
        bg, fg, hover_bg, active_bg = PANEL_BG, PANEL_MUTED, PANEL_TINT, PANEL_TINT_HOVER
        hover_fg, border, hover_border = PANEL_GREEN, PANEL_BG, PANEL_BORDER
    else:
        bg, fg, hover_bg, active_bg = PANEL_CARD, PANEL_GREEN, PANEL_TINT, PANEL_TINT_HOVER
        hover_fg, border, hover_border = PANEL_GREEN, PANEL_BORDER, PANEL_BORDER_STRONG
    font = (PANEL_FONT[0], PANEL_FONT[1], "bold") if bold else PANEL_FONT
    widget = tk.Button(parent, text=text, command=command, bg=bg, fg=fg, font=font,
                       activebackground=active_bg, activeforeground=hover_fg,
                       disabledforeground=PANEL_MUTED, relief="flat", padx=padx, pady=pady, takefocus=True,
                       highlightthickness=1, highlightbackground=border, highlightcolor=PANEL_GREEN, cursor="hand2")
    _bind_hover(widget, bg=bg, hover_bg=hover_bg, fg=fg, hover_fg=hover_fg, border=border, hover_border=hover_border)
    return widget


def _text_box(parent: tk.Widget, *, height: int = 4, width: int = 40, font=PANEL_FONT,
              undo: bool = True) -> tuple[tk.Frame, tk.Text]:
    shell = tk.Frame(parent, bg=PANEL_BORDER, padx=1, pady=1)
    editor = tk.Text(shell, height=height, width=width, wrap="word", font=font, bg=PANEL_CARD, fg=PANEL_INK,
                     insertbackground=PANEL_GREEN, selectbackground="#cce3d9", selectforeground=PANEL_INK,
                     padx=10, pady=8, relief="flat", borderwidth=0, highlightthickness=0, undo=undo)
    editor.pack(fill="both", expand=True)
    editor.bind("<FocusIn>", lambda _e: shell.configure(bg=PANEL_GREEN), add="+")
    editor.bind("<FocusOut>", lambda _e: shell.configure(bg=PANEL_BORDER), add="+")
    return shell, editor


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else f"{text[:limit - 1]}…"


def _is_today(state: FocusState) -> bool:
    return state.when.date() == datetime.now().date()


class Desktop:
    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self._icon_image = _app_icon_image()
        self._window_icon: ImageTk.PhotoImage | None = None
        try:
            self._window_icon = ImageTk.PhotoImage(self._icon_image, master=self.root)
            self.root.iconphoto(True, self._window_icon)
        except tk.TclError:
            self._window_icon = None
        style = ttk.Style(self.root)
        style.configure("WorkLedger.Horizontal.TProgressbar", troughcolor="#dde9e4", background=PANEL_GREEN,
                        bordercolor="#dde9e4", lightcolor=PANEL_GREEN, darkcolor=PANEL_GREEN)
        self.activate_window: Callable[[int], bool] | None = None
        self.icon: pystray.Icon | None = None
        self.modal = False
        self._panel_window: tk.Toplevel | None = None
        self._panel_focus_timer: str | None = None
        self._panel_refresh_timer: str | None = None
        self._quiz_window: tk.Toplevel | None = None
        self._browse_window: tk.Toplevel | None = None
        self._long_away_window: tk.Toplevel | None = None
        self._quiz_mode: str = ""
        self._busy_timer: str | None = None
        self._busy_bar: ttk.Progressbar | None = None
        self._anchor_window: tk.Toplevel | None = None
        self._anchor_timer: str | None = None
        self._anchor_status_var: tk.StringVar | None = None
        self._anchor_status_label: tk.Label | None = None
        self.on_anchor_closed: Callable[[], None] | None = None
        self._gap_window: tk.Toplevel | None = None
        self._gap_position: tuple[int, int] | None = None
        self._gap_signature: tuple[str, tuple[str, ...], str, tuple[str, ...]] | None = None
        self._gap_snoozed = False
        self._gap_actions: list[tuple[str, Callable[[], None]]] = []

    def start_tray(self, commands, enqueue, *, request_panel: Callable[[], None], ready: Callable[[], None]) -> None:
        def wrap(fn):
            return lambda icon, menu: enqueue(fn)

        def setup(icon):
            icon.visible = True
            enqueue(ready)

        def build_item(entry):
            if entry is None:
                return pystray.Menu.SEPARATOR
            visible = True
            if len(entry) == 3:
                label, action, visible = entry
            else:
                label, action = entry
            if isinstance(action, list):
                return pystray.MenuItem(label, pystray.Menu(*(build_item(child) for child in action)), visible=visible)
            return pystray.MenuItem(label, wrap(action), visible=visible)

        menu = pystray.Menu(pystray.MenuItem("打开快捷面板", request_panel, default=True),
                            pystray.Menu.SEPARATOR, *(build_item(entry) for entry in commands))
        self.icon = pystray.Icon("work-ledger", self._icon_image, TITLE, menu)
        Thread(target=self.icon.run, args=(setup,), name="tray", daemon=True).start()

    def status(self, text: str) -> None:
        if self.icon:
            self.icon.title = f"工作记账 · {text}"[:63]

    def refresh_menu(self) -> None:
        if self.icon:
            self.icon.update_menu()

    def notify(self, title: str, message: str) -> None:
        log.info("%s | %s", title, message.replace("\n", "  "))
        if self.icon and self.icon.visible:
            self.icon.notify(message, title)

    @contextmanager
    def _modal_dialog(self, title: str, *, body_bg: str = PANEL_CARD, keep_panel: bool = False,
                      min_width: int = 440):
        if not keep_panel:
            self.close_panel()
        window = tk.Toplevel(self.root)
        window.withdraw()
        self.modal = True
        try:
            window.title(title)
            window.resizable(False, False)
            window.attributes("-topmost", True)
            wrap = min(round(min_width * window.winfo_fpixels("1i") / 96), window.winfo_screenwidth() - 112)
            panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
            panel.pack(fill="both", expand=True)
            header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=9)
            header.pack(fill="x")
            tk.Label(header, text=title, bg=PANEL_GREEN, fg=PANEL_CARD, font=(PANEL_FONT[0], 11, "bold"),
                     wraplength=wrap, justify="left", anchor="w").pack(fill="x")

            viewport = tk.Frame(panel, bg=body_bg)
            footer = tk.Frame(panel, bg=PANEL_BG)
            footer.pack(side="bottom", fill="x", pady=(10, 0))
            viewport.pack(fill="both", expand=True, pady=(10, 0))
            canvas = tk.Canvas(viewport, bg=body_bg, width=1, height=1, highlightthickness=0, takefocus=False)
            canvas.pack(side="left", fill="both", expand=True)
            body = tk.Frame(canvas, bg=body_bg)
            body_id = canvas.create_window(0, 0, window=body, anchor="nw")
            canvas.bind("<Configure>", lambda event: canvas.itemconfigure(body_id, width=event.width))
            yield window, header, body, footer, wrap
        finally:
            self.modal = False
            if window.winfo_exists():
                window.destroy()

    def _wait_dialog(self, window: tk.Toplevel, body: tk.Frame, focus: tk.Widget, submit: Callable[[], None], *,
                     min_body_width: int = 1, max_body_height: int | None = None,
                     dynamic_height: bool = False) -> None:
        window.bind("<Return>", lambda _event: submit())
        window.bind("<Escape>", lambda _event: window.destroy())
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        window.update_idletasks()

        user = WinDLL("user32")
        work = w.RECT(0, 0, window.winfo_screenwidth(), window.winfo_screenheight())
        native(user, "SystemParametersInfoW", w.BOOL, w.UINT, w.UINT, w.LPRECT, w.UINT)(SPI_GETWORKAREA, 0, byref(work), 0)
        get_bounds = native(user, "GetWindowRect", w.BOOL, w.HWND, w.LPRECT)
        hwnd = int(window.frame(), 0)
        bounds = w.RECT()
        get_bounds(hwnd, byref(bounds))

        canvas = body.master
        width = max(body.winfo_reqwidth(), min_body_width)
        available_height = work.bottom - work.top - (bounds.bottom - bounds.top) + canvas.winfo_reqheight()
        height_limit = available_height if max_body_height is None else min(
            available_height, round(max_body_height * window.winfo_fpixels("1i") / 96)
        )
        scrollbar: ttk.Scrollbar | None = None
        scroll_state = [0, 0]

        def sync_scroll(_event=None) -> None:
            nonlocal scrollbar
            req_height = max(1, body.winfo_reqheight())
            visible = max(1, min(req_height, height_limit))
            if scroll_state == [req_height, visible]:
                return
            scroll_state[:] = [req_height, visible]
            canvas.configure(width=width, height=visible, scrollregion=(0, 0, width, req_height))
            if visible < req_height:
                if scrollbar is None:
                    scrollbar = ttk.Scrollbar(canvas.master, orient="vertical", command=canvas.yview, takefocus=False)
                    canvas.configure(yscrollcommand=scrollbar.set)
                if not scrollbar.winfo_ismapped():
                    scrollbar.pack(side="right", fill="y")
            else:
                if scrollbar is not None and scrollbar.winfo_ismapped():
                    scrollbar.pack_forget()
                canvas.yview_moveto(0)

        sync_scroll()
        if dynamic_height or scroll_state[1] < scroll_state[0]:
            def on_wheel(event) -> None:
                if canvas.winfo_height() < body.winfo_reqheight():
                    canvas.yview_scroll(int(-event.delta / 120), "units")

            def reveal_focus(event) -> None:
                widget = event.widget
                total_height = body.winfo_reqheight()
                if total_height > canvas.winfo_height() and str(widget).startswith(f"{body}."):
                    top = widget.winfo_rooty() - canvas.winfo_rooty()
                    bottom = top + widget.winfo_height()
                    shift = min(0, top) or max(0, bottom - canvas.winfo_height())
                    if shift:
                        canvas.yview_moveto((canvas.canvasy(0) + shift) / total_height)

            window.bind("<MouseWheel>", on_wheel)
            window.bind("<FocusIn>", reveal_focus)
        if dynamic_height:
            body.bind("<Configure>", sync_scroll)

        window.update_idletasks()
        get_bounds(hwnd, byref(bounds))
        x = (work.left + work.right - (bounds.right - bounds.left)) // 2
        y = (work.top + work.bottom - (bounds.bottom - bounds.top)) // 2
        window.geometry(f"+{x}+{y}")
        window.update_idletasks()
        window.deiconify()
        window.update_idletasks()
        window.lift()
        if self.activate_window is not None:
            self.activate_window(window.winfo_id())
        window.grab_set()
        focus.focus_force()
        window.wait_window()

    def info(self, title: str, message: str) -> None:
        with self._modal_dialog(title) as (window, _, body, footer, wrap):
            tk.Label(body, text=message, bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT, wraplength=wrap,
                     anchor="w", justify="left", padx=12, pady=10).pack(fill="x")
            close = _dialog_button(footer, "关闭", window.destroy, primary=True)
            close.pack(side="right")
            self._wait_dialog(window, body, close, window.destroy, max_body_height=260)

    def ask(self, title: str, prompt: str) -> str | None:
        result = None
        with self._modal_dialog(title) as (window, _, body, footer, wrap):
            body.configure(padx=12, pady=10)
            tk.Label(body, text=prompt, bg=PANEL_CARD, fg=PANEL_MUTED, font=PANEL_FONT,
                     wraplength=wrap, anchor="w", justify="left").pack(fill="x", pady=(0, 6))
            entry = ttk.Entry(body, width=32, font=(PANEL_FONT[0], 12))
            entry.pack(fill="x", ipady=5)

            def submit() -> None:
                nonlocal result
                result = entry.get()
                window.destroy()

            _dialog_button(footer, "确定", submit, primary=True).pack(side="right")
            _dialog_button(footer, "取消", window.destroy).pack(side="right", padx=(0, 8))
            self._wait_dialog(window, body, entry, submit)
        return result

    def redeem_dialog(self, title: str, balance_cents: int, unit: str,
                      presets: list[tuple[str, Decimal]], *, allow_overdraft: bool = False,
                      is_bonus: bool = False, default_note: str = "",
                      minutes_rate: Decimal | None = None) -> tuple[str, str] | None:
        result = None
        with self._modal_dialog(title, body_bg=PANEL_BG) as (window, header, body, footer, wrap):
            balance = Decimal(balance_cents) / 100
            balance_color = "#ffb8ac" if balance_cents < 0 else "#d9efe5"
            suffix = "（待专注补回）" if balance_cents < 0 else ""
            tk.Label(header, text=f"当前余额：{balance:.2f} {unit}{suffix}", bg=PANEL_GREEN,
                     fg=balance_color, font=PANEL_FONT, anchor="w").pack(fill="x")
            description = (
                "记录锻炼、白天守门等正向奖励加分，直接计入可用余额。" if is_bonus
                else "PC 外刷视频/娱乐超出每日免费额度可在此补扣（建议单日封顶 40 积分），允许余额暂时为负。" if allow_overdraft
                else "兑换金额需在可用余额内。"
            )
            tk.Label(body, text=description, bg=PANEL_BG, fg=PANEL_MUTED, font=PANEL_FONT,
                     wraplength=wrap, justify="left").pack(anchor="w", pady=(0, 10))

            amount_var = tk.StringVar()
            note_var = tk.StringVar(value=default_note)
            feedback = tk.Label(footer, bg=PANEL_BG, fg="#a13525", font=PANEL_FONT, anchor="w", height=1)
            feedback.pack(fill="x", pady=(0, 6))

            def validate_and_close(raw_amount: str, raw_note: str) -> None:
                nonlocal result
                invalid_amount = f"请输入正数 {unit}（最多两位小数）。"
                try:
                    value = Decimal(raw_amount.strip())
                    rounded = value.quantize(Decimal("0.01"))
                except InvalidOperation:
                    feedback.configure(text=invalid_amount)
                    return
                if not value.is_finite() or value <= 0 or rounded != value:
                    feedback.configure(text=invalid_amount)
                    return
                cents = int(value * 100)
                if not is_bonus and not allow_overdraft and cents > balance_cents:
                    feedback.configure(text=f"余额不足，当前可用 {balance:.2f} {unit}。")
                    return
                result = (f"{rounded:f}", raw_note.strip())
                window.destroy()

            if presets:
                section_title = (
                    "快捷加分（点击直接入账）" if is_bonus
                    else "按超时时长一键补扣" if allow_overdraft
                    else "快捷兑换（点击直接扣减）"
                )
                tk.Label(body, text=section_title, bg=PANEL_BG, fg=PANEL_MUTED, font=PANEL_FONT).pack(anchor="w", pady=(2, 6))
                for name, cost in presets:
                    cost_cents = int(cost * 100)
                    affordable = is_bonus or allow_overdraft or cost_cents <= balance_cents
                    label = f"{name}  ·  {'+' if is_bonus else ''}{cost:g} {unit}"
                    button = _dialog_button(body, label, lambda c=cost, n=name: validate_and_close(f"{c:f}", n))
                    button.configure(anchor="w", justify="left", wraplength=wrap - 20)
                    if not affordable:
                        shortfall = Decimal(cost_cents - balance_cents) / 100
                        button.configure(text=f"{label}（差 {shortfall:.2f}）", state="disabled", takefocus=False, cursor="")
                    button.pack(fill="x", pady=(0, 5))
                ttk.Separator(body, orient="horizontal").pack(fill="x", pady=(8, 10))

            custom_title = "自定义加分" if is_bonus else "自定义补扣" if allow_overdraft else "自定义兑换"
            tk.Label(body, text=custom_title, bg=PANEL_BG, fg=PANEL_MUTED, font=PANEL_FONT).pack(anchor="w", pady=(0, 6))
            form = tk.Frame(body, bg=PANEL_CARD, padx=12, pady=6)
            form.pack(fill="x")
            form.columnconfigure(1, weight=1)
            min_entry = None

            if not is_bonus and allow_overdraft and minutes_rate is not None and minutes_rate > 0:
                minutes_var = tk.StringVar()
                tk.Label(form, text="超刷分钟：", bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT).grid(
                    row=0, column=0, sticky="w", pady=4, padx=(0, 8))
                min_entry = ttk.Entry(form, textvariable=minutes_var, width=16, font=PANEL_FONT)
                min_entry.grid(row=0, column=1, sticky="ew", pady=4, ipady=3)
                tk.Label(form, text=f"（{minutes_rate:g} {unit}/小时）", bg=PANEL_CARD, fg=PANEL_MUTED, font=PANEL_FONT).grid(
                    row=0, column=2, sticky="w", padx=(6, 0))

                def on_minutes(*_):
                    try:
                        mins = Decimal(minutes_var.get().strip())
                        if not mins.is_finite() or mins <= 0:
                            return
                        calc = (mins * minutes_rate / Decimal(60)).quantize(Decimal("0.01"), ROUND_HALF_UP)
                    except InvalidOperation:
                        return
                    if calc > 0:
                        amount_var.set(f"{calc.normalize():f}")
                        note_var.set(f"PC外超刷 {mins:g} 分钟")

                minutes_var.trace_add("write", on_minutes)

            amount_label = f"增加{unit}：" if is_bonus else f"扣减{unit}："
            tk.Label(form, text=amount_label, bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT).grid(
                row=1, column=0, sticky="w", pady=4, padx=(0, 8))
            amount_entry = ttk.Entry(form, textvariable=amount_var, width=24, font=PANEL_FONT)
            amount_entry.grid(row=1, column=1, columnspan=2, sticky="ew", pady=4, ipady=3)

            tk.Label(form, text="说明备注：", bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT).grid(
                row=2, column=0, sticky="w", pady=4, padx=(0, 8))
            ttk.Entry(form, textvariable=note_var, width=24, font=PANEL_FONT).grid(
                row=2, column=1, columnspan=2, sticky="ew", pady=4, ipady=3)

            def submit() -> None:
                validate_and_close(amount_var.get(), note_var.get())

            action_text = "确认加分" if is_bonus else "确认补扣" if allow_overdraft else "确认兑换"
            _dialog_button(footer, action_text, submit, primary=True).pack(side="right")
            _dialog_button(footer, "取消", window.destroy).pack(side="right", padx=(0, 8))
            self._wait_dialog(window, body, min_entry or amount_entry, submit, min_body_width=wrap)
        return result

    def close_panel(self) -> bool:
        window = self._panel_window
        if window is None:
            return False
        self._panel_window = None
        for timer in (self._panel_focus_timer, self._panel_refresh_timer):
            if timer is not None:
                window.after_cancel(timer)
        self._panel_focus_timer = self._panel_refresh_timer = None
        window.destroy()
        return True

    def _choose_focus(self, state: FocusState, *, tag_todo: Callable[[TodoItem], None] | None = None) -> TodoItem | None:
        current = state.current
        candidates = [item for item in state.open_todos if item != current]
        if not candidates:
            return None
        chosen = None
        with self._modal_dialog("切换焦点", keep_panel=True) as (window, _, body, _footer, wrap):
            def choose(item: TodoItem) -> None:
                nonlocal chosen
                chosen = item
                window.destroy()

            def tag(item: TodoItem) -> None:
                window.destroy()
                tag_todo(item)

            buttons = []
            for item in candidates:
                row = tk.Frame(body, bg=PANEL_CARD)
                row.pack(fill="x", pady=2)
                if tag_todo is not None:
                    toggle = _dialog_button(row, "取消轻" if item.lightweight else "标为轻",
                                            lambda item=item: tag(item), padx=6, pady=4)
                    toggle.pack(side="right", padx=(4, 0))
                shell, btn = _framed_button(row, item.title, lambda item=item: choose(item), anchor="w", justify="left",
                                            wraplength=wrap - (110 if tag_todo is not None else 28))
                shell.pack(side="left", fill="x", expand=True)
                buttons.append(btn)
                if tag_todo is not None:
                    buttons.append(toggle)

            def submit() -> None:
                button = window.focus_get()
                if button in buttons:
                    button.invoke()

            self._wait_dialog(window, body, buttons[0], submit, min_body_width=wrap, max_body_height=360)
        return chosen

    def _confirm_focus_analysis(
        self, focus: TodoItem, analysis: FocusAnalysis,
        reanalyze: Callable[[FocusRefinement, Callable[[FocusAnalysis | str], None]], None],
    ) -> tuple[FocusDecision, FocusAnalysis, tuple[str, ...]] | None:
        chosen: tuple[FocusDecision, FocusAnalysis, tuple[str, ...]] | None = None
        latest = analysis
        with self._modal_dialog("理一下这件事", keep_panel=True, min_width=540) as (window, _, body, footer, wrap):
            rows: list[_FocusRow] = []
            decisions: dict[FocusDecision, tk.Button] = {}
            pending: str | None = None

            def step_texts(kept: bool) -> tuple[str, ...]:
                texts = (" ".join(item.entry.get().split()) for item in rows if item.kept == kept)
                return tuple(text for text in texts if text)

            def choose(action: FocusDecision) -> None:
                nonlocal chosen
                chosen = (action, latest, step_texts(True) if action == "adopt" else ())
                window.destroy()

            tk.Label(body, text=f"🎯 {focus.title}", fg=PANEL_GREEN, bg=PANEL_CARD,
                     font=(PANEL_FONT[0], PANEL_FONT[1], "bold"), wraplength=wrap - 24,
                     anchor="w", justify="left").pack(fill="x", padx=12, pady=(10, 2))
            verdict = tk.Label(body, bg=PANEL_CARD, font=(PANEL_FONT[0], PANEL_FONT[1], "bold"),
                               wraplength=wrap - 24, anchor="w", justify="left")
            verdict.pack(fill="x", padx=12, pady=2)
            reason = tk.Label(body, fg=PANEL_INK, bg=PANEL_CARD, font=PANEL_FONT,
                              wraplength=wrap - 24, anchor="w", justify="left")
            reason.pack(fill="x", padx=12, pady=(2, 6))
            tk.Frame(body, bg=PANEL_BORDER, height=1).pack(fill="x", padx=12, pady=(4, 6))
            tk.Label(body, text="下一步（点左侧色条或 Ctrl+Space 选/弃 · Alt+↑↓ 调序）", fg=PANEL_MUTED, bg=PANEL_CARD,
                     font=PANEL_FONT, anchor="w").pack(fill="x", padx=12, pady=(0, 4))

            rows_frame = tk.Frame(body, bg=PANEL_CARD)
            rows_frame.pack(fill="x")
            rows_frame.columnconfigure(0, weight=1)
            empty_label = tk.Label(rows_frame, text="暂无子步（采纳时仅写入必要性）", fg=PANEL_MUTED,
                                   bg=PANEL_CARD, font=PANEL_FONT, anchor="w")

            def refresh_rows() -> None:
                if not rows:
                    empty_label.grid(row=0, sticky="ew", padx=12, pady=6)
                    return
                empty_label.grid_remove()
                for index, item in enumerate(rows):
                    item.frame.grid(row=index, column=0, sticky="ew", padx=12, pady=3)
                    item.frame.lift()

            def add_row(initial: str = "", *, focus_entry: bool = False) -> None:
                row = tk.Frame(rows_frame, highlightthickness=1)
                stripe_area = tk.Frame(row, width=12, cursor="hand2")
                stripe_area.pack(side="left", fill="y", padx=(1, 4))
                stripe = tk.Frame(stripe_area, cursor="hand2")
                stripe.place(relx=0.5, rely=0.5, relheight=1, height=-8, width=4, anchor="center")
                tail = tk.Frame(row, width=25)
                tail.pack(side="right", fill="y")
                entry = tk.Entry(row, font=PANEL_FONT, insertbackground=PANEL_GREEN, selectbackground="#cce3d9",
                                 selectforeground=PANEL_INK, relief="flat", borderwidth=0, highlightthickness=0)
                entry.insert(0, initial)
                entry.pack(fill="x", expand=True, pady=4)
                item = _FocusRow(row, entry)
                rows.append(item)

                def remove() -> None:
                    if pending is not None:
                        return
                    index = rows.index(item)
                    focused = window.focus_get() is entry
                    rows.pop(index)
                    row.destroy()
                    refresh_rows()
                    if focused:
                        target = rows[min(index, len(rows) - 1)].entry if rows else add_btn
                        target.focus_set()

                delete = tk.Button(tail, text="×", command=remove, font=PANEL_FONT, fg="#8ba198",
                                   activeforeground=PANEL_ERROR, activebackground=PANEL_TINT, cursor="hand2",
                                   relief="flat", borderwidth=0, highlightthickness=0, takefocus=False)

                def style(focused: bool) -> None:
                    bg = PANEL_CARD if item.kept else PANEL_BG
                    border = (PANEL_GREEN if focused else PANEL_BORDER) if item.kept else "#e6efeb"
                    row.configure(bg=bg, highlightbackground=border, highlightcolor=border)
                    stripe_area.configure(bg=bg)
                    stripe.configure(bg=PANEL_GREEN if item.kept else PANEL_BORDER)
                    tail.configure(bg=bg)
                    delete.configure(bg=bg)
                    entry.configure(bg=bg, readonlybackground=bg, fg=PANEL_INK if item.kept else "#8ba198")

                def toggle(_event) -> str:
                    if pending is None:
                        item.kept = not item.kept
                        style(window.focus_get() is entry)
                    return "break"

                def navigate(delta: int, *, move: bool = False) -> str:
                    index = rows.index(item)
                    target = index + delta
                    if not 0 <= target < len(rows):
                        return "break"
                    if not move:
                        rows[target].entry.focus_set()
                        return "break"
                    if pending is None:
                        rows[index], rows[target] = rows[target], rows[index]
                        refresh_rows()
                    return "break"

                def show_delete(_event) -> None:
                    if pending is None:
                        delete.place(relwidth=1, relheight=1)

                def hide_delete(event) -> None:
                    x = event.x_root - row.winfo_rootx()
                    y = event.y_root - row.winfo_rooty()
                    if not (0 <= x < row.winfo_width() and 0 <= y < row.winfo_height()):
                        delete.place_forget()

                for widget in (row, stripe_area, stripe, tail, entry, delete):
                    widget.bind("<Enter>", show_delete)
                    widget.bind("<Leave>", hide_delete)
                for widget in (stripe_area, stripe):
                    widget.bind("<Button-1>", toggle)
                entry.bind("<Control-space>", toggle)
                entry.bind("<Return>", lambda _event: "break")
                entry.bind("<FocusIn>", lambda _event: style(True))
                entry.bind("<FocusOut>", lambda _event: style(False))
                for key, delta in (("Up", -1), ("Down", 1)):
                    entry.bind(f"<{key}>", lambda _event, delta=delta: navigate(delta))
                    for modifier in ("Alt", "Control"):
                        entry.bind(f"<{modifier}-{key}>", lambda _event, delta=delta: navigate(delta, move=True))
                style(False)
                if focus_entry:
                    refresh_rows()
                    window.update_idletasks()
                    entry.focus_set()

            add_btn = _dialog_button(body, "+ 新增子步", lambda: add_row(focus_entry=True), padx=8, pady=4)
            add_btn.pack(anchor="w", padx=12, pady=6)

            form = tk.Frame(body, bg=PANEL_CARD)
            form.pack(fill="x", padx=12, pady=(2, 10))
            feedback = tk.Entry(form, font=PANEL_FONT, bg=PANEL_BG, fg=PANEL_INK, readonlybackground=PANEL_BG,
                                insertbackground=PANEL_GREEN, relief="flat", highlightthickness=1,
                                highlightbackground=PANEL_BORDER, highlightcolor=PANEL_GREEN, width=1)
            feedback.pack(side="left", fill="both", expand=True, padx=(0, 6), ipadx=5)
            status = tk.Label(body, bg=PANEL_CARD, fg=PANEL_MUTED, font=PANEL_FONT, anchor="w",
                              wraplength=wrap - 24, justify="left")
            placeholder = "补充一句背景或纠偏，如：只有一篇，想找实验切入点"
            showing_hint = False

            def sync_placeholder(focused: bool) -> None:
                nonlocal showing_hint
                if pending is not None:
                    return
                if focused and showing_hint:
                    feedback.delete(0, "end")
                    feedback.configure(fg=PANEL_INK)
                    showing_hint = False
                if not focused and not feedback.get():
                    feedback.insert(0, placeholder)
                    feedback.configure(fg=PANEL_MUTED)
                    showing_hint = True

            def show_status(text: str, *, error: bool = False) -> None:
                status.configure(text=text, fg=PANEL_ERROR if error else PANEL_MUTED)
                if text:
                    status.pack(fill="x", padx=12, pady=(0, 8))
                    return
                status.pack_forget()

            def render_result() -> None:
                verdict.configure(text=latest.verdict_label, fg=FOCUS_COLORS[latest.verdict_label])
                reason.configure(text=latest.reason)
                for item in rows:
                    item.frame.destroy()
                rows.clear()
                for step in latest.steps:
                    add_row(step)
                refresh_rows()
                for button in decisions.values():
                    button.destroy()
                primary = {"do_now": "adopt", "defer": "defer", "drop": "drop"}[latest.verdict]
                for action, label in (("drop", "砍掉"), ("defer", "延后"), ("adopt", "采纳并写入笔记")):
                    button = _dialog_button(footer, label, lambda action=action: choose(action), primary=action == primary)
                    button.pack(side="right", padx=(0, 5))
                    decisions[action] = button

            def set_loading(loading: bool) -> None:
                for button in (refine_btn, decisions["adopt"], add_btn):
                    button.configure(state="disabled" if loading else "normal")
                for editor in (feedback, *(item.entry for item in rows)):
                    editor.configure(state="readonly" if loading else "normal")

            def refine(_event=None) -> str:
                nonlocal pending
                if pending is not None:
                    return "break"
                refinement = FocusRefinement("" if showing_hint else feedback.get().strip(),
                                             step_texts(True), step_texts(False))
                results: SimpleQueue[FocusAnalysis | str] = SimpleQueue()

                # The main action queue waits for this modal to close.
                def receive() -> None:
                    nonlocal pending, latest
                    if results.empty():
                        pending = self.root.after(50, receive)
                        return
                    outcome = results.get_nowait()
                    pending = None
                    set_loading(False)
                    focused = window.focus_get() is feedback
                    if isinstance(outcome, str):
                        sync_placeholder(focused)
                        show_status(outcome, error=True)
                        return
                    latest = outcome
                    sync_placeholder(True)
                    feedback.delete(0, "end")
                    sync_placeholder(focused)
                    show_status("")
                    render_result()

                pending = self.root.after(50, receive)
                set_loading(True)
                show_status("正在重理…")
                reanalyze(refinement, results.put)
                return "break"

            refine_btn = _dialog_button(form, "重理", refine, padx=8, pady=3)
            refine_btn.pack(side="right")
            feedback.bind("<Return>", refine)
            feedback.bind("<FocusIn>", lambda _event: sync_placeholder(True))
            feedback.bind("<FocusOut>", lambda _event: sync_placeholder(False))
            sync_placeholder(False)

            ignore = _dialog_button(footer, "忽略", window.destroy, subtle=True)
            ignore.pack(side="right")
            render_result()

            def submit() -> None:
                focused = window.focus_get()
                if isinstance(focused, tk.Button) and str(focused.cget("state")) != "disabled":
                    focused.invoke()

            try:
                self._wait_dialog(window, body, ignore, submit, min_body_width=wrap, max_body_height=460,
                                  dynamic_height=True)
            finally:
                if pending is not None:
                    self.root.after_cancel(pending)
                rows.clear()
        return chosen

    def toggle_panel(self, primary: tuple[PanelAction, ...], secondary: tuple[PanelAction, ...], *,
                     summary: Callable[[], tuple[str, int, str]], unit: str,
                     enqueue: Callable[[Callable[[], None]], None], todo: Callable[[str], bool] | None,
                     activate: Callable[[int], bool], focus_settings: JournalSettings | None = None,
                     analyze_focus: Callable[
                         [FocusState, Callable[[FocusAnalysis | str], None], FocusRefinement | None], None
                     ] | None = None,
                     sync_focus: Callable[[FocusState, TodoItem | None, bool], TodoItem | None] | None = None) -> None:
        if self.close_panel() or self.modal or self.root.grab_current() is not None:
            return
        if self.quiz_window_visible():
            self.focus_quiz_window()
            return
        if self._long_away_window is not None and self._long_away_window.winfo_exists():
            self.focus_long_away_split()
            return
        if self._browse_window is not None:
            self.focus_browse_guard()
            return

        initial_status = summary()
        window = tk.Toplevel(self.root)
        self._panel_window = window
        window.withdraw()
        window.title("快捷面板")
        window.resizable(False, False)
        window.attributes("-topmost", True)
        bg, green, muted, card = PANEL_BG, PANEL_GREEN, PANEL_MUTED, PANEL_CARD
        font = PANEL_FONT
        scale = window.winfo_fpixels("1i") / 96
        panel = tk.Frame(window, bg=bg, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        header = tk.Frame(panel, bg=green, padx=14, pady=9)
        header.pack(fill="x")
        status = tk.Label(header, bg=green, fg="white", font=(font[0], 11, "bold"),
                          wraplength=round(442 * scale), justify="left", anchor="w")
        status.pack(fill="x")
        balance = tk.Label(header, bg=green, font=font, anchor="w")
        balance.pack(fill="x")

        focus_card = tk.Frame(panel, bg=card, padx=10, pady=6, highlightthickness=1, highlightbackground=PANEL_BORDER)
        if focus_settings is not None:
            focus_card.pack(fill="x", pady=(10, 5))
        if focus_settings is None:
            task_title = "记一条待办" if todo is not None else "启用 Obsidian 日记后即可记待办"
            tk.Label(panel, text=task_title, bg=bg, fg=green, font=font).pack(anchor="w", pady=(12, 4))
        task = tk.Frame(panel, bg=bg)
        task.pack(fill="x", pady=(0, 12))
        entry = ttk.Entry(task, width=28, font=(font[0], 12), state="normal" if todo is not None else "disabled")
        entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))

        def perform(action: Callable[[], None]) -> str:
            self.close_panel()
            enqueue(action)
            return "break"

        def button(parent: tk.Frame, text: str, command: Callable[[], object], *, large: bool = False,
                   primary: bool = False) -> tk.Button:
            btn_bg, btn_fg = (green, "white") if primary else (card, green)
            hover_bg = PANEL_GREEN_HOVER if primary else PANEL_TINT
            border = green if primary else "#d8e6e0"
            hover_border = PANEL_GREEN_HOVER if primary else PANEL_BORDER_STRONG
            widget = tk.Button(parent, text=text, command=command, bg=btn_bg, fg=btn_fg,
                               activebackground="#226555" if primary else "#dcece5",
                               activeforeground=btn_fg, font=(font[0], 11, "bold") if large else font,
                               width=25 if large else 0, height=2 if large else 0, anchor="w", justify="left",
                               wraplength=round(210 * scale) if large else 0, padx=10, pady=5,
                               relief="flat", highlightthickness=1, highlightbackground=border,
                               highlightcolor=green, takefocus=True, cursor="hand2")
            _bind_hover(widget, bg=btn_bg, hover_bg=hover_bg, border=border, hover_border=hover_border)
            widget.bind("<Return>", lambda event: widget.invoke())
            return widget

        def submit(_event=None) -> str:
            if todo is not None and todo(entry.get()):
                self.close_panel()
            return "break"

        record = button(task, "记录", submit, primary=True)
        if todo is None:
            record.configure(state="disabled", takefocus=False, bg="#e4ece8", highlightbackground="#d8e6e0")
        record.pack(side="right", fill="y")
        entry.bind("<Return>", submit)

        focus_view = None
        filler_view = None
        step_page = 0
        reviewing = None
        focus_feedback = tk.StringVar(master=window)

        def draw_focus(state: FocusState, filler: TodoItem | None) -> None:
            nonlocal focus_view, filler_view, step_page
            previous_focus = focus_view.current if focus_view is not None else None
            focus_view, filler_view = state, filler
            previous = window.focus_get()
            if previous is not None and str(previous).startswith(f"{focus_card}."):
                entry.focus_set()
            for child in focus_card.winfo_children():
                child.destroy()
            focus = state.current
            todos = state.open_todos
            lightweight = state.lightweight_todos
            tk.Label(focus_card, textvariable=focus_feedback, bg=card, fg=muted, font=(font[0], 9),
                     anchor="w", justify="left", wraplength=round(410 * scale)).pack(side="bottom", fill="x")

            def label(text: str, color: str = green, *, bold: bool = False) -> None:
                tk.Label(focus_card, text=text, bg=card, fg=color, anchor="w",
                         font=(font[0], 9, "bold" if bold else "normal")).pack(fill="x")

            def action(parent: tk.Frame, text: str, run: Callable[[], None], *, primary: bool = False) -> tk.Button:
                btn = _dialog_button(parent, text, run, primary=primary, padx=6, pady=2)
                btn.bind("<Return>", lambda _event: btn.invoke())
                return btn

            def edit_todo(edit, item: TodoItem, source: FocusState) -> None:
                path = edit(focus_settings, item.line_index, source.when, expected=item) if _is_today(source) else None
                changed(path is not None)

            def choose() -> None:
                source = read_focus_state(focus_settings)
                item = self._choose_focus(source, tag_todo=lambda item: edit_todo(toggle_todo_lightweight, item, source))
                if self._panel_window is not window:
                    return
                if item is not None:
                    edit_todo(set_focus, item, source)
                entry.focus_force()

            if focus is None:
                add_step.pack_forget()
                label("当前焦点", bold=True)
                for item in todos[:5]:
                    row = tk.Frame(focus_card, bg=card)
                    row.pack(fill="x", pady=(2, 0))
                    action(row, "取消轻" if item.lightweight else "标为轻",
                           lambda item=item: edit_todo(toggle_todo_lightweight, item, state)).pack(side="right", padx=(4, 0))
                    btn = action(row, _one_line(item.title, 32), lambda item=item: edit_todo(set_focus, item, state))
                    btn.configure(anchor="w")
                    btn.pack(side="left", fill="x", expand=True)
                if not todos:
                    label("在下方输入一条待办并锁定焦点", muted)
                if not lightweight:
                    label("待办末尾加 #轻 可标记填缝小事", muted)
                if len(todos) > 5:
                    action(focus_card, "更多待办", choose).pack(anchor="w", pady=(2, 0))
                return

            add_step.pack(side="right", fill="y", padx=(0, 5))
            label(f"🎯 {_one_line(focus.title, 33)}", bold=True)
            if focus.necessity:
                color = FOCUS_COLORS.get(focus.necessity.split(" — ", 1)[0], muted)
                label(f"必要性：{_one_line(focus.necessity, 32)}", color)
            next_step = focus.next_step
            waiting = focus.waiting_steps
            if waiting or filler is not None:
                if next_step is not None:
                    label(f"此刻可做：{_one_line(next_step.text, 32)}")
                if waiting and next_step is None:
                    label("主线等待推进中", muted)
            last_page = max(0, (len(focus.steps) - 1) // 4)
            if previous_focus is None or (previous_focus.line_index, previous_focus.title) != (focus.line_index, focus.title):
                step_page = focus.steps.index(next_step) // 4 if next_step is not None else 0
            step_page = min(step_page, last_page)
            first = step_page * 4
            for index, step in enumerate(focus.steps[first:first + 4], first):
                mark = "✓" if step.done else ("⏳" if step.waiting else "□")
                row = tk.Frame(focus_card, bg=card)
                row.pack(fill="x", pady=(2, 0))

                def toggle(edit, index=index) -> None:
                    path = edit(focus_settings, index, state.when, expected=focus) if _is_today(state) else None
                    changed(path is not None)

                if not step.done:
                    action(row, "恢复" if step.waiting else "等",
                           lambda toggle=toggle: toggle(toggle_focus_step_waiting)).pack(side="right", padx=(4, 0))
                btn = action(row, f"{mark}  {_one_line(step.text, 30)}", lambda toggle=toggle: toggle(toggle_focus_step))
                btn.configure(anchor="w")
                btn.pack(side="left", fill="x", expand=True)

            if last_page:
                pages = tk.Frame(focus_card, bg=card)
                pages.pack(anchor="w", pady=(2, 0))

                def turn(offset: int) -> None:
                    nonlocal step_page
                    step_page += offset
                    draw_focus(state, filler)
                    center_panel()

                if step_page:
                    action(pages, "上一组子步", lambda: turn(-1)).pack(side="left", padx=(0, 4))
                if step_page < last_page:
                    action(pages, "下一组子步", lambda: turn(1)).pack(side="left")

            if not lightweight:
                label("待办末尾加 #轻 可标记填缝小事", muted)
            if lightweight:
                label("填缝小事", muted, bold=True)
                visible = ([filler] if filler is not None else []) + [item for item in lightweight if item != filler]
                for item in visible[:3]:
                    row = tk.Frame(focus_card, bg=card)
                    row.pack(fill="x", pady=(2, 0))
                    action(row, "✓", lambda item=item: edit_todo(complete_todo, item, state)).pack(side="right", padx=(4, 0))
                    prefix = "填缝中：" if item == filler else ""
                    btn = action(row, prefix + _one_line(item.title, 30),
                                 lambda item=item: changed(_is_today(state), pick=item), primary=item == filler)
                    btn.configure(anchor="w")
                    btn.pack(side="left", fill="x", expand=True)

            def review() -> None:
                nonlocal reviewing
                reviewing = state
                review_button.configure(state="disabled")
                focus_feedback.set("正在理一下…")

                def ready(outcome: FocusAnalysis | str) -> None:
                    nonlocal reviewing
                    if self._panel_window is not window or reviewing is not state:
                        return
                    reviewing = None
                    fresh = read_focus_state(focus_settings)
                    if self.modal or not _is_today(state) or fresh.current != focus:
                        changed(False)
                        return
                    if isinstance(outcome, str):
                        focus_feedback.set(outcome)
                        update_focus(fresh, redraw=True)
                        return
                    result = self._confirm_focus_analysis(
                        focus, outcome, lambda refinement, complete: analyze_focus(state, complete, refinement)
                    )
                    if self._panel_window is not window:
                        return
                    if result is None:
                        changed(True)
                    elif not _is_today(state):
                        changed(False)
                    else:
                        decision, latest, edited_steps = result
                        if decision == "adopt":
                            changed(apply_focus_analysis(focus_settings, verdict_label=latest.verdict_label,
                                                         reason=latest.reason, steps=edited_steps,
                                                         when=state.when, expected=focus) is not None)
                        elif decision in ("defer", "drop"):
                            resolve(defer_focus if decision == "defer" else drop_focus)
                    entry.focus_force()

                analyze_focus(state, ready, None)

            def resolve(edit) -> None:
                path = edit(focus_settings, state.when, expected=focus) if _is_today(state) else None
                changed(path is not None)

            actions = tk.Frame(focus_card, bg=card)
            actions.pack(fill="x", pady=(5, 0))
            review_button = action(actions, "理一下", review, primary=True)
            review_button.pack(side="left", padx=(0, 4))
            if reviewing is not None or analyze_focus is None:
                review_button.configure(state="disabled")
            switch = action(actions, "切换", choose)
            switch.pack(side="left", padx=(0, 4))
            if len(todos) == 1:
                switch.configure(state="disabled")
            for text, edit in (("完成", complete_focus), ("延后", defer_focus), ("砍掉", drop_focus)):
                action(actions, text, lambda edit=edit: resolve(edit)).pack(side="left", padx=(0, 4))
            if waiting or filler is not None:
                action(actions, "浮条", lambda: update_focus(read_focus_state(focus_settings), wake=True)).pack(side="left")

        def update_focus(state: FocusState, *, pick: TodoItem | None = None,
                         wake: bool = False, redraw: bool = False) -> None:
            filler = sync_focus(state, pick, wake) if sync_focus is not None else None
            if (redraw or focus_view is None or state.items != focus_view.items
                    or state.when.date() != focus_view.when.date() or filler != filler_view):
                draw_focus(state, filler)
                center_panel()

        def changed(ok: bool, *, pick: TodoItem | None = None) -> None:
            focus_feedback.set("" if ok else FOCUS_WRITE_ERROR)
            update_focus(read_focus_state(focus_settings), pick=pick if ok else None, redraw=True)

        def record_focus(_event=None) -> str:
            if entry.get().strip():
                path = append_todo(focus_settings, entry.get(), set_as_focus=True)
                if path is not None:
                    entry.delete(0, "end")
                changed(path is not None)
            return "break"

        def record_step(_event=None) -> str:
            nonlocal step_page
            focus = focus_view.current
            text = entry.get()
            if focus is not None and text.strip():
                path = (append_focus_step(focus_settings, text, focus_view.when, expected=focus)
                        if _is_today(focus_view) else None)
                if path is not None:
                    step_page = len(focus.steps) // 4
                    entry.delete(0, "end")
                changed(path is not None)
            return "break"

        if focus_settings is not None:
            add_step = button(task, "加子步", record_step)
            button(task, "设为焦点", record_focus).pack(side="right", fill="y", padx=(0, 5))
            entry.bind("<Shift-Return>", record_focus)
            entry.bind("<Control-Return>", record_step)

        grid = tk.Frame(panel, bg=bg)
        grid.pack(fill="x")
        grid.columnconfigure((0, 1), weight=1, uniform="action")
        action_buttons = []
        for index, (_, action) in enumerate(primary, 1):
            run = lambda action=action: perform(action)
            widget = button(grid, "", run, large=True)
            widget.grid(row=(index - 1) // 2, column=(index - 1) % 2, sticky="ew", padx=3, pady=3)
            action_buttons.append(widget)
            window.bind(f"<KeyPress-{index}>", lambda event, run=run: run() if event.widget is not entry else None)
            for modifier in ("Alt", "Control"):
                shortcut = f"<{modifier}-KeyPress-{index}>"
                handler = lambda event, run=run: run()
                window.bind(shortcut, handler)
                entry.bind(shortcut, handler)

        footer = tk.Frame(panel, bg=bg)
        footer.pack(fill="x", pady=(10, 0))
        secondary_buttons = []
        for _, action in secondary:
            widget = button(footer, "", lambda action=action: perform(action))
            widget.pack(side="left", padx=(0, 6))
            secondary_buttons.append(widget)
        hints = tk.Label(panel, bg=bg, fg=muted, font=font, anchor="w", justify="left")
        hints.pack(fill="x", pady=(8, 0))

        def refresh(initial: tuple[str, int, str] | None = None) -> None:
            if self._panel_window is not window:
                return
            if initial is None:
                self._panel_refresh_timer = window.after(500, lambda: enqueue(refresh))
            tracking, cents, hotkey = initial if initial is not None else summary()
            status.configure(text=tracking)
            balance.configure(text=f"可用余额  {amount_text(cents)} {unit}", fg="#ffb8ac" if cents < 0 else "#d9efe5")
            for index, ((label, _), widget) in enumerate(zip(primary, action_buttons, strict=True), 1):
                text = label() if callable(label) else label
                widget.configure(text=f"{index}  {text.removesuffix('...')}")
            for (label, _), widget in zip(secondary, secondary_buttons, strict=True):
                text = label() if callable(label) else label
                widget.configure(text=text.removesuffix("..."))
            todo_hint = "Enter 记待办 · " if todo is not None else ""
            open_hint = f"{hotkey} 唤起" if hotkey else "托盘左键唤起"
            if focus_settings is not None:
                update_focus(read_focus_state(focus_settings), wake=initial is not None)
            if focus_view is not None and focus_view.current is not None:
                open_hint += " · Ctrl+Enter 加子步，末尾加 #等待"
            hints.configure(text=f"{todo_hint}Alt/Ctrl+1–6 操作 · Esc 关闭\n{open_hint}")

        def close_if_unfocused() -> None:
            self._panel_focus_timer = None
            focus = window.focus_displayof()
            if not self.modal and (focus is None or focus.winfo_toplevel() is not window):
                self.close_panel()

        had_focus = False

        def focus_in(_event) -> None:
            nonlocal had_focus
            had_focus = True
            if self._panel_focus_timer is not None:
                window.after_cancel(self._panel_focus_timer)
                self._panel_focus_timer = None

        def focus_out(_event) -> None:
            if had_focus and self._panel_window is window and self._panel_focus_timer is None:
                # The tray's left-button release may arrive just after focus leaves the panel.
                self._panel_focus_timer = window.after(250, close_if_unfocused)

        def center_panel() -> None:
            window.update_idletasks()
            x = max(0, (window.winfo_screenwidth() - window.winfo_reqwidth()) // 2)
            y = max(0, (window.winfo_screenheight() - window.winfo_reqheight()) // 2)
            window.geometry(f"+{x}+{y}")

        window.bind("<FocusIn>", focus_in)
        window.bind("<FocusOut>", focus_out)
        window.bind("<Escape>", lambda event: self.close_panel())
        window.protocol("WM_DELETE_WINDOW", self.close_panel)
        refresh(initial_status)
        center_panel()
        window.deiconify()
        window.update_idletasks()
        window.lift()
        activate(window.winfo_id())
        (entry if todo is not None else action_buttons[0]).focus_force()
        self._panel_refresh_timer = window.after(500, lambda: enqueue(refresh))

    def _center_window(self, window: tk.Toplevel, width: int, height: int) -> None:
        screen_w = window.winfo_screenwidth()
        screen_h = window.winfo_screenheight()
        work_h = max(320, screen_h - 64)
        w = max(360, min(width, max(360, screen_w - 64)))
        h = max(140, min(height, max(240, work_h - 48)))
        x = max(0, (screen_w - w) // 2)
        y = max(0, (work_h - h) // 2)
        window.geometry(f"{w}x{h}+{x}+{y}")

    def _cancel_busy_state(self) -> None:
        if self._busy_timer is not None:
            try:
                self.root.after_cancel(self._busy_timer)
            except tk.TclError:
                pass
            self._busy_timer = None
        if self._busy_bar is not None:
            try:
                self._busy_bar.stop()
            except tk.TclError:
                pass
            self._busy_bar = None

    def _prepare_quiz_window(self, title: str, mode: str) -> tk.Toplevel:
        self.close_panel()
        self._cancel_busy_state()
        window = self._quiz_window
        if window is not None and window.winfo_exists():
            window.withdraw()
            for child in window.winfo_children():
                child.destroy()
            for seq in ("<Escape>", "<Return>", "<Control-Return>", "<MouseWheel>"):
                window.unbind(seq)
        else:
            window = tk.Toplevel(self.root)
            window.withdraw()
            self._quiz_window = window
        self._quiz_mode = mode
        window.title(title)
        window.resizable(True, True)
        return window

    def quiz_window_visible(self) -> bool:
        window = self._quiz_window
        if window is None or not window.winfo_exists():
            return False
        try:
            return window.state() != "withdrawn"
        except tk.TclError:
            return False

    def focus_quiz_window(self) -> bool:
        window = self._quiz_window
        if window is None or not window.winfo_exists():
            return False
        window.deiconify()
        try:
            window.state("normal")
        except tk.TclError:
            pass
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()
        return True

    def close_quiz_window(self) -> None:
        self._cancel_busy_state()
        window = self._quiz_window
        self._quiz_window = None
        self._quiz_mode = ""
        if window is not None and window.winfo_exists():
            window.destroy()

    def show_busy(self, title: str, message: str, *, allow_cancel: bool = False, on_cancel=None) -> None:
        window = self._prepare_quiz_window(title, "busy")
        window.resizable(False, False)
        window.configure(bg=PANEL_BG)
        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=9)
        header.pack(side="top", fill="x", pady=(0, 12))
        tk.Label(header, text=title, bg=PANEL_GREEN, fg=PANEL_CARD,
                 font=(PANEL_FONT[0], 11, "bold"), anchor="w").pack(fill="x")

        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(side="bottom", fill="x", pady=(14, 0))
        elapsed_var = tk.StringVar(value="已等待 0 秒")
        tk.Label(footer, textvariable=elapsed_var, bg=PANEL_BG, fg=PANEL_MUTED,
                 font=(PANEL_FONT[0], 9)).pack(side="left")

        def handle_close() -> None:
            if allow_cancel and on_cancel is not None:
                self.close_quiz_window()
                on_cancel()
            elif window.winfo_exists():
                window.withdraw()

        btn_text = "取消" if allow_cancel else "后台等待"
        _dialog_button(footer, btn_text, handle_close, padx=12, pady=5).pack(side="right")

        card = tk.Frame(panel, bg=PANEL_CARD, padx=14, pady=12,
                        highlightthickness=1, highlightbackground=PANEL_BORDER)
        card.pack(side="top", fill="x")
        tk.Label(card, text=message, bg=PANEL_CARD, fg=PANEL_INK, wraplength=420, justify="left",
                 anchor="w", font=PANEL_FONT).pack(side="top", fill="x", pady=(0, 10))
        bar = ttk.Progressbar(card, mode="indeterminate", style="WorkLedger.Horizontal.TProgressbar")
        bar.pack(side="top", fill="x")
        bar.start(12)
        self._busy_bar = bar

        seconds = 0

        def tick_elapsed() -> None:
            nonlocal seconds
            if self._quiz_window is not window or not window.winfo_exists() or self._quiz_mode != "busy":
                self._busy_timer = None
                return
            seconds += 1
            elapsed_var.set(f"已等待 {seconds} 秒")
            self._busy_timer = self.root.after(1000, tick_elapsed)

        self._busy_timer = self.root.after(1000, tick_elapsed)
        window.protocol("WM_DELETE_WINDOW", handle_close)
        window.bind("<Escape>", lambda event: handle_close())
        window.update_idletasks()
        width = max(470, window.winfo_reqwidth())
        height = max(185, window.winfo_reqheight())
        window.minsize(width, height)
        self._center_window(window, width, height)
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()

    def show_result(self, title: str, message: str, *, focus: FocusState | None = None, grade: Grade | None = None,
                    focus_settings: JournalSettings | None = None,
                    focus_changed: Callable[[], object] | None = None) -> None:
        window = self._prepare_quiz_window(title, "result")
        window.resizable(False, False)
        window.configure(bg=PANEL_BG)
        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=9)
        header.pack(side="top", fill="x", pady=(0, 12))
        tk.Label(header, text=title, bg=PANEL_GREEN, fg=PANEL_CARD,
                 font=(PANEL_FONT[0], 11, "bold"), anchor="w").pack(fill="x")

        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(side="bottom", fill="x", pady=(14, 0))
        done = _dialog_button(footer, "完成", self.close_quiz_window, primary=True, bold=True, padx=16, pady=6)
        done.pack(side="right")

        card = tk.Frame(panel, bg=PANEL_CARD, padx=14, pady=12,
                        highlightthickness=1, highlightbackground=PANEL_BORDER)
        card.pack(side="top", fill="both", expand=True)
        tk.Label(card, text=message, bg=PANEL_CARD, fg=PANEL_INK, wraplength=460, justify="left",
                 anchor="w", font=PANEL_FONT).pack(fill="both", expand=True)

        goal_buttons: list[tk.Button] = []
        current = focus.current if focus is not None else None
        if current is not None and focus_settings is not None:
            goal_status = grade.goal_status if grade is not None else ""
            hint = grade.next_hint if grade is not None else ""
            progress = {
                "in_progress": "当前焦点正在推进",
                "step_done": "✓ AI 判断当前子步已完成",
                "drifted": "⚠ 本段似乎偏离当前焦点",
            }.get(goal_status, "")
            goal = tk.Frame(panel, bg=PANEL_TINT, padx=12, pady=8)
            goal.pack(fill="x", pady=(8, 0))
            target = tk.StringVar(value=f"🎯 {current.summary}")
            tk.Label(goal, textvariable=target, bg=PANEL_TINT, fg=PANEL_GREEN, font=PANEL_FONT,
                     wraplength=440, justify="left", anchor="w").pack(fill="x")
            if progress or hint:
                tk.Label(goal, text="\n".join(text for text in (progress, hint) if text), bg=PANEL_TINT,
                         fg=PANEL_MUTED, font=PANEL_FONT, wraplength=440, justify="left", anchor="w").pack(fill="x")
            feedback = tk.Label(goal, bg=PANEL_TINT, fg=PANEL_GREEN, font=PANEL_FONT, anchor="w")
            feedback.pack(fill="x")
            controls = tk.Frame(goal, bg=PANEL_TINT)
            controls.pack(fill="x")

            def report(text: str, *, error: bool = False) -> None:
                feedback.configure(text=text, fg=PANEL_ERROR if error else PANEL_GREEN)
                done.focus_set()

            def advance(item: TodoItem) -> None:
                nonlocal current
                if not _is_today(focus):
                    report(FOCUS_WRITE_ERROR, error=True)
                    return
                step = item.next_step
                path = (toggle_focus_step(focus_settings, item.steps.index(step), focus.when, expected=item)
                        if step is not None else complete_focus(focus_settings, focus.when, expected=item))
                if path is None:
                    report(FOCUS_WRITE_ERROR, error=True)
                    return
                if focus_changed is not None:
                    focus_changed()
                updated = read_focus_state(focus_settings, focus.when).current if step is not None else None
                current = None
                if updated is not None and updated.line_index == item.line_index and updated.title == item.title:
                    target.set(f"🎯 {updated.summary}")
                    current = updated if updated.next_step is None else None
                report("已勾选当前子步。" if step is not None else "已完成当前焦点。")
                render_buttons()

            switched = False

            def switch_focus() -> None:
                nonlocal current, switched
                state = read_focus_state(focus_settings)
                active = state.current
                if not any(item != active for item in state.open_todos):
                    report("今天没有其他未完成待办。")
                    return
                item = self._choose_focus(state)
                if self._quiz_window is not window or self._quiz_mode != "result":
                    return
                if item is None:
                    done.focus_set()
                    return
                path = set_focus(focus_settings, item.line_index, state.when, expected=item) if _is_today(state) else None
                if path is None:
                    report(FOCUS_WRITE_ERROR, error=True)
                    return
                switched, current = True, None
                if focus_changed is not None:
                    focus_changed()
                target.set(f"🎯 {item.summary}")
                report("已切换焦点。")
                render_buttons()

            def render_buttons() -> None:
                for btn in goal_buttons:
                    btn.destroy()
                goal_buttons.clear()
                if current is not None and (current.next_step is not None or not current.waiting_steps):
                    has_step = current.next_step is not None
                    label = "✓ 勾选「当前子步」" if has_step else "✓ 完成当前焦点"
                    btn = _dialog_button(controls, label, lambda item=current: advance(item),
                                         primary=has_step and goal_status == "step_done", padx=9, pady=4)
                    btn.pack(side="left", padx=(0, 5))
                    goal_buttons.append(btn)
                if goal_status == "drifted" and not switched:
                    btn = _dialog_button(controls, "切换焦点", switch_focus, padx=9, pady=4)
                    btn.pack(side="left")
                    goal_buttons.append(btn)

            render_buttons()

        def submit(event) -> str:
            if event.widget in goal_buttons:
                event.widget.invoke()
                return "break"
            self.close_quiz_window()
            return "break"

        window.protocol("WM_DELETE_WINDOW", self.close_quiz_window)
        window.bind("<Escape>", lambda event: self.close_quiz_window())
        window.bind("<Return>", submit)
        window.update_idletasks()
        width = max(480, window.winfo_reqwidth())
        height = max(185, window.winfo_reqheight())
        window.minsize(width, height)
        self._center_window(window, width, height)
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()

    def quiz(self, title: str, questions: list[Question], complete, hint: str = "",
             *, submit_label: str = "提交答案", focus_summary: str = "") -> None:
        window = self._prepare_quiz_window(title, "quiz")
        window.configure(bg=PANEL_BG)
        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        submitted = False

        def finish(answers):
            nonlocal submitted
            if submitted:
                return
            submitted = True
            if answers is None:
                self.close_quiz_window()
            complete(answers)

        header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=10)
        header.pack(side="top", fill="x", pady=(0, 12))
        tk.Label(header, text=title, bg=PANEL_GREEN, fg=PANEL_CARD,
                 font=(PANEL_FONT[0], 11, "bold"), anchor="w").pack(fill="x")
        if focus_summary:
            target, separator, step = focus_summary.partition(" · 下一步：")
            anchor = f"{_one_line(target, 23)}{separator}{_one_line(step, 19)}" if separator else _one_line(target, 46)
            tk.Label(header, text=f"🎯 {anchor}", bg=PANEL_GREEN, fg=PANEL_SUBTITLE,
                     font=(PANEL_FONT[0], 9), anchor="w").pack(fill="x", pady=(3, 0))
        hint_label = None
        if hint:
            hint_label = tk.Label(header, text=hint, bg=PANEL_GREEN, fg=PANEL_SUBTITLE, wraplength=560,
                                  justify="left", anchor="w", font=(PANEL_FONT[0], 9))
            hint_label.pack(fill="x", pady=(3, 0))

        # Pack bottom footer FIRST so submit/skip buttons can never be clipped by content or resizing.
        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        tk.Frame(footer, bg=PANEL_BORDER, height=1).pack(fill="x", pady=(0, 10))
        feedback = tk.Label(footer, text="", bg=PANEL_BG, fg=PANEL_ERROR, wraplength=560, justify="left",
                            anchor="w", font=(PANEL_FONT[0], 9))
        feedback.pack(fill="x", pady=(0, 4))
        buttons = tk.Frame(footer, bg=PANEL_BG)
        buttons.pack(fill="x")
        tk.Label(buttons, text="Ctrl+Enter 提交 · Esc 跳过", bg=PANEL_BG, fg=PANEL_MUTED,
                 font=(PANEL_FONT[0], 9)).pack(side="left")

        editors: list[tk.Text] = []

        def submit():
            answers = [editor.get("1.0", "end-1c").strip() for editor in editors]
            if not any(answers):
                feedback.configure(text="请填写至少一道题，或选择跳过。")
                return
            if any(len(answer) > 2000 for answer in answers):
                feedback.configure(text="每道题的答案最多 2,000 字符。")
                return
            finish(answers)

        _dialog_button(buttons, submit_label, submit, primary=True, bold=True, padx=14, pady=6).pack(side="right")
        _dialog_button(buttons, "跳过", lambda: finish(None), subtle=True, padx=12, pady=6).pack(side="right", padx=(0, 8))

        # Scrollable middle container so long questions never push footer buttons out of view.
        body_outer = tk.Frame(panel, bg=PANEL_BG)
        body_outer.pack(side="top", fill="both", expand=True)
        canvas = tk.Canvas(body_outer, bg=PANEL_BG, highlightthickness=0, borderwidth=0, takefocus=False)
        scrollbar = ttk.Scrollbar(body_outer, orient="vertical", command=canvas.yview, takefocus=False)
        content = tk.Frame(canvas, bg=PANEL_BG)
        content_id = canvas.create_window((0, 0), window=content, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)

        question_labels: list[tk.Label] = []
        suggestion_buttons: list[tk.Button] = []
        for index, question in enumerate(questions, start=1):
            label = tk.Label(content, text=f"{index}. {question['question']}", bg=PANEL_BG, fg=PANEL_INK,
                             wraplength=560, justify="left", anchor="w", font=(PANEL_FONT[0], 10, "bold"))
            label.pack(fill="x", pady=(0, 6))
            question_labels.append(label)
            editor_shell, editor = _text_box(content, height=4, width=58, font=PANEL_FONT, undo=False)
            suggestions = question.get("suggestions") or []
            if suggestions:
                sug_box = tk.Frame(content, bg=PANEL_BG)
                sug_box.pack(fill="x", pady=(0, 8))
                tk.Label(sug_box, text="快捷起步（点一下填入，可直接提交或微调）：",
                         bg=PANEL_BG, fg=PANEL_MUTED, font=(PANEL_FONT[0], 9)).pack(anchor="w", pady=(0, 5))
                for text in suggestions[:3]:
                    def pick(chosen=text, target=editor):
                        target.delete("1.0", "end")
                        target.insert("1.0", chosen)
                        target.mark_set("insert", "end")
                        target.focus_set()
                        feedback.configure(text="")

                    shell, btn = _framed_button(
                        sug_box,
                        f"→  {text}",
                        pick,
                        bg=PANEL_CARD,
                        fg=PANEL_GREEN,
                        hover_bg=PANEL_TINT,
                        hover_fg="#0f362e",
                        active_bg=PANEL_TINT_HOVER,
                        border=PANEL_BORDER,
                        hover_border=PANEL_BORDER_STRONG,
                        font=(PANEL_FONT[0], 9),
                        padx=10,
                        pady=6,
                        anchor="w",
                        justify="left",
                        wraplength=540,
                    )
                    shell.pack(fill="x", pady=(0, 5))
                    suggestion_buttons.append(btn)
            editor_shell.pack(fill="x", pady=(0, 14))
            editors.append(editor)

        def sync_scroll(*_):
            canvas.configure(scrollregion=canvas.bbox("all"))
            need_scroll = content.winfo_reqheight() > canvas.winfo_height() + 2
            if need_scroll and not scrollbar.winfo_ismapped():
                scrollbar.pack(side="right", fill="y", padx=(6, 0))
            elif not need_scroll and scrollbar.winfo_ismapped():
                scrollbar.pack_forget()

        def on_canvas_configure(event):
            canvas.itemconfigure(content_id, width=event.width)
            wrap = max(320, event.width - 6)
            for label in question_labels:
                label.configure(wraplength=wrap)
            for btn in suggestion_buttons:
                btn.configure(wraplength=max(280, event.width - 28))
            if hint_label is not None:
                hint_label.configure(wraplength=max(300, event.width - 24))
            sync_scroll()

        content.bind("<Configure>", sync_scroll)
        canvas.bind("<Configure>", on_canvas_configure)

        def on_mousewheel(event):
            if scrollbar.winfo_ismapped():
                canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        window.bind("<MouseWheel>", on_mousewheel)
        window.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        window.bind("<Escape>", lambda event: finish(None))
        window.bind("<Control-Return>", lambda event: submit())

        window.update_idletasks()
        screen_w = window.winfo_screenwidth()
        screen_h = window.winfo_screenheight()
        max_h = max(360, screen_h - 140)
        desired_w = max(620, min(max(content.winfo_reqwidth() + 56, 620), screen_w - 80))
        chrome_h = header.winfo_reqheight() + footer.winfo_reqheight() + 58
        body_h = content.winfo_reqheight() + 8
        desired_h = min(max_h, max(320, body_h + chrome_h))
        canvas.configure(height=max(120, min(body_h, max_h - chrome_h)))
        window.minsize(560, min(desired_h, 320))
        self._center_window(window, desired_w, desired_h)
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()
        editors[0].focus_set()

    def show_followup(
        self,
        *,
        attempt: int,
        max_attempts: int,
        stayed_minutes: float,
        step_text: str,
        is_user_step: bool,
        deduction_minutes: float,
        on_return,
        on_dismiss,
    ) -> None:
        title = f"回到任务 · 轻提醒（{attempt}/{max_attempts}）"
        window = self._prepare_quiz_window(title, "followup")
        window.resizable(False, False)
        window.configure(bg=PANEL_BG)
        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        handled = False

        def handle_return():
            nonlocal handled
            if handled:
                return
            handled = True
            on_return()

        def handle_dismiss():
            nonlocal handled
            if handled:
                return
            handled = True
            self.close_quiz_window()
            on_dismiss()

        header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=9)
        header.pack(side="top", fill="x", pady=(0, 12))
        tk.Label(header, text=title, bg=PANEL_GREEN, fg=PANEL_CARD,
                 font=(PANEL_FONT[0], 11, "bold"), anchor="w").pack(fill="x")

        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(side="bottom", fill="x", pady=(14, 0))
        tk.Label(footer, text="Enter 一键切回 · Esc 稍后", bg=PANEL_BG, fg=PANEL_MUTED,
                 font=(PANEL_FONT[0], 9)).pack(side="left")
        _dialog_button(footer, "一键切回工作", handle_return, primary=True, bold=True, padx=14, pady=6).pack(side="right")
        _dialog_button(footer, "稍后", handle_dismiss, subtle=True, padx=12, pady=6).pack(side="right", padx=(0, 8))

        tk.Label(
            panel,
            text=f"刚才仍在娱乐页面停留了约 {stayed_minutes:.1f} 分钟，先切回去动手吧。",
            bg=PANEL_BG,
            fg=PANEL_INK,
            wraplength=440,
            justify="left",
            anchor="w",
            font=(PANEL_FONT[0], 10, "bold"),
        ).pack(fill="x", pady=(0, 6))

        if deduction_minutes > 0:
            tk.Label(
                panel,
                text=f"本次二次拉回已扣减当前区块 {deduction_minutes:.1f} 分钟。",
                bg=PANEL_BG,
                fg=PANEL_ERROR,
                wraplength=440,
                justify="left",
                anchor="w",
                font=(PANEL_FONT[0], 9),
            ).pack(fill="x", pady=(0, 10))

        card = tk.Frame(panel, bg=PANEL_GREEN, bd=0)
        card.pack(fill="x", pady=(2, 0))
        inner = tk.Frame(card, bg=PANEL_CARD, padx=12, pady=10)
        inner.pack(fill="both", expand=True, padx=(4, 1), pady=1)
        heading = "你刚才定好的最小一步：" if is_user_step else "打断前正在处理："
        tk.Label(inner, text=heading, bg=PANEL_CARD, fg=PANEL_GREEN,
                 font=(PANEL_FONT[0], 9, "bold"), anchor="w").pack(fill="x", pady=(0, 4))
        clean_step = " ".join(step_text.strip().split())[:220] or "回到上一个工作窗口，先做 2 分钟热身"
        tk.Label(inner, text=clean_step, bg=PANEL_CARD, fg=PANEL_INK,
                 font=PANEL_FONT, wraplength=410, justify="left", anchor="w").pack(fill="x")

        window.protocol("WM_DELETE_WINDOW", handle_dismiss)
        window.bind("<Escape>", lambda event: handle_dismiss())
        window.bind("<Return>", lambda event: handle_return())
        window.update_idletasks()
        width = max(490, window.winfo_reqwidth())
        height = max(220, window.winfo_reqheight())
        window.minsize(width, height)
        self._center_window(window, width, height)
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()

    def close_long_away_split(self) -> None:
        window = self._long_away_window
        self._long_away_window = None
        if window is not None and window.winfo_exists():
            window.destroy()

    def focus_long_away_split(self) -> bool:
        window = self._long_away_window
        if window is None or not window.winfo_exists():
            return False
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()
        return True

    def show_long_away_split(
        self,
        *,
        away_range: str,
        away_minutes: float,
        work_range: str,
        work_minutes: float,
        main_activity: str,
        fallback_ratio: float,
        complete: Callable[[LongAwayAction], None],
    ) -> None:
        self.close_panel()
        self.close_long_away_split()
        window = tk.Toplevel(self.root)
        self._long_away_window = window
        window.withdraw()
        window.title("检测到长离开 · 先处理离开前工时")
        window.resizable(False, False)
        window.configure(bg=PANEL_BG)
        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        handled = False

        def finish(action: LongAwayAction) -> None:
            nonlocal handled
            if handled:
                return
            handled = True
            self.close_long_away_split()
            complete(action)

        header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=9)
        header.pack(side="top", fill="x", pady=(0, 12))
        tk.Label(header, text="检测到长离开 · 先处理离开前工时", bg=PANEL_GREEN, fg=PANEL_CARD,
                 font=(PANEL_FONT[0], 11, "bold"), anchor="w").pack(fill="x")

        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(side="bottom", fill="x", pady=(14, 0))
        tk.Label(footer, text="可随时对照材料开卷复盘 · Esc 稍后", bg=PANEL_BG, fg=PANEL_MUTED,
                 font=(PANEL_FONT[0], 9)).pack(side="left")
        _dialog_button(footer, "立即验收结算", lambda: finish("review"),
                       primary=True, bold=True, padx=14, pady=6).pack(side="right")
        _dialog_button(footer, f"按保底直接入账（{fallback_ratio:.0%}）", lambda: finish("fallback"),
                       padx=12, pady=6).pack(side="right", padx=(0, 8))

        card = tk.Frame(panel, bg=PANEL_CARD, padx=14, pady=12,
                        highlightthickness=1, highlightbackground=PANEL_BORDER)
        card.pack(side="top", fill="x")
        tk.Label(
            card,
            text=f"你离开电脑约 {away_minutes:.0f} 分钟（{away_range}），离开前还有一段未结算工时：",
            bg=PANEL_CARD,
            fg=PANEL_INK,
            font=(PANEL_FONT[0], 10, "bold"),
            wraplength=460,
            justify="left",
            anchor="w",
        ).pack(fill="x", pady=(0, 8))
        summary_lines = [f"离开前工时：{work_range}，净专注 {work_minutes:.1f} 分钟"]
        if main_activity:
            summary_lines.append(f"主要活动：{_one_line(main_activity, 64)}")
        tk.Label(
            card,
            text="\n".join(summary_lines),
            bg=PANEL_TINT,
            fg=PANEL_GREEN,
            font=PANEL_FONT,
            padx=10,
            pady=8,
            wraplength=440,
            justify="left",
            anchor="w",
        ).pack(fill="x", pady=(0, 8))
        tk.Label(
            card,
            text="处理完这段工时后，回来新产生的专注时间会从新区块起算，不会和离开前混在一起。",
            bg=PANEL_CARD,
            fg=PANEL_MUTED,
            font=(PANEL_FONT[0], 9),
            wraplength=460,
            justify="left",
            anchor="w",
        ).pack(fill="x")

        window.protocol("WM_DELETE_WINDOW", lambda: finish("dismiss"))
        window.bind("<Escape>", lambda _event: finish("dismiss"))
        window.update_idletasks()
        width = max(520, window.winfo_reqwidth())
        height = max(230, window.winfo_reqheight())
        window.minsize(width, height)
        self._center_window(window, width, height)
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()

    def close_browse_guard(self) -> None:
        if self._browse_window is not None:
            self._browse_window.destroy()
            self._browse_window = None

    def focus_browse_guard(self) -> None:
        if self._browse_window is not None:
            self._browse_window.lift()
            self._browse_window.focus_force()

    def show_browse_guard(self, question: Question, background: str, todos: list[str], durations: tuple[int, ...],
                          complete: Callable[[BrowseAction, int, str], None], *, return_to_work: bool = False) -> None:
        self.close_panel()
        self.close_browse_guard()
        window = tk.Toplevel(self.root)
        self._browse_window = window
        window.withdraw()
        window.title("有意放松 / 刷网页")
        window.configure(bg=PANEL_BG)
        font = PANEL_FONT
        small_font = (font[0], 9)
        small_bold = (font[0], 9, "bold")
        scale = window.winfo_fpixels("1i") / 96

        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        header = tk.Frame(panel, bg=PANEL_GREEN, padx=15, pady=11)
        header.pack(side="top", fill="x", pady=(0, 12))
        tk.Label(header, text="有意放松 / 刷网页", bg=PANEL_GREEN, fg=PANEL_CARD,
                 font=(font[0], 11, "bold"), anchor="w").pack(fill="x")
        context = tk.Label(header, text=background, bg=PANEL_GREEN, fg=PANEL_SUBTITLE,
                           font=small_font, wraplength=round(520 * scale), justify="left", anchor="w")
        context.pack(fill="x", pady=(3, 0))

        default_hint = "点选一条或写一句收尾点 · Ctrl+Enter 有意继续 · Esc 关闭"
        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        tk.Frame(footer, bg=PANEL_BORDER, height=1).pack(fill="x", pady=(0, 10))
        feedback = tk.Label(footer, text=default_hint, bg=PANEL_BG, fg=PANEL_MUTED, font=small_font,
                            anchor="w", justify="left")
        feedback.pack(fill="x", pady=(0, 8))
        buttons = tk.Frame(footer, bg=PANEL_BG)
        buttons.pack(fill="x")

        selected_duration = [0]
        track_bg = "#e1ede8"
        duration_track = tk.Frame(buttons, bg=track_bg, padx=2, pady=2,
                                  highlightthickness=1, highlightbackground=PANEL_BORDER)
        duration_track.pack(side="left", fill="y")
        if len(durations) <= 5:
            duration_buttons: list[tk.Button] = []

            def select_duration(idx: int) -> None:
                selected_duration[0] = idx
                for pos, btn in enumerate(duration_buttons):
                    active = pos == idx
                    btn.configure(
                        bg=PANEL_CARD if active else track_bg,
                        fg=PANEL_GREEN if active else PANEL_MUTED,
                        font=small_bold if active else small_font,
                        highlightbackground=PANEL_BORDER_STRONG if active else track_bg,
                    )

            for idx, minutes in enumerate(durations):
                pill = tk.Button(
                    duration_track,
                    text=f"{minutes}分",
                    command=lambda i=idx: select_duration(i),
                    bg=track_bg,
                    fg=PANEL_MUTED,
                    activebackground=PANEL_CARD,
                    activeforeground=PANEL_GREEN,
                    font=small_font,
                    relief="flat",
                    borderwidth=0,
                    padx=9,
                    pady=4,
                    takefocus=True,
                    highlightthickness=0,
                    cursor="hand2",
                )
                pill.pack(side="left", padx=1)
                _bind_hover(pill, bg=track_bg, hover_bg="#eef6f2", fg=PANEL_MUTED, hover_fg=PANEL_GREEN,
                            active=lambda i=idx: selected_duration[0] == i)
                duration_buttons.append(pill)
            select_duration(0)
        else:
            duration_var = tk.StringVar(value=f"{durations[0]} 分钟")
            menu_btn = tk.Menubutton(
                duration_track,
                textvariable=duration_var,
                bg=PANEL_CARD,
                fg=PANEL_GREEN,
                activebackground=PANEL_TINT_HOVER,
                activeforeground=PANEL_GREEN,
                font=small_bold,
                relief="flat",
                padx=10,
                pady=4,
                cursor="hand2",
                indicatoron=True,
            )
            menu = tk.Menu(menu_btn, tearoff=False, bg=PANEL_CARD, fg=PANEL_INK,
                           activebackground=PANEL_TINT, activeforeground=PANEL_GREEN, font=small_font)
            for idx, minutes in enumerate(durations):
                def choose_duration(i=idx, m=minutes):
                    selected_duration[0] = i
                    duration_var.set(f"{m} 分钟")

                menu.add_command(label=f"{minutes} 分钟", command=choose_duration)
            menu_btn.configure(menu=menu)
            menu_btn.pack(side="left")

        def finish(action: BrowseAction) -> str:
            answer = editor.get("1.0", "end-1c").strip() if action != "dismiss" else ""
            if action == "continue" and not answer:
                feedback.configure(text="请先点选一条，或写下这段时间想在哪一步收尾。", fg=PANEL_ERROR)
                editor.focus_set()
                return "break"
            if len(answer) > 500:
                feedback.configure(text="这条表达最多 500 字。", fg=PANEL_ERROR)
                return "break"
            minutes = durations[selected_duration[0]]
            self.close_browse_guard()
            complete(action, minutes, answer)
            return "break"

        _dialog_button(buttons, "有意继续", lambda: finish("continue"),
                       primary=True, bold=True, padx=14, pady=5).pack(side="left", fill="y", padx=(8, 0))
        _dialog_button(buttons, "今晚免打扰", lambda: finish("mute"),
                       subtle=True, padx=10, pady=5).pack(side="right", fill="y")
        finish_shell, _ = _framed_button(
            buttons,
            "收尾 / 切回工作" if return_to_work else "收尾 / 换件事做",
            lambda: finish("finish"),
            padx=12,
            pady=5,
        )
        finish_shell.pack(side="right", fill="y", padx=(0, 6))

        body = tk.Frame(panel, bg=PANEL_BG)
        body.pack(side="top", fill="both", expand=True)
        canvas = tk.Canvas(body, bg=PANEL_BG, borderwidth=0, highlightthickness=0, takefocus=False)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=canvas.yview, takefocus=False)
        canvas.pack(side="left", fill="both", expand=True)
        canvas.configure(yscrollcommand=scrollbar.set)
        content = tk.Frame(canvas, bg=PANEL_BG)
        body_id = canvas.create_window((0, 0), window=content, anchor="nw")

        question_label = tk.Label(content, text=question["question"], bg=PANEL_BG, fg=PANEL_INK,
                                  font=(font[0], 12, "bold"), wraplength=round(520 * scale),
                                  anchor="w", justify="left")
        question_label.pack(fill="x", pady=(2, 10))

        choice_items: list[tuple[tk.Frame, tk.Frame | None, tk.Button, str, bool]] = []
        suggestion_buttons: list[tk.Button] = []

        def refresh_selection(*_) -> None:
            current = editor.get("1.0", "end-1c").strip()
            for shell, accent, btn, value, is_chip in choice_items:
                selected = bool(current) and current == value
                if selected:
                    shell.configure(bg=PANEL_GREEN)
                    if accent is not None:
                        accent.configure(bg=PANEL_GREEN)
                    btn.configure(bg=PANEL_TINT_HOVER if is_chip else PANEL_TINT,
                                  fg=PANEL_GREEN, highlightbackground=PANEL_GREEN)
                elif is_chip:
                    shell.configure(bg="#c4dbd2")
                    btn.configure(bg=PANEL_TINT, fg=PANEL_GREEN, highlightbackground="#c4dbd2")
                else:
                    shell.configure(bg=PANEL_BORDER)
                    if accent is not None:
                        accent.configure(bg=PANEL_CARD)
                    btn.configure(bg=PANEL_CARD, fg=PANEL_INK, highlightbackground=PANEL_BORDER)

        def pick(text: str) -> None:
            editor.delete("1.0", "end")
            editor.insert("1.0", text)
            editor.mark_set("insert", "end")
            editor.focus_set()
            feedback.configure(text="已填入 · Ctrl+Enter 有意继续 · Esc 关闭", fg=PANEL_MUTED)
            refresh_selection()

        for text in question.get("suggestions", []):
            shell = tk.Frame(content, bg=PANEL_BORDER, padx=1, pady=1)
            shell.pack(fill="x", pady=(0, 6))
            accent = tk.Frame(shell, bg=PANEL_CARD, width=3)
            accent.pack(side="left", fill="y")
            btn = tk.Button(
                shell,
                text=f"→  {text}",
                command=lambda chosen=text: pick(chosen),
                bg=PANEL_CARD,
                fg=PANEL_INK,
                activebackground=PANEL_TINT_HOVER,
                activeforeground=PANEL_GREEN,
                anchor="w",
                justify="left",
                wraplength=round(490 * scale),
                padx=11,
                pady=7,
                cursor="hand2",
                relief="flat",
                borderwidth=0,
                highlightthickness=0,
                highlightbackground=PANEL_BORDER,
                font=font,
            )
            btn.pack(side="left", fill="both", expand=True)
            _bind_hover(btn, bg=PANEL_CARD, hover_bg="#f0f7f4", fg=PANEL_INK, hover_fg=PANEL_GREEN,
                        border=PANEL_BORDER, hover_border=PANEL_BORDER_STRONG, shell=shell,
                        active=lambda chosen=text: editor.get("1.0", "end-1c").strip() == chosen)
            choice_items.append((shell, accent, btn, text, False))
            suggestion_buttons.append(btn)

        if todos:
            tasks = tk.Frame(content, bg=PANEL_BG)
            tasks.pack(fill="x", pady=(6, 4))
            tasks_head = tk.Frame(tasks, bg=PANEL_BG)
            tasks_head.pack(fill="x", pady=(0, 6))
            tk.Label(tasks_head, text="今日待办", bg=PANEL_BG, fg=PANEL_MUTED, font=small_bold).pack(side="left")
            tk.Label(tasks_head, text="  ·  点选作为收尾后的下一步", bg=PANEL_BG, fg="#6d877c",
                     font=small_font).pack(side="left")
            chips = tk.Frame(tasks, bg=PANEL_BG)
            chips.pack(fill="x")
            has_focus = todos[0].startswith("🎯 ")
            for index, text in enumerate(todos[:5]):
                is_focus = has_focus and index == 0
                chip_shell, chip = _framed_button(
                    chips,
                    text if is_focus else f"•  {_one_line(text, 21)}",
                    lambda chosen=text: pick(chosen),
                    bg=PANEL_TINT,
                    fg=PANEL_GREEN,
                    hover_bg=PANEL_TINT_HOVER,
                    hover_fg=PANEL_GREEN,
                    active_bg=PANEL_TINT_HOVER,
                    border="#c4dbd2",
                    hover_border=PANEL_GREEN,
                    font=small_font,
                    padx=10,
                    pady=4,
                    anchor="w",
                    wraplength=round(460 * scale) if is_focus else 0,
                    active=lambda chosen=text: editor.get("1.0", "end-1c").strip() == chosen,
                )
                choice_items.append((chip_shell, None, chip, text, True))
                if is_focus:
                    chip_shell.grid(row=0, column=0, columnspan=2, sticky="w", padx=(0, 8), pady=(0, 6))
                    continue
                offset = index - int(has_focus)
                chip_shell.grid(row=offset // 2 + int(has_focus), column=offset % 2, sticky="w", padx=(0, 8), pady=(0, 6))

        tk.Label(content, text="收尾计划 / 备注", bg=PANEL_BG, fg=PANEL_MUTED, font=small_bold,
                 anchor="w").pack(fill="x", pady=(8, 4))
        editor_shell, editor = _text_box(content, height=3, width=40, font=font)
        editor_shell.pack(fill="x", pady=(0, 2))

        def on_editor_change(_event=None) -> None:
            if editor.get("1.0", "end-1c").strip():
                feedback.configure(text=default_hint, fg=PANEL_MUTED)
            refresh_selection()

        editor.bind("<KeyRelease>", on_editor_change)

        def sync_scroll(*_) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))
            need_scroll = content.winfo_reqheight() > canvas.winfo_height() + 2
            if need_scroll and not scrollbar.winfo_ismapped():
                scrollbar.pack(side="right", fill="y", padx=(6, 0))
            elif not need_scroll and scrollbar.winfo_ismapped():
                scrollbar.pack_forget()

        def on_canvas_configure(event) -> None:
            canvas.itemconfigure(body_id, width=event.width)
            wrap = max(300, event.width - 6)
            question_label.configure(wraplength=wrap)
            for btn in suggestion_buttons:
                btn.configure(wraplength=max(260, event.width - 32))
            sync_scroll()

        def on_panel_configure(event) -> None:
            context.configure(wraplength=max(280, event.width - 66))

        content.bind("<Configure>", sync_scroll)
        canvas.bind("<Configure>", on_canvas_configure)
        panel.bind("<Configure>", on_panel_configure)

        def on_mousewheel(event) -> None:
            if scrollbar.winfo_ismapped():
                canvas.yview_scroll(-int(event.delta / 120), "units")

        window.bind("<MouseWheel>", on_mousewheel)
        window.bind("<Escape>", lambda event: finish("dismiss"))
        window.bind("<Control-Return>", lambda event: finish("continue"))
        editor.bind("<Control-Return>", lambda event: finish("continue"))
        window.protocol("WM_DELETE_WINDOW", lambda: finish("dismiss"))

        screen_w = window.winfo_screenwidth()
        screen_h = window.winfo_screenheight()
        desired_w = min(round(600 * scale), max(480, screen_w - 80))
        inner_w = max(360, desired_w - 36)
        canvas.configure(width=inner_w)
        canvas.itemconfigure(body_id, width=inner_w)
        context.configure(wraplength=max(280, inner_w - 30))
        question_label.configure(wraplength=max(300, inner_w - 6))
        for btn in suggestion_buttons:
            btn.configure(wraplength=max(260, inner_w - 32))
        window.update_idletasks()
        chrome_h = header.winfo_reqheight() + footer.winfo_reqheight() + 56
        body_h = content.winfo_reqheight() + 6
        max_h = max(340, screen_h - 130)
        desired_h = min(max_h, max(320, chrome_h + body_h))
        canvas.configure(height=max(140, desired_h - chrome_h))
        window.minsize(min(desired_w, round(500 * scale)), min(desired_h, 300))
        self._center_window(window, desired_w, desired_h)
        window.attributes("-topmost", True)
        window.deiconify()
        window.update_idletasks()
        sync_scroll()
        self.focus_browse_guard()
        editor.focus_set()

    def _hide_gap_anchor(self) -> None:
        window = self._gap_window
        if window is not None:
            self._gap_position = (window.winfo_x(), window.winfo_y())
            self._gap_window = None
            self._gap_actions = []
            window.destroy()

    def close_gap_anchor(self) -> None:
        self._hide_gap_anchor()
        self._gap_signature = None
        self._gap_snoozed = False

    def update_gap_anchor(self, title: str, waiting: tuple[str, ...], cue: str,
                          actions: list[tuple[str, Callable[[], None]]], *, wake: bool = False) -> None:
        signature = (title, waiting, cue, tuple(text for text, _ in actions))
        if signature != self._gap_signature:
            self._hide_gap_anchor()
            self._gap_signature = signature
            self._gap_snoozed = False
        if wake:
            self._gap_snoozed = False
        if self.anchor_bar_visible() or self._gap_snoozed:
            return
        self._gap_actions = actions
        if self._gap_window is not None:
            return

        window = tk.Toplevel(self.root)
        self._gap_window = window
        window.withdraw()
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        scale = window.winfo_fpixels("1i") / 96
        outer = tk.Frame(window, bg=PANEL_GREEN)
        outer.pack(fill="both", expand=True)
        body = tk.Frame(outer, bg=PANEL_BG, padx=10, pady=7)
        body.pack(fill="both", expand=True, padx=(4, 1), pady=1)
        header = tk.Frame(body, bg=PANEL_BG)
        header.pack(fill="x")

        def snooze() -> None:
            self._gap_snoozed = True
            self._hide_gap_anchor()

        close = _dialog_button(header, "×", snooze, subtle=True, padx=5, pady=0)
        close.configure(takefocus=False)
        close.pack(side="right")
        heading = tk.Label(header, text=f"🎯 {_one_line(title, 70)}", bg=PANEL_BG, fg=PANEL_GREEN,
                           font=(PANEL_FONT[0], 10, "bold"), wraplength=round(320 * scale), justify="left", anchor="w")
        heading.pack(side="left", fill="x", expand=True)
        labels = []
        waiting_cue = f"等待：{_one_line(waiting[0], 80)}" if waiting else ""
        if len(waiting) > 1:
            waiting_cue += f"（共 {len(waiting)} 步）"
        for text, color in ((waiting_cue, PANEL_MUTED), (cue, PANEL_INK)):
            if text:
                label = tk.Label(body, text=_one_line(text, 120), bg=PANEL_BG, fg=color, font=PANEL_FONT,
                                 wraplength=round(350 * scale), justify="left", anchor="w")
                label.pack(fill="x")
                labels.append(label)
        controls = tk.Frame(body, bg=PANEL_BG)
        controls.pack(fill="x", pady=(5, 0))
        for index, (text, _) in enumerate(actions):
            button = _dialog_button(controls, text, lambda index=index: self._gap_actions[index][1](), padx=5, pady=1)
            button.configure(takefocus=False)
            button.pack(side="left", padx=(0, 4))

        _bind_anchor_drag(window, body, header, heading, *labels)
        window.update_idletasks()
        width = max(round(360 * scale), window.winfo_reqwidth())
        x, y = self._gap_position or (max(12, window.winfo_screenwidth() - width - 24), 18)
        window.geometry(f"{width}x{window.winfo_reqheight()}+{x}+{y}")
        _show_noactivate_topmost(window)

    def _cancel_anchor_timer(self) -> None:
        if self._anchor_timer is not None:
            try:
                self.root.after_cancel(self._anchor_timer)
            except tk.TclError:
                pass
            self._anchor_timer = None

    def anchor_bar_visible(self) -> bool:
        window = self._anchor_window
        return window is not None and window.winfo_exists()

    def close_anchor_bar(self) -> None:
        self._cancel_anchor_timer()
        window = self._anchor_window
        self._anchor_window = None
        self._anchor_status_var = None
        self._anchor_status_label = None
        if window is not None and window.winfo_exists():
            window.destroy()
            if self.on_anchor_closed is not None:
                self.on_anchor_closed()

    def show_anchor_bar(self, step_text: str, duration_seconds: float, *, status: str = "",
                        on_finish=None, on_close=None) -> None:
        self.close_anchor_bar()
        self._hide_gap_anchor()
        window = tk.Toplevel(self.root)
        window.withdraw()
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        self._anchor_window = window

        def dismiss():
            self.close_anchor_bar()
            if on_close is not None:
                on_close()

        outer = tk.Frame(window, bg="#174b41", bd=0)
        outer.pack(fill="both", expand=True)
        body = tk.Frame(outer, bg="#f7faf9", padx=12, pady=9)
        body.pack(fill="both", expand=True, padx=(4, 1), pady=1)

        header = tk.Frame(body, bg="#f7faf9")
        header.pack(fill="x", pady=(0, 4))
        total_secs = max(1, int(round(duration_seconds)))
        mins_label = max(1, round(total_secs / 60))
        title_label = tk.Label(
            header,
            text=f"回到工作 · 先专注 {mins_label} 分钟",
            bg="#f7faf9",
            fg="#174b41",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        title_label.pack(side="left")

        close_btn = tk.Label(
            header,
            text="×",
            bg="#f7faf9",
            fg="#6b7280",
            font=("Microsoft YaHei UI", 11, "bold"),
            cursor="hand2",
            padx=4,
        )
        close_btn.pack(side="right")
        close_btn.bind("<Button-1>", lambda _e: dismiss())

        timer_var = tk.StringVar(value=f"{total_secs // 60:02d}:{total_secs % 60:02d}")
        timer_label = tk.Label(
            header,
            textvariable=timer_var,
            bg="#f7faf9",
            fg="#174b41",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=6,
        )
        timer_label.pack(side="right")

        clean_step = " ".join(step_text.strip().split())
        if len(clean_step) > 120:
            clean_step = clean_step[:119] + "…"
        step_label = tk.Label(
            body,
            text=f"下一步：{clean_step or '先回到任务推进一小步'}",
            bg="#f7faf9",
            fg="#111827",
            font=("Microsoft YaHei UI", 9),
            wraplength=330,
            justify="left",
            anchor="w",
        )
        step_label.pack(fill="x")

        status_var = tk.StringVar(value=status)
        status_label = tk.Label(
            body,
            textvariable=status_var,
            bg="#f7faf9",
            fg="#4b5563",
            font=("Microsoft YaHei UI", 8),
            wraplength=330,
            justify="left",
            anchor="w",
        )
        if status:
            status_label.pack(fill="x", pady=(4, 0))
        self._anchor_status_var = status_var
        self._anchor_status_label = status_label

        _bind_anchor_drag(window, body, header, title_label, timer_label, step_label, status_label)

        window.update_idletasks()
        width = max(360, min(400, window.winfo_reqwidth()))
        height = window.winfo_reqheight()
        screen_w = window.winfo_screenwidth()
        x = max(12, screen_w - width - 24)
        y = 18
        window.geometry(f"{width}x{height}+{x}+{y}")
        _show_noactivate_topmost(window)

        remaining = total_secs

        def tick():
            nonlocal remaining
            if self._anchor_window is not window or not window.winfo_exists():
                self._anchor_timer = None
                return
            remaining -= 1
            if remaining > 0:
                timer_var.set(f"{remaining // 60:02d}:{remaining % 60:02d}")
                self._anchor_timer = self.root.after(1000, tick)
                return
            timer_var.set("已进入状态 ✓")
            if on_finish is not None:
                on_finish()
            self._anchor_timer = self.root.after(2500, dismiss)

        self._anchor_timer = self.root.after(1000, tick)

    def update_anchor_status(self, text: str, *, highlight: bool = False) -> None:
        window = self._anchor_window
        if window is None or not window.winfo_exists() or self._anchor_status_var is None or self._anchor_status_label is None:
            return
        self._anchor_status_var.set(text)
        self._anchor_status_label.configure(fg="#a13525" if highlight else "#4b5563")
        if text and not self._anchor_status_label.winfo_ismapped():
            self._anchor_status_label.pack(fill="x", pady=(4, 0))
        elif not text and self._anchor_status_label.winfo_ismapped():
            self._anchor_status_label.pack_forget()
        window.update_idletasks()
        x, y = window.winfo_x(), window.winfo_y()
        width = max(360, min(400, window.winfo_reqwidth()))
        height = window.winfo_reqheight()
        window.geometry(f"{width}x{height}+{x}+{y}")

    def stop(self) -> None:
        self.close_panel()
        self.close_gap_anchor()
        self.on_anchor_closed = None
        self.close_anchor_bar()
        self.close_long_away_split()
        self.close_browse_guard()
        self.close_quiz_window()
        if self.icon:
            self.icon.stop()
        self.root.destroy()
