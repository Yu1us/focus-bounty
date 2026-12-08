from contextlib import closing
from ctypes import WinDLL, WinError, c_void_p, get_last_error, wintypes as w
from dataclasses import replace
from datetime import datetime, timedelta
from functools import cache
import gc
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import call, patch
from urllib.parse import unquote
from uuid import uuid4

import pystray

from aw_tracker import Context, Snapshot, Span
from config import JournalSettings, PanelSettings, ROOT, load_config, parse_hotkey
from focus import build_block
from hotkey import HOTKEY_ID, WM_HOTKEY, HotkeyListener
from journal import append_todo, daily_note_path, read_focus_state, set_focus
from ledger import Ledger
from llm_client import Grade
from main import App, Quiz, Recall
from screen_capture import native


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


class _AppTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.journal = JournalSettings(True, self.folder)
        settings = load_config(EXAMPLE)
        settings = replace(settings, journal=self.journal, capture=replace(settings.capture, enabled=False))
        self.ledger = self.enterContext(closing(Ledger(self.folder / "ledger.sqlite3", settings.reward_per_hour)))
        self.app = App(settings, self.ledger, monitoring=True, offline=True)
        self.ui = self.app.ui

    def run_action(self):
        self.app.actions.get(timeout=2)()


class _PanelUIStub:
    modal = False

    def __init__(self):
        self.root = self
        self.notices = []
        self.explore_prompts = []
        self.chore_prompts = []
        self.followups = []
        self.gap_detail = ""
        self.quiz_open = False

    def status(self, text):
        pass

    def refresh_menu(self):
        pass

    def notify(self, title, message):
        self.notices.append((title, message))

    def update_gap_anchor(self, *args, detail="", **kwargs):
        self.gap_detail = detail

    def close_gap_anchor(self):
        self.gap_detail = ""

    def close_timebox(self):
        pass

    def show_explore_closeout(self, title, budget, overruns, conclusion, complete):
        self.explore_prompts.append(complete)

    def show_chore_budget(self, title, spent, budget, complete):
        self.chore_prompts.append((title, spent, budget, complete))

    def _choose_focus(self, state):
        return next(item for item in state.open_todos if item != state.current)

    def show_followup(self, *, step_text, on_return, **kwargs):
        self.followups.append((step_text, on_return))

    def show_busy(self, *args, **kwargs):
        self.quiz_open = True

    def quiz(self, title, questions, complete, hint, **kwargs):
        self.quiz_open = True
        self.answer_quiz = complete

    def quiz_window_visible(self):
        return self.quiz_open

    def close_quiz_window(self):
        self.quiz_open = False

    def show_result(self, *args, **kwargs):
        pass


