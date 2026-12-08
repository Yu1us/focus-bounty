from contextlib import closing
from ctypes import WinDLL, byref, c_void_p, wintypes as w
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import gc
import json
import os
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from time import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import call, patch
from urllib.parse import unquote
from uuid import uuid4

import pystray

from aw_tracker import Context, Event, Snapshot, Span, classify
from config import JournalSettings, PanelSettings, ROOT, load_config, parse_hotkey
from focus import build_block
from hotkey import HOTKEY_ID, WM_HOTKEY, HotkeyListener
from journal import append_todo, daily_note_path, read_focus_state, read_open_todos
from ledger import Ledger
from llm_client import FocusAnalysis, Grade, LLMError
from main import App, Quiz, Recall
from screen_capture import native
from ui_popup import PANEL_BG, PANEL_BORDER, PANEL_CARD, PANEL_GREEN, WS_EX_NOACTIVATE, WS_EX_TOPMOST


EXAMPLE = ROOT / "config.example.json"
TEST_HOTKEY = "Ctrl+Alt+F10"


class PanelConfigTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "config.json"
        self.data = json.loads(EXAMPLE.read_text(encoding="utf-8"))

    def load(self):
        self.path.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        return load_config(self.path).panel

    def test_default_override_and_disable(self):
        default = PanelSettings("Ctrl+Alt+W")
        self.assertEqual(self.load(), default)
        self.data.pop("panel")
        self.assertEqual(self.load(), default)
        self.data["panel"] = {}
        self.assertEqual(self.load(), default)
        self.data["panel"] = {"hotkey": " Control + Shift + F8 "}
        self.assertEqual(self.load().binding, (0x0006, 0x77))
        self.assertEqual(self.load().hotkey, "Control + Shift + F8")
        self.data["panel"] = {"hotkey": ""}
        self.assertEqual(self.load().hotkey, "")
        self.assertIsNone(self.load().binding)

    def test_invalid_configuration(self):
        for value in (None, [], "Alt+W", {"hotkey": 42}, {"hotkey": None}, {"hotkey": "Alt+F13"}):
            with self.subTest(value=value):
                self.data["panel"] = value
                with self.assertRaisesRegex(ValueError, "panel"):
                    self.load()

    def test_virtual_keys_and_modifiers(self):
        for shortcut, expected in {
            "alT+SHIFT+w": (0x0005, 0x57), " Ctrl + Win + 0 ": (0x000A, 0x30),
            "Control+Tab": (0x0002, 0x09), "alt+space": (0x0001, 0x20), "Ctrl+Enter": (0x0002, 0x0D),
            "Shift+ESC": (0x0004, 0x1B), "Win+Left": (0x0008, 0x25), "Win+Alt+Ctrl+Shift+F1": (0x000F, 0x70),
            "Alt+f12": (0x0001, 0x7B), "": None,
        }.items():
            with self.subTest(shortcut=shortcut):
                self.assertEqual(parse_hotkey(shortcut), expected)

    def test_invalid_combinations(self):
        for shortcut in ("W", "Ctrl", "Ctrl+Shift", "Alt+", "+W", "Alt++W", "Hyper+W", "Alt+W+X",
                         "Alt+F0", "Alt+F13", "Alt+F01", "Alt+中文", "Alt+AA", "Shift+shift+W", "Ctrl+Control+W"):
            with self.subTest(shortcut=shortcut), self.assertRaisesRegex(ValueError, "panel.hotkey"):
                parse_hotkey(shortcut)


GENERIC_ALL = 0x10000000
_HIDDEN_DESKTOP = None


class _HiddenDesktop:
    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        try:
            native(WinDLL("imm32"), "ImmDisableIME", w.BOOL, w.DWORD)(0xFFFFFFFF)
        except OSError:
            pass
        user = WinDLL("user32", use_last_error=True)
        create_desktop = native(user, "CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR, c_void_p,
                                w.DWORD, w.DWORD, c_void_p)
        self._set_desktop = native(user, "SetThreadDesktop", w.BOOL, w.HANDLE)
        close_desktop = native(user, "CloseDesktop", w.BOOL, w.HANDLE)
        handle = create_desktop(f"work-ledger-test-{os.getpid()}-{uuid4().hex[:8]}", None, None, 0,
                                GENERIC_ALL, None)
        if not handle:
            return
        if not self._set_desktop(handle):
            close_desktop(handle)
            return
        self.handle = handle

    def attach_current_thread(self):
        if self.handle:
            self._set_desktop(self.handle)


def _ensure_hidden_desktop() -> _HiddenDesktop:
    global _HIDDEN_DESKTOP
    if _HIDDEN_DESKTOP is None:
        _HIDDEN_DESKTOP = _HiddenDesktop()
    return _HIDDEN_DESKTOP


class PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        desktop = _ensure_hidden_desktop()
        if desktop.handle:
            orig_tray_run = pystray.Icon.run
            orig_hotkey_run = HotkeyListener.run

            def tray_run(icon, *args, **kwargs):
                desktop.attach_current_thread()
                return orig_tray_run(icon, *args, **kwargs)

            def hotkey_run(listener):
                desktop.attach_current_thread()
                return orig_hotkey_run(listener)

            cls.enterClassContext(patch.object(pystray.Icon, "run", tray_run))
            cls.enterClassContext(patch.object(HotkeyListener, "run", hotkey_run))

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        settings = load_config(EXAMPLE)
        settings = replace(settings, journal=JournalSettings(True, self.folder),
                           capture=replace(settings.capture, enabled=False))
        self.ledger = self.enterContext(closing(Ledger(self.folder / "ledger.sqlite3", settings.reward_per_hour)))
        self.app = App(settings, self.ledger, monitoring=True, offline=True)
        self.app.next_poll = float("inf")
        self.ui = self.app.ui
        self.addCleanup(gc.collect)
        self.addCleanup(self.ui.stop)

    def open_panel(self):
        self.app._toggle_panel()
        self.ui.root.update()
        window = self.ui._panel_window
        self.assertIsNotNone(window)
        return window

    def wait_for_tk(self, millis):
        elapsed = tk.BooleanVar(master=self.ui.root)
        self.ui.root.after(millis, elapsed.set, True)
        self.ui.root.wait_variable(elapsed)

    def widgets(self, window):
        for child in window.winfo_children():
            yield child
            yield from self.widgets(child)

    def widget(self, kind, contains="", *, window=None):
        return next(widget for widget in self.widgets(self.ui._panel_window if window is None else window)
                    if isinstance(widget, kind) and (not contains or contains in widget.cget("text")))

    def run_action(self):
        self.app.actions.get(timeout=2)()

    def run_dialog(self, action, inspect, *, parent=None, closes_panel=False):
        root = self.ui.root
        panel = self.ui._panel_window if parent is not None else None
        errors = []
        self.assertFalse(self.ui.modal)

        def interact():
            windows = [child for child in root.winfo_children() if isinstance(child, tk.Toplevel) and child is not parent]
            try:
                window, = windows
                self.assertIs(self.ui._panel_window, panel)
                self.assertTrue(self.ui.modal)
                self.assertIs(root.grab_current(), window)
                self.assertTrue(window.attributes("-topmost"))
                user = WinDLL("user32")
                work, bounds = w.RECT(), w.RECT()
                get_work = native(user, "SystemParametersInfoW", w.BOOL, w.UINT, w.UINT, w.LPRECT, w.UINT)
                get_bounds = native(user, "GetWindowRect", w.BOOL, w.HWND, w.LPRECT)
                self.assertTrue(get_work(0x0030, 0, byref(work), 0))
                self.assertTrue(get_bounds(int(window.frame(), 0), byref(bounds)))
                self.assertLessEqual(abs(bounds.left + bounds.right - work.left - work.right), 1)
                self.assertLessEqual(abs(bounds.top + bounds.bottom - work.top - work.bottom), 1)
                self.assertGreaterEqual(bounds.top, work.top)
                self.assertLessEqual(bounds.bottom, work.bottom)
                inspect(window)
                self.assertFalse(window.winfo_exists())
            except Exception as error:
                errors.append(error)
            finally:
                for window in windows:
                    if window.winfo_exists():
                        window.destroy()

        def after_map():
            root.after(40, interact)

        timer = root.after(0, after_map)
        try:
            result = action()
        finally:
            root.after_cancel(timer)
        if errors:
            raise errors[0]
        self.assertFalse(self.ui.modal)
        self.assertIsNone(root.grab_current())
        self.assertIs(self.ui._panel_window, None if closes_panel else panel)
        return result

    def test_info_shows_title_and_content_and_closes(self):
        for key in ("<Escape>", "<Return>", "WM_DELETE_WINDOW"):
            with self.subTest(key=key):
                self.open_panel()

                def inspect(window):
                    self.assertEqual(window.title(), "工作与奖励统计")
                    title = self.widget(tk.Label, "工作与奖励统计", window=window)
                    self.assertEqual(title.cget("bg"), "#174b41")
                    content = self.widget(tk.Label, "专注 25 分钟", window=window)
                    self.assertEqual(content.cget("bg"), "#ffffff")
                    self.assertFalse(any(isinstance(item, ttk.Scrollbar) for item in self.widgets(window)))
                    close = self.widget(tk.Button, "关闭", window=window)
                    self.assertIs(window.focus_get(), close)
                    if key == "WM_DELETE_WINDOW":
                        window.tk.call(window.protocol(key))
                        return
                    close.event_generate(key)

                self.run_dialog(lambda: self.ui.info("工作与奖励统计", "专注 25 分钟"), inspect)

    def test_info_scrolls_ledger_records_with_mouse_wheel(self):
        for index in range(15):
            self.ledger.add_bonus("1", f"记录 {index + 1}")

        def inspect(window):
            self.assertEqual(window.title(), "账本变动记录")
            self.widget(tk.Label, "最近 15 笔记录", window=window)
            self.assertTrue(self.widget(ttk.Scrollbar, window=window).winfo_ismapped())
            canvas = self.widget(tk.Canvas, window=window)
            self.assertLess(canvas.yview()[1], 1)
            canvas.event_generate("<MouseWheel>", delta=-120)
            self.assertGreater(canvas.yview()[0], 0)
            self.widget(tk.Button, "关闭", window=window).invoke()

        self.run_dialog(self.app._show_redemptions, inspect)

    def test_ask_focuses_entry_and_returns_text_or_none(self):
        for key, expected in (("<Return>", " 取书 "), ("<Escape>", None)):
            with self.subTest(key=key):
                def inspect(window):
                    self.assertEqual(window.title(), "记一条待办")
                    self.widget(tk.Label, "写入今天的 Obsidian 日记", window=window)
                    entry = self.widget(ttk.Entry, window=window)
                    self.assertIs(window.focus_get(), entry)
                    entry.insert(0, " 取书 ")
                    entry.event_generate(key)

                self.assertEqual(self.run_dialog(lambda: self.ui.ask("记一条待办", "写入今天的 Obsidian 日记"), inspect),
                                 expected)

    def test_redeem_and_bonus_presets_respect_balance(self):
        for title, balance, options in (("兑换奖励", 300, {}), ("日常奖励加分", -200, {"is_bonus": True})):
            with self.subTest(title=title):
                def inspect(window):
                    self.assertEqual(window.title(), title)
                    amount = self.widget(ttk.Entry, window=window)
                    self.assertIs(window.focus_get(), amount)
                    unavailable = self.widget(tk.Button, "大额", window=window)
                    balance_label = self.widget(tk.Label, "当前余额", window=window)
                    if options:
                        self.assertEqual(balance_label.cget("fg"), "#ffb8ac")
                        self.assertEqual(unavailable.cget("state"), "normal")
                        unavailable.invoke()
                        return
                    self.assertEqual(balance_label.cget("fg"), "#d9efe5")
                    self.assertEqual(unavailable.cget("state"), "disabled")
                    self.assertIn("差 2.00", unavailable.cget("text"))
                    unavailable.invoke()
                    self.assertTrue(window.winfo_exists())
                    self.widget(tk.Button, "小额", window=window).invoke()

                presets = [("小额", Decimal("2.5")), ("大额", Decimal("5"))]
                expected = ("5.00", "大额") if options else ("2.50", "小额")
                self.assertEqual(self.run_dialog(lambda: self.ui.redeem_dialog(title, balance, "积分", presets, **options),
                                                 inspect), expected)

    def test_overdraft_converts_minutes_and_keeps_focused_form_visible(self):
        presets = [(f"超刷预设 {index}", Decimal("5")) for index in range(self.ui.root.winfo_screenheight() // 20)]

        def inspect(window):
            self.assertEqual(window.title(), "PC 外超刷补扣")
            minutes, amount, note = [item for item in self.widgets(window) if isinstance(item, ttk.Entry)]
            self.assertIs(window.focus_get(), minutes)
            self.assertTrue(self.widget(ttk.Scrollbar, window=window).winfo_ismapped())
            canvas = self.widget(tk.Canvas, window=window)
            self.assertGreater(canvas.yview()[0], 0)
            self.assertGreaterEqual(minutes.winfo_rooty(), canvas.winfo_rooty())
            self.assertLessEqual(minutes.winfo_rooty() + minutes.winfo_height(), canvas.winfo_rooty() + canvas.winfo_height())
            minutes.insert(0, "NaN")
            self.assertEqual(amount.get(), "")
            minutes.delete(0, "end")
            minutes.insert(0, "30.5")
            self.assertEqual(amount.get(), "5.59")
            self.assertEqual(note.get(), "PC外超刷 30.5 分钟")
            minutes.event_generate("<Tab>")
            window.update()
            self.assertIs(window.focus_get(), amount)
            amount.event_generate("<Return>")

        result = self.run_dialog(lambda: self.ui.redeem_dialog(
            "PC 外超刷补扣", -120, "积分", presets, allow_overdraft=True, minutes_rate=Decimal("11")), inspect)
        self.assertEqual(result, ("5.59", "PC外超刷 30.5 分钟"))

    def test_redeem_validates_amount_and_cancels_with_escape(self):
        def inspect(window):
            amount = self.widget(ttk.Entry, window=window)
            for value, feedback in (("", "请输入正数"), ("NaN", "请输入正数"), ("-1", "请输入正数"),
                                    ("0", "请输入正数"), ("1.001", "最多两位小数"), ("3.01", "余额不足")):
                with self.subTest(value=value):
                    amount.delete(0, "end")
                    amount.insert(0, value)
                    amount.event_generate("<Return>")
                    label = self.widget(tk.Label, feedback, window=window)
                    self.assertEqual(label.cget("fg"), "#a13525")
                    self.assertIs(self.ui.root.grab_current(), window)
            amount.event_generate("<Escape>")

        self.assertIsNone(self.run_dialog(lambda: self.ui.redeem_dialog("兑换奖励", 300, "积分", []), inspect))

    def test_toggle_escape_focus_and_timer_cleanup(self):
        window = self.open_panel()
        entry = self.widget(ttk.Entry)
        self.assertIs(window.focus_get(), entry)
        self.assertTrue(window.attributes("-topmost"))
        self.assertLess(abs(window.winfo_x() + window.winfo_width() / 2 - window.winfo_screenwidth() / 2), 16)
        self.assertLess(abs(window.winfo_y() + window.winfo_height() / 2 - window.winfo_screenheight() / 2), 40)
        refresh = self.ui._panel_refresh_timer
        self.app._toggle_panel()
        self.assertIsNone(self.ui._panel_window)
        self.assertNotIn(refresh, self.ui.root.tk.call("after", "info"))
        self.assertFalse(window.winfo_exists())
        window = self.open_panel()
        window.focus_get().event_generate("<Escape>")
        self.assertIsNone(self.ui._panel_window)

    def test_tab_stays_open_and_external_focus_dismisses(self):
        window = self.open_panel()
        window.focus_get().event_generate("<Tab>")
        self.wait_for_tk(300)
        self.assertIs(self.ui._panel_window, window)
        self.assertIs(window.focus_get(), self.widget(tk.Button, "记录"))
        other = tk.Toplevel(self.ui.root)
        other.update_idletasks()
        other.focus_force()
        self.wait_for_tk(300)
        self.assertIs(other.focus_get(), other)
        self.assertIsNone(self.ui._panel_window)
        self.assertIsNone(self.ui._panel_focus_timer)

    def test_todo_entry_and_record_button_use_daily_note(self):
        window = self.open_panel()
        entry = self.widget(ttk.Entry)
        entry.event_generate("<Return>")
        self.assertIs(self.ui._panel_window, window)
        entry.insert(0, "整理第 ")
        entry.event_generate("<KeyPress-2>")
        self.assertEqual(entry.get(), "整理第 2")
        entry.event_generate("<Return>")
        self.assertIsNone(self.ui._panel_window)
        self.open_panel()
        entry = self.widget(ttk.Entry)
        self.assertEqual(entry.get(), "")
        entry.insert(0, "寄快递")
        self.widget(tk.Button, "记录").invoke()
        self.assertIsNone(self.ui._panel_window)
        self.assertEqual(read_open_todos(self.app.settings.journal), ["整理第 2", "寄快递"])

    def test_focus_panel_selection_steps_switch_and_resolution(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        note.write_text("## 今日待办\n- [ ] 复核回放\n  - [ ] 检查丢帧\n- [ ] 整理资料\n", encoding="utf-8")
        window = self.open_panel()
        self.widget(tk.Button, "复核回放").invoke()
        self.widget(tk.Label, "🎯 复核回放")
        self.assertIs(self.ui._panel_window, window)
        self.widget(tk.Button, "□  检查丢帧").invoke()
        self.widget(tk.Button, "✓  检查丢帧")
        self.assertTrue(read_focus_state(settings).current.steps[0].done)
        self.run_dialog(self.widget(tk.Button, "切换").invoke,
                        lambda modal: self.widget(tk.Button, "整理资料", window=modal).invoke(), parent=window)
        self.widget(tk.Label, "🎯 整理资料")
        self.widget(tk.Button, "延后").invoke()
        self.assertIsNone(read_focus_state(settings).current)
        self.widget(tk.Button, "整理资料").invoke()
        self.widget(tk.Button, "砍掉").invoke()
        self.assertIn("- [-] 整理资料", note.read_text(encoding="utf-8"))

        entry = self.widget(ttk.Entry)
        entry.focus_force()
        entry.insert(0, "准备明天的演示")
        entry.event_generate("<Shift-Return>")
        self.assertEqual(entry.get(), "")
        self.widget(tk.Label, "🎯 准备明天的演示")
        self.widget(tk.Button, "完成").invoke()
        self.assertIn("- [x] 准备明天的演示", note.read_text(encoding="utf-8"))
        self.assertEqual(read_open_todos(settings), ["复核回放"])
        self.assertIs(self.ui._panel_window, window)

    def test_focus_ai_confirmation_requires_a_choice(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        source = "## 今日待办\n- [ ] 🎯 修复回放\n  - [x] 查日志\n- [ ] 其他\n"
        rules = replace(self.app.settings.rules, excluded_domains=frozenset({"private.arxiv.org"}))
        self.app.settings = replace(self.app.settings, rules=rules)
        browser = {"app": "chrome.exe", "title": "论文 - Google Chrome"}
        url = "https://arxiv.org/abs/2601.12345"
        tab = Event(0, 1, {"title": "论文", "url": url + "?token=hidden#section", "incognito": False})
        for verdict, label, choice, expected, current, expected_window in (
            ("do_now", "现在做", "忽略", source, classify(browser, rules, tab),
             {"app": "chrome.exe", "title": "论文", "url": url}),
            ("do_now", "现在做", "采纳并写入笔记", "必要性：现在做 — 今晚验收",
             Context("WeChat.EXE", "私人聊天", "neutral"), None),
            ("defer", "建议延后", "延后", "- [ ] 修复回放",
             classify(browser, rules, replace(tab, data=tab.data | {"url": "https://private.arxiv.org/draft"})), None),
            ("drop", "可砍掉", "砍掉", "- [-] 修复回放",
             classify(browser, rules, replace(tab, data=tab.data | {"incognito": True})), None),
        ):
            with self.subTest(verdict=verdict, choice=choice):
                note.write_text(source, encoding="utf-8")
                self.app.latest = Snapshot(time(), [], current, True, False, True, None)
                requests = Queue()

                def analyze(*args, current_window, **kwargs):
                    requests.put(current_window)
                    return FocusAnalysis(verdict, "今晚验收", ("复现卡顿", "记录结果"))

                self.app.llm.analyze_focus = analyze
                window = self.open_panel()
                self.assertTrue(self.app.actions.empty())
                review = self.widget(tk.Button, "理一下")
                review.invoke()
                self.assertEqual((review.cget("state"), self.widget(tk.Button, "贴步骤").cget("state")),
                                 ("disabled", "disabled"))
                self.assertEqual(note.read_text(encoding="utf-8"), source)

                def inspect(modal):
                    self.assertEqual(modal.title(), "理一下这件事")
                    self.assertEqual(requests.get_nowait(), expected_window)
                    self.widget(tk.Label, label, window=modal)
                    widgets = list(self.widgets(modal))
                    entries = [w for w in widgets if isinstance(w, tk.Entry)]
                    self.assertEqual([entry.get() for entry in entries[:-1]], ["复现卡顿", "记录结果"])
                    self.assertTrue(entries[-1].get().startswith("补充一句背景或纠偏"))
                    self.assertFalse(any(isinstance(w, tk.Checkbutton) for w in widgets))
                    self.assertFalse(any(isinstance(w, tk.Button) and w.cget("text") in {"↑", "↓", "全选", "全不选"}
                                         for w in widgets))
                    self.widget(tk.Label, "🎯 修复回放", window=modal)
                    primary = {"do_now": "采纳并写入笔记", "defer": "延后", "drop": "砍掉"}[verdict]
                    self.assertEqual(self.widget(tk.Button, primary, window=modal).cget("bg"), PANEL_GREEN)
                    self.assertEqual(note.read_text(encoding="utf-8"), source)
                    button = self.widget(tk.Button, choice, window=modal)
                    button.focus_force()
                    button.event_generate("<Return>")

                self.run_dialog(self.run_action, inspect, parent=window)
                updated = note.read_text(encoding="utf-8")
                self.assertIn(expected, updated)
                self.assertIn("  - [x] 查日志", updated)
                if choice == "采纳并写入笔记":
                    self.assertIn("  - [ ] 记录结果", updated)
                    self.widget(tk.Label, expected)
                self.ui.close_panel()

    def test_focus_analysis_supports_editing_reordering_toggling_and_adding_steps(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        source = "---\nstatus: draft\n---\n## 今日待办\n- [ ] 🎯 看学长论文找目标\n  - [x] 收集目录\n"
        note.write_text(source, encoding="utf-8")
        requests = Queue()
        current = Context("Obsidian.exe", "实验日志", "work")
        now = time()
        self.app.latest = Snapshot(now, [Span(now - 90, now, current)], current, True, False, False, None)

        def analyze(*args, **kwargs):
            requests.put(kwargs)
            if not kwargs["user_note"]:
                return FocusAnalysis("do_now", "午后适合收敛目标", ("选定2篇论文", "精读摘要引言", "汇总局限"))
            if kwargs["user_note"] == "只有一篇":
                raise LLMError("暂时无法重理")
            return FocusAnalysis("defer", "等拿到实验配置再做", ("标出实验参数", "对照原文"))

        self.app.llm.analyze_focus = analyze
        window = self.open_panel()
        self.widget(tk.Button, "理一下").invoke()

        def steps(modal):
            return [w for w in self.widgets(modal) if isinstance(w, tk.Entry)][:-1]

        def inspect(modal):
            initial = requests.get_nowait()
            self.assertEqual(initial["current_window"], {"app": current.app, "title": current.title})
            self.assertEqual(initial["daily_note"], source.split("---\n")[-1].strip())
            self.assertEqual(initial["trace"][0]["title"], current.title)
            first, second, third = steps(modal)
            first.focus_force()
            first.delete(0, "end")
            first.insert(0, "先打开今年那篇论文")
            first.event_generate("<Return>")
            self.assertTrue(modal.winfo_exists())

            first.event_generate("<Down>")
            self.assertIs(modal.focus_get(), second)
            stripe_area = next(w for w in second.master.winfo_children() if w.cget("cursor") == "hand2")
            stripe_area.event_generate("<Button-1>")
            self.assertEqual((second.cget("bg"), stripe_area.winfo_children()[0].cget("bg")), (PANEL_BG, PANEL_BORDER))
            second.event_generate("<Control-slash>")
            self.assertEqual(second.cget("bg"), PANEL_CARD)
            second.event_generate("<Control-Shift-KeyPress>", keycode=191)
            self.assertEqual(second.cget("bg"), PANEL_BG)
            second.event_generate("<Down>")
            third.event_generate("<Alt-Up>")
            self.assertEqual(steps(modal), [first, third, second])
            self.assertIs(modal.focus_get(), third)
            third.event_generate("<Alt-Down>")
            self.assertEqual(steps(modal), [first, second, third])
            third.event_generate("<Control-Up>")
            self.assertEqual(steps(modal), [first, third, second])

            delete = self.widget(tk.Button, "×", window=third.master)
            self.assertFalse(delete.winfo_ismapped())
            # Tk's grab filters synthetic pointer crossings on the hidden desktop.
            modal.grab_release()
            third.event_generate("<Enter>")
            modal.update_idletasks()
            third.event_generate("<Leave>", rootx=delete.winfo_rootx() + 2, rooty=delete.winfo_rooty() + 2)
            self.assertTrue(delete.winfo_ismapped())
            third.event_generate("<Leave>", rootx=third.master.winfo_rootx() - 1, rooty=third.winfo_rooty())
            self.assertFalse(delete.winfo_ismapped())
            third.event_generate("<Enter>")
            modal.update_idletasks()
            modal.grab_set()
            delete.invoke()
            add = self.widget(tk.Button, "+ 新增子步", window=modal)
            add.invoke()
            added = steps(modal)[-1]
            added.insert(0, "标出能复现的设置")
            added.event_generate("<Alt-Up>")
            added.event_generate("<Alt-Up>")
            add.invoke()
            steps(modal)[-1].insert(0, "   ")

            feedback = [w for w in self.widgets(modal) if isinstance(w, tk.Entry)][-1]
            feedback.focus_force()
            modal.update()
            self.assertEqual(feedback.get(), "")
            refine = self.widget(tk.Button, "重理", window=modal)
            adopt = self.widget(tk.Button, "采纳并写入笔记", window=modal)
            self.app.latest = replace(self.app.latest, current=Context("pythonw.exe", "快捷面板", "neutral"))
            for text, trigger in (("只有一篇", lambda: feedback.event_generate("<Return>")),
                                  ("只有一篇，想找实验切入点", refine.invoke)):
                feedback.delete(0, "end")
                feedback.insert(0, text)
                trigger()
                self.assertEqual((refine.cget("state"), adopt.cget("state")), ("disabled", "disabled"))
                self.widget(tk.Label, "正在重理", window=modal)
                request = requests.get(timeout=2)
                self.assertIsNone(request["current_window"])
                self.assertEqual((request["user_note"], request["kept_steps"], request["discarded_steps"]),
                                 (text, ("标出能复现的设置", "先打开今年那篇论文"), ("精读摘要引言",)))
                self.wait_for_tk(120)
                if text == "只有一篇":
                    self.widget(tk.Label, "暂时无法重理", window=modal)
                    self.assertEqual(feedback.get(), text)
                    self.assertEqual(steps(modal)[:3], [added, first, second])

            self.widget(tk.Label, "建议延后", window=modal)
            self.widget(tk.Label, "等拿到实验配置再做", window=modal)
            self.assertEqual(self.widget(tk.Button, "延后", window=modal).cget("bg"), PANEL_GREEN)
            edited, blank = steps(modal)
            self.assertEqual([edited.get(), blank.get()], ["标出实验参数", "对照原文"])
            self.assertEqual(feedback.get(), "")
            edited.delete(0, "end")
            edited.insert(0, "标出原文的实验参数")
            blank.delete(0, "end")
            self.widget(tk.Button, "采纳并写入笔记", window=modal).invoke()

        self.run_dialog(self.run_action, inspect, parent=window)
        self.assertEqual(note.read_text(encoding="utf-8"),
                         source.replace("  - [x]", "  - 必要性：建议延后 — 等拿到实验配置再做\n  - [x]")
                         + "  - [ ] 标出原文的实验参数\n")

        self.ui.close_panel()
        while not self.app.actions.empty():
            self.run_action()
        self.app.latest = replace(self.app.latest, now=now - self.app.settings.poll_seconds * 3, current=current)
        window = self.open_panel()
        self.widget(tk.Button, "理一下").invoke()

        def adopt_empty(modal):
            self.assertIsNone(requests.get_nowait()["current_window"])
            for entry in steps(modal):
                entry.delete(0, "end")
            self.widget(tk.Button, "采纳并写入笔记", window=modal).invoke()

        self.run_dialog(self.run_action, adopt_empty, parent=window)
        self.assertEqual(note.read_text(encoding="utf-8"),
                         source.replace("  - [x]", "  - 必要性：现在做 — 午后适合收敛目标\n  - [x]")
                         + "  - [ ] 标出原文的实验参数\n")
        self.ui.close_panel()

    def test_pasted_steps_refine_append_and_update_rows_in_place(self):
        note = daily_note_path(self.app.settings.journal)
        source = "## 今日待办\n- [ ] 🎯 修复回放\n  - 必要性: 今晚验收  \n  - [ ] 核对日志\n"
        note.write_text(source, encoding="utf-8")
        window = self.open_panel()
        pasted = "- [ ] 复现卡顿\n2、记录耗时"
        window.clipboard_clear()
        window.clipboard_append(pasted)
        review = self.widget(tk.Button, "理一下")
        extract = self.widget(tk.Button, "贴步骤")

        def submit_source(modal):
            self.assertEqual(modal.title(), "从文本整理步骤")
            self.assertEqual((review.cget("state"), extract.cget("state")), ("disabled", "disabled"))
            editor = self.widget(tk.Text, window=modal)
            self.assertEqual(editor.get("sel.first", "sel.last"), pasted)
            editor.event_generate("<Control-v>")
            self.assertEqual(editor.get("1.0", "end-1c"), pasted)
            editor.tag_remove("sel", "1.0", "end")
            editor.mark_set("insert", "end-1c")
            editor.event_generate("<Return>")
            self.assertEqual(editor.get("1.0", "end-1c"), pasted + "\n")
            editor.event_generate("<Control-Return>")

        self.run_dialog(extract.invoke, submit_source, parent=window)
        self.assertEqual(extract.cget("state"), "disabled")
        source = "## 随记\n新增说明\n\n" + source
        note.write_text(source, encoding="utf-8")

        def edit_steps(modal):
            self.assertEqual(modal.title(), "整理出来的步骤")
            first, second, feedback = [w for w in self.widgets(modal) if isinstance(w, tk.Entry)]
            self.assertEqual((first.get(), second.get()), ("复现卡顿", "记录耗时"))
            first.delete(0, "end")
            first.insert(0, "以 1080p 复现卡顿")
            second.focus_force()
            second.event_generate("<Control-slash>")
            feedback.focus_force()
            modal.update()
            feedback.insert(0, "保留分辨率")
            self.widget(tk.Button, "重理", window=modal).invoke()
            self.assertEqual(self.widget(tk.Button, "写入笔记", window=modal).cget("state"), "disabled")
            self.wait_for_tk(120)
            step, feedback = [w for w in self.widgets(modal) if isinstance(w, tk.Entry)]
            self.assertEqual(step.get(), "以 1080p 复现卡顿")
            self.assertEqual(note.read_text(encoding="utf-8"), source)
            self.widget(tk.Button, "写入笔记", window=modal).invoke()

        self.run_dialog(self.run_action, edit_steps, parent=window)
        self.assertEqual(note.read_text(encoding="utf-8"), source + "  - [ ] 以 1080p 复现卡顿\n")
        self.assertEqual(self.widget(tk.Button, "贴步骤").cget("state"), "normal")

        step = self.widget(tk.Button, "□  核对日志")
        wait = self.widget(tk.Button, "等", window=step.master)
        window.geometry("+70+90")
        window.update_idletasks()
        geometry = window.geometry()
        step.invoke()
        self.assertIs(self.widget(tk.Button, "✓  核对日志"), step)
        step.event_generate("<Enter>")
        self.assertEqual((step.cget("fg"), step.cget("activeforeground"), wait.winfo_manager()), ("#8ba198", "#8ba198", ""))
        self.assertEqual(window.geometry(), geometry)
        step.invoke()
        self.assertIs(self.widget(tk.Button, "□  核对日志"), step)
        self.assertEqual((step.cget("fg"), wait.winfo_manager()), (PANEL_GREEN, "pack"))

    def test_focus_ai_applies_result_after_todo_lines_shift(self):
        note = daily_note_path(self.app.settings.journal)
        source = "## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 核对日志\n"
        note.write_text(source, encoding="utf-8")
        window = self.open_panel()
        self.widget(tk.Button, "理一下").invoke()
        prefix = "## 工作复盘\n\n新增复盘记录\n\n"
        note.write_text(prefix + source, encoding="utf-8")

        def adopt(modal):
            self.assertEqual(note.read_text(encoding="utf-8"), prefix + source)
            self.widget(tk.Button, "采纳并写入笔记", window=modal).invoke()

        self.run_dialog(self.run_action, adopt, parent=window)
        self.assertIn("  - 必要性：现在做", note.read_text(encoding="utf-8"))
        step = "用一个最小样例复现实际问题"
        self.assertIn(f"  - [ ] {step}", note.read_text(encoding="utf-8"))
        self.widget(tk.Button, f"□  {step}")

    def test_focus_ai_discards_results_for_closed_or_edited_panel(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        source = "## 今日待办\n- [ ] 🎯 旧焦点\n"
        note.write_text(source, encoding="utf-8")
        self.open_panel()
        self.widget(tk.Button, "理一下").invoke()
        self.ui.close_panel()
        self.run_action()
        self.assertEqual(self.ui.root.winfo_children(), [])
        self.assertEqual(note.read_text(encoding="utf-8"), source)

        window = self.open_panel()
        self.widget(tk.Button, "理一下").invoke()
        note.write_text(source.replace("旧焦点", "Obsidian 重命名"), encoding="utf-8")
        self.run_action()
        self.assertFalse(self.ui.modal)
        self.assertIs(self.ui._panel_window, window)
        self.widget(tk.Label, "🎯 Obsidian 重命名")
        self.widget(tk.Label, "焦点已变化")
        self.assertEqual(self.widget(tk.Button, "理一下").cget("state"), "normal")

    def test_regular_quiz_focus_result_marks_step_and_completes_in_place(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        note.write_text("## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 验证帧率\n", encoding="utf-8")

        def grade(questions, answers, scoring, **kwargs):
            self.assertEqual(kwargs["focus"]["next_step"], "验证帧率")
            return Grade(91, "提供了具体数据", "passed", "step_done", "记录验证结果")

        self.app.llm.grade = grade
        now = time()
        block = build_block([Span(now - 180, now, Context("Code.exe", "回放", "work"))])
        self.app._start_block(block, "focus")
        self.run_action()
        window = self.ui._quiz_window
        self.widget(tk.Label, "🎯 修复回放 · 下一步：验证帧率", window=window)
        self.widget(tk.Text, window=window).insert("1.0", "回放从 40 FPS 提升至 60 FPS")
        self.widget(tk.Button, "提交答案", window=window).invoke()
        self.run_action()
        self.run_action()
        self.assertIs(self.ui._quiz_window, window)
        self.widget(tk.Label, "AI 判断当前子步已完成", window=window)
        self.widget(tk.Label, "记录验证结果", window=window)
        check = self.widget(tk.Button, "✓ 勾选「当前子步」", window=window)
        self.assertEqual(check.cget("bg"), PANEL_GREEN)
        self.assertFalse(read_focus_state(settings).current.steps[0].done)
        check.invoke()
        self.widget(tk.Label, "已勾选当前子步", window=window)
        self.widget(tk.Button, "✓ 完成当前焦点", window=window).invoke()
        self.assertIs(self.ui._quiz_window, window)
        self.widget(tk.Label, "已完成当前焦点", window=window)
        text = note.read_text(encoding="utf-8")
        self.assertIn("- [x] 修复回放\n  - [x] 验证帧率", text)
        self.assertIn("- **聚焦目标**：修复回放 · 下一步：验证帧率", text)

    def test_quiz_result_completes_focus_when_review_moves_todo_lines(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        note.write_text("## 工作复盘\n\n## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 验证帧率\n", encoding="utf-8")
        now = time()
        block = build_block([Span(now - 180, now, Context("Code.exe", "回放", "work"))])
        self.app._start_block(block, "focus")
        snapshot = self.app.quiz.focus.current
        self.run_action()
        window = self.ui._quiz_window
        self.widget(tk.Text, window=window).insert("1.0", "回放从 40 FPS 提升至 60 FPS")
        self.widget(tk.Button, "提交答案", window=window).invoke()
        self.run_action()
        self.run_action()

        self.assertEqual(window.title(), "工作区块已入账")
        self.assertGreater(read_focus_state(settings).current.line_index, snapshot.line_index)
        summary = self.widget(tk.Label, "🎯 修复回放 · 下一步：验证帧率", window=window)
        self.widget(tk.Button, "✓ 勾选「当前子步」", window=window).invoke()
        feedback = self.widget(tk.Label, "已勾选当前子步。", window=window)
        self.assertEqual(summary.cget("text"), "🎯 修复回放")
        self.assertTrue(read_focus_state(settings).current.steps[0].done)
        self.widget(tk.Button, "✓ 完成当前焦点", window=window).invoke()
        self.assertEqual(feedback.cget("text"), "已完成当前焦点。")
        self.assertIsNone(read_focus_state(settings).current)
        text = note.read_text(encoding="utf-8")
        self.assertLess(text.index("· 专注复盘"), text.index("## 今日待办"))
        self.assertIn("- [x] 修复回放\n  - [x] 验证帧率\n", text)

    def test_result_stale_actions_are_safe_and_drift_can_switch_focus(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        source = "## 今日待办\n- [ ] 🎯 原任务\n  - [ ] 原子步\n- [ ] 新任务\n"
        note.write_text(source, encoding="utf-8")
        focus = read_focus_state(settings)
        self.ui.show_result("工作区块已入账", "得分 90", focus=focus, focus_settings=settings,
                            grade=Grade(90, "做了其他实际工作", "passed", "drifted"))
        window = self.ui._quiz_window
        updated = source.replace("[ ] 原子步", "[x] 原子步")
        note.write_text(updated, encoding="utf-8")
        self.widget(tk.Button, "勾选「当前子步」", window=window).invoke()
        self.assertEqual(note.read_text(encoding="utf-8"), updated)
        self.widget(tk.Label, "焦点已变化", window=window)
        self.run_dialog(self.widget(tk.Button, "切换焦点", window=window).invoke,
                        lambda modal: self.widget(tk.Button, "新任务", window=modal).invoke(), parent=window)
        self.assertIs(self.ui._quiz_window, window)
        self.widget(tk.Label, "已切换焦点", window=window)
        self.assertEqual(read_focus_state(settings).current.title, "新任务")

    def test_distraction_and_browse_prioritize_focus_next_step(self):
        settings = self.app.settings.journal
        daily_note_path(settings).write_text("## 今日待办\n- [ ] 其他待办\n- [ ] 🎯 修复回放\n  - [ ] 验证帧率\n", encoding="utf-8")
        returned = []
        self.app.windows.return_to_work = lambda *args, **kwargs: returned.append(kwargs["fallback_app"])
        now = time()
        block = build_block([Span(now - 180, now, Context("Code.exe", "其他轨迹", "work"))])
        quiz = Quiz("分心拉回", block.trace, recall=Recall("distraction", block, work_app="Code.exe"))
        self.app._start_quiz(quiz)
        self.run_action()
        window = self.ui._quiz_window
        self.widget(tk.Label, "🎯 修复回放 · 下一步：验证帧率", window=window)
        step = "先核对「验证帧率」的现状"
        self.widget(tk.Button, step, window=window).invoke()
        self.widget(tk.Button, "提交并切回工作", window=window).invoke()
        self.run_action()
        self.assertEqual(returned, ["Code.exe"])
        self.assertTrue(quiz.silent_grading)
        self.assertEqual(self.app.followup.next_step, step)
        self.assertEqual(self.ui.root.winfo_children(), [])
        with self.assertLogs("ui_popup", "INFO") as notices:
            self.run_action()
        self.assertIn("拉回验收 | 得分 90", notices.output[0])
        self.assertIsNone(self.app.quiz)
        self.assertEqual(self.ui.root.winfo_children(), [])

        quiz = Quiz("分心拉回", block.trace, recall=Recall("distraction", block))
        self.app._start_quiz(quiz)
        self.run_action()
        self.widget(tk.Button, "跳过", window=self.ui._quiz_window).invoke()
        self.run_action()
        self.assertEqual(self.app.followup.next_step, "验证帧率")

        page = Context("chrome.exe", "测试视频", "distraction", "chrome", "测试视频", "https://example.test/video")
        snapshot = Snapshot(datetime.now().timestamp(), [], page, True, False, True, None, [], now - 200, True)
        self.app.windows.current_foreground = lambda browser: None
        self.app._observe(snapshot)
        self.run_action()
        window = self.ui._browse_window
        chip = self.widget(tk.Button, "🎯 修复回放 · 下一步：验证帧率", window=window)
        self.assertEqual(chip.master.grid_info()["row"], 0)
        self.assertIn("验证帧率", self.widget(tk.Label, "测试视频", window=window).cget("text"))

    def test_distraction_followup_reminds_and_ends_after_cumulative_work(self):
        triggers = replace(self.app.settings.triggers, warmup_seconds=45, followup_seconds=15)
        self.app.settings = replace(self.app.settings, triggers=triggers)
        work = Context("Code.exe", "工作文件", "work")
        page = Context("chrome.exe", "测试视频", "distraction", "chrome", "测试视频", "https://example.test/video")
        now = time()
        spans = [Span(now - 600, now, work)]
        block = build_block(spans)
        recall = Recall("distraction", block, work_app=work.app, work_title=work.title)
        self.app._start_distraction_followup(Quiz("分心拉回", block.trace, recall=recall), "核对日志", is_user_step=True)
        followup = self.app.followup
        first_work = Snapshot(followup.last_observed_at + 20, spans, work, True, False, True, None)
        self.app._observe(first_work)
        self.assertEqual(followup.work_accum, 20)
        self.app._observe(replace(first_work, now=first_work.now + 15, current=page,
                                  distraction_since=first_work.now, distraction_is_web=True))
        self.assertTrue(self.app.followup_open)
        self.assertGreater(self.ledger.checkpoint().deduction, 0)
        window = self.ui._quiz_window
        self.widget(tk.Label, "核对日志", window=window)
        returned = []
        self.app.windows.return_to_work = lambda *args, **kwargs: returned.append(kwargs["fallback_title"])
        self.widget(tk.Button, "一键切回工作", window=window).invoke()
        self.assertEqual(returned, [work.title])
        self.assertFalse(self.app.followup_open)
        self.assertEqual(self.ui.root.winfo_children(), [])

        resumed_at = followup.last_observed_at
        self.app._observe(replace(first_work, now=resumed_at + 24))
        self.assertIs(self.app.followup, followup)
        self.app._observe(replace(first_work, now=resumed_at + 25))
        self.assertIsNone(self.app.followup)

    def test_disabled_and_failed_todo(self):
        self.app.settings = replace(self.app.settings, journal=JournalSettings(), panel=PanelSettings(""))
        self.app._start_panel_hotkey()
        self.assertIsNone(self.app.hotkey)
        self.open_panel()
        self.assertTrue(self.widget(ttk.Entry).instate(["disabled"]))
        self.assertEqual(self.widget(tk.Button, "记录").cget("state"), "disabled")
        self.widget(tk.Label, "启用 Obsidian 日记")
        self.ui.close_panel()
        blocked = self.folder / "blocked"
        blocked.touch()
        self.app.settings = replace(self.app.settings, journal=JournalSettings(True, blocked))
        window = self.open_panel()
        entry = self.widget(ttk.Entry)
        entry.insert(0, "稍后重试")
        with self.assertLogs("journal", "WARNING"):
            entry.event_generate("<Return>")
        self.assertIs(self.ui._panel_window, window)
        self.assertEqual(entry.get(), "稍后重试")

    def test_panel_adds_waiting_substeps_and_keeps_keyboard_focus(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        note.write_text("## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 核对日志\n", encoding="utf-8")
        self.open_panel()
        self.assertIsNone(self.ui._gap_window)
        entry = self.widget(ttk.Entry)
        entry.insert(0, "等 CI #等待 #等待")
        entry.event_generate("<Control-Return>")
        self.ui.root.update()
        self.assertEqual(entry.get(), "")
        self.assertIs(self.ui.root.focus_get(), entry)
        self.widget(tk.Label, "此刻可做：核对日志")
        waiting = self.widget(tk.Button, "⏳  等 CI")
        self.assertIn("- [ ] 等 CI #等待\n", note.read_text(encoding="utf-8"))
        anchor = self.ui._gap_window
        get_style = native(WinDLL("user32"), "GetWindowLongW", w.LONG, w.HWND, w.INT)
        flags = WS_EX_NOACTIVATE | WS_EX_TOPMOST
        self.assertEqual(get_style(int(anchor.frame(), 0), -20) & flags, flags)
        self.widget(tk.Label, "🎯 修复回放", window=anchor)
        self.widget(tk.Label, "等待：等 CI", window=anchor)

        ready = self.widget(tk.Button, "□  核对日志")
        wait = self.widget(tk.Button, "等", window=ready.master)
        wait.invoke()
        self.widget(tk.Label, "主线等待推进中")
        self.assertIsNone(read_focus_state(settings).current.next_step)
        self.assertIs(self.widget(tk.Button, "⏳  核对日志"), ready)
        self.assertEqual(wait.cget("text"), "恢复")
        wait.invoke()
        self.widget(tk.Button, "⏳  等 CI").invoke()
        self.widget(tk.Button, "✓  等 CI")
        self.assertIsNone(self.ui._gap_window)
        self.assertIn("- [x] 等 CI\n", note.read_text(encoding="utf-8"))
        for index in range(3):
            entry.insert(0, f"补充子步 {index}")
            self.widget(tk.Button, "加子步").invoke()
        self.widget(tk.Button, "□  补充子步 2")
        self.widget(tk.Button, "上一组子步").invoke()
        self.widget(tk.Button, "□  核对日志")

    def test_panel_marks_lightweight_todos_and_selects_or_completes_a_filler(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        note.write_text("## 今日待办\n- [ ] 🎯 修复回放\n- [ ] 回团队邮件\n", encoding="utf-8")
        window = self.open_panel()
        self.widget(tk.Label, "待办末尾加 #轻")
        for label in ("标为轻", "取消轻", "标为轻"):
            self.run_dialog(self.widget(tk.Button, "切换").invoke,
                            lambda modal: self.widget(tk.Button, label, window=modal).invoke(), parent=window)
        self.assertEqual(read_focus_state(settings).lightweight_todos[0].title, "回团队邮件")
        entry = self.widget(ttk.Entry)
        entry.insert(0, "检查日程 #轻")
        entry.event_generate("<Return>")
        self.assertIsNone(self.ui._panel_window)
        self.open_panel()
        self.widget(tk.Button, "回团队邮件").invoke()
        self.widget(tk.Button, "填缝中：回团队邮件")
        self.widget(tk.Label, "填缝中：回团队邮件", window=self.ui._gap_window)
        self.widget(tk.Button, "填缝中：回团队邮件").invoke()
        self.assertIsNone(self.app.active_filler)
        self.assertIsNone(self.ui._gap_window)
        self.widget(tk.Button, "检查日程").invoke()
        row = self.widget(tk.Button, "填缝中：检查日程").master
        self.widget(tk.Button, "✓", window=row).invoke()
        self.assertIsNone(self.ui._gap_window)
        self.assertIn("- [x] 检查日程 #轻", note.read_text(encoding="utf-8"))
        self.assertEqual(read_focus_state(settings).current.title, "修复回放")

    def test_gap_bar_buttons_update_the_note_and_ignore_a_stale_step(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        source = ("## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 等构建 #等待\n  - [ ] 等单测 #等待\n"
                  "- [ ] 回团队邮件 #轻\n")
        note.write_text(source, encoding="utf-8")
        self.app._sync_gap_anchor()
        self.widget(tk.Label, "可填缝：回团队邮件", window=self.ui._gap_window)
        self.widget(tk.Button, "面板", window=self.ui._gap_window).invoke()
        self.assertIsNone(self.ui._panel_window)
        self.run_action()
        self.widget(tk.Button, "回团队邮件").invoke()
        self.widget(tk.Button, "回主线", window=self.ui._gap_window).invoke()
        self.run_action()
        self.assertIsNone(self.app.active_filler)
        self.assertEqual(note.read_text(encoding="utf-8"), source)
        self.ui.close_panel()
        self.open_panel()
        self.widget(tk.Button, "回团队邮件").invoke()
        self.widget(tk.Button, "完成填缝", window=self.ui._gap_window).invoke()
        self.run_action()
        self.ui.close_panel()
        self.assertIsNone(self.app.active_filler)

        moved = "# 外部插入行\n" + source.replace("[ ] 回团队邮件", "[x] 回团队邮件")
        note.write_text(moved, encoding="utf-8")
        self.widget(tk.Button, "结束等待", window=self.ui._gap_window).invoke()
        self.run_action()
        resumed = moved.replace("等构建 #等待", "等构建")
        self.assertEqual(note.read_text(encoding="utf-8"), resumed)
        self.widget(tk.Label, "此刻可做：等构建", window=self.ui._gap_window)

        edited = resumed.replace("等单测", "等回归")
        note.write_text(edited, encoding="utf-8")
        self.widget(tk.Button, "完成等待", window=self.ui._gap_window).invoke()
        self.run_action()
        self.assertEqual(note.read_text(encoding="utf-8"), edited)
        self.widget(tk.Button, "完成等待", window=self.ui._gap_window).invoke()
        self.run_action()
        self.assertIsNone(self.ui._gap_window)
        self.assertEqual(note.read_text(encoding="utf-8"), edited.replace("[ ] 等回归 #等待", "[x] 等回归"))
        self.assertEqual(read_focus_state(settings).current.title, "修复回放")

    def test_gap_bar_snooze_drag_and_restore(self):
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        source = "## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 等构建 #等待\n  - [ ] 核对日志\n"
        note.write_text(source, encoding="utf-8")
        self.open_panel()
        self.widget(tk.Button, "×", window=self.ui._gap_window).invoke()
        self.app._sync_gap_anchor()
        self.assertIsNone(self.ui._gap_window)
        self.widget(tk.Button, "浮条").invoke()
        self.widget(tk.Button, "×", window=self.ui._gap_window).invoke()
        note.write_text(source + "  - [ ] 等单测 #等待\n", encoding="utf-8")
        self.app._sync_gap_anchor()
        anchor = self.ui._gap_window
        self.ui.root.update()
        heading = self.widget(tk.Label, "🎯 修复回放", window=anchor)
        x, y = anchor.winfo_x(), anchor.winfo_y()
        heading.event_generate("<ButtonPress-1>", rootx=x + 20, rooty=y + 10)
        heading.event_generate("<Motion>", state=0x0100, rootx=x + 10, rooty=y + 45)
        self.ui.root.update_idletasks()
        self.assertEqual((anchor.winfo_x(), anchor.winfo_y()), (x - 10, y + 35))

        self.ui.close_panel()
        self.widget(tk.Label, "等待：等构建（共 2 步）", window=anchor)

        note.write_text(source.replace(" #等待", ""), encoding="utf-8")
        self.app._sync_gap_anchor()
        self.assertIsNone(self.ui._gap_window)
        note.write_text(source, encoding="utf-8")
        self.app._sync_gap_anchor()
        restored = self.ui._gap_window
        self.ui.root.update_idletasks()
        self.widget(tk.Label, "等待：等构建", window=restored)
        self.assertEqual((restored.winfo_x(), restored.winfo_y()), (x - 10, y + 35))

    def test_waiting_only_result_keeps_the_primary_focus_open(self):
        settings = self.app.settings.journal
        daily_note_path(settings).write_text(
            "## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 等构建 #等待\n", encoding="utf-8")
        state = read_focus_state(settings)
        self.ui.show_result("工作区块已入账", "得分 90", focus=state, focus_settings=settings)
        window = self.ui._quiz_window
        self.widget(tk.Label, "修复回放 · 等待推进中", window=window)
        self.assertFalse(any(isinstance(widget, tk.Button) and "完成当前焦点" in widget.cget("text")
                             for widget in self.widgets(window)))
        self.assertEqual(read_focus_state(settings).current, state.current)

    def test_actions_close_first_and_use_existing_app_operations(self):
        settled = []
        self.app._manual_settlement = lambda *, wrap_up=False: settled.append(wrap_up)
        window = self.open_panel()
        for index, title in enumerate(("立即结算", "刷网页提醒", "打开今日日记", "兑换奖励", "日常奖励加分", "PC 外超刷补扣")):
            with self.subTest(title=title):
                button = self.widget(tk.Button, f"{index + 1}  {title}")
                layout = button.grid_info()
                self.assertEqual((layout["row"], layout["column"]), divmod(index, 2))
        window.focus_get().event_generate("<Control-KeyPress-1>")
        self.assertIsNone(self.ui._panel_window)
        self.run_action()
        self.assertEqual(settled, [False])
        self.assertFalse(self.app.pending_wrap_up)
        self.assertFalse(self.app._is_paused())

        self.app._enter_wrap_up(notify=False)
        self.open_panel()
        self.widget(tk.Button, "恢复计时（已收工）").invoke()
        self.assertIsNone(self.ui._panel_window)
        self.run_action()
        self.assertFalse(self.app._is_paused())

        self.open_panel().focus_get().event_generate("<Alt-KeyPress-2>")
        self.run_action()
        self.assertEqual(self.ui._browse_manager_window.title(), "刷网页提醒")
        self.assertIsNone(self.ui._panel_window)
        self.widget(tk.Button, "关闭", window=self.ui._browse_manager_window).invoke()

        calls = []

        def choose(title, balance, unit, presets, **options):
            self.assertIsNone(self.ui._panel_window)
            calls.append(title)
            return "1", title

        self.ui.redeem_dialog = choose
        self.ledger.add_bonus("3", "准备余额")
        for number, title, cents in ((4, "兑换奖励", 200), (5, "日常奖励加分", 300), (6, "PC 外超刷补扣", 200)):
            with self.subTest(action=title):
                self.open_panel()
                button = self.widget(tk.Button, f"{number}  {title}")
                button.focus_force()
                self.ui.root.update()
                button.event_generate("<Return>")
                self.run_action()
                self.assertEqual(calls[-1], title)
                self.assertEqual(self.ledger.balance(), cents)

        messages = []
        self.ui.info = lambda title, message: messages.append((title, message))
        for button, title in (("查看统计", "工作与奖励统计"), ("账本变动记录", "账本变动记录")):
            self.open_panel()
            self.widget(tk.Button, button).invoke()
            self.assertIsNone(self.ui._panel_window)
            self.run_action()
            self.assertEqual(messages[-1][0], title)
            self.assertTrue(messages[-1][1])
        self.open_panel()
        self.widget(tk.Button, "退出").invoke()
        self.run_action()
        self.assertTrue(self.app.quit)

    def test_open_today_journal_creates_file_and_reports_errors(self):
        when = datetime(2026, 12, 8, 13)
        self.enterContext(patch("main.time", return_value=when.timestamp()))
        journal = JournalSettings(True, self.folder / "Obsidian", filename_format="%Y/%m/%d.md")
        self.app.settings = replace(self.app.settings, journal=journal)
        path = daily_note_path(journal, when)
        notices = []
        self.ui.notify = lambda title, message: notices.append((title, message))
        with patch("main.os.startfile") as startfile:
            self.open_panel().focus_get().event_generate("<Control-KeyPress-3>")
            self.assertIsNone(self.ui._panel_window)
            self.run_action()
            startfile.assert_called_once_with(path)
            self.assertEqual(path.read_text(encoding="utf-8"), "")

            path.write_text("今天的记录\n", encoding="utf-8")
            startfile.side_effect = OSError("没有关联的默认应用")
            self.app._open_today_journal()
            self.assertIn("无法打开今日日记", notices[-1][1])
            self.assertIn("没有关联的默认应用", notices[-1][1])
            self.assertEqual(path.read_text(encoding="utf-8"), "今天的记录\n")

            startfile.reset_mock()
            self.app.settings = replace(self.app.settings, journal=JournalSettings())
            self.open_panel()
            self.widget(tk.Button, "3  打开今日日记").invoke()
            self.run_action()
            startfile.assert_not_called()
        self.assertEqual(notices[-1], ("打开今日日记", "启用 Obsidian 日记后即可打开今日日记。"))

    def test_open_today_journal_prefers_obsidian_and_falls_back_on_error(self):
        when = datetime(2026, 12, 8, 13)
        self.enterContext(patch("main.time", return_value=when.timestamp()))
        vault = self.folder / "笔记 仓库"
        (vault / ".obsidian").mkdir(parents=True)
        journal = JournalSettings(True, vault / "每日记录", filename_format="%Y/%m/%d 今日日记 #记录.md")
        self.app.settings = replace(self.app.settings, journal=journal)
        path = daily_note_path(journal, when)
        notices = []
        self.ui.notify = lambda title, message: notices.append((title, message))

        with patch("main.os.startfile") as startfile:
            self.app._open_today_journal()
            startfile.assert_called_once()
            uri, = startfile.call_args.args
        prefix = "obsidian://open?path="
        self.assertTrue(uri.startswith(prefix))
        encoded = uri.removeprefix(prefix)
        self.assertRegex(encoded, r"^[a-zA-Z0-9._~%-]+$")
        self.assertEqual(unquote(encoded), path.resolve().as_posix())
        self.assertEqual(path.read_text(encoding="utf-8"), "")

        uri_error = OSError("没有注册 Obsidian 协议")
        with patch("main.os.startfile", side_effect=[uri_error, None]) as startfile:
            with self.assertLogs("work-ledger", level="WARNING") as logs:
                self.app._open_today_journal()
        self.assertEqual(startfile.call_args_list, [call(uri), call(path)])
        self.assertIn(str(uri_error), logs.output[0])
        self.assertEqual(notices, [])

        file_error = OSError("没有关联的默认应用")
        with patch("main.os.startfile", side_effect=[uri_error, file_error]) as startfile:
            with self.assertLogs("work-ledger", level="WARNING"):
                self.app._open_today_journal()
        self.assertEqual(startfile.call_args_list, [call(uri), call(path)])
        self.assertEqual(notices, [("打开今日日记", f"无法打开今日日记 {path.name}。{file_error}")])

    def test_open_panel_refreshes_tracking_balance_and_labels(self):
        window = self.open_panel()
        balance = self.widget(tk.Label, "可用余额")
        positive_color = balance.cget("fg")
        self.app._tracking_status("区块 12.5 分钟")
        self.app.pending_wrap_up = True
        self.app._save_browse_state(replace(self.app.checkpoint, intentional_until=time() + 900,
                                            browse_muted_until=time() + 1800))
        self.ledger.redeem("2.5", "测试补扣", allow_overdraft=True)
        self.wait_for_tk(550)
        self.run_action()
        self.assertIs(self.ui._panel_window, window)
        self.assertEqual(self.widget(tk.Label, "区块 12.5 分钟").cget("text"), "区块 12.5 分钟")
        self.assertIn("剩 15 分", self.widget(tk.Label, "计划内刷网页至").cget("text"))
        self.widget(tk.Label, "刷网页提醒已免打扰（至")
        self.assertIn("-2.50", balance.cget("text"))
        self.assertIn(self.app.settings.reward_unit, balance.cget("text"))
        self.assertNotEqual(balance.cget("fg"), positive_color)
        for label in ("1  立即结算", "今日收工（结算后生效）", "2  计划内刷网页（至", "3  打开今日日记"):
            with self.subTest(label=label):
                self.widget(tk.Button, label)
        self.app._enter_wrap_up(notify=False)
        self.app.aw_problem = "ActivityWatch 离线"
        self.wait_for_tk(550)
        self.run_action()
        self.assertIn("自动恢复", self.widget(tk.Label, "今日已收工").cget("text"))
        self.widget(tk.Label, "ActivityWatch 离线")
        self.widget(tk.Button, "1  立即结算（已收工）")
        self.widget(tk.Button, "恢复计时（已收工）")

    def test_panel_can_end_and_restore_browse_status_without_losing_focus(self):
        now = datetime(2026, 12, 8, 7, 54).timestamp()
        self.enterContext(patch("main.time", return_value=now))
        panel_clock = self.enterContext(patch("ui_popup.monotonic", return_value=10.0))
        muted = self.app._next_day_boundary(now)
        self.app._save_browse_state(replace(self.app.checkpoint, intentional_until=now + 61,
                                            intentional_note="看完这一集\n" + "收尾" * 20, browse_muted_until=muted))
        window = self.open_panel()
        plan = self.widget(tk.Label, "计划内刷网页至 07:55（剩 2 分）")
        note = self.widget(tk.Label, "目标：看完这一集")
        self.assertTrue(note.cget("text").endswith("…"))
        self.assertNotIn("\n", note.cget("text"))
        self.widget(tk.Label, "刷网页提醒已免打扰（至 04:00）")

        end = self.widget(tk.Button, "结束")
        end.focus_force()
        end.invoke()
        self.run_action()
        self.wait_for_tk(280)
        self.assertIs(self.ui._panel_window, window)
        self.assertIs(window.focus_get().winfo_toplevel(), window)
        self.assertFalse(plan.winfo_ismapped())
        self.widget(tk.Label, "已结束计划内刷网页，今晚仍免打扰")
        self.widget(tk.Button, "2  刷网页提醒（已免打扰）")
        self.assertEqual(self.ledger.checkpoint().intentional_until, 0)

        restore = self.widget(tk.Button, "恢复")
        restore.focus_force()
        self.ui.root.update()
        restore.event_generate("<Return>")
        while not self.app.actions.empty():
            self.run_action()
        self.wait_for_tk(280)
        self.assertIs(self.ui._panel_window, window)
        self.assertIs(window.focus_get().winfo_toplevel(), window)
        feedback = self.widget(tk.Label, "已恢复刷网页提醒")
        self.assertTrue(feedback.winfo_ismapped())
        self.assertFalse(restore.winfo_ismapped())
        self.assertEqual(self.widget(tk.Button, "2  刷网页提醒").cget("text"), "2  刷网页提醒")
        self.assertEqual(self.ledger.checkpoint().browse_muted_until, 0)

        panel_clock.return_value = 14.0
        self.wait_for_tk(550)
        self.run_action()
        self.ui.root.update_idletasks()
        self.assertFalse(feedback.winfo_ismapped())
        self.assertIs(self.ui._panel_window, window)

    def test_browse_manager_saves_and_closes_for_start_update_extend_and_return(self):
        when = datetime(2026, 12, 8, 3, 10)
        now = when.timestamp()
        clock = self.enterContext(patch("main.time", return_value=now))
        llm = self.enterContext(patch.object(self.app.llm, "generate_browse_checkin"))
        notices = []
        self.ui.notify = lambda title, message: notices.append((title, message))
        self.open_panel()
        self.widget(tk.Button, "2  刷网页提醒").invoke()
        self.run_action()
        window = self.ui._browse_manager_window
        self.ui.root.update()
        self.assertTrue(window.attributes("-topmost"))
        self.widget(tk.Label, "正常提醒中（非工作或收工时连续刷网页满 3 分钟触发）", window=window)
        self.assertEqual(self.widget(ttk.Entry, window=window).get(), "")

        def open_manager():
            self.app._show_browse_manager()
            self.ui.root.update()
            return self.ui._browse_manager_window

        def saved(window, remaining):
            self.run_action()
            self.assertFalse(window.winfo_exists())
            self.assertIsNone(self.ui._browse_manager_window)
            self.assertIsNone(self.ui._browse_manager_timer)
            capsule = self.ui._gap_window
            self.assertEqual(self.widget(tk.Label, "计划内刷网页 ·", window=capsule).cget("text"),
                             f"计划内刷网页 · {remaining}")

        self.widget(tk.Button, "开始计划内刷网页", window=window).invoke()
        saved(window, "15:00")
        self.assertEqual(self.ledger.checkpoint().intentional_until, now + 15 * 60)
        self.assertEqual(self.ledger.checkpoint().intentional_note, "")

        clock.return_value += 60
        window = open_manager()
        self.widget(ttk.Entry, window=window).insert(0, "看完这一集")
        self.widget(tk.Button, "30分", window=window).invoke()
        self.app.intentional_work_since = now
        self.widget(tk.Button, "更新计划", window=window).invoke()
        saved(window, "30:00")
        self.assertIsNone(self.app.intentional_work_since)
        self.assertEqual(self.ledger.checkpoint().intentional_note, "看完这一集")

        self.widget(tk.Button, "×", window=self.ui._gap_window).invoke()
        window = open_manager()
        goal = self.widget(ttk.Entry, window=window)
        goal.delete(0, "end")
        goal.insert(0, "看完当前片段")
        self.widget(tk.Button, "+15分", window=window).invoke()
        saved(window, "45:00")
        window = open_manager()
        self.widget(tk.Button, "+15分", window=window).invoke()
        saved(window, "49:00")
        boundary = datetime(2026, 12, 8, 4).timestamp()
        self.assertEqual(self.ledger.checkpoint().intentional_until, boundary)
        self.assertEqual(notices, [])

        self.widget(tk.Button, "×", window=self.ui._gap_window).invoke()
        window = open_manager()
        self.widget(tk.Button, "+15分", window=window).invoke()
        saved(window, "49:00")
        self.assertEqual(self.ledger.checkpoint().intentional_until, boundary)
        self.assertEqual(notices, [("刷网页提醒", "已到今日上限（至 04:00），已保存收尾目标")])
        self.assertEqual(self.ledger.checkpoint().intentional_note, "看完当前片段")

        window = open_manager()
        goal = self.widget(ttk.Entry, window=window)
        self.assertEqual(goal.get(), "看完当前片段")
        goal.delete(0, "end")
        long_goal = "读完第三页" * 8
        goal.insert(0, f"  {long_goal} ")
        goal.event_generate("<Return>")
        saved(window, "15:00")
        self.assertEqual(self.ledger.checkpoint().intentional_note, long_goal)
        target = self.widget(tk.Label, "目标：", window=self.ui._gap_window)
        self.assertTrue(target.cget("text").endswith("…"))
        self.assertEqual(int(target.cget("wraplength")), 0)
        self.assertIsNone(self.ui._browse_window)
        llm.assert_not_called()
        journal_text = daily_note_path(self.app.settings.journal, when).read_text(encoding="utf-8")
        for line in ("计划内刷网页 15 分钟", "计划内刷网页 30 分钟", "计划内刷网页至 04:00", "读完第三页"):
            self.assertIn(line, journal_text)

    def test_browse_manager_end_and_mute_actions_close_and_notify(self):
        when = datetime(2026, 12, 8, 21)
        now = when.timestamp()
        self.enterContext(patch("main.time", return_value=now))
        notices = []
        self.ui.notify = lambda title, message: notices.append((title, message))
        daily_note_path(self.app.settings.journal, when).write_text(
            "## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 等构建 #等待\n", encoding="utf-8"
        )
        page = Context("chrome.exe", "测试视频", "distraction", "chrome", "测试视频", "https://example.test/video")
        self.app.windows.current_foreground = lambda browser: None
        self.app._observe(Snapshot(now, [], page, True, False, True, None, [], now - 200, True))
        self.run_action()
        self.assertIsNotNone(self.ui._browse_window)

        def click(text):
            self.app._show_browse_manager()
            window = self.ui._browse_manager_window
            self.widget(tk.Button, text, window=window).invoke()
            self.run_action()
            self.assertFalse(window.winfo_exists())
            self.assertIsNone(self.ui._browse_manager_window)

        click("今晚免打扰")
        self.assertIsNone(self.app.browse_prompt)
        self.assertIsNone(self.ui._browse_window)
        self.assertGreater(self.ledger.checkpoint().browse_muted_until, now)

        self.app._save_manual_browse_plan(15, "看完节目", False)
        capsule = self.ui._gap_window
        click("恢复刷网页提醒")
        self.assertEqual(self.ledger.checkpoint().browse_muted_until, 0)
        self.assertEqual(self.ledger.checkpoint().intentional_until, now + 900)
        self.assertIs(self.ui._gap_window, capsule)

        self.app.browse_renewals = 2
        click("提前结束")
        state = self.ledger.checkpoint()
        self.assertEqual((state.intentional_until, state.intentional_note), (0, ""))
        self.assertEqual(self.app.browse_renewals, 0)
        self.assertEqual(self.app.distraction_resume_at, now)
        self.assertEqual(self.app.browse_cooldown_until, now + 15 * 60)
        self.assertFalse(capsule.winfo_exists())
        self.widget(tk.Label, "等待：等构建", window=self.ui._gap_window)
        self.assertEqual(notices, [
            ("刷网页提醒", "已开启今晚免打扰（至 04:00）"),
            ("刷网页提醒", "已恢复刷网页提醒"),
            ("刷网页提醒", "已结束计划内刷网页，恢复提醒"),
        ])

    def test_browse_manager_restores_after_minimize_and_closes_without_ending_plan(self):
        now = datetime(2026, 12, 8, 21).timestamp()
        self.enterContext(patch("main.time", return_value=now))
        self.app._save_manual_browse_plan(15, "读两页", False)
        capsule = self.ui._gap_window
        self.app._show_browse_manager()
        window = self.ui._browse_manager_window
        self.ui.root.update()
        window.iconify()
        self.ui.root.update()
        self.assertEqual(window.state(), "iconic")
        self.app._toggle_panel()
        self.ui.root.update()
        self.assertIs(self.ui._browse_manager_window, window)
        self.assertEqual(window.state(), "normal")

        for dismiss in ("关闭", "<Escape>", "WM_DELETE_WINDOW"):
            with self.subTest(dismiss=dismiss):
                self.app._show_browse_manager()
                self.ui.root.update()
                window = self.ui._browse_manager_window
                if dismiss == "关闭":
                    self.widget(tk.Button, "关闭", window=window).invoke()
                if dismiss == "<Escape>":
                    self.widget(ttk.Entry, window=window).event_generate(dismiss)
                if dismiss == "WM_DELETE_WINDOW":
                    window.tk.call(window.protocol(dismiss))
                self.assertIsNone(self.ui._browse_manager_window)
                self.assertEqual(self.ledger.checkpoint().intentional_until, now + 900)
                self.assertIs(self.ui._gap_window, capsule)

    def test_browse_capsule_ticks_without_rebuild_and_distinguishes_click_from_drag(self):
        now = datetime(2026, 12, 8, 21).timestamp()
        clock = self.enterContext(patch("main.time", return_value=now))
        self.open_panel()
        entry = self.widget(ttk.Entry)
        self.app._save_manual_browse_plan(15, "看看瓶子君", False)
        self.app.polling = True
        self.ui.root.update()
        self.assertIs(self.ui.root.focus_get(), entry)
        capsule = self.ui._gap_window
        heading = self.widget(tk.Label, "计划内刷网页 · 15:00", window=capsule)
        target = self.widget(tk.Label, "目标：看看瓶子君", window=capsule)
        self.assertEqual(target.cget("cursor"), "hand2")
        self.assertEqual([widget.cget("text") for widget in self.widgets(capsule) if isinstance(widget, tk.Button)], ["×"])
        self.assertEqual(capsule.winfo_width(), capsule.winfo_reqwidth())
        self.assertTrue(capsule.overrideredirect())
        get_style = native(WinDLL("user32"), "GetWindowLongW", w.LONG, w.HWND, w.INT)
        flags = WS_EX_NOACTIVATE | WS_EX_TOPMOST
        self.assertEqual(get_style(int(capsule.frame(), 0), -20) & flags, flags)

        def tick(elapsed):
            clock.return_value = now + elapsed
            self.app._tick()
            self.ui.root.after_cancel(self.app.timer)

        with patch.object(heading, "configure", wraps=heading.configure) as configure:
            tick(28)
            tick(28.25)
            configure.assert_called_once_with(text="计划内刷网页 · 14:32")
        self.assertIs(self.ui._gap_window, capsule)
        self.assertEqual(heading.cget("text"), "计划内刷网页 · 14:32")

        x, y = capsule.winfo_x(), capsule.winfo_y()
        heading.event_generate("<ButtonPress-1>", rootx=x + 40, rooty=y + 8)
        heading.event_generate("<B1-Motion>", rootx=x + 10, rooty=y + 30)
        heading.event_generate("<ButtonRelease-1>", rootx=x + 10, rooty=y + 30)
        self.ui.root.update_idletasks()
        dragged = (x - 30, y + 22)
        self.assertEqual((capsule.winfo_x(), capsule.winfo_y()), dragged)
        self.assertIsNone(self.ui._browse_manager_window)

        x, y = dragged
        target.event_generate("<ButtonPress-1>", rootx=x + 20, rooty=y + 28)
        target.event_generate("<B1-Motion>", rootx=x + 23, rooty=y + 30)
        target.event_generate("<ButtonRelease-1>", rootx=x + 23, rooty=y + 30)
        manager = self.ui._browse_manager_window
        self.assertEqual(manager.title(), "刷网页提醒")
        self.assertEqual((capsule.winfo_x(), capsule.winfo_y()), dragged)
        self.widget(tk.Button, "关闭", window=manager).invoke()

        self.widget(tk.Button, "×", window=capsule).invoke()
        tick(30)
        self.assertIsNone(self.ui._gap_window)
        self.assertIsNone(self.ui._browse_manager_window)
        self.assertTrue(self.ui._gap_snoozed)
        self.assertEqual(self.ledger.checkpoint().intentional_until, now + 900)
        self.app._save_manual_browse_plan(15, "看看瓶子君", False)
        self.ui.root.update_idletasks()
        capsule = self.ui._gap_window
        self.assertEqual((capsule.winfo_x(), capsule.winfo_y()), dragged)
        self.widget(tk.Label, "计划内刷网页 · 15:00", window=capsule)

    def test_browse_guard_continue_opens_countdown(self):
        now = datetime(2026, 12, 8, 21).timestamp()
        self.enterContext(patch("main.time", return_value=now))
        page = Context("chrome.exe", "测试视频", "distraction", "chrome", "测试视频", "https://example.test/video")
        self.app.windows.current_foreground = lambda browser: None
        self.app._observe(Snapshot(now, [], page, True, False, True, None, [], now - 200, True))
        self.run_action()
        window = self.ui._browse_window
        self.widget(tk.Text, window=window).insert("1.0", "看完当前视频")
        self.widget(tk.Button, "计划内刷网页", window=window).invoke()
        self.run_action()
        self.assertIsNone(self.ui._browse_window)
        self.assertEqual(self.ledger.checkpoint().intentional_until, now + 900)
        self.widget(tk.Label, "计划内刷网页 · 15:00", window=self.ui._gap_window)
        self.widget(tk.Label, "目标：看完当前视频", window=self.ui._gap_window)

    def test_settle_now_credits_block_without_pausing_tracking(self):
        notices = []
        self.ui.notify = lambda title, message: notices.append((title, message))
        self.app._poll = lambda: None
        self.app._tracking_status("区块 18.0 分钟")
        self.app._settle_now()
        self.assertTrue(self.app.manual)
        self.assertFalse(self.app.pending_wrap_up)

        now = time()
        work = [Span(now - 1080, now, Context("Code.exe", "ledger.py", "work"))]
        self.app._observe(Snapshot(now, work, work[0].context, True, True, True, None))
        self.run_action()
        window = self.ui._quiz_window
        self.widget(tk.Text, window=window).insert("1.0", "完成了立即结算功能拆分与快捷面板布局调整")
        self.widget(tk.Button, "提交答案", window=window).invoke()
        self.run_action()
        self.run_action()
        self.assertFalse(self.app._is_paused())
        self.assertFalse(self.app.pending_wrap_up)
        self.assertFalse(self.app.capture_paused.is_set())
        self.assertGreater(self.ledger.balance(), 0)
        self.assertEqual(self.app.tracking_text, "区块 0.0 分钟")
        self.ui.close_quiz_window()

        self.app._settle_now()
        self.app._observe(Snapshot(now + 10, [], Context("Code.exe", "ledger.py", "work"), True, True, True, None))
        self.assertFalse(self.app._is_paused())
        self.assertEqual(notices[-1], ("立即结算", "当前区块还没有可结算工时。"))

        self.app._enter_wrap_up(notify=False)
        self.app._settle_now()
        self.assertTrue(self.app._is_paused())
        self.assertEqual(notices[-1][0], "今日已收工")

    def test_modal_and_quiz_keep_their_focus(self):
        self.ui.modal = True
        self.app._request_panel()
        self.assertTrue(self.app.actions.empty())
        self.app._toggle_panel()
        self.assertIsNone(self.ui._panel_window)
        self.ui.modal = False
        self.open_panel()
        self.ui.show_busy("验收中", "正在准备题目")
        self.assertIsNone(self.ui._panel_window)
        self.app._toggle_panel()
        self.ui.root.update()
        self.assertIsNone(self.ui._panel_window)
        self.assertTrue(self.ui.quiz_window_visible())
        self.assertIs(self.ui.root.focus_get().winfo_toplevel(), self.ui._quiz_window)

    def test_win32_hotkey_and_tray_default_share_the_panel_toggle(self):
        self.app.settings = replace(self.app.settings, panel=PanelSettings(TEST_HOTKEY))
        self.ui.start_tray([], self.app.actions.put, request_panel=self.app._request_panel,
                           ready=self.app._start_panel_hotkey)
        self.run_action()
        listener = self.app.hotkey
        self.addCleanup(listener.stop)
        self.assertTrue(listener._queue_ready.wait(2))
        self.assertTrue(listener._post(listener.native_id, WM_HOTKEY, HOTKEY_ID, 0))
        self.run_action()
        self.ui.root.update()
        self.assertIsNotNone(self.ui._panel_window)
        self.widget(tk.Label, f"{TEST_HOTKEY} 唤起")
        self.assertTrue(next(iter(self.ui.icon.menu)).default)
        self.ui.icon()
        self.run_action()
        self.assertIsNone(self.ui._panel_window)
        listener.stop()
        self.assertFalse(listener.is_alive())
        self.assertFalse(listener.registered)

    def test_hotkey_conflict_warns_and_panel_remains_available(self):
        setting = PanelSettings(TEST_HOTKEY)
        self.app.settings = replace(self.app.settings, panel=setting)
        callbacks = Queue()
        owner = HotkeyListener(setting.binding, lambda: callbacks.put("triggered"), callbacks.put)
        owner.start()
        self.addCleanup(owner.stop)
        self.assertTrue(owner._queue_ready.wait(2))
        self.assertTrue(owner._post(owner.native_id, WM_HOTKEY, HOTKEY_ID, 0))
        self.assertEqual(callbacks.get(timeout=2), "triggered")
        self.ui.start_tray([], self.app.actions.put, request_panel=self.app._request_panel,
                           ready=self.app._start_panel_hotkey)
        ready = self.app.actions.get(timeout=2)
        notices = []
        self.ui.icon.notify = lambda message, title: notices.append((title, message))
        ready()
        self.addCleanup(self.app.hotkey.stop)
        with self.assertLogs("work-ledger", "WARNING") as log:
            self.run_action()
        self.assertTrue(any(TEST_HOTKEY in message for message in log.output))
        self.assertFalse(self.app.hotkey.registered)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][0], "快捷面板热键不可用")
        self.assertIn(TEST_HOTKEY, notices[0][1])
        self.ui.icon()
        self.run_action()
        self.widget(tk.Label, "托盘左键唤起")

    def test_browse_guard_theme_pills_selection_and_actions(self):
        results = []
        question = {
            "question": "这段休息想在哪一步收尾？",
            "suggestions": ["到点起身倒杯水", "做完手头这件事就收尾"],
        }
        self.ui.show_browse_guard(
            question,
            "从托盘主动安排一段休息",
            ["看学长论文找目标"],
            (15, 30, 45),
            lambda action, minutes, answer: results.append((action, minutes, answer)),
            return_to_work=False,
        )
        self.ui.root.update()
        window = self.ui._browse_window
        self.assertIsNotNone(window)
        self.assertEqual(window.title(), "刷网页提醒")
        self.widget(tk.Label, "刷网页提醒", window=window)
        self.widget(tk.Label, "Ctrl+Enter 计划内刷网页", window=window)
        self.assertFalse(any(isinstance(w, ttk.Button) or isinstance(w, ttk.Combobox) for w in self.widgets(window)))
        self.assertFalse(self.widget(ttk.Scrollbar, window=window).winfo_ismapped())
        self.widget(tk.Button, "计划内刷网页", window=window).invoke()
        self.assertEqual(results, [])
        self.assertEqual(self.widget(tk.Label, "请先点选一条", window=window).cget("fg"), "#a13525")

        suggestion = self.widget(tk.Button, "做完手头这件事就收尾", window=window)
        suggestion.invoke()
        self.assertEqual(suggestion.cget("highlightbackground"), "#174b41")
        todo_chip = self.widget(tk.Button, "看学长论文找目标", window=window)
        todo_chip.invoke()
        self.assertEqual(todo_chip.cget("highlightbackground"), "#174b41")
        self.widget(tk.Button, "30分", window=window).invoke()
        self.widget(tk.Label, "Ctrl+Enter 计划内刷网页", window=window)
        self.widget(tk.Text, window=window).event_generate("<Control-Return>")
        self.assertIsNone(self.ui._browse_window)
        self.assertEqual(results, [("continue", 30, "看学长论文找目标")])

        self.ui.show_browse_guard(
            question,
            "已在网页停留 3.0 分钟",
            [],
            (10, 20),
            lambda action, minutes, answer: results.append((action, minutes, answer)),
            return_to_work=True,
        )
        self.ui.root.update()
        window = self.ui._browse_window
        self.widget(tk.Button, "收尾 / 切回工作", window=window).invoke()
        self.assertEqual(results[-1], ("finish", 10, ""))

    def test_panel_shows_category_and_budget_buttons_and_records_selection(self):
        settings = self.app.settings.journal
        window = self.open_panel()
        widgets = tuple(self.widgets(window))
        labels = {item.cget("text") for item in widgets if isinstance(item, (tk.Button, tk.Label))}
        self.assertTrue(labels.isdisjoint(("创建长期关切", "打开长期关切", "关联关切")))
        self.assertFalse(any(isinstance(item, ttk.Combobox) for item in widgets))
        for label in ("长远", "紧急", "杂务", "探索", "15m", "30m", "45m", "90m"):
            self.assertTrue(self.widget(tk.Button, label).winfo_ismapped())
        ten_minutes = self.widget(tk.Button, "10m")
        self.assertFalse(ten_minutes.winfo_ismapped())
        self.widget(tk.Button, "探索").invoke()
        self.assertTrue(ten_minutes.winfo_ismapped())
        self.widget(tk.Button, "紧急").invoke()
        self.assertFalse(ten_minutes.winfo_ismapped())
        self.widget(tk.Button, "紧急").invoke()
        self.widget(tk.Button, "长远").invoke()
        self.widget(tk.Button, "45m").invoke()
        entry = self.widget(ttk.Entry)
        entry.insert(0, "完成实验脚本")
        entry.focus_force()
        entry.event_generate("<Return>")
        self.assertIsNone(self.ui._panel_window)
        saved = read_focus_state(settings).open_todos[0]
        self.assertEqual((saved.title, saved.quadrant, saved.budget_minutes), ("完成实验脚本", "long_term", 45))

    def test_exploration_excludes_white_list_poll_and_prompts_again_after_dismissal(self):
        start = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        clock = self.enterContext(patch("main.time", return_value=start))
        settings = self.app.settings.journal
        append_todo(settings, "论文回归 #长远 @45m", set_as_focus=True)
        self.ledger.advance_anchor(self.app.checkpoint, start - 300)
        self.app.checkpoint = self.ledger.checkpoint()
        work = Context("Code.exe", "实验脚本", "work")
        self.open_panel()
        self.widget(tk.Button, "探索").invoke()
        self.widget(tk.Label, "🎯 论文回归")
        self.assertTrue(self.widget(tk.Button, "10m").winfo_ismapped())
        self.widget(ttk.Entry).insert(0, "看看工具额度")
        self.widget(tk.Button, "开始限时探索").invoke()
        self.assertTrue(self.app.capture_paused.is_set())
        self.assertEqual(read_focus_state(settings).current.title, "论文回归")
        self.widget(tk.Label, "剩 10:00", window=self.ui._gap_window)
        self.open_panel()
        self.widget(tk.Label, "限时探索：看看工具额度")
        self.ui.close_panel()

        now = start + 120
        clock.return_value = now
        snapshot = Snapshot(now, [Span(start - 300, now, work)], work, True, True, True,
                            ("distraction", start + 5))
        with patch.object(self.app, "capture") as capture, patch.object(self.app.tracker, "poll", return_value=snapshot):
            self.app._poll()
            self.run_action()
            capture.capture.assert_not_called()
        self.assertEqual(self.app.latest.work, [Span(start - 300, start, work)])
        self.assertIsNone(self.app.quiz)

        clock.return_value = start + 600
        self.app._observe_exploration(start + 600)
        window = self.ui._timebox_window
        self.widget(tk.Label, "原定 10 分钟 · 超时续期 0 次", window=window)
        self.widget(ttk.Entry, window=window).insert(0, "对照找到了一处兼容差异")
        self.widget(tk.Button, "再续 5 分钟", window=window).invoke()
        self.run_action()
        self.assertEqual((self.ledger.checkpoint().explore_until, self.ledger.checkpoint().explore_overruns),
                         (start + 900, 1))
        clock.return_value = start + 900
        self.app._observe_exploration(start + 900)
        self.ui.root.update()
        self.ui._timebox_window.event_generate("<Escape>")
        self.run_action()
        self.assertIsNone(self.ui._timebox_window)
        self.widget(tk.Label, "限时探索已超时", window=self.ui._gap_window)
        self.app._observe_exploration(start + 1079)
        self.assertIsNone(self.ui._timebox_window)
        clock.return_value = start + 1080
        self.app._observe_exploration(start + 1080)
        with patch.object(self.app.windows, "return_to_work") as restore_window:
            self.widget(tk.Button, "收尾并切回主线", window=self.ui._timebox_window).invoke()
            self.run_action()
        restore_window.assert_called_once()
        self.assertEqual(self.ledger.explore_intervals(start - 1), [(start, start + 1080)])
        self.assertEqual(self.ledger.balance(), 0)
        self.assertIn("对照找到了一处兼容差异", daily_note_path(settings).read_text(encoding="utf-8"))
        self.assertFalse(self.app.capture_paused.is_set())
        end = start + 1140
        clock.return_value = end
        self.app._observe(replace(snapshot, now=end, work=[Span(start - 300, end, work)], recall=None))
        self.assertEqual(self.app.latest.work, [Span(start - 300, start, work), Span(start + 1080, end, work)])
        flow = self.ledger.time_flow_data(start - 300, end)
        self.assertEqual((flow["quadrants"]["explore"], flow["explore_overruns"]), (1080, 1))

    def test_chore_budget_uses_cumulative_work_and_switches_after_settlement(self):
        start = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        clock = self.enterContext(patch("main.time", return_value=start + 60))
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        text = "## 今日待办\n- [ ] 🎯 提交报销单 #杂务 @15m\n- [ ] 回归实验 #长远\n"
        note.write_text(text, encoding="utf-8")
        self.ledger.advance_anchor(self.app.checkpoint, start)
        self.app.checkpoint = self.ledger.checkpoint()
        self.ledger.record_focus_segment("work", start - 840, start, title="提交报销单", quadrant="chore")
        work = Context("Code.exe", "报销", "work")

        def observe(minutes):
            now = start + minutes * 60
            clock.return_value = now
            self.app._observe(Snapshot(now, [Span(start, now, work)], work, True, False, True, None))

        observe(1)
        window = self.ui._timebox_window
        self.widget(tk.Label, "已投入 15 / 15 分钟", window=window)
        self.widget(tk.Button, "延长 15 分钟", window=window).invoke()
        self.run_action()
        observe(15)
        self.assertIsNone(self.ui._timebox_window)
        observe(16)
        self.widget(tk.Label, "已投入 30 / 30 分钟", window=self.ui._timebox_window)
        self.widget(tk.Button, "本次不再提醒", window=self.ui._timebox_window).invoke()
        self.run_action()
        observe(17)
        self.assertIsNone(self.ui._timebox_window)
        note.write_text(text.replace("@15m", "@16m"), encoding="utf-8")
        observe(18)
        self.app.polling = True
        self.widget(tk.Button, "立即结算并切换焦点", window=self.ui._timebox_window).invoke()
        self.run_action()
        observe(18)
        self.run_action()
        self.app._answered(self.app.quiz, None)
        self.run_dialog(self.run_action, lambda modal: self.widget(tk.Button, "回归实验", window=modal).invoke())
        self.assertEqual(read_focus_state(settings).current.title, "回归实验")
        self.assertEqual(self.ledger.goal_spent_seconds("提交报销单", start - 840), 1920)
        self.assertFalse(self.app._is_paused())

    def test_long_term_and_urgent_show_soft_over_budget_progress(self):
        start = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        self.enterContext(patch("main.time", return_value=start + 120))
        self.ledger.advance_anchor(self.app.checkpoint, start)
        self.app.checkpoint = self.ledger.checkpoint()
        note = daily_note_path(self.app.settings.journal)
        work = Context("Code.exe", "实验", "work")
        snapshot = Snapshot(start + 120, [Span(start, start + 120, work)], work, True, False, True, None)
        for label in ("长远", "紧急"):
            with self.subTest(label=label):
                note.write_text(f"## 今日待办\n- [ ] 🎯 实验 #{label} @1m\n  - [ ] 等设备 #等待\n",
                                encoding="utf-8")
                self.app._observe(snapshot)
                self.assertIsNone(self.ui._timebox_window)
                self.open_panel()
                progress = self.widget(tk.Label, f"{label} · 2/1m")
                self.assertEqual(progress.cget("fg"), "#78602d")
                self.widget(tk.Label, "已投入 2 / 1 分钟", window=self.ui._gap_window)
                self.ui.close_panel()

    def test_switching_focus_preserves_each_goals_time_in_one_block(self):
        start = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        clock = self.enterContext(patch("main.time", return_value=start + 120))
        note = daily_note_path(self.app.settings.journal)
        self.ledger.advance_anchor(self.app.checkpoint, start)
        self.app.checkpoint = self.ledger.checkpoint()
        source = "## 今日待办\n- [ ] 🎯 论文实验 #长远 @45m\n- [ ] 修复回归 #紧急 @30m\n"
        note.write_text(source, encoding="utf-8")
        work = Context("Code.exe", "任务", "work")
        snapshot = Snapshot(start + 120, [Span(start, start + 120, work)], work, True, False, True, None)
        self.app._observe(snapshot)
        note.write_text(source.replace("🎯 论文实验", "论文实验").replace("] 修复回归", "] 🎯 修复回归"), encoding="utf-8")
        self.app._sync_gap_anchor()
        clock.return_value = start + 180
        self.app._observe(replace(snapshot, now=start + 180, work=[Span(start, start + 180, work)]))
        self.open_panel()
        self.widget(tk.Label, "紧急 · 1/30m")
        self.ui.close_panel()
        self.app._start_block(build_block(self.app.latest.work), "manual")
        self.run_action()
        self.app._book(self.app.quiz, Grade(90, "两项工作均有进展", "passed"))
        flow = self.ledger.time_flow_data(start, start + 180)
        self.assertEqual((flow["quadrants"]["long_term"], flow["quadrants"]["urgent"]), (120, 60))

    def test_focus_analysis_converts_to_exploration_with_edited_budget(self):
        settings = self.app.settings.journal
        append_todo(settings, "看看 gpt pro 用不完", set_as_focus=True)
        window = self.open_panel()
        self.widget(tk.Button, "理一下").invoke()

        def convert(modal):
            widgets = tuple(self.widgets(modal))
            labels = {item.cget("text") for item in widgets if isinstance(item, (tk.Button, tk.Label))}
            self.assertTrue({"分类", "预计分钟"} <= labels)
            self.assertTrue(labels.isdisjoint(("创建长期关切", "打开长期关切", "关联关切")))
            category, = (item for item in widgets if isinstance(item, ttk.OptionMenu))
            menu = category["menu"]
            self.assertEqual([menu.entrycget(index, "label") for index in range(menu.index("end") + 1)],
                             ["不分类", "长远", "紧急", "杂务", "探索"])
            budget = self.widget(tk.Spinbox, window=modal)
            self.assertEqual(budget.tk.splitlist(budget.cget("values")), ("", "10", "15", "30", "45", "90"))
            self.assertEqual(budget.get(), "10")
            budget.delete(0, "end")
            budget.insert(0, "15")
            self.widget(tk.Button, "转为限时探索", window=modal).invoke()

        self.run_dialog(self.run_action, convert, parent=window, closes_panel=True)
        self.assertIsNone(self.ui._panel_window)
        self.assertIsNone(read_focus_state(settings).current)
        task = read_focus_state(settings).open_todos[0]
        self.assertEqual((task.quadrant, task.budget_minutes), ("explore", 15))
        self.assertEqual((self.ledger.checkpoint().explore_title, self.ledger.checkpoint().explore_budget_minutes),
                         ("看看 gpt pro 用不完", 15))

    def test_pseudo_work_result_appeal_updates_card_and_note(self):
        end = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        self.enterContext(patch("main.time", return_value=end))
        settings = self.app.settings.journal
        note = daily_note_path(settings)
        append_todo(settings, "跑消融 #长远 @3m", set_as_focus=True)

        def grade(_questions, _answers, _scoring, *, focus, **_kwargs):
            self.assertNotIn("concerns", focus)
            self.assertNotIn("concern", focus)
            self.assertEqual((focus["quadrant"], focus["budget_minutes"], focus["spent_minutes"]), ("long_term", 3, 4))
            return Grade(92, "记录了正在讨论的内容", "passed", "drifted",
                         pseudo_work=True, pseudo_work_reason="大部分时间在想怎么用完工具额度")

        self.app.llm.grade = grade
        block = build_block([Span(end - 240, end, Context("Code.exe", "工具讨论", "work"))])
        self.app._start_block(block, "focus")
        record_id = self.app.quiz.record_id
        self.run_action()
        window = self.ui._quiz_window
        self.widget(tk.Label, "已投入 4 / 3 分钟", window=window)
        self.widget(tk.Text, window=window).insert("1.0", "说了工具额度的用法")
        self.widget(tk.Button, "提交答案", window=window).invoke()
        self.run_action()
        self.run_action()
        self.assertEqual(self.ledger.balance(), 0)
        self.widget(tk.Label, "大部分时间在想怎么用完工具额度", window=window)
        self.widget(tk.Label, "原评阅可入账 4.00 分钟", window=window)
        self.widget(tk.Button, "误判了，按正常工时入账", window=window).invoke()
        self.widget(tk.Label, "已恢复 4.00 分钟", window=window)
        self.assertEqual(window.title(), "工作区块已入账")
        self.assertGreater(self.ledger.balance(), 0)
        self.app._restore_pseudo_work(record_id, end - 240, end)
        text = note.read_text(encoding="utf-8")
        self.assertEqual(text.count(f"伪工作更正 #{record_id}"), 1)
        self.assertIn("- **目标归属**：长远 · 已投入 4 / 3 分钟", text)
        self.assertIn("- 长远 4.0 分钟（100%）", text)
        self.assertIn("- 隐性伪工作 0.0 分钟", text)

    def test_exploration_wrap_up_and_rollover_update_one_summary_per_logical_day(self):
        day = datetime.now().replace(hour=4, minute=0, second=0, microsecond=0)
        start = day.timestamp() - 1200
        clock = self.enterContext(patch("main.time", return_value=start))
        settings = self.app.settings.journal
        previous = day - timedelta(days=1)
        note = daily_note_path(settings, previous)
        note.write_text("## 时间流向\n\n旧内容\n\n## 私人备注\n原文\n", encoding="utf-8")
        self.ledger.advance_anchor(self.app.checkpoint, start)
        self.app.checkpoint = self.ledger.checkpoint()
        self.assertTrue(self.app._start_exploration("夜间短试", 10))
        clock.return_value = start + 600
        self.app._observe_exploration(start + 600)
        window = self.ui._timebox_window
        self.app.polling = True
        self.widget(tk.Button, "结束并今日收工", window=window).invoke()
        self.run_action()
        self.app._observe(Snapshot(start + 600, [], None, True, False, True, None))
        self.assertTrue(self.app._is_paused())
        first = note.read_bytes()
        self.app._enter_wrap_up(notify=False)
        self.assertEqual(note.read_bytes(), first)
        text = note.read_text(encoding="utf-8")
        self.assertEqual(text.count("## 时间流向"), 1)
        self.assertIn("- 探索 10.0 分钟（100%）", text)
        self.assertIn("## 私人备注\n原文", text)
        self.assertNotIn("旧内容", text)

        clock.return_value = day.timestamp() + 60
        self.app._resume_tracking(automatic=True)
        self.ledger.advance_anchor(self.app.checkpoint, start + 650)
        self.app.checkpoint = self.ledger.checkpoint()
        work = Context("Code.exe", "收尾", "work")
        after = Snapshot(day.timestamp() + 60, [Span(start + 650, day.timestamp(), work)], work, True, False, True, None)
        self.app._observe(after)
        self.assertEqual(self.app.checkpoint.anchor, day.timestamp())
        updated = note.read_bytes()
        text = note.read_text(encoding="utf-8")
        self.assertEqual(text.count("## 时间流向"), 1)
        self.assertIn("- 探索 10.0 分钟", text)
        self.assertIn("- 未分类 9.2 分钟", text)
        self.assertIn("## 私人备注\n原文", text)
        self.app._observe(replace(after, work=[]))
        self.assertEqual(note.read_bytes(), updated)


if __name__ == "__main__":
    unittest.main()
