from collections.abc import Callable, Sequence
from contextlib import contextmanager
from ctypes import WinDLL, byref, c_long
from ctypes import wintypes as w
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, DecimalException, InvalidOperation, ROUND_HALF_UP
import logging
from queue import SimpleQueue
import sqlite3
from threading import Thread
from time import monotonic
import tkinter as tk
from tkinter import ttk
from types import EllipsisType
from typing import Literal, Protocol, TypeVar

from PIL import Image, ImageDraw, ImageTk
import pystray

from config import BrowseGuardSettings, JournalSettings
from focus import QUADRANT_LABELS, Goal, parse_budget
from journal import (FocusState, TodoItem, append_focus_step, append_focus_steps, append_todo,
                     complete_focus, complete_todo, defer_focus, drop_focus, read_focus_state, set_focus,
                     sync_focus_steps, toggle_focus_step, toggle_focus_step_waiting, toggle_todo_lightweight)
from ledger import amount_text
from llm_client import MOTIVATION_UNSURE, FocusAnalysis, FocusQuestion, Grade, MotivationFollowup, Question, focus_step_key
from screen_capture import native


log = logging.getLogger(__name__)
BrowseAction = Literal["continue", "finish", "mute", "dismiss", "purpose", "purpose_continue"]
LongAwayAction = Literal["review", "fallback", "dismiss"]
ExploreAction = Literal["finish", "extend_5", "extend_10", "wrap_up", "dismiss"]
ChoreAction = Literal["settle", "extend", "mute", "dismiss"]
PanelAction = tuple[str | Callable[[], str], Callable[[], None]]
FocusDecision = Literal["save", "defer", "drop", "explore"]
_TimeboxAction = TypeVar("_TimeboxAction", ExploreAction, ChoreAction)
TITLE = "工作记账助手"
BROWSE_TITLE = "刷网页提醒"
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
FOCUS_STEP_DONE = "#8ba198"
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


class RecordTodo(Protocol):
    def __call__(self, text: str, *, quadrant: str | None = None, budget_minutes: int | None = None) -> bool: ...


@dataclass(frozen=True)
class BrowseStatus:
    plan: str
    note: str
    muted_until: str


@dataclass(frozen=True)
class FocusRefinement:
    feedback: str
    kept_steps: tuple[str, ...]
    discarded_steps: tuple[str, ...]
    clarifications: tuple[tuple[str, str], ...] = ()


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


def _bind_anchor_drag(window: tk.Toplevel, *widgets: tk.Widget, on_click: Callable[[], None] | None = None,
                      on_move: Callable[[int, int], None] | None = None) -> None:
    press: tuple[int, int] | None = None
    origin = (0, 0)
    dragging = False

    def start(event) -> None:
        nonlocal press, origin, dragging
        press = (event.x_root, event.y_root)
        origin = (window.winfo_x(), window.winfo_y())
        dragging = False

    def drag(event) -> None:
        nonlocal dragging
        if press is None:
            return
        dx, dy = event.x_root - press[0], event.y_root - press[1]
        if not dragging and dx * dx + dy * dy <= 4 ** 2:
            return
        dragging = True
        x, y = max(0, origin[0] + dx), max(0, origin[1] + dy)
        window.geometry(f"+{x}+{y}")
        if on_move is not None:
            on_move(x, y)

    def release(event) -> None:
        nonlocal press
        if press is None:
            return
        drag(event)
        press = None
        if not dragging and on_click is not None:
            on_click()

    for widget in widgets:
        widget.bind("<ButtonPress-1>", start)
        widget.bind("<B1-Motion>", drag)
        if on_click is not None:
            widget.configure(cursor="hand2")
            widget.bind("<ButtonRelease-1>", release)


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
    _bind_hover(widget, bg=bg, hover_bg=hover_bg, fg=fg if fg != hover_fg else None, hover_fg=hover_fg,
                border=border, hover_border=hover_border)
    return widget


def _browse_duration_picker(parent: tk.Frame, durations: tuple[int, ...]) -> tuple[tk.Frame, Callable[[], int]]:
    selected = 0
    small_font = (PANEL_FONT[0], 9)
    small_bold = (*small_font, "bold")
    track_bg = "#e1ede8"
    track = tk.Frame(parent, bg=track_bg, padx=2, pady=2, highlightthickness=1, highlightbackground=PANEL_BORDER)
    if len(durations) <= 5:
        buttons = []

        def select(index: int) -> None:
            nonlocal selected
            selected = index
            for pos, btn in enumerate(buttons):
                active = pos == selected
                btn.configure(bg=PANEL_CARD if active else track_bg, fg=PANEL_GREEN if active else PANEL_MUTED,
                              font=small_bold if active else small_font,
                              highlightbackground=PANEL_BORDER_STRONG if active else track_bg)

        for index, minutes in enumerate(durations):
            pill = tk.Button(track, text=f"{minutes}分", command=lambda i=index: select(i), bg=track_bg, fg=PANEL_MUTED,
                             activebackground=PANEL_CARD, activeforeground=PANEL_GREEN, font=small_font,
                             relief="flat", borderwidth=0, padx=9, pady=4, takefocus=True,
                             highlightthickness=0, cursor="hand2")
            pill.pack(side="left", padx=1)
            _bind_hover(pill, bg=track_bg, hover_bg="#eef6f2", fg=PANEL_MUTED, hover_fg=PANEL_GREEN,
                        active=lambda i=index: selected == i)
            buttons.append(pill)
        select(0)
        return track, lambda: durations[selected]

    value = tk.StringVar(master=track, value=f"{durations[0]} 分钟")
    menu_btn = tk.Menubutton(track, textvariable=value, bg=PANEL_CARD, fg=PANEL_GREEN,
                             activebackground=PANEL_TINT_HOVER, activeforeground=PANEL_GREEN,
                             font=small_bold, relief="flat", padx=10, pady=4, cursor="hand2", indicatoron=True)
    menu = tk.Menu(menu_btn, tearoff=False, bg=PANEL_CARD, fg=PANEL_INK,
                   activebackground=PANEL_TINT, activeforeground=PANEL_GREEN, font=small_font)

    def select(index: int) -> None:
        nonlocal selected
        selected = index
        value.set(f"{durations[index]} 分钟")

    for index, minutes in enumerate(durations):
        menu.add_command(label=f"{minutes} 分钟", command=lambda i=index: select(i))
    menu_btn.configure(menu=menu)
    menu_btn.pack(side="left")
    return track, lambda: durations[selected]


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