class PanelAppLogicTests(_AppTestCase):
    def setUp(self):
        self.when = datetime(2026, 12, 8, 12)
        self.start = self.when.timestamp()
        self.clock = self.enterContext(patch("main.time", return_value=self.start))
        with patch("main.Desktop", _PanelUIStub), patch("ledger.time", return_value=self.start):
            super().setUp()
        self.note = daily_note_path(self.journal, self.when)

    def set_anchor(self, start):
        self.ledger.advance_anchor(self.app.checkpoint, start)
        self.app.checkpoint = self.ledger.checkpoint()

    def test_open_today_journal_creates_file_and_reports_when_disabled(self):
        journal = JournalSettings(True, self.folder / "日记", filename_format="%Y/%m/%d.md")
        self.app.settings = replace(self.app.settings, journal=journal)
        path = daily_note_path(journal, self.when)
        self.assertFalse(path.exists())
        with patch("main.os.startfile") as launch:
            self.app._open_today_journal()
            launch.assert_called_once_with(path)
            self.assertEqual(path.read_text(encoding="utf-8"), "")

            launch.reset_mock()
            self.app.settings = replace(self.app.settings, journal=JournalSettings())
            self.app._open_today_journal()
            launch.assert_not_called()
        self.assertEqual(self.ui.notices, [("打开今日日记", "启用 Obsidian 日记后即可打开今日日记。")])

    def test_open_today_journal_prefers_obsidian_and_falls_back_on_error(self):
        vault = self.folder / "笔记 仓库"
        (vault / ".obsidian").mkdir(parents=True)
        journal = JournalSettings(True, vault / "每日记录", filename_format="%Y/%m/%d 今日日记 #记录.md")
        self.app.settings = replace(self.app.settings, journal=journal)
        path = daily_note_path(journal, self.when)
        with patch("main.os.startfile") as launch:
            self.app._open_today_journal()
            launch.assert_called_once()
            uri, = launch.call_args.args
        prefix = "obsidian://open?path="
        self.assertTrue(uri.startswith(prefix))
        encoded = uri.removeprefix(prefix)
        self.assertRegex(encoded, r"^[a-zA-Z0-9._~%-]+$")
        self.assertEqual(unquote(encoded), path.resolve().as_posix())
        self.assertTrue(path.is_file())
        path.write_text("已有的日记\n", encoding="utf-8")

        uri_error = OSError("没有注册 Obsidian 协议")
        file_error = OSError("没有关联的默认应用")
        for error in (None, file_error):
            with self.subTest(fallback_error=error), patch("main.os.startfile", side_effect=[uri_error, error]) as launch:
                with self.assertLogs("work-ledger", "WARNING"):
                    self.app._open_today_journal()
                self.assertEqual(launch.call_args_list, [call(uri), call(path)])
                expected = [("打开今日日记", f"无法打开今日日记 {path.name}。{file_error}")] if error else []
                self.assertEqual(self.ui.notices, expected)
        self.assertEqual(path.read_text(encoding="utf-8"), "已有的日记\n")

    def test_switching_focus_preserves_each_goals_time_in_one_block(self):
        start = self.start
        work = Context("Code.exe", "任务", "work")
        self.note.write_text("## 今日待办\n- [ ] 🎯 论文实验 #长远 @45m\n- [ ] 修复回归 #紧急 @30m\n", encoding="utf-8")
        self.clock.return_value = start + 120
        snapshot = Snapshot(start + 120, [Span(start, start + 120, work)], work, True, False, True, None)
        self.app._observe(snapshot)
        first, second = read_focus_state(self.journal, self.when).open_todos
        set_focus(self.journal, second.line_index, self.when, expected=second)
        self.app._sync_gap_anchor()

        self.clock.return_value = start + 180
        self.app._observe(replace(snapshot, now=start + 180, work=[Span(start, start + 180, work)]))
        self.assertEqual(self.app._focus_minutes(second), 1)
        self.app._start_block(build_block(self.app.latest.work), "manual")
        self.run_action()
        self.app._book(self.app.quiz, Grade(90, "两项工作均有进展", "passed"))
        self.assertEqual(self.ledger.goal_spent_seconds(first.title, start), 120)
        self.assertEqual(self.ledger.goal_spent_seconds(second.title, start), 60)
        quadrants = self.ledger.time_flow_data(start, start + 180)["quadrants"]
        self.assertEqual((quadrants["long_term"], quadrants["urgent"]), (120, 60))

    def test_exploration_excludes_white_list_and_reminds_after_dismissal(self):
        start = self.start
        append_todo(self.journal, "论文回归 #长远 @45m", self.when, set_as_focus=True)
        self.set_anchor(start - 300)
        self.assertTrue(self.app._start_exploration("看看工具额度", 10))
        self.assertTrue(self.app.capture_paused.is_set())
        self.assertEqual(read_focus_state(self.journal, self.when).current.title, "论文回归")
        self.assertIn("剩 10:00", self.ui.gap_detail)

        work = Context("Code.exe", "实验脚本", "work")
        self.clock.return_value = start + 120
        snapshot = Snapshot(start + 120, [Span(start - 300, start + 120, work)], work, True, True, True,
                            ("distraction", start + 5))
        with patch.object(self.app, "capture") as capture, patch.object(self.app.tracker, "poll", return_value=snapshot):
            self.app._poll()
            self.run_action()
            capture.capture.assert_not_called()
        self.assertEqual(self.app.latest.work, [Span(start - 300, start, work)])
        self.assertIsNone(self.app.quiz)

        def closeout(elapsed, action):
            self.clock.return_value = start + elapsed
            self.app._observe_exploration(start + elapsed)
            self.assertTrue(self.app.explore_open)
            self.ui.explore_prompts[-1](action, "记录兼容差异")
            self.run_action()

        closeout(600, "extend_5")
        checkpoint = self.ledger.checkpoint()
        self.assertEqual((checkpoint.explore_until, checkpoint.explore_overruns), (start + 900, 1))
        closeout(900, "dismiss")
        self.app._observe_exploration(start + 1079)
        self.assertEqual(len(self.ui.explore_prompts), 2)
        with patch.object(self.app.windows, "return_to_work") as restore:
            closeout(1080, "finish")
        restore.assert_called_once()

        self.assertEqual(self.ledger.explore_intervals(start - 1), [(start, start + 1080)])
        self.assertFalse(self.app.capture_paused.is_set())
        self.assertEqual(self.ledger.balance(), 0)
        self.assertIn("记录兼容差异", self.note.read_text(encoding="utf-8"))
        end = start + 1140
        self.clock.return_value = end
        self.app._observe(replace(snapshot, now=end, work=[Span(start - 300, end, work)], recall=None))
        self.assertEqual(self.app.latest.work, [Span(start - 300, start, work), Span(start + 1080, end, work)])
        flow = self.ledger.time_flow_data(start - 300, end)
        self.assertEqual((flow["quadrants"]["explore"], flow["explore_overruns"]), (1080, 1))

    def test_exploration_wrap_up_and_rollover_update_one_summary_per_logical_day(self):
        boundary = self.when.replace(hour=self.app.settings.triggers.day_start_hour)
        end_of_day = boundary.timestamp()
        start = end_of_day - 1200
        note = daily_note_path(self.journal, boundary - timedelta(days=1))
        note.write_text("## 时间流向\n\n旧内容\n\n## 私人备注\n原文\n", encoding="utf-8")
        self.set_anchor(start)
        self.clock.return_value = start
        self.assertTrue(self.app._start_exploration("夜间短试", 10))
        self.clock.return_value = start + 600
        self.app._observe_exploration(start + 600)
        self.app.polling = True
        self.ui.explore_prompts[-1]("wrap_up", "")
        self.run_action()
        self.app._observe(Snapshot(start + 600, [], None, True, False, True, None))
        self.assertTrue(self.app._is_paused())
        self.assertEqual(self.ledger.checkpoint().paused_until, end_of_day)
        first = note.read_text(encoding="utf-8")
        self.app._enter_wrap_up(notify=False)
        self.assertEqual(note.read_text(encoding="utf-8"), first)
        self.assertEqual(first.count("## 时间流向"), 1)
        self.assertIn("- 探索 10.0 分钟（100%）", first)
        self.assertNotIn("旧内容", first)

        self.clock.return_value = end_of_day + 60
        self.app._resume_tracking(automatic=True)
        self.set_anchor(start + 650)
        work = Context("Code.exe", "收尾", "work")
        after = Snapshot(end_of_day + 60, [Span(start + 650, end_of_day, work)], work, True, False, True, None)
        self.app._observe(after)
        self.assertEqual(self.ledger.checkpoint().anchor, end_of_day)
        updated = note.read_text(encoding="utf-8")
        self.assertEqual(updated.count("## 时间流向"), 1)
        self.assertIn("- 探索 10.0 分钟", updated)
        self.assertIn("- 未分类 9.2 分钟", updated)
        self.assertIn("## 私人备注\n原文", updated)
        self.app._observe(replace(after, work=[]))
        self.assertEqual(note.read_text(encoding="utf-8"), updated)

    def test_chore_budget_uses_cumulative_work_and_switches_after_settlement(self):
        start = self.start
        source = "## 今日待办\n- [ ] 🎯 提交报销单 #杂务 @15m\n- [ ] 回归实验 #长远\n"
        self.note.write_text(source, encoding="utf-8")
        self.ledger.record_focus_segment("work", start - 840, start, title="提交报销单", quadrant="chore")
        work = Context("Code.exe", "报销", "work")

        def observe(minutes):
            now = start + minutes * 60
            self.clock.return_value = now
            self.app._observe(Snapshot(now, [Span(start, now, work)], work, True, False, True, None))

        observe(1)
        title, spent, budget, choose = self.ui.chore_prompts[-1]
        self.assertEqual((title, spent, budget), ("提交报销单", 15, 15))
        choose("extend")
        self.run_action()
        observe(15)
        self.assertEqual(len(self.ui.chore_prompts), 1)
        observe(16)
        _, spent, budget, choose = self.ui.chore_prompts[-1]
        self.assertEqual((spent, budget), (30, 30))
        choose("mute")
        self.run_action()
        observe(17)
        self.assertEqual(len(self.ui.chore_prompts), 2)

        self.note.write_text(source.replace("@15m", "@16m"), encoding="utf-8")
        observe(18)
        self.assertEqual(len(self.ui.chore_prompts), 3)
        self.app.polling = True
        self.ui.chore_prompts[-1][-1]("settle")
        self.run_action()
        observe(18)
        self.run_action()
        self.ui.answer_quiz(None)
        self.run_action()
        self.run_action()
        self.assertEqual(read_focus_state(self.journal, self.when).current.title, "回归实验")
        self.assertEqual(self.ledger.goal_spent_seconds("提交报销单", start - 840), 1920)
        self.assertFalse(self.app._is_paused())

    def test_settle_now_credits_block_without_pausing_tracking(self):
        now = self.start + 1080
        self.clock.return_value = now
        self.app.polling = True
        self.app._settle_now()
        self.assertTrue(self.app.manual)
        self.assertFalse(self.app.pending_wrap_up)
        work = Context("Code.exe", "ledger.py", "work")
        snapshot = Snapshot(now, [Span(self.start, now, work)], work, True, True, True, None)
        self.app._observe(snapshot)
        self.run_action()
        self.ui.answer_quiz(["完成了立即结算功能拆分与快捷面板布局调整"])
        self.run_action()
        self.run_action()
        self.assertFalse(self.app._is_paused())
        self.assertFalse(self.app.capture_paused.is_set())
        self.assertGreater(self.ledger.balance(), 0)
        self.assertEqual(self.app.tracking_text, "区块 0.0 分钟")

        self.app._settle_now()
        self.app._observe(replace(snapshot, now=now + 10, work=[]))
        self.assertFalse(self.app._is_paused())
        self.assertEqual(self.ui.notices[-1], ("立即结算", "当前区块还没有可结算工时。"))
        self.app._enter_wrap_up(notify=False)
        self.app._settle_now()
        self.assertTrue(self.app._is_paused())
        self.assertEqual(self.ui.notices[-1][0], "今日已收工")

    def test_distraction_followup_reminds_and_ends_after_cumulative_work(self):
        triggers = replace(self.app.settings.triggers, warmup_seconds=45, followup_seconds=15)
        self.app.settings = replace(self.app.settings, triggers=triggers)
        work = Context("Code.exe", "工作文件", "work")
        page = Context("chrome.exe", "测试视频", "distraction", "chrome", "测试视频", "https://example.test/video")
        now = self.start
        spans = [Span(now - 600, now, work)]
        block = build_block(spans)
        recall = Recall("distraction", block, work_app=work.app, work_title=work.title)
        self.app._start_distraction_followup(Quiz("分心拉回", block.trace, recall=recall), "核对日志", is_user_step=True)
        followup = self.app.followup
        first = Snapshot(now + 20, spans, work, True, False, True, None)
        self.app._observe(first)
        self.assertEqual(followup.work_accum, 20)
        self.clock.return_value = now + 35
        self.app._observe(replace(first, now=now + 35, current=page,
                                  distraction_since=first.now, distraction_is_web=True))
        self.assertTrue(self.app.followup_open)
        self.assertGreater(self.ledger.checkpoint().deduction, 0)
        step, return_to_work = self.ui.followups[-1]
        self.assertIn("核对日志", step)
        with patch.object(self.app.windows, "return_to_work") as restore:
            return_to_work()
        self.assertEqual(restore.call_args.kwargs["fallback_title"], work.title)
        self.assertFalse(self.app.followup_open)

        resumed_at = followup.last_observed_at
        self.app._observe(replace(first, now=resumed_at + 24))
        self.assertIs(self.app.followup, followup)
        self.app._observe(replace(first, now=resumed_at + 25))
        self.assertIsNone(self.app.followup)