class _FocusStepEditor(tk.Frame):
    def __init__(self, parent: tk.Widget, *, enter_adds_row: bool = False):
        super().__init__(parent, bg=PANEL_CARD)
        self.rows: list[_FocusRow] = []
        self.removed_steps: list[str] = []
        self.loading = False
        self.enter_adds_row = enter_adds_row
        self.rows_frame = tk.Frame(self, bg=PANEL_CARD)
        self.rows_frame.pack(fill="x")
        self.rows_frame.columnconfigure(0, weight=1)
        self.empty_label = tk.Label(self.rows_frame, text="暂无子步", fg=PANEL_MUTED, bg=PANEL_CARD,
                                   font=PANEL_FONT, anchor="w")
        self.actions = tk.Frame(self, bg=PANEL_CARD)
        self.actions.pack(fill="x", padx=12, pady=6)
        self.add_button = _dialog_button(self.actions, "+ 新增子步", lambda: self.add_row(focus_entry=True), padx=8, pady=4)
        self.add_button.pack(side="left")

    def texts(self, kept: bool) -> tuple[str, ...]:
        texts = (" ".join(item.entry.get().split()) for item in self.rows if item.kept == kept)
        return tuple(text for text in texts if text)

    def refresh(self) -> None:
        if not self.rows:
            self.empty_label.grid(row=0, sticky="ew", padx=12, pady=6)
            return
        self.empty_label.grid_remove()
        for index, item in enumerate(self.rows):
            item.frame.grid(row=index, column=0, sticky="ew", padx=12, pady=3)
            item.frame.lift()

    def replace_steps(self, steps: tuple[str, ...]) -> None:
        for item in self.rows:
            item.frame.destroy()
        self.rows.clear()
        self.removed_steps.clear()
        for step in steps:
            self.add_row(step)
        self.refresh()

    def set_loading(self, loading: bool) -> None:
        self.loading = loading
        self.add_button.configure(state="disabled" if loading else "normal")
        for item in self.rows:
            item.entry.configure(state="readonly" if loading else "normal")

    def add_row(self, initial: str = "", *, index: int | None = None, focus_entry: bool = False) -> tk.Entry:
        window = self.winfo_toplevel()
        row = tk.Frame(self.rows_frame, highlightthickness=1)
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
        self.rows.insert(len(self.rows) if index is None else index, item)

        def remove() -> None:
            if self.loading:
                return
            at = self.rows.index(item)
            focused = window.focus_get() is entry
            if entry.get().strip():
                self.removed_steps.append(entry.get())
            self.rows.pop(at)
            row.destroy()
            self.refresh()
            if focused:
                target = self.rows[min(at, len(self.rows) - 1)].entry if self.rows else self.add_button
                target.focus_set()

        delete = tk.Button(tail, text="×", command=remove, font=PANEL_FONT, fg=FOCUS_STEP_DONE,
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
            entry.configure(bg=bg, readonlybackground=bg, fg=PANEL_INK if item.kept else FOCUS_STEP_DONE)

        def toggle(_event) -> str:
            if not self.loading:
                item.kept = not item.kept
                style(window.focus_get() is entry)
            return "break"

        def toggle_ime(event: tk.Event) -> str | None:
            if event.keycode == 191 or event.keysym in {"slash", "question"}:
                return toggle(event)
            return None

        def navigate(delta: int, *, move: bool = False) -> str:
            at = self.rows.index(item)
            target = at + delta
            if not 0 <= target < len(self.rows):
                return "break"
            if not move:
                self.rows[target].entry.focus_set()
                return "break"
            if not self.loading:
                self.rows[at], self.rows[target] = self.rows[target], self.rows[at]
                self.refresh()
            return "break"

        def next_line(_event) -> str:
            if not self.enter_adds_row or self.loading or not entry.get().strip():
                return "break"
            at = self.rows.index(item) + 1
            following = self.rows[at] if at < len(self.rows) else None
            if following is not None and following.kept and not following.entry.get().strip():
                following.entry.focus_set()
                return "break"
            self.add_row(index=at, focus_entry=True)
            return "break"

        def show_delete(_event) -> None:
            if not self.loading:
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
        entry.bind("<Control-slash>", toggle)
        entry.bind("<Control-KeyPress>", toggle_ime)
        entry.bind("<Return>", next_line)
        if self.enter_adds_row:
            # Pass Ctrl+Enter to the dialog instead of the plain Return binding.
            entry.bind("<Control-Return>", lambda _event: None)
        entry.bind("<FocusIn>", lambda _event: style(True))
        entry.bind("<FocusOut>", lambda _event: style(False))
        for key, delta in (("Up", -1), ("Down", 1)):
            entry.bind(f"<{key}>", lambda _event, delta=delta: navigate(delta))
            for modifier in ("Alt", "Control"):
                entry.bind(f"<{modifier}-{key}>", lambda _event, delta=delta: navigate(delta, move=True))
        style(False)
        if focus_entry:
            self.refresh()
            self.update_idletasks()
            entry.focus_set()
        return entry


class _FocusFeedback(tk.Entry):
    def __init__(self, parent: tk.Widget, placeholder: str):
        super().__init__(parent, font=PANEL_FONT, bg=PANEL_BG, fg=PANEL_INK, readonlybackground=PANEL_BG,
                         insertbackground=PANEL_GREEN, relief="flat", highlightthickness=1,
                         highlightbackground=PANEL_BORDER, highlightcolor=PANEL_GREEN, width=1)
        self.placeholder = placeholder
        self.showing_hint = False
        self.bind("<FocusIn>", lambda _event: self.sync_hint(True))
        self.bind("<FocusOut>", lambda _event: self.sync_hint(False))
        self.sync_hint(False)

    def text(self) -> str:
        return "" if self.showing_hint else self.get().strip()

    def clear(self) -> None:
        self.sync_hint(True)
        self.delete(0, "end")
        self.sync_hint(self.focus_get() is self)

    def sync_hint(self, focused: bool) -> None:
        if self.cget("state") == "readonly":
            return
        if focused and self.showing_hint:
            self.delete(0, "end")
            self.configure(fg=PANEL_INK)
            self.showing_hint = False
        if not focused and not self.get():
            self.insert(0, self.placeholder)
            self.configure(fg=PANEL_MUTED)
            self.showing_hint = True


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
        self._focus_editor_window: tk.Toplevel | None = None
        self._panel_focus_timer: str | None = None
        self._panel_refresh_timer: str | None = None
        self._quiz_window: tk.Toplevel | None = None
        self._browse_window: tk.Toplevel | None = None
        self._browse_manager_window: tk.Toplevel | None = None
        self._browse_manager_timer: str | None = None
        self._long_away_window: tk.Toplevel | None = None
        self._motivation_window: tk.Toplevel | None = None
        self._timebox_window: tk.Toplevel | None = None
        self._quiz_mode: str = ""
        self._busy_timer: str | None = None
        self._busy_bar: ttk.Progressbar | None = None
        self._gap_window: tk.Toplevel | None = None
        self._gap_position: tuple[int, int] | None = None
        self._gap_signature: tuple[str, tuple[str, ...], str, tuple[str, ...], bool, bool, bool] | None = None
        self._gap_detail: tk.Label | None = None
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

    def has_popup(self) -> bool:
        return any(isinstance(window, tk.Toplevel) and window is not self._gap_window
                   and window.state() != "withdrawn" for window in self.root.winfo_children())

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
                      minutes_rate: Decimal | None = None, currency_rate: Decimal | None = None,
                      rate_multipliers: Sequence[tuple[str, Decimal]] = ()) -> tuple[str, str] | None:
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
            conversion_entry = None
            amount_row = 1

            if not is_bonus and allow_overdraft and minutes_rate is not None and minutes_rate > 0:
                minutes_var = tk.StringVar()
                tk.Label(form, text="超刷分钟：", bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT).grid(
                    row=0, column=0, sticky="w", pady=4, padx=(0, 8))
                conversion_entry = ttk.Entry(form, textvariable=minutes_var, width=16, font=PANEL_FONT)
                conversion_entry.grid(row=0, column=1, sticky="ew", pady=4, ipady=3)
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

            if not is_bonus and not allow_overdraft and currency_rate is not None and currency_rate > 0:
                yuan_var = tk.StringVar()
                tk.Label(form, text="实付金额（¥）：", bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT).grid(
                    row=0, column=0, sticky="w", pady=4, padx=(0, 8))
                yuan_entry = ttk.Entry(form, textvariable=yuan_var, width=16, font=PANEL_FONT)
                yuan_entry.grid(row=0, column=1, sticky="ew", pady=4, ipady=3)
                conversion_entry = yuan_entry
                rate_hint = tk.Label(form, bg=PANEL_CARD, fg=PANEL_MUTED, font=PANEL_FONT)
                rate_hint.grid(row=0, column=2, sticky="w", padx=(6, 0))

                active_index = 0
                last_auto_note = ""
                rate_labels = [f"{name} {format(multiplier, '.2f').removesuffix('0')}x"
                               for name, multiplier in rate_multipliers]
                rate_buttons = []

                def on_yuan(*_) -> None:
                    nonlocal last_auto_note
                    multiplier = rate_multipliers[active_index][1] if rate_multipliers else Decimal(1)
                    rate_hint.configure(text=f"（{(currency_rate * multiplier).normalize():f} {unit}/元）")
                    try:
                        yuan = Decimal(yuan_var.get().strip())
                        if not yuan.is_finite() or yuan <= 0:
                            return
                        calc = (yuan * currency_rate * multiplier).quantize(Decimal("0.01"), ROUND_HALF_UP)
                    except DecimalException:
                        return
                    if calc <= 0:
                        return
                    amount_var.set(f"{calc.normalize():f}")
                    current_note = note_var.get().strip()
                    if not current_note or current_note == last_auto_note:
                        category = f"（{rate_labels[active_index]}）" if rate_labels else ""
                        last_auto_note = f"消费 ¥{yuan.normalize():f}{category}"
                        note_var.set(last_auto_note)

                def select_rate(index: int) -> None:
                    nonlocal active_index
                    active_index = index
                    for position, (shell, button) in enumerate(rate_buttons):
                        selected = position == active_index
                        border = PANEL_GREEN if selected else PANEL_BORDER
                        foreground = PANEL_CARD if selected else PANEL_GREEN
                        shell.configure(bg=border)
                        button.configure(bg=PANEL_GREEN if selected else PANEL_CARD, fg=foreground,
                                         activebackground=PANEL_GREEN_HOVER if selected else PANEL_TINT_HOVER,
                                         activeforeground=foreground, highlightbackground=border)
                    on_yuan()

                if rate_labels:
                    amount_row = 2
                    tk.Label(form, text="品类倍率：", bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT).grid(
                        row=1, column=0, sticky="w", pady=4, padx=(0, 8))
                    choices = tk.Frame(form, bg=PANEL_CARD)
                    choices.grid(row=1, column=1, columnspan=2, sticky="w", pady=4)
                    for index, label in enumerate(rate_labels):
                        shell, button = _framed_button(
                            choices, label, lambda index=index: select_rate(index),
                            font=(PANEL_FONT[0], 9), padx=6, pady=2, active=lambda index=index: index == active_index,
                        )
                        shell.pack(side="left", padx=(0, 4))
                        rate_buttons.append((shell, button))
                select_rate(0)
                yuan_var.trace_add("write", on_yuan)

            amount_label = f"增加{unit}：" if is_bonus else f"扣减{unit}："
            tk.Label(form, text=amount_label, bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT).grid(
                row=amount_row, column=0, sticky="w", pady=4, padx=(0, 8))
            amount_entry = ttk.Entry(form, textvariable=amount_var, width=24, font=PANEL_FONT)
            amount_entry.grid(row=amount_row, column=1, columnspan=2, sticky="ew", pady=4, ipady=3)

            tk.Label(form, text="说明备注：", bg=PANEL_CARD, fg=PANEL_GREEN, font=PANEL_FONT).grid(
                row=amount_row + 1, column=0, sticky="w", pady=4, padx=(0, 8))
            ttk.Entry(form, textvariable=note_var, width=24, font=PANEL_FONT).grid(
                row=amount_row + 1, column=1, columnspan=2, sticky="ew", pady=4, ipady=3)

            def submit() -> None:
                validate_and_close(amount_var.get(), note_var.get())

            action_text = "确认加分" if is_bonus else "确认补扣" if allow_overdraft else "确认兑换"
            _dialog_button(footer, action_text, submit, primary=True).pack(side="right")
            _dialog_button(footer, "取消", window.destroy).pack(side="right", padx=(0, 8))
            self._wait_dialog(window, body, conversion_entry or amount_entry, submit, min_body_width=wrap)
        return result

    def close_panel(self) -> bool:
        window = self._panel_window
        if window is None:
            return False
        self._panel_window = None
        if self._focus_editor_window is not None and self._focus_editor_window.winfo_exists():
            self._focus_editor_window.destroy()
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

    def _prompt_steps_source(self, focus: TodoItem) -> str | None:
        source = None
        with self._modal_dialog("从文本整理步骤", keep_panel=True, min_width=520) as (window, _, body, footer, wrap):
            tk.Label(body, text=f"🎯 {focus.title}", fg=PANEL_GREEN, bg=PANEL_CARD,
                     font=(PANEL_FONT[0], PANEL_FONT[1], "bold"), wraplength=wrap - 24,
                     anchor="w", justify="left").pack(fill="x", padx=12, pady=(10, 2))
            tk.Label(body, text="粘贴聊天记录、草稿或大纲，整理成当前焦点的可执行子步", fg=PANEL_MUTED, bg=PANEL_CARD,
                     font=PANEL_FONT, wraplength=wrap - 24, anchor="w", justify="left").pack(fill="x", padx=12, pady=(2, 8))
            shell, editor = _text_box(body, height=8, width=54)
            shell.pack(fill="x", padx=12)
            try:
                clipboard = window.clipboard_get()
            except tk.TclError:
                clipboard = ""
            if clipboard.strip():
                editor.insert("1.0", clipboard)
                editor.tag_add("sel", "1.0", "end-1c")
            error = tk.Label(body, bg=PANEL_CARD, fg=PANEL_ERROR, font=PANEL_FONT, anchor="w")
            error.pack(fill="x", padx=12, pady=(4, 8))

            def submit(_event=None) -> str:
                nonlocal source
                text = editor.get("1.0", "end-1c").strip()
                if not text:
                    error.configure(text="请先粘贴或输入一段文本")
                    return "break"
                source = text
                window.destroy()
                return "break"

            cancel = _dialog_button(footer, "取消", window.destroy, subtle=True)
            cancel.pack(side="right")
            organize = _dialog_button(footer, "整理步骤", submit, primary=True)
            organize.pack(side="right", padx=(0, 5))
            editor.bind("<Control-Return>", submit)
            window.bind("<Control-Return>", submit)

            def activate_button() -> None:
                focused = window.focus_get()
                if focused in (cancel, organize):
                    focused.invoke()

            self._wait_dialog(window, body, editor, activate_button, min_body_width=wrap)
        return source

    def _edit_focus_steps(
        self, focus: TodoItem,
        ask: Callable[[tuple[str, ...], Callable[[tuple[FocusQuestion, ...] | str], None]], None] | None,
        analyze: Callable[[FocusRefinement, Callable[[FocusAnalysis | str], None]], None] | None,
        is_current: Callable[[], bool], allow_exploration: Callable[[], bool],
    ) -> tuple[FocusDecision, tuple[str, ...], str | None, int | None | EllipsisType] | None:
        chosen = None
        with self._modal_dialog("理一下这件事", keep_panel=True, min_width=540) as (window, _, body, footer, wrap):
            tk.Label(body, text=f"🎯 {focus.title}", fg=PANEL_GREEN, bg=PANEL_CARD,
                     font=(PANEL_FONT[0], PANEL_FONT[1], "bold"), wraplength=wrap - 24,
                     anchor="w", justify="left").pack(fill="x", padx=12, pady=(10, 2))
            quadrant_keys = {label: key for key, label in QUADRANT_LABELS.items()}
            initial_meta = (focus.quadrant_label or "不分类", str(focus.budget_minutes or ""))
            displayed_defaults = list(initial_meta)
            quadrant_value = tk.StringVar(master=window, value=initial_meta[0])
            minutes_value = tk.StringVar(master=window)
            metadata = tk.Frame(body, bg=PANEL_CARD)
            quadrant = ttk.OptionMenu(metadata, quadrant_value, initial_meta[0], "不分类", *quadrant_keys)
            minutes = tk.Spinbox(metadata, values=("", 10, 15, 30, 45, 90), width=5, textvariable=minutes_value,
                                 font=PANEL_FONT)
            minutes_value.set(initial_meta[1])
            for label, widget in (("分类", quadrant), ("预计分钟", minutes)):
                tk.Label(metadata, text=label, fg=PANEL_MUTED, bg=PANEL_CARD, font=PANEL_FONT).pack(side="left")
                widget.pack(side="left", padx=(3, 8))

            def refresh_metadata(*_args) -> None:
                label = quadrant_value.get()
                minutes_text = minutes_value.get().strip()
                detail = " · ".join(part for part in (label if label != "不分类" else "",
                                                      f"{minutes_text}m" if minutes_text else "") if part)
                arrow = "▾" if metadata.winfo_manager() else "▸"
                metadata_button.configure(text=f"{arrow} 分类 / 预计时间" + (f"（{detail}）" if detail else ""))

            def toggle_metadata() -> None:
                if metadata.winfo_manager():
                    metadata.pack_forget()
                    refresh_metadata()
                    return
                metadata.pack(fill="x", padx=12, pady=(0, 6), after=metadata_button)
                refresh_metadata()

            metadata_button = _dialog_button(body, "", toggle_metadata, subtle=True, padx=6, pady=2)
            metadata_button.pack(anchor="w", padx=12, pady=(2, 5))
            quadrant_value.trace_add("write", refresh_metadata)
            minutes_value.trace_add("write", refresh_metadata)
            refresh_metadata()

            editor = _FocusStepEditor(body, enter_adds_row=True)
            editor.pack(fill="x")
            editor.replace_steps(tuple(f"{step.text} #等待" if step.waiting else step.text
                                       for step in focus.steps if not step.done) + ("",))

            extras = tk.Frame(body, bg=PANEL_CARD)
            extras.pack(fill="x", padx=12)
            extras.columnconfigure(0, weight=1)
            status = tk.Label(extras, bg=PANEL_CARD, font=PANEL_FONT, anchor="w", justify="left", wraplength=wrap - 24)
            questions_area = tk.Frame(extras, bg=PANEL_BG, padx=8, pady=6)
            notice = tk.Label(extras, bg=PANEL_TINT, font=PANEL_FONT, anchor="w", justify="left", wraplength=wrap - 40,
                              padx=8, pady=5)
            form = tk.Frame(extras, bg=PANEL_CARD)
            feedback = _FocusFeedback(form, "补充一句纠偏…")
            feedback.pack(side="left", fill="both", expand=True, padx=(0, 6), ipadx=5)
            answers: list[tuple[str, tk.Entry]] = []
            question_buttons: list[tk.Button] = []
            clarifications: tuple[tuple[str, str], ...] = ()
            pending: str | None = None
            results: SimpleQueue[tuple[FocusQuestion, ...] | FocusAnalysis | str] = SimpleQueue()

            def show_status(message: str, *, error: bool = False) -> None:
                if message:
                    status.configure(text=message, fg=PANEL_ERROR if error else PANEL_MUTED)
                    status.grid(row=0, column=0, sticky="ew", pady=(0, 6))
                    return
                status.grid_remove()

            def choose(action: FocusDecision) -> None:
                nonlocal chosen
                if pending is not None:
                    return
                if not is_current():
                    window.destroy()
                    return
                if action in ("defer", "drop"):
                    chosen = (action, (), None, ...)
                    window.destroy()
                    return
                raw = minutes_value.get().strip()
                budget = parse_budget(raw) if raw else None
                if raw and budget is None:
                    show_status("请输入正整数分钟，或清空预计时间。", error=True)
                    if not metadata.winfo_manager():
                        toggle_metadata()
                    minutes.focus_set()
                    return
                label = quadrant_value.get()
                selected = quadrant_keys.get(label, "") if label != displayed_defaults[0] else None
                changed_budget = budget if raw != displayed_defaults[1] else ...
                chosen = (action, editor.texts(True), "explore" if action == "explore" else selected,
                          (budget or 10) if action == "explore" else changed_budget)
                window.destroy()

            save_button = _dialog_button(footer, "保存步骤", lambda: choose("save"), primary=True)
            save_button.pack(side="right")
            _dialog_button(footer, "取消", window.destroy, subtle=True).pack(side="right", padx=(0, 5))
            defer_button = _dialog_button(footer, "延后", lambda: choose("defer"))
            drop_button = _dialog_button(footer, "砍掉", lambda: choose("drop"))
            explore_button = _dialog_button(footer, "转为限时探索", lambda: choose("explore"), primary=True)

            def set_loading(loading: bool) -> None:
                editor.set_loading(loading)
                state = "disabled" if loading else "normal"
                for button in (save_button, defer_button, drop_button, explore_button, *question_buttons):
                    button.configure(state=state)
                for entry in (feedback, *(entry for _, entry in answers)):
                    entry.configure(state="readonly" if loading else "normal")
                rework_button.configure(state="disabled" if loading or answers else "normal")
                help_button.configure(state="normal" if not loading and not answers and ask and analyze else "disabled")

            def close_questions() -> None:
                questions_area.grid_remove()
                for widget in questions_area.winfo_children():
                    widget.destroy()
                answers.clear()
                question_buttons.clear()

            def focus_last_step() -> None:
                window.update_idletasks()
                (editor.rows[-1].entry if editor.rows else editor.add_button).focus_set()

            def dismiss_questions() -> None:
                close_questions()
                show_status("")
                set_loading(False)
                focus_last_step()

            def render_questions(questions: tuple[FocusQuestion, ...]) -> None:
                tk.Label(questions_area, text="先确认一下", bg=PANEL_BG, fg=PANEL_GREEN,
                         font=(PANEL_FONT[0], PANEL_FONT[1], "bold"), anchor="w").pack(fill="x")
                for question in questions:
                    tk.Label(questions_area, text=question.question, bg=PANEL_BG, fg=PANEL_INK, font=PANEL_FONT,
                             anchor="w", justify="left", wraplength=wrap - 45).pack(fill="x", pady=(5, 2))
                    options = tk.Frame(questions_area, bg=PANEL_BG)
                    options.pack(fill="x")
                    answer_value = tk.StringVar(master=window)
                    answer = tk.Entry(questions_area, textvariable=answer_value, font=PANEL_FONT, width=1)
                    for column, option in enumerate(question.options):
                        button = _dialog_button(options, option, lambda value=answer_value, text=option: value.set(text),
                                                padx=5, pady=2)
                        button.configure(wraplength=(wrap - 54) // len(question.options))
                        button.grid(row=0, column=column, sticky="nsew", padx=(0, 4))
                        options.columnconfigure(column, weight=1, uniform="option")
                        question_buttons.append(button)
                    answer.pack(fill="x", pady=(3, 1))
                    answers.append((question.question, answer))
                    answer.bind("<Return>", lambda _event: generate())
                    answer.bind("<Control-Return>", lambda _event: "break")
                controls = tk.Frame(questions_area, bg=PANEL_BG)
                controls.pack(fill="x", pady=(5, 0))
                for label, run, primary in (
                    ("生成步骤", generate, True),
                    ("跳过直接生成", lambda: generate(skip=True), False),
                    ("收起", dismiss_questions, False),
                ):
                    button = _dialog_button(controls, label, run, primary=primary, padx=6, pady=3)
                    button.pack(side="left", padx=(0, 5))
                    question_buttons.append(button)
                questions_area.grid(row=1, column=0, sticky="ew", pady=(0, 8))
                window.update_idletasks()
                answers[0][1].focus_set()

            def render_analysis(analysis: FocusAnalysis) -> None:
                key_set = {focus_step_key(step.text) for step in focus.steps}
                key_set.update(map(focus_step_key, (*editor.texts(True), *editor.texts(False), *editor.removed_steps)))
                trailing_blank = bool(editor.rows and editor.rows[-1].kept and not editor.rows[-1].entry.get().strip())
                for step in analysis.steps:
                    key = focus_step_key(step)
                    if key and key not in key_set:
                        editor.add_row(step, index=len(editor.rows) - int(trailing_blank))
                        key_set.add(key)
                if not trailing_blank:
                    editor.add_row()
                editor.refresh()

                explore = analysis.suggested_quadrant == "explore"
                suggested = ("探索", str(analysis.suggested_budget_minutes or focus.budget_minutes or 10)) if explore else initial_meta
                # Keep user edits separate from the previewed values in the collapsed row.
                for index, var in enumerate((quadrant_value, minutes_value)):
                    if var.get() == displayed_defaults[index]:
                        displayed_defaults[index] = suggested[index]
                        var.set(suggested[index])
                labels = [analysis.verdict_label] if analysis.verdict != "do_now" else []
                if explore:
                    labels.append("限时探索")
                notice.grid_remove()
                if labels:
                    notice.configure(text=" · ".join((*labels, analysis.reason)),
                                     fg=FOCUS_COLORS[analysis.verdict_label])
                    notice.grid(row=2, column=0, sticky="ew", pady=(0, 8))
                for button, visible in (
                    (explore_button, explore and allow_exploration()),
                    (defer_button, analysis.verdict == "defer"),
                    (drop_button, analysis.verdict == "drop"),
                ):
                    button.pack_forget()
                    if visible:
                        button.pack(side="left", padx=(0, 5))
                form.grid(row=3, column=0, sticky="ew", pady=(0, 8))

            def receive() -> None:
                nonlocal pending
                if results.empty():
                    pending = self.root.after(50, receive)
                    return
                pending = None
                outcome = results.get_nowait()
                if not is_current():
                    window.destroy()
                    return
                show_status("")
                if isinstance(outcome, str):
                    set_loading(False)
                    feedback.sync_hint(window.focus_get() is feedback)
                    show_status(outcome, error=True)
                    return
                if isinstance(outcome, tuple):
                    render_questions(outcome)
                    set_loading(False)
                    return
                was_answering = bool(answers)
                close_questions()
                render_analysis(outcome)
                set_loading(False)
                feedback.clear()
                if was_answering:
                    focus_last_step()

            def start_request(message: str) -> bool:
                nonlocal pending
                if pending is not None:
                    return False
                if not is_current():
                    window.destroy()
                    return False
                pending = self.root.after(50, receive)
                show_status(message)
                set_loading(True)
                return True

            def help_me() -> None:
                if ask is not None and analyze is not None and start_request("正在想问题…"):
                    ask(editor.texts(True), results.put)

            def generate(_event=None, *, skip: bool = False, rework: bool = False) -> str:
                nonlocal clarifications
                if analyze is None or (rework and answers):
                    return "break"
                if not start_request("正在重理…" if rework else "正在理步骤…"):
                    return "break"
                if not rework:
                    clarifications = () if skip else tuple((question, entry.get().strip()) for question, entry in answers)
                kept = editor.texts(True)
                kept_keys = set(map(focus_step_key, kept))
                discarded = tuple(dict.fromkeys(text for text in (*editor.texts(False), *editor.removed_steps)
                                                if focus_step_key(text) not in kept_keys))
                analyze(FocusRefinement(feedback.text() if rework else "", kept, discarded, clarifications), results.put)
                return "break"

            help_button = _dialog_button(editor.actions, "帮我理", help_me, padx=8, pady=4)
            help_button.pack(side="left", padx=(6, 0))
            rework_button = _dialog_button(form, "重理", lambda: generate(rework=True), padx=8, pady=3)
            rework_button.pack(side="right")
            feedback.bind("<Return>", lambda _event: generate(rework=True))
            feedback.bind("<Control-Return>", lambda _event: "break")
            set_loading(False)

            def save_shortcut(_event) -> str:
                focused = window.focus_get()
                if focused is not feedback and all(focused is not entry for _, entry in answers):
                    choose("save")
                return "break"

            def submit() -> None:
                button = window.focus_get()
                if isinstance(button, tk.Button):
                    button.invoke()

            window.bind("<Control-Return>", save_shortcut)
            self._focus_editor_window = window
            try:
                self._wait_dialog(window, body, editor.rows[-1].entry, submit, min_body_width=wrap, max_body_height=460,
                                  dynamic_height=True)
            finally:
                self._focus_editor_window = None
                if pending is not None:
                    self.root.after_cancel(pending)
        return chosen

    def _confirm_extracted_steps(
        self, focus: TodoItem, steps: tuple[str, ...],
        reextract: Callable[[FocusRefinement, Callable[[tuple[str, ...] | str], None]], None],
        is_current: Callable[[], bool],
    ) -> tuple[str, ...] | None:
        chosen = None
        with self._modal_dialog("整理出来的步骤", keep_panel=True, min_width=540) as (window, _, body, footer, wrap):
            tk.Label(body, text=f"🎯 {focus.title}", fg=PANEL_GREEN, bg=PANEL_CARD,
                     font=(PANEL_FONT[0], PANEL_FONT[1], "bold"), wraplength=wrap - 24,
                     anchor="w", justify="left").pack(fill="x", padx=12, pady=(10, 2))
            tk.Frame(body, bg=PANEL_BORDER, height=1).pack(fill="x", padx=12, pady=(4, 6))
            tk.Label(body, text="下一步（点左侧色条或 Ctrl+/ 选/弃 · Alt+↑↓ 调序）", fg=PANEL_MUTED, bg=PANEL_CARD,
                     font=PANEL_FONT, anchor="w").pack(fill="x", padx=12, pady=(0, 4))
            editor = _FocusStepEditor(body)
            editor.pack(fill="x")
            editor.replace_steps(steps)
            pending: str | None = None
            previous_discards: tuple[str, ...] = ()

            form = tk.Frame(body, bg=PANEL_CARD)
            form.pack(fill="x", padx=12, pady=(2, 10))
            feedback = _FocusFeedback(form, "补充一句整理要求，如：合并前两条、保留具体参数")
            feedback.pack(side="left", fill="both", expand=True, padx=(0, 6), ipadx=5)
            status = tk.Label(body, bg=PANEL_CARD, fg=PANEL_MUTED, font=PANEL_FONT, anchor="w",
                              wraplength=wrap - 24, justify="left")

            def adopt() -> None:
                nonlocal chosen
                chosen = editor.texts(True)
                window.destroy()

            def set_loading(loading: bool) -> None:
                editor.set_loading(loading)
                for button in (refine_button, write_button):
                    button.configure(state="disabled" if loading else "normal")
                feedback.configure(state="readonly" if loading else "normal")

            def refine(_event=None) -> str:
                nonlocal pending
                if pending is not None:
                    return "break"
                kept = editor.texts(True)
                kept_keys = {text.casefold() for text in kept}
                discarded = tuple(text for text in previous_discards if text.casefold() not in kept_keys)
                refinement = FocusRefinement(feedback.text(), kept, tuple(dict.fromkeys((*discarded, *editor.texts(False)))))
                results: SimpleQueue[tuple[str, ...] | str] = SimpleQueue()

                # The main action queue waits for this modal to close.
                def receive() -> None:
                    nonlocal pending, previous_discards
                    if results.empty():
                        pending = self.root.after(50, receive)
                        return
                    outcome = results.get_nowait()
                    pending = None
                    if not is_current():
                        window.destroy()
                        return
                    set_loading(False)
                    if isinstance(outcome, str):
                        feedback.sync_hint(window.focus_get() is feedback)
                        status.configure(text=outcome, fg=PANEL_ERROR)
                        return
                    previous_discards = refinement.discarded_steps
                    feedback.clear()
                    status.pack_forget()
                    editor.replace_steps(outcome)

                pending = self.root.after(50, receive)
                set_loading(True)
                status.configure(text="正在重理…", fg=PANEL_MUTED)
                status.pack(fill="x", padx=12, pady=(0, 8))
                reextract(refinement, results.put)
                return "break"

            refine_button = _dialog_button(form, "重理", refine, padx=8, pady=3)
            refine_button.pack(side="right")
            feedback.bind("<Return>", refine)
            cancel = _dialog_button(footer, "取消", window.destroy, subtle=True)
            cancel.pack(side="right")
            write_button = _dialog_button(footer, "写入笔记", adopt, primary=True)
            write_button.pack(side="right", padx=(0, 5))

            def submit() -> None:
                button = window.focus_get()
                if isinstance(button, tk.Button):
                    button.invoke()

            try:
                self._wait_dialog(window, body, cancel, submit, min_body_width=wrap, max_body_height=460,
                                  dynamic_height=True)
            finally:
                if pending is not None:
                    self.root.after_cancel(pending)
        return chosen

    def toggle_panel(self, primary: tuple[PanelAction, ...], secondary: tuple[PanelAction, ...], *,
                     summary: Callable[[], tuple[str, int, str]], unit: str,
                     enqueue: Callable[[Callable[[], None]], None], todo: RecordTodo | None,
                     activate: Callable[[int], bool], browse_status: Callable[[], BrowseStatus],
                     manage_browse: Callable[[], None], end_browse_plan: Callable[[], str],
                     restore_browse: Callable[[], str], focus_settings: JournalSettings | None = None,
                     analyze_focus: Callable[
                         [FocusState, Callable[[FocusAnalysis | str], None], FocusRefinement], None
                     ] | None = None,
                     ask_focus_questions: Callable[
                         [FocusState, tuple[str, ...], Callable[[tuple[FocusQuestion, ...] | str], None]], None
                     ] | None = None,
                     extract_focus_steps: Callable[
                         [FocusState, str, Callable[[tuple[str, ...] | str], None], FocusRefinement | None], None
                     ] | None = None,
                     sync_focus: Callable[[FocusState, TodoItem | None, bool], TodoItem | None] | None = None,
                     focus_minutes: Callable[[TodoItem], float] | None = None,
                     start_exploration: Callable[[str, int | None], bool] | None = None,
                     allow_focus_exploration: Callable[[], bool] | None = None,
                     exploration_status: Callable[[], str] | None = None,
                     finish_exploration: Callable[[], None] | None = None) -> None:
        if self.close_panel() or self.modal or self.root.grab_current() is not None or self._focus_browse_manager():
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

        browse_rows = tk.Frame(panel, bg=bg)
        browse_rows.columnconfigure(0, weight=1)
        browse_feedback_until = 0.0
        browse_feedback = tk.Label(browse_rows, bg=bg, fg=green, font=font, anchor="w")
        browse_feedback.grid(row=3, column=0, sticky="ew")

        def inline_browse_action(action: Callable[[], str]) -> None:
            window.focus_force()

            def apply() -> None:
                nonlocal browse_feedback_until
                message = action()
                if self._panel_window is window:
                    browse_feedback.configure(text=message)
                    browse_feedback_until = monotonic() + 3.5
                    refresh()

            enqueue(apply)

        def browse_row(index: int, actions: tuple[tuple[str, Callable[[], object]], ...]) -> tuple[tk.Frame, tk.Label]:
            row = tk.Frame(browse_rows, bg=PANEL_TINT, padx=8, pady=4, highlightthickness=1,
                           highlightbackground=PANEL_BORDER)
            row.grid(row=index, column=0, sticky="ew", pady=(0, 4))
            row.columnconfigure(0, weight=1)
            label = tk.Label(row, bg=PANEL_TINT, fg=green, font=font, anchor="w", justify="left",
                             wraplength=round(335 * scale))
            label.grid(row=0, column=0, sticky="ew")
            for column, (text, run) in enumerate(actions, 1):
                btn = _dialog_button(row, text, run, padx=6, pady=2)
                btn.grid(row=0, column=column, padx=(4, 0))
                btn.bind("<Return>", lambda _event, btn=btn: btn.invoke())
            return row, label

        plan_row, plan_label = browse_row(1, (("管理", lambda: perform(manage_browse)),
                                             ("结束", lambda: inline_browse_action(end_browse_plan))))
        muted_row, muted_label = browse_row(2, (("管理", lambda: perform(manage_browse)),
                                               ("恢复", lambda: inline_browse_action(restore_browse))))
        explore_row, explore_label = browse_row(0, (("结束", lambda: perform(finish_exploration)),))
        plan_note = tk.Label(plan_row, bg=PANEL_TINT, fg=muted, font=(font[0], 9), anchor="w")
        plan_note.grid(row=1, column=0, columnspan=3, sticky="ew")

        def refresh_browse() -> None:
            view = browse_status()
            exploration = exploration_status() if exploration_status is not None and finish_exploration is not None else ""
            explore_label.configure(text=exploration)
            plan_label.configure(text=view.plan)
            plan_note.configure(text=f"目标：{_one_line(view.note, 30)}" if view.note else "")
            muted_label.configure(text=f"刷网页提醒已免打扰（至 {view.muted_until}）" if view.muted_until else "")
            has_feedback = browse_feedback_until > monotonic()
            for widget, visible in ((explore_row, exploration), (plan_row, view.plan), (plan_note, view.note),
                                    (muted_row, view.muted_until),
                                    (browse_feedback, has_feedback)):
                if visible:
                    widget.grid()
                    continue
                widget.grid_remove()
            if not (exploration or view.plan or view.muted_until or has_feedback):
                browse_rows.pack_forget()
                return
            if not browse_rows.winfo_manager():
                browse_rows.pack(fill="x", after=header, pady=(6, 0))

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

        quadrant_pick = tk.StringVar(master=window)
        budget_pick = tk.IntVar(master=window)

        def entered_goal() -> Goal:
            return Goal(entry.get(), quadrant_pick.get(), budget_pick.get() or None)

        def submit(_event=None) -> str:
            goal = entered_goal()
            if start_exploration is not None and goal.quadrant == "explore":
                if start_exploration(goal.title, goal.budget_minutes or 10):
                    self.close_panel()
                return "break"
            if todo is None:
                return "break"
            saved = (todo(goal.title, quadrant=goal.quadrant or None, budget_minutes=goal.budget_minutes)
                     if goal != Goal(goal.title) else todo(goal.title))
            if saved:
                self.close_panel()
            return "break"

        record = button(task, "记录", submit, primary=True)
        if todo is None:
            record.configure(state="disabled", takefocus=False, bg="#e4ece8", highlightbackground="#d8e6e0")
        record.pack(side="right", fill="y")
        entry.bind("<Return>", submit)

        if todo is not None:
            task.pack_configure(pady=(0, 3))
            metadata = tk.Frame(panel, bg=bg)
            metadata.pack(fill="x", pady=(0, 9))
            quadrants = tk.Frame(metadata, bg=bg)
            budgets = tk.Frame(metadata, bg=bg)
            quadrants.pack(side="left")
            budgets.pack(side="left", padx=6)
            meta_buttons = []

            def refresh_pills() -> None:
                exploring = quadrant_pick.get() == "explore"
                record.configure(text="开始限时探索" if exploring and start_exploration is not None else "记录")
                if focus_settings is not None:
                    focus_record.configure(state="disabled" if exploring and start_exploration is not None else "normal")
                for widget, var, value in meta_buttons:
                    selected = var.get() == value
                    widget.configure(bg=PANEL_TINT_HOVER if selected else PANEL_CARD,
                                     highlightbackground=PANEL_BORDER_STRONG if selected else PANEL_BORDER,
                                     font=(font[0], 9, "bold" if selected else "normal"))
                if exploring:
                    ten_minutes.pack(side="left", padx=(0, 2), before=fifteen_minutes)
                if not exploring:
                    ten_minutes.pack_forget()
                center_panel()

            def pick_meta(var: tk.Variable, value: str | int, empty: str | int) -> None:
                var.set(empty if var.get() == value else value)
                if var is quadrant_pick and quadrant_pick.get() == "explore" and budget_pick.get() == 0:
                    budget_pick.set(10)
                if var is quadrant_pick and quadrant_pick.get() != "explore" and budget_pick.get() == 10:
                    budget_pick.set(0)
                refresh_pills()

            def pill(parent: tk.Frame, label: str, var: tk.Variable, value: str | int, empty: str | int) -> tk.Button:
                widget = tk.Button(parent, text=label, command=lambda: pick_meta(var, value, empty), bg=card, fg=green,
                                   activebackground=PANEL_TINT, font=(font[0], 9), relief="flat", padx=4, pady=2,
                                   borderwidth=0, highlightthickness=1, highlightbackground=PANEL_BORDER,
                                   highlightcolor=green, cursor="hand2")
                widget.bind("<Return>", lambda _event: widget.invoke())
                meta_buttons.append((widget, var, value))
                return widget

            for key, label in QUADRANT_LABELS.items():
                pill(quadrants, label, quadrant_pick, key, "").pack(side="left", padx=(0, 2))
            ten_minutes = pill(budgets, "10m", budget_pick, 10, 0)
            fifteen_minutes = pill(budgets, "15m", budget_pick, 15, 0)
            fifteen_minutes.pack(side="left", padx=(0, 2))
            for minutes in (30, 45, 90):
                pill(budgets, f"{minutes}m", budget_pick, minutes, 0).pack(side="left", padx=(0, 2))

        focus_view = None
        filler_view = None
        step_page = 0
        reviewing = None
        focus_layout = None
        cue_label = None
        goal_label = None
        step_buttons: list[tuple[tk.Button, tk.Button]] = []
        request_buttons: list[tuple[tk.Button, bool]] = []
        focus_feedback = tk.StringVar(master=window)

        def set_request_states() -> None:
            for widget, available in request_buttons:
                widget.configure(state="normal" if available and reviewing is None else "disabled")

        def refresh_steps(focus: TodoItem, cue: str) -> None:
            if cue_label is not None:
                cue_label.configure(text=cue, fg=green if focus.next_step is not None else muted)
            first = step_page * 4
            for step, (btn, wait) in zip(focus.steps[first:first + 4], step_buttons, strict=True):
                mark = "✓" if step.done else ("⏳" if step.waiting else "□")
                color = FOCUS_STEP_DONE if step.done else green
                btn.configure(text=f"{mark}  {_one_line(step.text, 30)}", fg=color, activeforeground=color)
                if step.done:
                    wait.pack_forget()
                    continue
                wait.configure(text="恢复" if step.waiting else "等")
                if not wait.winfo_manager():
                    wait.pack(side="right", padx=(4, 0), before=btn)

        def refresh_goal(focus: TodoItem) -> None:
            if goal_label is not None:
                spent = focus_minutes(focus) if focus_minutes is not None and focus.budget_minutes else 0.0
                over = focus.budget_minutes is not None and spent > focus.budget_minutes
                goal_label.configure(text=focus.goal.description(spent, compact=True),
                                     fg=FOCUS_COLORS["建议延后"] if over else muted)

        def draw_focus(state: FocusState, filler: TodoItem | None) -> None:
            nonlocal focus_view, filler_view, step_page, focus_layout, cue_label, goal_label
            focus_view, filler_view = state, filler
            focus = state.current
            todos = state.open_todos
            lightweight = state.lightweight_todos
            layout = None
            if focus is not None:
                identity = (state.when.date(), focus.line_index, focus.title)
                next_step = focus.next_step
                waiting = bool(focus.waiting_steps)
                show_gap = waiting or filler is not None
                cue = "主线等待推进中" if waiting else ""
                if show_gap and next_step is not None:
                    cue = f"此刻可做：{_one_line(next_step.text, 32)}"
                last_page = max(0, (len(focus.steps) - 1) // 4)
                if focus_layout is None or focus_layout[0] != identity:
                    step_page = focus.steps.index(next_step) // 4 if next_step is not None else 0
                step_page = min(step_page, last_page)
                layout = (identity, focus.goal, focus.necessity, len(focus.steps), step_page, show_gap, bool(cue),
                          len(todos) == 1, lightweight, filler)
                if layout == focus_layout:
                    refresh_steps(focus, cue)
                    refresh_goal(focus)
                    set_request_states()
                    return
            focus_layout = layout
            cue_label = None
            goal_label = None
            step_buttons.clear()
            request_buttons.clear()
            previous = window.focus_get()
            if previous is not None and str(previous).startswith(f"{focus_card}."):
                entry.focus_set()
            for child in focus_card.winfo_children():
                child.destroy()
            tk.Label(focus_card, textvariable=focus_feedback, bg=card, fg=muted, font=(font[0], 9),
                     anchor="w", justify="left", wraplength=round(410 * scale)).pack(side="bottom", fill="x")

            def label(text: str, color: str = green, *, bold: bool = False) -> tk.Label:
                widget = tk.Label(focus_card, text=text, bg=card, fg=color, anchor="w",
                                  font=(font[0], 9, "bold" if bold else "normal"))
                widget.pack(fill="x")
                return widget

            def action(parent: tk.Frame, text: str, run: Callable[[], None], *, primary: bool = False) -> tk.Button:
                btn = _dialog_button(parent, text, run, primary=primary, padx=6, pady=2)
                btn.bind("<Return>", lambda _event: btn.invoke())
                return btn

            def edit_todo(edit, item: TodoItem, source: FocusState) -> None:
                path = edit(focus_settings, item.line_index, source.when, expected=item) if _is_today(source) else None
                changed(path is not None)

            def pick_todo(item: TodoItem, source: FocusState) -> None:
                if item.quadrant == "explore" and start_exploration is not None:
                    current = read_focus_state(focus_settings, source.when)
                    if not _is_today(source) or not any(item.same_snapshot(entry) for entry in current.open_todos):
                        changed(False)
                        return
                    if start_exploration(item.title, item.budget_minutes):
                        self.close_panel()
                    return
                edit_todo(set_focus, item, source)

            def choose() -> None:
                source = read_focus_state(focus_settings)
                item = self._choose_focus(source, tag_todo=lambda item: edit_todo(toggle_todo_lightweight, item, source))
                if self._panel_window is not window:
                    return
                if item is not None:
                    pick_todo(item, source)
                if self._panel_window is window:
                    entry.focus_force()

            if focus is None:
                add_step.pack_forget()
                label("当前焦点", bold=True)
                for item in todos[:5]:
                    row = tk.Frame(focus_card, bg=card)
                    row.pack(fill="x", pady=(2, 0))
                    action(row, "取消轻" if item.lightweight else "标为轻",
                           lambda item=item: edit_todo(toggle_todo_lightweight, item, state)).pack(side="right", padx=(4, 0))
                    btn = action(row, _one_line(item.title, 32), lambda item=item: pick_todo(item, state))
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
            if focus.goal.description():
                goal_label = label("", muted)
                refresh_goal(focus)
            label(f"🎯 {_one_line(focus.title, 33)}", bold=True)
            if focus.necessity:
                color = FOCUS_COLORS.get(focus.necessity.split(" — ", 1)[0], muted)
                label(f"必要性：{_one_line(focus.necessity, 32)}", color)
            if cue:
                cue_label = label(cue)
            first = step_page * 4
            for index in range(first, min(first + 4, len(focus.steps))):
                row = tk.Frame(focus_card, bg=card)
                row.pack(fill="x", pady=(2, 0))

                def toggle(edit, index=index) -> None:
                    source = focus_view
                    path = edit(focus_settings, index, source.when, expected=source.current) if _is_today(source) else None
                    changed(path is not None)

                wait = action(row, "", lambda toggle=toggle: toggle(toggle_focus_step_waiting))
                btn = action(row, "", lambda toggle=toggle: toggle(toggle_focus_step))
                btn.configure(anchor="w")
                btn.pack(side="left", fill="x", expand=True)
                step_buttons.append((btn, wait))
            refresh_steps(focus, cue)

            if last_page:
                pages = tk.Frame(focus_card, bg=card)
                pages.pack(anchor="w", pady=(2, 0))

                def turn(offset: int) -> None:
                    nonlocal step_page
                    step_page += offset
                    draw_focus(focus_view, filler_view)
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

            def resolve(edit) -> None:
                source = focus_view
                path = edit(focus_settings, source.when, expected=source.current) if _is_today(source) else None
                changed(path is not None)

            actions = tk.Frame(focus_card, bg=card)
            actions.pack(fill="x", pady=(5, 0))
            review_button = action(actions, "理一下", review, primary=True)
            review_button.pack(side="left", padx=(0, 4))
            extract_button = action(actions, "贴步骤", paste_steps)
            extract_button.pack(side="left", padx=(0, 4))
            request_buttons.extend(((review_button, True), (extract_button, extract_focus_steps is not None)))
            set_request_states()
            switch = action(actions, "切换", choose)
            switch.pack(side="left", padx=(0, 4))
            if len(todos) == 1:
                switch.configure(state="disabled")
            for text, edit in (("完成", complete_focus), ("延后", defer_focus), ("砍掉", drop_focus)):
                action(actions, text, lambda edit=edit: resolve(edit)).pack(side="left", padx=(0, 4))
            if show_gap:
                action(actions, "浮条", lambda: update_focus(read_focus_state(focus_settings), wake=True)).pack(side="left")

        def update_focus(state: FocusState, *, pick: TodoItem | None = None,
                         wake: bool = False, redraw: bool = False) -> None:
            filler = sync_focus(state, pick, wake) if sync_focus is not None else None
            if (redraw or focus_view is None or state.items != focus_view.items
                    or state.when.date() != focus_view.when.date() or filler != filler_view):
                draw_focus(state, filler)
                center_panel()
                return
            if state.current is not None:
                refresh_goal(state.current)

        def changed(ok: bool, *, pick: TodoItem | None = None) -> None:
            focus_feedback.set("" if ok else FOCUS_WRITE_ERROR)
            update_focus(read_focus_state(focus_settings), pick=pick if ok else None, redraw=True)

        def is_current(state: FocusState, focus: TodoItem) -> bool:
            return (self._panel_window is window and _is_today(state)
                    and focus.same_snapshot(read_focus_state(focus_settings, state.when).current))

        def can_convert_focus() -> bool:
            return (start_exploration is not None
                    and (allow_focus_exploration is None or allow_focus_exploration())
                    and (exploration_status is None or not exploration_status()))

        def review() -> None:
            if reviewing is not None or self.modal:
                return
            state = focus_view
            focus = state.current
            if not is_current(state, focus):
                changed(False)
                return
            result = self._edit_focus_steps(
                focus,
                (lambda draft, complete: ask_focus_questions(state, draft, complete)) if ask_focus_questions else None,
                (lambda refinement, complete: analyze_focus(state, complete, refinement)) if analyze_focus else None,
                lambda: is_current(state, focus), can_convert_focus,
            )
            if self._panel_window is not window:
                return
            if not is_current(state, focus):
                changed(False)
                entry.focus_force()
                return
            if result is None:
                entry.focus_force()
                return

            decision, steps, quadrant, budget = result
            if decision in ("defer", "drop"):
                resolve = defer_focus if decision == "defer" else drop_focus
                changed(resolve(focus_settings, state.when, expected=focus) is not None)
                entry.focus_force()
                return
            converting = decision == "explore"
            if converting and not can_convert_focus():
                focus_feedback.set("暂时无法开始限时探索。")
                entry.focus_force()
                return
            path = sync_focus_steps(focus_settings, steps, state.when, expected=focus,
                                    quadrant=quadrant, budget_minutes=budget, clear_focus=converting)
            if path is not None and converting and start_exploration is not None and start_exploration(focus.title, budget):
                self.close_panel()
                return
            changed(path is not None)
            entry.focus_force()

        def paste_steps() -> None:
            nonlocal reviewing
            if reviewing is not None or extract_focus_steps is None:
                return
            state = focus_view
            focus = state.current
            reviewing = state
            set_request_states()
            source_text = self._prompt_steps_source(focus)

            def finish(message: str = "") -> None:
                nonlocal reviewing
                reviewing = None
                if self._panel_window is not window:
                    if message:
                        self.notify("整理步骤", "快捷面板已关闭，已忽略整理结果。")
                    return
                focus_feedback.set(message)
                update_focus(read_focus_state(focus_settings), redraw=True)
                if not self.modal:
                    entry.focus_force()

            if source_text is None:
                finish()
                return
            if not is_current(state, focus):
                finish(FOCUS_WRITE_ERROR)
                return
            focus_feedback.set("正在整理步骤…")

            def ready(outcome: tuple[str, ...] | str) -> None:
                if self.modal or not is_current(state, focus):
                    finish(FOCUS_WRITE_ERROR)
                    return
                if isinstance(outcome, str):
                    finish(outcome)
                    return
                steps = self._confirm_extracted_steps(
                    focus, outcome, lambda refinement, complete: extract_focus_steps(state, source_text, complete, refinement),
                    lambda: is_current(state, focus),
                )
                if not is_current(state, focus):
                    finish(FOCUS_WRITE_ERROR)
                    return
                path = append_focus_steps(focus_settings, steps, state.when, expected=focus) if steps is not None else None
                finish("" if steps is None or path is not None else FOCUS_WRITE_ERROR)

            entry.focus_force()
            extract_focus_steps(state, source_text, ready, None)

        def record_focus(_event=None) -> str:
            if quadrant_pick.get() == "explore" and start_exploration is not None:
                return submit()
            goal = entered_goal()
            if goal.title.strip():
                path = append_todo(focus_settings, goal.title, set_as_focus=True, quadrant=goal.quadrant or None,
                                   budget_minutes=goal.budget_minutes)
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
            focus_record = button(task, "设为焦点", record_focus)
            focus_record.pack(side="right", fill="y", padx=(0, 5))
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
            tracking, cents, hotkey = initial if initial is not None else summary()
            status.configure(text=tracking)
            balance.configure(text=f"可用余额  {amount_text(cents)} {unit}", fg="#ffb8ac" if cents < 0 else "#d9efe5")
            refresh_browse()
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

        def refresh_periodically() -> None:
            if self._panel_window is window:
                self._panel_refresh_timer = window.after(500, lambda: enqueue(refresh_periodically))
                refresh()

        def close_if_unfocused() -> None:
            self._panel_focus_timer = None
            focus = str(window.tk.call("focus", "-displayof", window._w))
            if not self.modal and focus != str(window) and not focus.startswith(f"{window}."):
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

        panel_size = None

        def center_panel() -> None:
            nonlocal panel_size
            window.update_idletasks()
            size = (window.winfo_reqwidth(), window.winfo_reqheight())
            if size == panel_size:
                return
            panel_size = size
            x = max(0, (window.winfo_screenwidth() - size[0]) // 2)
            y = max(0, (window.winfo_screenheight() - size[1]) // 2)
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
        self._panel_refresh_timer = window.after(500, lambda: enqueue(refresh_periodically))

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
                    focus_changed: Callable[[], object] | None = None,
                    restore_pseudo: Callable[[], str] | None = None,
                    restore_work: Callable[[], str] | None = None,
                    regrade: Callable[[str, Callable[[str, bool], None], Callable[[str], None]], None] | None = None,
                    on_close: Callable[[], None] | None = None) -> None:
        window = self._prepare_quiz_window(title, "result")
        window.resizable(False, False)
        window.configure(bg=PANEL_BG)
        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=9)
        header.pack(side="top", fill="x", pady=(0, 12))
        heading = tk.Label(header, text=title, bg=PANEL_GREEN, fg=PANEL_CARD,
                           font=(PANEL_FONT[0], 11, "bold"), anchor="w")
        heading.pack(fill="x")

        def close() -> None:
            self.close_quiz_window()
            if on_close is not None:
                on_close()

        def resize(*, center: bool = False) -> None:
            window.update_idletasks()
            width = max(480, window.winfo_reqwidth())
            height = max(185, window.winfo_reqheight())
            window.minsize(width, height)
            if center:
                self._center_window(window, width, height)
                return
            window.geometry(f"{width}x{height}")

        restore = restore_pseudo or restore_work
        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(side="bottom", fill="x", pady=(14, 0))
        done = _dialog_button(footer, "完成", close, primary=restore is None, bold=True, padx=16, pady=6)
        done.pack(side="right")

        card = tk.Frame(panel, bg=PANEL_CARD, padx=14, pady=12,
                        highlightthickness=1, highlightbackground=PANEL_BORDER)
        card.pack(side="top", fill="both", expand=True)
        result_label = tk.Label(card, text=message, bg=PANEL_CARD, fg=PANEL_INK, wraplength=460, justify="left",
                                anchor="w", font=PANEL_FONT)
        result_label.pack(fill="both", expand=True)
        restore_button = regrade_button = supplement_input = None
        if restore is not None:
            remedies = tk.Frame(card, bg=PANEL_CARD)
            remedies.pack(fill="x")
            appeal_feedback = tk.Label(remedies, bg=PANEL_CARD, font=PANEL_FONT, anchor="w",
                                       wraplength=460, justify="left")

            def report_appeal(text: str, *, error: bool = False) -> None:
                appeal_feedback.configure(text=text, fg=PANEL_ERROR if error else PANEL_MUTED)
                appeal_feedback.pack(fill="x", pady=(4, 0))
                resize()

            def refresh_result(updated: str, passed: bool) -> None:
                result_label.configure(text=updated)
                if passed:
                    window.title("工作区块已入账")
                    heading.configure(text="工作区块已入账")
                    remedies.destroy()
                    restore_button.destroy()
                    if regrade_button is not None:
                        regrade_button.destroy()
                    done.focus_set()
                resize()

            def restore_full_credit() -> None:
                try:
                    restored = restore()
                except (ValueError, sqlite3.Error) as exc:
                    report_appeal(str(exc), error=True)
                    return
                refresh_result(restored, True)

            restore_label = "误判了，按正常工时入账" if restore_pseudo is not None else "按正常工时入账"
            restore_button = _dialog_button(footer, restore_label, restore_full_credit, primary=regrade is None, bold=True)
            restore_button.pack(side="right", padx=(0, 8))

            if regrade is not None:
                tk.Label(remedies, text="补说一句，重新评阅", bg=PANEL_CARD, fg=PANEL_GREEN,
                         font=(PANEL_FONT[0], 10, "bold"), anchor="w").pack(fill="x", pady=(10, 0))
                tk.Label(remedies, text="可补充刚才实际做的细节或背景。", bg=PANEL_CARD, fg=PANEL_MUTED,
                         font=PANEL_FONT, anchor="w").pack(fill="x")
                shell, supplement_input = _text_box(remedies, height=2)
                shell.pack(fill="x", pady=(4, 0))

                def reviewing(pending: bool) -> None:
                    state = "disabled" if pending else "normal"
                    regrade_button.configure(state=state)
                    restore_button.configure(state=state)
                    supplement_input.configure(state=state)

                def reviewed(updated: str, passed: bool) -> None:
                    if not remedies.winfo_exists():
                        return
                    reviewing(False)
                    appeal_feedback.pack_forget()
                    refresh_result(updated, passed)

                def review_failed(error: str) -> None:
                    if not remedies.winfo_exists():
                        return
                    reviewing(False)
                    report_appeal(error, error=True)

                def submit_supplement() -> None:
                    supplement = supplement_input.get("1.0", "end-1c").strip()
                    if not supplement:
                        report_appeal("请先补充一句。", error=True)
                        return
                    reviewing(True)
                    report_appeal("正在重新评阅…")
                    regrade(supplement, reviewed, review_failed)

                regrade_button = _dialog_button(footer, "补说并重判", submit_supplement, primary=True, bold=True)
                regrade_button.pack(side="right", padx=(0, 8))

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
                if updated is not None:
                    checked = replace(item, steps=tuple(
                        replace(candidate, done=True) if candidate == step else candidate for candidate in item.steps
                    ))
                    if updated.same_snapshot(checked):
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
            if event.widget is supplement_input:
                return "break"
            if event.widget in (restore_button, regrade_button) or event.widget in goal_buttons:
                event.widget.invoke()
                return "break"
            close()
            return "break"

        window.protocol("WM_DELETE_WINDOW", close)
        window.bind("<Escape>", lambda event: close())
        window.bind("<Return>", submit)
        resize(center=True)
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
        clean_step = " ".join(step_text.strip().split())[:220] or "回到上一个工作窗口，先推进一小步"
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

    def close_motivation_moment(self) -> None:
        window = self._motivation_window
        self._motivation_window = None
        if window is not None:
            window.destroy()

    def show_motivation_moment(
        self, *, submit: Callable[[str], None], dismiss: Callable[[], None], away_range: str = "",
        away_minutes: float | None = None, when: datetime | None = None,
    ) -> Callable[[MotivationFollowup, Callable[[tuple[str, ...], str], None]], None]:
        away = f"{away_range}，约 {away_minutes:.0f} 分钟" if away_range and away_minutes is not None else ""
        title = "欢迎回来 · 启动记录" if away else "启动记录"
        window = tk.Toplevel(self.root)
        self._motivation_window = window
        window.withdraw()
        window.title(title)
        window.resizable(False, False)
        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)
        header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=9)
        header.pack(fill="x", pady=(0, 10))
        tk.Label(header, text=title, bg=PANEL_GREEN, fg=PANEL_CARD, font=(PANEL_FONT[0], 11, "bold"),
                 anchor="w").pack(fill="x")
        tk.Label(panel, text=away or f"{when or datetime.now():%H:%M} · 手动记录", bg=PANEL_BG, fg=PANEL_MUTED,
                 font=PANEL_FONT, anchor="w").pack(fill="x", pady=(0, 8))
        body = tk.Frame(panel, bg=PANEL_CARD, padx=14, pady=12,
                        highlightthickness=1, highlightbackground=PANEL_BORDER)
        body.pack(fill="both", expand=True)
        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(fill="x", pady=(12, 0))

        def fit() -> None:
            window.update_idletasks()
            self._center_window(window, max(480, window.winfo_reqwidth()), window.winfo_reqheight())

        def on_dismiss(action: Callable[[], None]) -> None:
            window.protocol("WM_DELETE_WINDOW", action)
            window.bind("<Escape>", lambda _event: action())

        def clear_form() -> None:
            for widget in (*body.winfo_children(), *footer.winfo_children()):
                widget.destroy()

        def show_question(question: str) -> None:
            tk.Label(body, text=question, bg=PANEL_CARD, fg=PANEL_INK, font=(PANEL_FONT[0], 10, "bold"),
                     wraplength=420, justify="left", anchor="w").pack(fill="x", pady=(0, 8))

        show_question("刚才有没有哪个瞬间，你意外地一下就动起来了，或者死活动不了？")
        shell, editor = _text_box(body, height=4)
        shell.pack(fill="x")

        def record() -> None:
            text = editor.get("1.0", "end-1c").strip()
            if not text:
                return
            window.focus_set()
            clear_form()
            show_question("正在想一个追问…")
            fit()
            submit(text)

        def record_shortcut(_event) -> str:
            record()
            return "break"

        editor.bind("<Control-Return>", record_shortcut)
        _dialog_button(footer, "记下来", record, primary=True, bold=True).pack(side="right")
        _dialog_button(footer, "没有，跳过", dismiss).pack(side="right", padx=(0, 8))
        on_dismiss(dismiss)
        fit()
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        editor.focus_force()

        def show_followup(followup: MotivationFollowup, complete: Callable[[tuple[str, ...], str], None]) -> None:
            focus = window.focus_get()
            had_focus = focus is not None and focus.winfo_toplevel() is window
            clear_form()
            show_question(followup.question)
            choices = [(option, tk.BooleanVar(master=window)) for option in (*followup.options, MOTIVATION_UNSURE)]
            for option, checked in choices:
                tk.Checkbutton(body, text=option, variable=checked, bg=PANEL_CARD, fg=PANEL_INK, font=PANEL_FONT,
                               selectcolor=PANEL_TINT, activebackground=PANEL_TINT, activeforeground=PANEL_INK,
                               wraplength=408, justify="left", anchor="w").pack(fill="x")
            tk.Label(body, text="补充（可选）", bg=PANEL_CARD, fg=PANEL_MUTED, font=PANEL_FONT,
                     anchor="w").pack(fill="x", pady=(8, 4))
            extra_shell, extra = _text_box(body, height=2)
            extra_shell.pack(fill="x")

            def save() -> None:
                complete(tuple(option for option, checked in choices if checked.get()), extra.get("1.0", "end-1c"))

            def skip_answer() -> None:
                complete((), "")

            _dialog_button(footer, "保存", save, primary=True, bold=True).pack(side="right")
            _dialog_button(footer, "不答了，直接保存", skip_answer).pack(side="right", padx=(0, 8))
            on_dismiss(skip_answer)
            fit()
            if had_focus:
                extra.focus_set()

        return show_followup

    def _focus_browse_manager(self) -> bool:
        window = self._browse_manager_window
        if window is None:
            return False
        if window.state() == "iconic":
            window.deiconify()
        window.lift()
        window.focus_force()
        return True

    def close_browse_manager(self) -> None:
        window = self._browse_manager_window
        if window is None:
            return
        window.after_cancel(self._browse_manager_timer)
        self._browse_manager_window = None
        self._browse_manager_timer = None
        window.destroy()

    def show_browse_manager(self, settings: BrowseGuardSettings, resume_time: str, read_status: Callable[[], BrowseStatus],
                            save_plan: Callable[[int, str], str | None], end_plan: Callable[[], str],
                            set_muted: Callable[[bool], str], *, enqueue: Callable[[Callable[[], None]], None]) -> None:
        if self.modal or self._focus_browse_manager():
            return
        self.close_panel()
        window = tk.Toplevel(self.root)
        self._browse_manager_window = window
        window.withdraw()
        window.title(BROWSE_TITLE)
        window.resizable(False, False)
        window.attributes("-topmost", True)
        scale = window.winfo_fpixels("1i") / 96
        wrap = min(round(450 * scale), window.winfo_screenwidth() - 112)
        bold = (*PANEL_FONT, "bold")
        durations = settings.continue_durations_minutes

        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)
        header = tk.Frame(panel, bg=PANEL_GREEN, padx=14, pady=10)
        header.pack(fill="x")
        tk.Label(header, text=BROWSE_TITLE, bg=PANEL_GREEN, fg=PANEL_CARD, font=bold, anchor="w").pack(fill="x")
        status = tk.Label(header, bg=PANEL_GREEN, fg=PANEL_SUBTITLE, font=PANEL_FONT, height=2, anchor="nw",
                          wraplength=wrap, justify="left")
        status.pack(fill="x", pady=(4, 0))

        plan = tk.Frame(panel, bg=PANEL_CARD, padx=10, pady=8, highlightthickness=1, highlightbackground=PANEL_BORDER)
        plan.pack(fill="x", pady=(10, 0))
        tk.Label(plan, text="计划内刷网页", bg=PANEL_CARD, fg=PANEL_GREEN, font=bold).pack(anchor="w")
        picker, selected_minutes = _browse_duration_picker(plan, durations)
        goal_label = tk.Label(plan, text="收尾目标（选填，例如：看完这一集）", bg=PANEL_CARD, fg=PANEL_MUTED,
                              font=PANEL_FONT)
        goal_label.pack(anchor="w")
        view = read_status()
        goal = tk.StringVar(master=window, value=" ".join(view.note.split()))
        entry = ttk.Entry(plan, textvariable=goal, font=PANEL_FONT)
        entry.pack(fill="x", ipady=3, pady=(4, 0))

        def apply(action: Callable[[], str | None]) -> None:
            def run() -> None:
                message = action()
                if self._browse_manager_window is window:
                    self.close_browse_manager()
                if message:
                    self.notify(BROWSE_TITLE, message)

            enqueue(run)

        def save() -> None:
            minutes = selected_minutes()
            note = " ".join(goal.get().split())
            apply(lambda: save_plan(minutes, note))

        actions = tk.Frame(plan, bg=PANEL_CARD)
        actions.pack(fill="x", pady=(8, 0))
        start = _dialog_button(actions, "", save, primary=True)
        end = _dialog_button(actions, "提前结束", lambda: apply(end_plan))
        for column, btn in enumerate((start, end)):
            btn.grid(row=0, column=column, padx=(0, 6))

        def toggle_mute() -> None:
            mute = not view.muted_until
            apply(lambda: set_muted(mute))

        mute_row = tk.Frame(panel, bg=PANEL_TINT, padx=10, pady=8, highlightthickness=1, highlightbackground=PANEL_BORDER)
        mute_row.pack(fill="x", pady=(10, 0))
        mute_button = _dialog_button(mute_row, "", toggle_mute)
        mute_button.pack(side="right", padx=(8, 0))
        tk.Label(mute_row, text=f"今夜暂停网页停留提醒，到 {resume_time} 自动恢复。", bg=PANEL_TINT, fg=PANEL_MUTED,
                 font=PANEL_FONT, anchor="w", wraplength=round(235 * scale), justify="left").pack(side="left", fill="x")

        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(fill="x", pady=(10, 0))
        close = _dialog_button(footer, "关闭", self.close_browse_manager)
        close.pack(side="right")
        entry.bind("<Return>", lambda _event: save())
        for btn in (start, end, mute_button, close):
            btn.bind("<Return>", lambda _event, btn=btn: btn.invoke())

        threshold = settings.threshold_seconds / 60
        normal = (f"最近 5 分钟累计刷非工作网页满 {threshold:g} 分钟，仍在浏览时提醒"
                  if settings.enabled else "配置中已关闭刷网页提醒")

        def refresh() -> None:
            nonlocal view
            view = read_status()
            mute_status = f"今晚免打扰中（至 {view.muted_until} 自动恢复）" if view.muted_until else ""
            status.configure(text="\n".join(filter(None, (view.plan, mute_status))) or normal)
            start.configure(text="保存收尾目标" if view.plan else "开始计划内刷网页")
            mute_button.configure(text="恢复刷网页提醒" if view.muted_until else "今晚免打扰")
            if view.plan:
                picker.pack_forget()
                end.grid()
                return
            picker.pack(before=goal_label, anchor="w", pady=(5, 8))
            end.grid_remove()

        def update_status() -> None:
            refresh()
            self._browse_manager_timer = window.after(500, update_status)

        window.bind("<Escape>", lambda _event: self.close_browse_manager())
        window.protocol("WM_DELETE_WINDOW", self.close_browse_manager)
        update_status()
        window.update_idletasks()
        self._center_window(window, max(round(490 * scale), window.winfo_reqwidth()), window.winfo_reqheight())
        window.deiconify()
        window.lift()
        entry.focus_force()

    def close_browse_guard(self) -> None:
        if self._browse_window is not None:
            self._browse_window.destroy()
            self._browse_window = None

    def focus_browse_guard(self) -> None:
        if self._browse_window is not None:
            self._browse_window.lift()
            self._browse_window.focus_force()

    def show_browse_guard(self, question: Question, background: str, todos: list[str], durations: tuple[int, ...],
                          complete: Callable[[BrowseAction, int, str], None], *, return_to_work: bool = False,
                          closeout: bool = False, purpose_note: str = "") -> None:
        self.close_panel()
        self.close_browse_guard()
        window = tk.Toplevel(self.root)
        self._browse_window = window
        window.withdraw()
        window.title(BROWSE_TITLE)
        window.configure(bg=PANEL_BG)
        font = PANEL_FONT
        small_font = (font[0], 9)
        small_bold = (font[0], 9, "bold")
        scale = window.winfo_fpixels("1i") / 96

        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)

        header = tk.Frame(panel, bg=PANEL_GREEN, padx=15, pady=11)
        header.pack(side="top", fill="x", pady=(0, 12))
        tk.Label(header, text=BROWSE_TITLE, bg=PANEL_GREEN, fg=PANEL_CARD,
                 font=(font[0], 11, "bold"), anchor="w").pack(fill="x")
        context = tk.Label(header, text=background, bg=PANEL_GREEN, fg=PANEL_SUBTITLE,
                           font=small_font, wraplength=round(520 * scale), justify="left", anchor="w")
        context.pack(fill="x", pady=(3, 0))

        default_hint = ("可写一句收尾备注 · Esc 关闭" if closeout
                        else "点选一条或写一句收尾点 · Ctrl+Enter 计划内刷网页 · Esc 关闭")
        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        tk.Frame(footer, bg=PANEL_BORDER, height=1).pack(fill="x", pady=(0, 10))
        feedback = tk.Label(footer, text=default_hint, bg=PANEL_BG, fg=PANEL_MUTED, font=small_font,
                            anchor="w", justify="left")
        feedback.pack(fill="x", pady=(0, 8))
        buttons = tk.Frame(footer, bg=PANEL_BG)
        buttons.pack(fill="x")

        if not closeout:
            duration_track, selected_minutes = _browse_duration_picker(buttons, durations)
            duration_track.pack(side="left", fill="y")

        def finish(action: BrowseAction) -> str:
            answer = "" if action in {"dismiss", "purpose_continue"} else editor.get("1.0", "end-1c").strip()
            if action == "purpose" and not answer:
                feedback.configure(text="请写一句实际在做的事，例如「跟帕梅拉做了 10 分钟 HIIT」。", fg=PANEL_ERROR)
                editor.focus_set()
                return "break"
            if action == "continue" and not answer:
                feedback.configure(text="请先点选一条，或写下这段时间想在哪一步收尾。", fg=PANEL_ERROR)
                editor.focus_set()
                return "break"
            if len(answer) > 500:
                feedback.configure(text="这条表达最多 500 字。", fg=PANEL_ERROR)
                return "break"
            minutes = selected_minutes() if action == "continue" and not closeout else 0
            self.close_browse_guard()
            complete(action, minutes, answer)
            return "break"

        _dialog_button(footer, "这是有目的的 · 记录我在做的事", lambda: finish("purpose"),
                       padx=10, pady=5).pack(fill="x", pady=(6, 0))
        if purpose_note:
            _dialog_button(footer, f"还是刚才这件事：{_one_line(purpose_note, 30)}", lambda: finish("purpose_continue"),
                           padx=10, pady=5).pack(fill="x", pady=(6, 0))
        if not closeout:
            _dialog_button(buttons, "计划内刷网页", lambda: finish("continue"),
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
            feedback.configure(text="已填入 · Ctrl+Enter 计划内刷网页 · Esc 关闭", fg=PANEL_MUTED)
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

        tk.Label(content, text="收尾计划 / 实际在做的事", bg=PANEL_BG, fg=PANEL_MUTED, font=small_bold,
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
        if not closeout:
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
            self._gap_window = None
            self._gap_detail = None
            self._gap_actions = []
            window.destroy()

    def close_gap_anchor(self) -> None:
        self._hide_gap_anchor()
        self._gap_signature = None
        self._gap_snoozed = False

    def update_gap_anchor(self, title: str, waiting: tuple[str, ...], cue: str,
                          actions: list[tuple[str, Callable[[], None]]], *, wake: bool = False,
                          detail: str = "", exploration: bool = False, compact: bool = False,
                          on_click: Callable[[], None] | None = None) -> None:
        signature = (title, waiting, cue, tuple(text for text, _ in actions), bool(detail), exploration, compact)
        if signature != self._gap_signature:
            self._hide_gap_anchor()
            self._gap_signature = signature
            self._gap_snoozed = False
        if wake:
            self._gap_snoozed = False
        if self._gap_snoozed:
            return
        self._gap_actions = actions
        if self._gap_window is not None:
            if self._gap_detail is not None and self._gap_detail.cget("text") != detail:
                self._gap_detail.configure(text=detail)
            return

        window = tk.Toplevel(self.root)
        self._gap_window = window
        window.withdraw()
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        scale = window.winfo_fpixels("1i") / 96
        outer = tk.Frame(window, bg=PANEL_GREEN)
        outer.pack(fill="both", expand=True)
        body = tk.Frame(outer, bg=PANEL_BG, padx=8 if compact else 10, pady=4 if compact else 7)
        body.pack(fill="both", expand=True, padx=(4, 1), pady=1)
        header = tk.Frame(body, bg=PANEL_BG)
        header.pack(fill="x")

        def snooze() -> None:
            self._gap_snoozed = True
            self._hide_gap_anchor()

        if not exploration:
            close = _dialog_button(header, "×", snooze, subtle=True, padx=5, pady=0)
            close.configure(takefocus=False)
            close.pack(side="right")
        detail_in_heading = exploration or compact
        heading = tk.Label(header, text=detail if detail_in_heading else f"🎯 {_one_line(title, 70)}",
                           bg=PANEL_BG, fg=PANEL_GREEN, font=(*PANEL_FONT, "bold"),
                           wraplength=round(320 * scale), justify="left", anchor="w")
        heading.pack(side="left", fill="x", expand=True)
        labels = []
        if detail_in_heading:
            self._gap_detail = heading
        if detail and not detail_in_heading:
            self._gap_detail = tk.Label(body, text=detail, bg=PANEL_BG, fg=PANEL_MUTED, font=PANEL_FONT,
                                        wraplength=round(350 * scale), justify="left", anchor="w")
            self._gap_detail.pack(fill="x")
            labels.append(self._gap_detail)
        waiting_cue = f"等待：{_one_line(waiting[0], 80)}" if waiting else ""
        if len(waiting) > 1:
            waiting_cue += f"（共 {len(waiting)} 步）"
        for text, color in ((waiting_cue, PANEL_MUTED), (cue, PANEL_MUTED if compact else PANEL_INK)):
            if text:
                label = tk.Label(body, text=_one_line(text, 24 if compact else 120), bg=PANEL_BG, fg=color,
                                 font=PANEL_FONT, wraplength=0 if compact else round(350 * scale),
                                 justify="left", anchor="w")
                label.pack(fill="x")
                labels.append(label)
        if actions:
            controls = tk.Frame(body, bg=PANEL_BG)
            controls.pack(fill="x", pady=(5, 0))
            for index, (text, _) in enumerate(actions):
                button = _dialog_button(controls, text, lambda index=index: self._gap_actions[index][1](), padx=5, pady=1)
                button.configure(takefocus=False)
                button.pack(side="left", padx=(0, 4))

        def remember_position(x: int, y: int) -> None:
            self._gap_position = (x, y)

        _bind_anchor_drag(window, outer, body, header, heading, *labels, on_click=on_click, on_move=remember_position)
        window.update_idletasks()
        width = window.winfo_reqwidth() if compact else max(round(360 * scale), window.winfo_reqwidth())
        screen_width = window.winfo_screenwidth()
        x, y = self._gap_position or (max(12, screen_width - width - 24), 18)
        if x < screen_width:
            x = min(x, max(0, screen_width - width))
        position = f"+{x}+{y}"
        window.geometry(position if compact else f"{width}x{window.winfo_reqheight()}{position}")
        _show_noactivate_topmost(window)

    def close_timebox(self) -> None:
        window = self._timebox_window
        self._timebox_window = None
        if window is not None and window.winfo_exists():
            window.destroy()

    def _show_timebox(self, title: str, message: str, actions: tuple[tuple[str, _TimeboxAction], ...],
                      dismiss: _TimeboxAction, complete: Callable[[_TimeboxAction, str], None], *,
                      conclusion: str | None = None) -> None:
        self.close_panel()
        self.close_timebox()
        window = tk.Toplevel(self.root)
        self._timebox_window = window
        window.withdraw()
        window.title(title)
        window.resizable(False, False)
        panel = tk.Frame(window, bg=PANEL_BG, padx=18, pady=16)
        panel.pack(fill="both", expand=True)
        tk.Label(panel, text=title, bg=PANEL_GREEN, fg=PANEL_CARD, padx=12, pady=8, anchor="w",
                 font=(PANEL_FONT[0], 11, "bold")).pack(fill="x")
        card = tk.Frame(panel, bg=PANEL_CARD, padx=12, pady=10, highlightthickness=1, highlightbackground=PANEL_BORDER)
        card.pack(fill="x", pady=10)
        tk.Label(card, text=message, bg=PANEL_CARD, fg=PANEL_INK, font=PANEL_FONT,
                 wraplength=480, justify="left", anchor="w").pack(fill="x")
        editor = None
        if conclusion is not None:
            tk.Label(card, text="留一句结论（可选）", bg=PANEL_CARD, fg=PANEL_MUTED,
                     font=PANEL_FONT, anchor="w").pack(fill="x", pady=(8, 2))
            editor = ttk.Entry(card, font=PANEL_FONT)
            editor.insert(0, conclusion)
            editor.pack(fill="x", ipady=3)

        def finish(action: _TimeboxAction) -> None:
            text = editor.get().strip() if editor is not None else ""
            self.close_timebox()
            complete(action, text)

        footer = tk.Frame(panel, bg=PANEL_BG)
        footer.pack(fill="x")
        for index, (label, action) in enumerate(actions):
            button = _dialog_button(footer, label, lambda action=action: finish(action),
                                    primary=index == 0, padx=8, pady=5)
            button.pack(side="left", padx=(0, 5))
            button.bind("<Return>", lambda _event, button=button: button.invoke())
        if editor is not None:
            editor.bind("<Return>", lambda _event: finish(actions[0][1]))
        window.protocol("WM_DELETE_WINDOW", lambda: finish(dismiss))
        window.bind("<Escape>", lambda _event: finish(dismiss))
        window.update_idletasks()
        self._center_window(window, max(500, window.winfo_reqwidth()), window.winfo_reqheight())
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        (editor if editor is not None else window).focus_force()

    def show_explore_closeout(self, title: str, budget: int, overruns: int, conclusion: str,
                               complete: Callable[[ExploreAction, str], None]) -> None:
        self._show_timebox(
            "限时探索收口",
            f"{title}\n原定 {budget} 分钟 · 超时续期 {overruns} 次\n探索全程 0 积分，续期计为超时。",
            (("收尾并切回主线", "finish"), ("再续 5 分钟", "extend_5"), ("再续 10 分钟", "extend_10"),
             ("结束并今日收工", "wrap_up")),
            "dismiss", complete, conclusion=conclusion,
        )

    def show_chore_budget(self, title: str, spent: float, budget: int, complete: Callable[[ChoreAction], None]) -> None:
        self._show_timebox(
            "杂务到点",
            f"{title}\n已投入 {int(spent)} / {budget} 分钟。",
            (("立即结算并切换焦点", "settle"), ("延长 15 分钟", "extend"), ("本次不再提醒", "mute")),
            "dismiss", lambda action, _note: complete(action),
        )

    def stop(self) -> None:
        self.close_panel()
        self.close_browse_manager()
        self.close_gap_anchor()
        self.close_long_away_split()
        self.close_motivation_moment()
        self.close_timebox()
        self.close_browse_guard()
        self.close_quiz_window()
        if self.icon:
            self.icon.stop()
        self.root.destroy()