GENERIC_ALL = 0x10000000


class _HiddenDesktop:
    def __init__(self):
        try:
            native(WinDLL("imm32"), "ImmDisableIME", w.BOOL, w.DWORD)(0xFFFFFFFF)
        except OSError:
            pass
        user = WinDLL("user32", use_last_error=True)
        create_desktop = native(user, "CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR, c_void_p,
                                w.DWORD, w.DWORD, c_void_p)
        self._set_desktop = native(user, "SetThreadDesktop", w.BOOL, w.HANDLE)
        self.handle = create_desktop(f"work-ledger-test-{os.getpid()}-{uuid4().hex[:8]}", None, None, 0,
                                     GENERIC_ALL, None)
        if not self.handle:
            raise WinError(get_last_error())
        try:
            self.attach_current_thread()
        except OSError:
            native(user, "CloseDesktop", w.BOOL, w.HANDLE)(self.handle)
            raise

    def attach_current_thread(self):
        if not self._set_desktop(self.handle):
            raise WinError(get_last_error())


@cache
def _ensure_hidden_desktop() -> _HiddenDesktop:
    return _HiddenDesktop()


class PanelTests(_AppTestCase):
    @classmethod
    def setUpClass(cls):
        desktop = _ensure_hidden_desktop()
        tray_run = pystray.Icon.run
        hotkey_run = HotkeyListener.run

        def run_tray(icon, *args, **kwargs):
            desktop.attach_current_thread()
            return tray_run(icon, *args, **kwargs)

        def run_hotkey(listener):
            desktop.attach_current_thread()
            return hotkey_run(listener)

        cls.enterClassContext(patch.object(pystray.Icon, "run", run_tray))
        cls.enterClassContext(patch.object(HotkeyListener, "run", run_hotkey))

    def setUp(self):
        when = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        self.now = when.timestamp()
        self.clock = self.enterContext(patch("main.time", return_value=self.now))
        super().setUp()
        self.addCleanup(gc.collect)
        self.addCleanup(self.ui.stop)
        self.note = daily_note_path(self.journal, when)

    def open_panel(self):
        self.app._toggle_panel()
        self.ui.root.update()
        window = self.ui._panel_window
        self.assertIsNotNone(window)
        return window

    def widgets(self, window):
        for child in window.winfo_children():
            yield child
            yield from self.widgets(child)

    def widget(self, kind, text="", *, window=None):
        for widget in self.widgets(self.ui._panel_window if window is None else window):
            if isinstance(widget, kind) and (not text or text in widget.cget("text")):
                return widget
        self.fail(f"找不到 {kind.__name__} {text!r}")

    def run_dialog(self, action, inspect):
        root = self.ui.root
        before = set(root.winfo_children())
        outcomes = []

        def interact():
            opened = [window for window in root.winfo_children() if window not in before]
            try:
                window, = opened
                self.assertIs(root.grab_current(), window)
                window.update()
                inspect(window)
                self.assertFalse(window.winfo_exists())
                outcomes.append(None)
            except Exception as error:
                outcomes.append(error)
            finally:
                for window in opened:
                    if window.winfo_exists():
                        window.destroy()

        timer = root.after(0, interact)
        try:
            result = action()
        finally:
            root.after_cancel(timer)
        self.assertEqual(len(outcomes), 1, "弹窗未进入事件循环")
        if outcomes[0] is not None:
            raise outcomes[0]
        self.assertFalse(self.ui.modal)
        self.assertIsNone(root.grab_current())
        return result

    def submit_quiz(self, answer):
        self.run_action()
        window = self.ui._quiz_window
        self.widget(tk.Text, window=window).insert("1.0", answer)
        self.widget(tk.Button, "提交答案", window=window).invoke()
        self.run_action()
        self.run_action()
        self.assertIs(self.ui._quiz_window, window)
        return window

    def test_panel_refreshes_balance_and_status_and_closes(self):
        root = self.ui.root
        ready = tk.BooleanVar(master=root)
        enqueue = self.app.actions.put

        def signal(action):
            enqueue(action)
            ready.set(True)

        with patch.object(self.app.actions, "put", signal):
            window = self.open_panel()
            self.assertIs(window.focus_get(), self.widget(ttk.Entry))
            self.app._tracking_status("区块 12.5 分钟")
            self.ledger.redeem("2.50", "测试补扣", allow_overdraft=True)
            if not ready.get():
                deadline = root.after(2000, ready.set, False)
                try:
                    root.wait_variable(ready)
                finally:
                    root.after_cancel(deadline)
            self.assertTrue(ready.get(), "快捷面板未安排定时刷新")
        self.run_action()
        self.widget(tk.Label, "区块 12.5 分钟")
        self.widget(tk.Label, f"-2.50 {self.app.settings.reward_unit}")
        self.assertIs(self.ui._panel_window, window)
        window.focus_get().event_generate("<Escape>")
        self.assertFalse(window.winfo_exists())
        self.assertIsNone(self.ui._panel_refresh_timer)
        window = self.open_panel()
        window.tk.call(window.protocol("WM_DELETE_WINDOW"))
        self.assertIsNone(self.ui._panel_window)

    def test_panel_dispatches_keyboard_and_button_actions_after_closing(self):
        with patch("main.os.startfile") as launch:
            self.open_panel().focus_get().event_generate("<Control-KeyPress-3>")
            self.assertIsNone(self.ui._panel_window)
            self.run_action()
            launch.assert_called_once_with(self.note)

        self.open_panel()
        self.widget(tk.Button, "刷网页提醒").invoke()
        self.assertIsNone(self.ui._panel_window)
        self.run_action()
        self.assertEqual(self.ui._browse_manager_window.title(), "刷网页提醒")

    def test_todo_categories_and_budgets_are_saved(self):
        window = self.open_panel()
        labels = {widget.cget("text") for widget in self.widgets(window) if isinstance(widget, (tk.Button, tk.Label))}
        self.assertFalse(any("长期关切" in text or "关联关切" in text for text in labels))
        for label in ("长远", "紧急", "杂务", "探索", "15m", "30m", "45m", "90m"):
            self.assertTrue(self.widget(tk.Button, label).winfo_ismapped())
        ten_minutes = self.widget(tk.Button, "10m")
        self.assertFalse(ten_minutes.winfo_ismapped())
        self.widget(tk.Button, "探索").invoke()
        self.assertTrue(ten_minutes.winfo_ismapped())
        self.widget(tk.Button, "长远").invoke()
        self.assertFalse(ten_minutes.winfo_ismapped())
        self.widget(tk.Button, "45m").invoke()
        entry = self.widget(ttk.Entry)
        entry.insert(0, "完成实验脚本")
        entry.event_generate("<Return>")
        self.assertIsNone(self.ui._panel_window)

        for category, budget, title in (("紧急", "30m", "修复回归"), ("杂务", "15m", "提交报销"), ("长远", "90m", "整理资料")):
            self.open_panel()
            self.widget(tk.Button, category).invoke()
            self.widget(tk.Button, budget).invoke()
            self.widget(ttk.Entry).insert(0, title)
            self.widget(tk.Button, "记录").invoke()
            self.assertIsNone(self.ui._panel_window)
        saved = [(item.title, item.quadrant, item.budget_minutes) for item in read_focus_state(self.journal).open_todos]
        self.assertEqual(saved, [("完成实验脚本", "long_term", 45), ("修复回归", "urgent", 30),
                                 ("提交报销", "chore", 15), ("整理资料", "long_term", 90)])

        self.open_panel()
        self.widget(tk.Button, "探索").invoke()
        self.widget(ttk.Entry).insert(0, "对照工具兼容性")
        self.widget(tk.Button, "开始限时探索").invoke()
        self.assertIsNone(self.ui._panel_window)
        self.assertEqual(self.ledger.checkpoint().explore_budget_minutes, 10)
        self.clock.return_value += 60
        self.widget(tk.Button, "结束回主线", window=self.ui._gap_window).invoke()
        with patch.object(self.app.windows, "return_to_work"):
            self.run_action()
        self.assertIn("限时探索 · 对照工具兼容性", self.note.read_text(encoding="utf-8"))

    def test_focus_panel_selects_edits_and_switches_focus(self):
        self.note.write_text("## 今日待办\n- [ ] 复核回放\n- [ ] 整理资料\n- [ ] 回团队邮件\n", encoding="utf-8")
        window = self.open_panel()
        mail = self.widget(tk.Button, "回团队邮件")
        self.widget(tk.Button, "标为轻", window=mail.master).invoke()
        self.widget(tk.Button, "复核回放").invoke()
        self.widget(tk.Label, "🎯 复核回放")
        entry = self.widget(ttk.Entry)
        entry.insert(0, "核对日志")
        self.widget(tk.Button, "加子步").invoke()
        entry.insert(0, "等 CI #等待")
        entry.event_generate("<Control-Return>")
        state = read_focus_state(self.journal)
        self.assertEqual(state.current.next_step.text, "核对日志")
        self.assertEqual(state.current.waiting_steps[0].text, "等 CI")
        self.assertEqual(state.lightweight_todos[0].title, "回团队邮件")
        self.widget(tk.Button, "□  核对日志").invoke()
        self.assertTrue(read_focus_state(self.journal).current.steps[0].done)

        self.run_dialog(self.widget(tk.Button, "切换").invoke,
                        lambda modal: self.widget(tk.Button, "整理资料", window=modal).invoke())
        self.assertIs(self.ui._panel_window, window)
        self.assertEqual(read_focus_state(self.journal).current.title, "整理资料")
        self.widget(tk.Button, "完成").invoke()
        self.assertIsNone(read_focus_state(self.journal).current)
        self.assertIn("- [x] 整理资料", self.note.read_text(encoding="utf-8"))

    def test_focus_ai_adopts_edited_steps_after_note_lines_shift(self):
        source = "## 今日待办\n- [ ] 🎯 修复回放\n  - [x] 核对日志\n- [ ] 其他待办\n"
        self.note.write_text(source, encoding="utf-8")
        window = self.open_panel()
        self.widget(tk.Button, "理一下").invoke()
        moved = "## 工作复盘\n\n新增复盘记录\n\n" + source
        self.note.write_text(moved, encoding="utf-8")

        def adopt(modal):
            self.assertEqual(self.note.read_text(encoding="utf-8"), moved)
            step = self.widget(tk.Entry, window=modal)
            step.delete(0, "end")
            step.insert(0, "用 1080p 回放复现卡顿")
            self.widget(tk.Button, "采纳并写入笔记", window=modal).invoke()

        self.run_dialog(self.run_action, adopt)
        self.assertIs(self.ui._panel_window, window)
        self.widget(tk.Button, "用 1080p 回放复现卡顿")
        text = self.note.read_text(encoding="utf-8")
        self.assertIn("新增复盘记录", text)
        self.assertIn("  - [x] 核对日志\n  - [ ] 用 1080p 回放复现卡顿", text)
        self.assertIn("- [ ] 其他待办", text)

    def test_focus_ai_ignores_closed_panel_and_converts_to_exploration(self):
        append_todo(self.journal, "看看 gpt pro 用不完", set_as_focus=True)
        source = self.note.read_text(encoding="utf-8")
        self.open_panel()
        self.widget(tk.Button, "理一下").invoke()
        self.ui.close_panel()
        self.run_action()
        self.assertEqual(self.ui.root.winfo_children(), [])
        self.assertEqual(self.note.read_text(encoding="utf-8"), source)

        self.open_panel()
        self.widget(tk.Button, "理一下").invoke()

        def convert(modal):
            budget = self.widget(tk.Spinbox, window=modal)
            budget.delete(0, "end")
            budget.insert(0, "15")
            self.widget(tk.Button, "转为限时探索", window=modal).invoke()

        self.run_dialog(self.run_action, convert)
        self.assertIsNone(self.ui._panel_window)
        state = read_focus_state(self.journal)
        self.assertIsNone(state.current)
        task, = state.open_todos
        self.assertEqual((task.quadrant, task.budget_minutes), ("explore", 15))
        checkpoint = self.ledger.checkpoint()
        self.assertEqual((checkpoint.explore_title, checkpoint.explore_budget_minutes), (task.title, 15))

    def test_quiz_result_marks_step_and_completes_focus_after_review(self):
        self.note.write_text("## 工作复盘\n\n## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 验证帧率\n", encoding="utf-8")
        self.app._start_block(build_block([Span(self.now - 180, self.now, Context("Code.exe", "回放", "work"))]), "focus")
        before = self.app.quiz.focus.current.line_index
        window = self.submit_quiz("回放从 40 FPS 提升至 60 FPS")
        self.assertGreater(read_focus_state(self.journal).current.line_index, before)
        self.widget(tk.Button, "勾选「当前子步」", window=window).invoke()
        self.assertTrue(read_focus_state(self.journal).current.steps[0].done)
        self.widget(tk.Button, "完成当前焦点", window=window).invoke()
        self.widget(tk.Label, "已完成当前焦点", window=window)
        self.assertIn("- [x] 修复回放\n  - [x] 验证帧率", self.note.read_text(encoding="utf-8"))

    def test_pseudo_work_appeal_updates_balance_and_note(self):
        append_todo(self.journal, "跑消融 #长远 @3m", set_as_focus=True)
        self.app.llm.grade = lambda *args, **kwargs: Grade(
            92, "记录了正在讨论的内容", "passed", "drifted", pseudo_work=True,
            pseudo_work_reason="大部分时间在想怎么用完工具额度",
        )
        block = build_block([Span(self.now - 240, self.now, Context("Code.exe", "工具讨论", "work"))])
        self.app._start_block(block, "focus")
        record_id = self.app.quiz.record_id
        window = self.submit_quiz("说了工具额度的用法")
        self.assertEqual(self.ledger.balance(), 0)
        self.widget(tk.Label, "大部分时间在想怎么用完工具额度", window=window)
        self.widget(tk.Button, "误判了，按正常工时入账", window=window).invoke()
        self.widget(tk.Label, "已恢复 4.00 分钟", window=window)
        self.assertGreater(self.ledger.balance(), 0)
        self.app._restore_pseudo_work(record_id, block.start, block.end)
        text = self.note.read_text(encoding="utf-8")
        self.assertEqual(text.count(f"伪工作更正 #{record_id}"), 1)
        self.assertIn("- 长远 4.0 分钟（100%）", text)
        self.assertIn("- 隐性伪工作 0.0 分钟", text)

    def test_browse_plan_updates_countdown_opens_manager_and_ends(self):
        self.app._show_browse_manager()
        manager = self.ui._browse_manager_window
        self.widget(ttk.Entry, window=manager).insert(0, "看完这一集")
        self.widget(tk.Button, "开始计划内刷网页", window=manager).invoke()
        self.run_action()
        self.assertFalse(manager.winfo_exists())
        self.assertEqual(self.ledger.checkpoint().intentional_until, self.now + 900)
        capsule = self.ui._gap_window
        heading = self.widget(tk.Label, "计划内刷网页 · 15:00", window=capsule)
        self.ui.root.update()

        self.clock.return_value += 28
        self.app.next_poll = float("inf")
        self.app._tick()
        self.ui.root.after_cancel(self.app.timer)
        self.assertIs(self.ui._gap_window, capsule)
        self.assertEqual(heading.cget("text"), "计划内刷网页 · 14:32")
        heading.event_generate("<ButtonPress-1>")
        heading.event_generate("<ButtonRelease-1>")
        manager = self.ui._browse_manager_window
        self.assertIsNotNone(manager)
        self.assertEqual(self.widget(ttk.Entry, window=manager).get(), "看完这一集")
        self.widget(tk.Button, "+15分", window=manager).invoke()
        self.run_action()
        self.assertEqual(self.ledger.checkpoint().intentional_until, self.now + 1800)

        self.app._show_browse_manager()
        self.widget(tk.Button, "提前结束", window=self.ui._browse_manager_window).invoke()
        self.run_action()
        self.assertIsNone(self.ui._browse_manager_window)
        self.assertIsNone(self.ui._gap_window)
        self.assertEqual(self.ledger.checkpoint().intentional_until, 0)
        self.assertIn("看完这一集", self.note.read_text(encoding="utf-8"))

    def test_browse_manager_mutes_and_restores_reminders(self):
        page = Context("chrome.exe", "测试视频", "distraction", "chrome", "测试视频", "https://example.test/video")
        self.app.windows.current_foreground = lambda browser: None
        self.app._observe(Snapshot(self.now, [], page, True, False, True, None, [], self.now - 200, True))
        self.run_action()
        self.assertIsNotNone(self.ui._browse_window)
        boundary = self.app._next_day_boundary(self.now)
        for action, muted_until in (("今晚免打扰", boundary), ("恢复刷网页提醒", 0)):
            with self.subTest(action=action):
                self.app._show_browse_manager()
                self.widget(tk.Button, action, window=self.ui._browse_manager_window).invoke()
                self.run_action()
                self.assertIsNone(self.ui._browse_manager_window)
                self.assertIsNone(self.ui._browse_window)
                self.assertEqual(self.ledger.checkpoint().browse_muted_until, muted_until)

    def test_gap_bar_snoozes_restores_and_updates_waiting_step(self):
        source = "## 今日待办\n- [ ] 🎯 修复回放\n  - [ ] 等构建 #等待\n"
        self.note.write_text(source, encoding="utf-8")
        self.open_panel()
        self.widget(tk.Button, "×", window=self.ui._gap_window).invoke()
        self.app._sync_gap_anchor()
        self.assertIsNone(self.ui._gap_window)
        self.widget(tk.Button, "浮条").invoke()
        self.widget(tk.Label, "等待：等构建", window=self.ui._gap_window)

        edited = source.replace("等构建", "等回归")
        self.note.write_text(edited, encoding="utf-8")
        self.widget(tk.Button, "完成等待", window=self.ui._gap_window).invoke()
        self.run_action()
        self.assertEqual(self.note.read_text(encoding="utf-8"), edited)
        self.widget(tk.Button, "完成等待", window=self.ui._gap_window).invoke()
        self.run_action()
        self.assertIsNone(self.ui._gap_window)
        self.assertEqual(self.note.read_text(encoding="utf-8"), edited.replace("[ ] 等回归 #等待", "[x] 等回归"))

    def test_info_and_ask_dialogs_close_and_return_input(self):
        def dismiss(window):
            self.assertEqual(window.title(), "工作与奖励统计")
            self.widget(tk.Label, "专注 25 分钟", window=window)
            self.widget(tk.Button, "关闭", window=window).invoke()

        self.run_dialog(lambda: self.ui.info("工作与奖励统计", "专注 25 分钟"), dismiss)

        def enter(window):
            entry = self.widget(ttk.Entry, window=window)
            self.assertIs(window.focus_get(), entry)
            entry.insert(0, "取书")
            entry.event_generate("<Return>")

        def ask():
            return self.ui.ask("记一条待办", "写入今天的 Obsidian 日记")

        self.assertEqual(self.run_dialog(ask, enter), "取书")
        self.assertIsNone(self.run_dialog(ask, lambda window: self.widget(ttk.Entry, window=window).event_generate("<Escape>")))

    def test_reward_forms_validate_and_post_ledger_changes(self):
        self.ledger.add_bonus("3", "准备余额")

        def redeem(window):
            amount = self.widget(ttk.Entry, window=window)
            confirm = self.widget(tk.Button, "确认兑换", window=window)
            self.assertEqual(self.widget(tk.Button, "买一份小零食", window=window).cget("state"), "disabled")
            for value, message in (("NaN", "请输入正数"), ("1.001", "最多两位小数"), ("3.01", "余额不足")):
                amount.delete(0, "end")
                amount.insert(0, value)
                confirm.invoke()
                self.widget(tk.Label, message, window=window)
            amount.delete(0, "end")
            amount.insert(0, "2")
            amount.event_generate("<Return>")

        self.run_dialog(self.app._redeem, redeem)
        self.assertEqual(self.ledger.balance(), 100)

        def bonus(window):
            self.widget(ttk.Entry, window=window).insert(0, "1.50")
            self.widget(tk.Button, "确认加分", window=window).invoke()

        self.run_dialog(self.app._bonus, bonus)
        self.assertEqual(self.ledger.balance(), 250)

        def overdraft(window):
            minutes, amount, note = [widget for widget in self.widgets(window) if isinstance(widget, ttk.Entry)]
            minutes.insert(0, "30.5")
            self.assertEqual((amount.get(), note.get()), ("5.08", "PC外超刷 30.5 分钟"))
            self.widget(tk.Button, "确认补扣", window=window).invoke()

        self.run_dialog(self.app._deduct, overdraft)
        self.assertEqual(self.ledger.balance(), -258)

    def test_win32_hotkey_and_tray_toggle_and_conflict_fallback(self):
        self.app.settings = replace(self.app.settings, panel=PanelSettings(TEST_HOTKEY))
        self.ui.start_tray([], self.app.actions.put, request_panel=self.app._request_panel,
                           ready=self.app._start_panel_hotkey)
        self.run_action()
        listener = self.app.hotkey
        self.addCleanup(listener.stop)
        self.assertTrue(listener._queue_ready.wait(2))
        self.assertTrue(listener._post(listener.native_id, WM_HOTKEY, HOTKEY_ID, 0))
        self.run_action()
        self.widget(tk.Label, f"{TEST_HOTKEY} 唤起")
        self.ui.icon()
        self.run_action()
        self.assertIsNone(self.ui._panel_window)

        notices = []
        self.ui.icon.notify = lambda message, title: notices.append((title, message))
        self.app._start_panel_hotkey()
        self.addCleanup(self.app.hotkey.stop)
        with self.assertLogs("work-ledger", "WARNING"):
            self.run_action()
        self.assertFalse(self.app.hotkey.registered)
        (title, message), = notices
        self.assertEqual(title, "快捷面板热键不可用")
        self.assertIn(TEST_HOTKEY, message)
        self.ui.icon()
        self.run_action()
        self.widget(tk.Label, "托盘左键唤起")


if __name__ == "__main__":
    unittest.main()
