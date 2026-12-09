from contextlib import closing
from ctypes import WinDLL, WinError, c_void_p, get_last_error, wintypes as w
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from functools import cache
import gc
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import call, patch
from urllib.parse import unquote
from uuid import uuid4

import pystray

from aw_tracker import Context, Snapshot, Span
from config import JournalSettings, PanelSettings, ROOT, RateMultiplier, load_config, parse_hotkey
from focus import build_block
from hotkey import HOTKEY_ID, WM_HOTKEY, HotkeyListener
from journal import append_todo, daily_note_path, read_focus_state, set_focus
from ledger import Ledger
from llm_client import FocusAnalysis, FocusQuestion, Grade, LLMError
from main import App, Quiz, Recall
from screen_capture import native
from ui_popup import PANEL_CARD, PANEL_GREEN, PANEL_TINT
from window_control import WindowRef


EXAMPLE = ROOT / "config.example.json"
TEST_HOTKEY = "Ctrl+Alt+F10"


class PanelConfigTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "config.json"
        self.data = json.loads(EXAMPLE.read_text(encoding="utf-8"))

    def load(self):
        self.path.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        return load_config(self.path)

    def test_default_override_and_disable(self):
        default = PanelSettings("Ctrl+Alt+W")
        self.assertEqual(self.load().panel, default)
        self.data.pop("panel")
        self.assertEqual(self.load().panel, default)
        self.data["panel"] = {}
        self.assertEqual(self.load().panel, default)
        self.data["panel"] = {"hotkey": " Control + Shift + F8 "}
        self.assertEqual(self.load().panel.binding, (0x0006, 0x77))
        self.assertEqual(self.load().panel.hotkey, "Control + Shift + F8")
        self.data["panel"] = {"hotkey": ""}
        self.assertEqual(self.load().panel.hotkey, "")
        self.assertIsNone(self.load().panel.binding)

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

    def test_reward_conversion_loads_decimal_settings(self):
        self.data["reward"].update(points_per_yuan=5.23, rate_multipliers=[
            {"name": " 吃喝 / 默认 ", "multiplier": 1.0},
            {"name": "非饮食 / 体验", "multiplier": 0.85},
        ])
        settings = self.load()
        self.assertEqual(settings.reward_points_per_yuan, Decimal("5.23"))
        self.assertEqual(settings.reward_rate_multipliers, (
            RateMultiplier("吃喝 / 默认", Decimal("1.0")),
            RateMultiplier("非饮食 / 体验", Decimal("0.85")),
        ))

    def test_reward_conversion_settings_are_optional(self):
        settings = self.load()
        self.assertIsNone(settings.reward_points_per_yuan)
        self.assertEqual(settings.reward_rate_multipliers, ())
        self.data["reward"]["points_per_yuan"] = None
        self.assertIsNone(self.load().reward_points_per_yuan)

    def test_reward_conversion_rejects_invalid_points_per_yuan(self):
        for value in (0, -1, 5.123, 1_000_001, "5", True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "points_per_yuan"):
                self.data["reward"]["points_per_yuan"] = value
                self.load()

    def test_reward_conversion_rejects_invalid_multipliers(self):
        for value, field in (
            ({}, "rate_multipliers"), (None, "rate_multipliers"), ([1], "rate_multipliers"),
            ([{"name": "默认"}], "multiplier"), ([{"multiplier": 1}], "name"),
            ([{"name": "  ", "multiplier": 1}], "name"),
            ([{"name": "默认", "multiplier": 0}], "multiplier"),
            ([{"name": "默认", "multiplier": 0.875}], "multiplier"),
            ([{"name": "默认", "multiplier": 101}], "multiplier"),
            ([{"name": "默认", "multiplier": "1"}], "multiplier"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, field):
                self.data["reward"]["rate_multipliers"] = value
                self.load()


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
        self.quiz_open = True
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

    def distraction_case(self, *, trigger="distraction", loading=False):
        work = Context("Code.exe", "工作文件", "work")
        page = Context("chrome.exe", "测试视频", "distraction")
        spans = [Span(self.start - 600, self.start, work)]
        block = build_block(spans)
        recall = Recall(trigger, block, work_app=work.app, work_title=work.title)
        questions = [] if loading else [dict(question="下一步做什么？", focus="工作文件", answer_criteria="具体行动")]
        return Quiz("分心拉回", block.trace, recall=recall, questions=questions, show_loading=loading), Snapshot(
            self.start, spans, page, True, False, True, None,
        )

    def test_distraction_quiz_times_out_on_distraction_and_books_one_skip(self):
        triggers = replace(self.app.settings.triggers, distraction_ignore_seconds=60)
        self.app.settings = replace(self.app.settings, triggers=triggers)
        quiz, snapshot = self.distraction_case()
        self.app._start_quiz(quiz)
        self.assertTrue(self.ui.quiz_open)

        self.app._observe(replace(snapshot, now=self.start + 100))
        self.assertEqual(quiz.ignored_seconds, 30)
        neutral = Context("WorkLedger.exe", "弹窗", "neutral")
        for offset, state in enumerate((replace(snapshot, current=snapshot.work[0].context),
                                        replace(snapshot, active=False), replace(snapshot, current=neutral)), 2):
            self.app._observe(replace(state, now=self.start + offset * 100))
            self.assertIs(self.app.quiz, quiz)
            self.assertEqual(quiz.ignored_seconds, 30)

        self.clock.return_value = self.start + 430
        self.app._observe(replace(snapshot, now=self.start + 430))
        self.assertIsNone(self.app.quiz)
        self.assertFalse(self.ui.quiz_open)
        self.assertIsNotNone(self.app.followup)
        self.assertEqual(self.ledger.checkpoint().deduction, 300)
        self.assertEqual(self.app.checkpoint.deduction, 300)
        self.assertEqual(self.ui.notices, [("拉回验收", "已跳过。 本区块扣减 5.00 分钟。")])

        self.app._observe(replace(snapshot, now=self.start + 440))
        rows = self.ledger.db.execute("SELECT trigger_type, status, deduction_seconds FROM work WHERE kind='recall'")
        self.assertEqual([tuple(row) for row in rows], [("distraction", "skipped", 300)])

    def test_distraction_quiz_timer_starts_when_questions_are_shown(self):
        self.app.settings = replace(self.app.settings, triggers=replace(self.app.settings.triggers,
                                                                        distraction_ignore_seconds=30))
        quiz, snapshot = self.distraction_case(loading=True)
        self.app._start_quiz(quiz)
        self.assertTrue(self.ui.quiz_open)
        self.clock.return_value = self.start + 300
        self.app._observe(replace(snapshot, now=self.start + 300))
        self.assertIs(self.app.quiz, quiz)
        self.assertEqual(quiz.ignored_seconds, 0)

        self.run_action()
        self.app._observe(replace(snapshot, now=self.start + 329))
        self.assertIs(self.app.quiz, quiz)
        self.clock.return_value = self.start + 330
        self.app._observe(replace(snapshot, now=self.start + 330))
        self.assertIsNone(self.app.quiz)
        self.assertIsNotNone(self.app.followup)

    def test_distraction_quiz_timeout_only_applies_when_enabled_and_unanswered(self):
        for trigger, limit in (("distraction", 0), ("afk_return", 10), ("distraction", 10)):
            with self.subTest(trigger=trigger, limit=limit):
                quiz, snapshot = self.distraction_case(trigger=trigger)
                triggers = replace(self.app.settings.triggers, distraction_ignore_seconds=limit)
                self.app.settings = replace(self.app.settings, triggers=triggers)
                self.app._start_quiz(quiz)
                if trigger == "distraction" and limit:
                    self.ui.answer_quiz(["核对日志"])  # The UI has submitted, with booking still queued.
                self.app._observe(replace(snapshot, now=self.start + 600))
                self.assertIs(self.app.quiz, quiz)
                self.assertEqual(self.ledger.checkpoint().deduction, 0)
                self.app._finish_quiz()
        self.run_action()

    def test_distraction_followup_resets_work_after_afk_threshold(self):
        self.app.settings = replace(self.app.settings, poll_seconds=20)
        quiz, snapshot = self.distraction_case()
        self.app._start_distraction_followup(quiz, "核对日志", is_user_step=True)
        fu = self.app.followup
        working = replace(snapshot, current=snapshot.work[0].context)
        self.app._observe(replace(working, now=self.start + 60))
        self.assertEqual(fu.work_accum, 60)

        self.app._observe(replace(working, now=self.start + 299, active=False))
        self.assertEqual(fu.work_accum, 60)
        self.app._observe(replace(working, now=self.start + 300, active=False))
        self.assertEqual(fu.work_accum, 0)

        for offset in (310, 370, 430):
            self.app._observe(replace(working, now=self.start + offset))
        self.assertIs(self.app.followup, fu)
        self.assertEqual(fu.work_accum, 120)
        self.app._observe(replace(working, now=self.start + 490))
        self.assertIsNone(self.app.followup)

    def test_distraction_followup_closes_open_card_during_long_afk(self):
        triggers = replace(self.app.settings.triggers, followup_seconds=20)
        self.app.settings = replace(self.app.settings, triggers=triggers)
        quiz, snapshot = self.distraction_case()
        self.app._start_distraction_followup(quiz, "核对日志", is_user_step=True)
        self.app._observe(replace(snapshot, now=self.start + 20))
        self.assertTrue(self.app.followup_open)
        self.assertTrue(self.ui.quiz_open)

        self.app._observe(replace(snapshot, now=self.start + 20 + triggers.long_away_split_seconds, active=False))
        self.assertIsNone(self.app.followup)
        self.assertFalse(self.app.followup_open)
        self.assertFalse(self.ui.quiz_open)

    def test_distraction_followup_honors_afk_history_with_split_disabled(self):
        triggers = replace(self.app.settings.triggers, long_away_split_seconds=0, max_away_recall_seconds=600)
        self.app.settings = replace(self.app.settings, triggers=triggers)
        quiz, snapshot = self.distraction_case()
        self.app._start_distraction_followup(quiz, "核对日志", is_user_step=True)
        fu = self.app.followup
        working = replace(snapshot, current=snapshot.work[0].context)
        self.app._observe(replace(working, now=self.start + 10, afk_gaps=[(self.start - 700, self.start - 100)]))
        self.assertIs(self.app.followup, fu)
        self.assertEqual(fu.work_accum, 10)

        short_gap = (self.start + 10, self.start + 10 + triggers.away_seconds)
        self.app._observe(replace(working, now=short_gap[1], afk_gaps=[short_gap]))
        self.assertEqual(fu.work_accum, 0)
        self.app._observe(replace(working, now=short_gap[1] + 10, afk_gaps=[short_gap]))
        self.assertEqual(fu.work_accum, 10)

        long_gap = (short_gap[1] + 10, short_gap[1] + 610)
        self.app._observe(replace(working, now=long_gap[1], afk_gaps=[short_gap, long_gap]))
        self.assertIsNone(self.app.followup)

    def test_distraction_followup_reminds_and_ends_after_cumulative_work(self):
        triggers = replace(self.app.settings.triggers, warmup_seconds=45, followup_seconds=15)
        self.app.settings = replace(self.app.settings, triggers=triggers)
        work = Context("Code.exe", "工作文件", "work")
        launcher = Context("Steam.exe", "商城", "distraction")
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
        self.app._observe(replace(first, now=now + 35, current=launcher))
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

    def visible_text(self, window):
        return {widget.cget("text") for widget in self.widgets(window)
                if isinstance(widget, (tk.Button, tk.Label)) and widget.winfo_ismapped()}

    def visible_entries(self, window):
        return sorted((widget for widget in self.widgets(window) if isinstance(widget, tk.Entry) and widget.winfo_ismapped()),
                      key=lambda widget: widget.winfo_rooty())

    def wait_for(self, condition):
        deadline = monotonic() + 2
        while not condition() and monotonic() < deadline:
            self.ui.root.after(10)
            self.ui.root.update()
        self.assertTrue(condition(), "界面未在等待时间内更新")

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

    def test_panel_start_log_uses_secondary_row_and_keeps_primary_shortcuts(self):
        window = self.open_panel()
        expected = ("立即结算", "刷网页提醒", "打开今日日记", "兑换奖励", "日常奖励加分", "PC 外超刷补扣")
        primary = self.widget(tk.Button, "1  立即结算", window=window).master
        self.assertEqual([widget.cget("text") for widget in primary.winfo_children()],
                         [f"{index}  {label}" for index, label in enumerate(expected, 1)])
        for index in range(1, 7):
            self.assertTrue(window.bind(f"<Alt-KeyPress-{index}>"))
        self.assertFalse(window.bind("<Alt-KeyPress-7>"))

        start_log = self.widget(tk.Button, "启动记录", window=window)
        self.assertIs(start_log.master, self.widget(tk.Button, "查看统计", window=window).master)
        start_log.invoke()
        self.assertFalse(window.winfo_exists())
        self.run_action()
        self.ui.root.update()
        moment = self.ui._motivation_window
        self.assertEqual(moment.title(), "启动记录")
        labels = self.visible_text(moment)
        self.assertIn(f"{datetime.fromtimestamp(self.now):%H:%M} · 手动记录", labels)
        self.assertFalse(any("分钟" in label for label in labels))

    def test_tray_start_log_opens_manual_prompt(self):
        self.app.settings = replace(self.app.settings, panel=PanelSettings(""))

        def use_tray():
            self.run_action()
            items = list(self.ui.icon.menu)
            labels = [item.text for item in items]
            item = items[labels.index("打开今日日记") + 1]
            self.assertEqual(item.text, "启动记录...")
            item(self.ui.icon)
            self.run_action()
            self.assertEqual(self.ui._motivation_window.title(), "启动记录")

        with patch.object(self.ui.root, "mainloop", side_effect=use_tray), patch.object(self.ui, "stop"):
            self.app.run()

    def test_distraction_timeout_destroys_the_quiz_window(self):
        triggers = replace(self.app.settings.triggers, distraction_ignore_seconds=10)
        self.app.settings = replace(self.app.settings, triggers=triggers)
        spans = [Span(self.now - 600, self.now, Context("Code.exe", "工作文件", "work"))]
        block = build_block(spans)
        self.app._start_quiz(Quiz("分心拉回", block.trace, recall=Recall("distraction", block),
                                  questions=[dict(question="下一步做什么？", focus="工作文件", answer_criteria="具体行动")]))
        window = self.ui._quiz_window
        self.assertTrue(self.ui.quiz_window_visible())
        self.clock.return_value = self.now + 10
        self.app._observe(Snapshot(self.now + 10, spans, Context("chrome.exe", "测试视频", "distraction"),
                                   True, False, True, None))
        self.assertFalse(window.winfo_exists())
        self.assertIsNotNone(self.app.followup)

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

    def test_focus_opens_for_handwriting_without_model_and_saves_after_note_shifts(self):
        source = ("## 今日待办\n- [ ] 🎯 修复回放\n  - [x] 核对日志\n  - [ ] 旧复现动作\n  - [ ] 等 CI #等待\n"
                  "  - [ ] 弃选这个\n  - [ ] 删掉这个\n- [ ] 其他待办\n")
        self.note.write_text(source, encoding="utf-8")
        self.app.settings = replace(self.app.settings, llm=replace(self.app.settings.llm, api_key=""))
        self.app.llm.offline = False
        window = self.open_panel()

        def edit(modal):
            self.assertEqual(modal.title(), "理一下这件事")
            text = self.visible_text(modal)
            self.assertIn("▸ 分类 / 预计时间", text)
            self.assertIn("🎯 修复回放", text)
            self.assertTrue({"分类", "预计分钟", "重理", "先确认一下"}.isdisjoint(text))
            self.assertNotIn("AI", " ".join(text))
            self.assertEqual(str(self.widget(tk.Button, "帮我理", window=modal).cget("state")), "disabled")
            self.assertFalse(self.widget(tk.Spinbox, window=modal).winfo_ismapped())
            first, waiting, discarded, removed, blank = self.visible_entries(modal)
            self.assertEqual([entry.get() for entry in (first, waiting, discarded, removed, blank)],
                             ["旧复现动作", "等 CI #等待", "弃选这个", "删掉这个", ""])
            self.assertIs(modal.focus_get(), blank)
            blank.event_generate("<Return>")
            self.assertEqual(len(self.visible_entries(modal)), 5)
            blank.insert(0, "写入回放结论")
            blank.event_generate("<Return>")
            modal.update()
            self.assertIs(modal.focus_get(), self.visible_entries(modal)[-1])
            self.assertEqual(modal.focus_get().get(), "")
            self.assertEqual(len(self.visible_entries(modal)), 6)

            first.delete(0, "end")
            first.insert(0, "用 1080p 回放复现卡顿")
            first.focus_force()
            first.event_generate("<Down>")
            self.assertIs(modal.focus_get(), waiting)
            waiting.event_generate("<Control-Up>")
            modal.update()
            self.assertIs(self.visible_entries(modal)[0], waiting)
            discarded.focus_force()
            discarded.event_generate("<Control-slash>")
            removed.event_generate("<Enter>")
            delete = self.widget(tk.Button, "×", window=removed.master)
            self.assertEqual(delete.winfo_manager(), "place")
            delete.invoke()
            self.note.write_text("## 工作复盘\n\n新增复盘记录\n\n" + source, encoding="utf-8")
            self.widget(tk.Button, "保存步骤", window=modal).invoke()

        with patch.object(self.app.llm, "ask_focus_questions") as ask, patch.object(self.app.llm, "analyze_focus") as generate:
            self.run_dialog(self.widget(tk.Button, "理一下").invoke, edit)
        ask.assert_not_called()
        generate.assert_not_called()
        self.assertIs(self.ui._panel_window, window)
        self.widget(tk.Button, "用 1080p 回放复现卡顿")
        self.assertEqual(self.note.read_text(encoding="utf-8"), (
            "## 工作复盘\n\n新增复盘记录\n\n## 今日待办\n- [ ] 🎯 修复回放\n  - [x] 核对日志\n"
            "  - [ ] 等 CI #等待\n  - [ ] 用 1080p 回放复现卡顿\n  - [ ] 写入回放结论\n- [ ] 其他待办\n"
        ))

    def test_focus_metadata_fold_and_ctrl_enter_save(self):
        append_todo(self.journal, "修复回放 #紧急 @30m", set_as_focus=True)
        self.open_panel()

        def edit(modal):
            toggle = self.widget(tk.Button, "▸ 分类 / 预计时间", window=modal)
            self.assertEqual(toggle.cget("text"), "▸ 分类 / 预计时间（紧急 · 30m）")
            toggle.invoke()
            modal.update()
            self.assertIn("分类", self.visible_text(modal))
            self.assertIn("预计分钟", self.visible_text(modal))
            menu = self.widget(ttk.OptionMenu, window=modal)
            modal.nametowidget(str(menu.cget("menu"))).invoke("长远")
            budget = self.widget(tk.Spinbox, window=modal)
            budget.delete(0, "end")
            budget.insert(0, "45")
            self.assertEqual(toggle.cget("text"), "▾ 分类 / 预计时间（长远 · 45m）")
            toggle.invoke()
            editor, = self.visible_entries(modal)
            editor.insert(0, "保留这个动作")
            editor.focus_force()
            editor.event_generate("<Control-Return>")

        self.run_dialog(self.widget(tk.Button, "理一下").invoke, edit)
        focus = read_focus_state(self.journal).current
        self.assertEqual((focus.quadrant, focus.budget_minutes, focus.next_step.text), ("long_term", 45, "保留这个动作"))

    def test_focus_questions_fill_generate_and_refine_without_losing_draft(self):
        self.note.write_text("## 今日待办\n- [ ] 🎯 修复回放\n  - [x] 核对日志\n  - [ ] 等 CI #等待\n"
                             "  - [ ] 查旧配置\n- [ ] 交接结果\n", encoding="utf-8")
        self.open_panel()
        questions = (FocusQuestion("先查哪个分支？", ("当前分支", "上个发布分支")),
                     FocusQuestion("对照什么？", ("正常回放", "最小样例")))
        analysis = FocusAnalysis("do_now", "先复现再确认。", ("等 CI", "核对日志", "查旧配置", "用一条素材重跑"))
        refined = FocusAnalysis("do_now", "核实结果。", ("用 1080p 重跑", "记录首帧延迟"))
        with (patch.object(self.app.llm, "ask_focus_questions", return_value=questions) as ask,
              patch.object(self.app.llm, "analyze_focus", side_effect=(analysis, refined)) as generate):
            def edit(modal):
                ask.assert_not_called()
                generate.assert_not_called()
                waiting, discarded, draft = self.visible_entries(modal)
                draft.insert(0, "写下触发条件")
                discarded.focus_force()
                discarded.event_generate("<Control-slash>")
                self.widget(tk.Button, "帮我理", window=modal).invoke()
                modal.update_idletasks()
                self.assertIn("正在想问题…", self.visible_text(modal))
                self.assertEqual(str(self.widget(tk.Button, "保存步骤", window=modal).cget("state")), "disabled")
                self.wait_for(lambda: "先确认一下" in self.visible_text(modal))
                self.assertEqual(ask.call_args.kwargs["draft_steps"], ("等 CI #等待", "写下触发条件"))
                self.assertEqual(ask.call_args.kwargs["steps"], [("核对日志", True), ("等 CI #等待", False), ("查旧配置", False)])
                self.assertEqual(ask.call_args.kwargs["todos"], ["交接结果"])
                generate.assert_not_called()
                self.widget(tk.Button, "当前分支", window=modal).invoke()
                answer = next(entry for entry in self.visible_entries(modal) if entry.get() == "当前分支")
                answer.insert("end", "的启动路径")
                answer.focus_force()
                answer.event_generate("<Control-Return>")
                self.assertTrue(modal.winfo_exists())
                generate.assert_not_called()
                answer.event_generate("<Return>")
                modal.update_idletasks()
                self.assertIn("正在理步骤…", self.visible_text(modal))
                self.wait_for(lambda: "重理" in self.visible_text(modal))
                self.assertTrue({"先确认一下", "先复现再确认。", "延后", "砍掉"}.isdisjoint(self.visible_text(modal)))
                kwargs = generate.call_args.kwargs
                self.assertEqual(kwargs["kept_steps"], ("等 CI #等待", "写下触发条件"))
                self.assertEqual(kwargs["discarded_steps"], ("查旧配置",))
                self.assertEqual(kwargs["clarifications"], (("先查哪个分支？", "当前分支的启动路径"), ("对照什么？", "")))
                entries = {entry.get(): entry for entry in self.visible_entries(modal)}
                self.assertEqual(set(entries), {"等 CI #等待", "查旧配置", "写下触发条件", "用一条素材重跑", "", "补充一句纠偏…"})
                entries["用一条素材重跑"].delete(0, "end")
                entries["用一条素材重跑"].insert(0, "用 1080p 重跑")
                feedback = entries["补充一句纠偏…"]
                feedback.focus_force()
                modal.update()
                feedback.insert(0, "测启动路径")
                feedback.event_generate("<Control-Return>")
                self.assertTrue(modal.winfo_exists())
                self.widget(tk.Button, "重理", window=modal).invoke()
                modal.update_idletasks()
                self.assertIn("正在重理…", self.visible_text(modal))
                self.wait_for(lambda: any(entry.get() == "记录首帧延迟" for entry in self.visible_entries(modal)))
                self.assertEqual(generate.call_args.kwargs["user_note"], "测启动路径")
                self.assertEqual(generate.call_args.kwargs["clarifications"], kwargs["clarifications"])
                self.widget(tk.Button, "保存步骤", window=modal).invoke()

            self.run_dialog(self.widget(tk.Button, "理一下").invoke, edit)
        focus = read_focus_state(self.journal).current
        self.assertEqual([(step.text, step.done) for step in focus.steps], [
            ("核对日志", True), ("等 CI", False), ("写下触发条件", False), ("用 1080p 重跑", False), ("记录首帧延迟", False),
        ])
        self.assertEqual(focus.necessity, "")

    def test_focus_exploration_preview_can_save_or_convert_with_edited_budget(self):
        append_todo(self.journal, "看看 gpt pro 用不完", set_as_focus=True)
        self.open_panel()

        def assist(modal):
            self.widget(tk.Button, "帮我理", window=modal).invoke()
            self.wait_for(lambda: "先确认一下" in self.visible_text(modal))
            self.widget(tk.Button, "跳过直接生成", window=modal).invoke()
            self.wait_for(lambda: "转为限时探索" in self.visible_text(modal))
            text = self.visible_text(modal)
            self.assertIn("延后", text)
            self.assertNotIn("砍掉", text)
            self.assertIn("▸ 分类 / 预计时间（探索 · 10m）", text)
            self.assertIn("建议延后 · 限时探索 · 可以短试一次，给它留一个明确的结束时间。", text)

        def convert(modal):
            assist(modal)
            self.widget(tk.Button, "▸ 分类 / 预计时间", window=modal).invoke()
            budget = self.widget(tk.Spinbox, window=modal)
            budget.delete(0, "end")
            budget.insert(0, "15")
            self.widget(tk.Button, "转为限时探索", window=modal).invoke()

        def save(modal):
            self.widget(tk.Entry, window=modal).insert(0, "先定一个用途")
            assist(modal)
            self.widget(tk.Button, "保存步骤", window=modal).invoke()

        with patch.object(self.app.llm, "analyze_focus", wraps=self.app.llm.analyze_focus) as generate:
            self.run_dialog(self.widget(tk.Button, "理一下").invoke, save)
            self.assertEqual(generate.call_args.kwargs["clarifications"], ())
        focus = read_focus_state(self.journal).current
        self.assertEqual((focus.quadrant, focus.budget_minutes, focus.next_step.text), ("", None, "先定一个用途"))
        self.run_dialog(self.widget(tk.Button, "理一下").invoke, convert)
        self.assertIsNone(self.ui._panel_window)
        state = read_focus_state(self.journal)
        self.assertIsNone(state.current)
        task, = state.open_todos
        self.assertEqual((task.quadrant, task.budget_minutes), ("explore", 15))
        self.assertEqual([step.text for step in task.steps], ["先定一个用途", "记一句有用的发现，时间到就收尾"])
        self.assertEqual(task.necessity, "")
        checkpoint = self.ledger.checkpoint()
        self.assertEqual((checkpoint.explore_title, checkpoint.explore_budget_minutes), (task.title, 15))

    def test_focus_discards_late_results_after_panel_close_or_focus_switch(self):
        source = "## 今日待办\n- [ ] 🎯 修复回放\n- [ ] 其他待办\n"
        self.note.write_text(source, encoding="utf-8")

        def close_panel(modal):
            self.widget(tk.Button, "帮我理", window=modal).invoke()
            self.ui.close_panel()
            ask.call_args.args[-1]((FocusQuestion("先查哪段？", ("启动时", "关掉时")),))
            self.ui.root.update()

        with patch.object(self.app, "_ask_focus_questions") as ask:
            self.open_panel()
            self.run_dialog(self.widget(tk.Button, "理一下").invoke, close_panel)
        self.assertEqual(self.ui.root.winfo_children(), [])
        self.assertEqual(self.note.read_text(encoding="utf-8"), source)

        def switch(modal):
            self.widget(tk.Button, "帮我理", window=modal).invoke()
            self.wait_for(lambda: "先确认一下" in self.visible_text(modal))
            self.widget(tk.Button, "收起", window=modal).invoke()
            modal.update()
            self.assertTrue({"先确认一下", "重理"}.isdisjoint(self.visible_text(modal)))
            self.widget(tk.Button, "帮我理", window=modal).invoke()
            self.wait_for(lambda: "先确认一下" in self.visible_text(modal))
            self.widget(tk.Button, "生成步骤", window=modal).invoke()
            other = read_focus_state(self.journal).open_todos[1]
            self.assertEqual(set_focus(self.journal, other.line_index, expected=other), self.note)
            generate.call_args.args[1](FocusAnalysis("do_now", "理由", ("过期步骤",)))
            self.wait_for(lambda: not modal.winfo_exists())

        with patch.object(self.app, "_analyze_focus") as generate:
            window = self.open_panel()
            self.run_dialog(self.widget(tk.Button, "理一下").invoke, switch)
        self.assertIs(self.ui._panel_window, window)
        self.widget(tk.Label, "焦点已变化")
        self.assertEqual(self.note.read_text(encoding="utf-8"), source.replace("🎯 修复回放", "修复回放").replace(
            "其他待办", "🎯 其他待办"
        ))

    def test_paste_steps_still_refines_and_appends(self):
        self.note.write_text("## 今日待办\n- [ ] 🎯 修复回放\n  - [x] 核对日志\n  - [ ] 保留旧子步\n", encoding="utf-8")
        window = self.open_panel()

        def paste(modal):
            editor = self.widget(tk.Text, window=modal)
            editor.delete("1.0", "end")
            editor.insert("1.0", "- [ ] 跑一次回放\n2. 对照录屏")
            self.widget(tk.Button, "整理步骤", window=modal).invoke()

        def confirm(modal):
            self.assertEqual(modal.title(), "整理出来的步骤")
            first, second, feedback = self.visible_entries(modal)
            self.assertEqual((first.get(), second.get()), ("跑一次回放", "对照录屏"))
            second.focus_force()
            second.event_generate("<Control-slash>")
            first.delete(0, "end")
            first.insert(0, "用 1080p 回放")
            feedback.focus_force()
            modal.update()
            feedback.insert(0, "保留具体参数")
            self.widget(tk.Button, "重理", window=modal).invoke()
            modal.update_idletasks()
            self.assertIn("正在重理…", self.visible_text(modal))
            self.wait_for(lambda: "正在重理…" not in self.visible_text(modal))
            self.assertEqual([entry.get() for entry in self.visible_entries(modal) if entry is not feedback], ["用 1080p 回放"])
            self.widget(tk.Button, "写入笔记", window=modal).invoke()

        self.run_dialog(self.widget(tk.Button, "贴步骤").invoke, paste)
        self.run_dialog(self.run_action, confirm)
        self.assertIs(self.ui._panel_window, window)
        self.assertEqual(self.note.read_text(encoding="utf-8"),
                         "## 今日待办\n- [ ] 🎯 修复回放\n  - [x] 核对日志\n  - [ ] 保留旧子步\n  - [ ] 用 1080p 回放\n")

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

    def test_silent_low_score_opens_card_and_regrades_without_losing_credit(self):
        append_todo(self.journal, "核对回放指标 #长远 @15m", set_as_focus=True)
        block = build_block([Span(self.now - 240, self.now, Context("Code.exe", "回放采样", "work"))])
        self.app._start_block(block, "focus")
        self.run_action()
        quiz = self.app.quiz
        quiz.silent_grading = True
        self.app.llm.offline = False
        request = self.enterContext(patch.object(self.app.llm, "_request", side_effect=[
            {"score": 62, "level": "partial", "comment": "细节较少"},
            LLMError("请求超时"),
            {"score": 30, "level": "failed", "comment": "仍需要细节"},
            {"score": 70, "level": "passed", "comment": "说清了回放采样过程"},
        ]))
        window = self.ui._quiz_window
        self.widget(tk.Text, window=window).insert("1.0", "在看回放")
        self.widget(tk.Button, "提交答案", window=window).invoke()
        self.run_action()
        self.ui.close_quiz_window()
        self.run_action()

        window = self.ui._quiz_window
        self.assertTrue(self.ui.quiz_window_visible())
        self.assertEqual(self.ledger.balance(), 57)
        editor = self.widget(tk.Text, window=window)
        regrade = self.widget(tk.Button, "补说并重判", window=window)
        restore = self.widget(tk.Button, "按正常工时入账", window=window)
        editor.insert("1.0", "核对了回放的帧率采样间隔")
        regrade.invoke()
        self.widget(tk.Label, "正在重新评阅", window=window)
        self.assertEqual((regrade.cget("state"), restore.cget("state")), ("disabled", "disabled"))
        self.run_action()
        self.widget(tk.Label, "重新评阅未完成", window=window)
        self.assertEqual((regrade.cget("state"), restore.cget("state")), ("normal", "normal"))
        self.assertEqual(self.ledger.balance(), 57)

        regrade.invoke()
        self.run_action()
        self.widget(tk.Label, "得分 62：仍需要细节", window=window)
        self.assertEqual(self.ledger.balance(), 57)
        self.assertNotIn("工时更正", self.note.read_text(encoding="utf-8"))

        regrade.invoke()
        self.run_action()
        self.assertIs(self.ui._quiz_window, window)
        self.assertEqual(window.title(), "工作区块已入账")
        self.assertFalse(editor.winfo_exists() or regrade.winfo_exists() or restore.winfo_exists())
        self.widget(tk.Label, "得分 70：说清了回放采样过程", window=window)
        self.assertEqual(self.ledger.balance(), 67)
        row = self.ledger.db.execute("SELECT status, score, credited_seconds FROM work WHERE id = ?",
                                     (quiz.record_id,)).fetchone()
        self.assertEqual(tuple(row), ("passed", 70, 240))
        note = self.note.read_text(encoding="utf-8")
        self.assertIn(f"### 工时更正 #{quiz.record_id}\n- 入账调整为 4.00 分钟", note)
        self.assertIn("补答重判", note)
        self.assertIn("- 长远 4.0 分钟（100%）", note)
        prompt = request.call_args.args[0]
        for text in (quiz.questions[0]["question"], "在看回放", "核对了回放的帧率采样间隔", "回放采样", "核对回放指标"):
            self.assertIn(text, prompt)

    def test_manual_full_credit_replaces_correction_after_a_partial_regrade(self):
        scoring = replace(self.app.settings.scoring, pass_ratio=0.95)
        self.app.settings = replace(self.app.settings, scoring=scoring)
        self.app.checkpoint = replace(self.app.checkpoint, deduction=60)
        block = build_block([Span(self.now - 360, self.now, Context("Code.exe", "回放", "work"))])
        grades = iter((Grade(35, "没说清", "failed"), Grade(58, "有了部分细节", "partial")))
        self.app.llm.grade = lambda *args, **kwargs: next(grades)
        self.app._start_block(block, "focus")
        record_id = self.app.quiz.record_id
        self.run_action()
        window = self.ui._quiz_window
        self.widget(tk.Text, window=window).insert("1.0", "在看回放")
        self.widget(tk.Button, "提交答案", window=window).invoke()
        self.run_action()
        self.widget(tk.Button, "后台等待", window=window).invoke()
        self.assertFalse(self.ui.quiz_window_visible())
        self.run_action()
        self.assertTrue(self.ui.quiz_window_visible())

        editor = self.widget(tk.Text, window=window)
        editor.insert("1.0", "在核对采样顺序")
        self.widget(tk.Button, "补说并重判", window=window).invoke()
        self.run_action()
        self.widget(tk.Label, "部分通过，入账 4.25 分钟", window=window)
        self.assertEqual(self.ledger.balance(), 71)
        self.assertIn("补答重判", self.note.read_text(encoding="utf-8"))

        restore = self.widget(tk.Button, "按正常工时入账", window=window)
        restore.invoke()
        self.assertIs(self.ui._quiz_window, window)
        self.widget(tk.Label, "已恢复 4.75 分钟", window=window)
        self.assertFalse(editor.winfo_exists() or restore.winfo_exists())
        row = self.ledger.db.execute("SELECT status, ratio, credited_seconds, deduction_seconds FROM work WHERE id = ?",
                                     (record_id,)).fetchone()
        self.assertEqual(tuple(row), ("passed", 0.95, 285, 60))
        self.assertEqual(self.ledger.balance(), 79)
        note = self.note.read_text(encoding="utf-8")
        self.assertEqual(note.count(f"### 工时更正 #{record_id}"), 1)
        self.assertNotIn("补答重判", note)
        self.assertIn("入账调整为 4.75 分钟，奖励 0.79", note)
        self.assertIn("手动确认正常工时", note)

    def test_pseudo_work_appeal_updates_balance_and_note(self):
        append_todo(self.journal, "跑消融 #长远 @3m", set_as_focus=True)
        self.app.llm.grade = lambda *args, **kwargs: Grade(
            58, "记录了正在讨论的内容", "partial", "drifted", pseudo_work=True,
            pseudo_work_reason="大部分时间在想怎么用完工具额度",
        )
        block = build_block([Span(self.now - 240, self.now, Context("Code.exe", "工具讨论", "work"))])
        self.app._start_block(block, "focus")
        record_id = self.app.quiz.record_id
        window = self.submit_quiz("说了工具额度的用法")
        self.assertEqual(self.ledger.balance(), 0)
        self.widget(tk.Label, "大部分时间在想怎么用完工具额度", window=window)
        self.widget(tk.Label, "原评阅可入账 3.40 分钟", window=window)
        self.widget(tk.Button, "误判了，按正常工时入账", window=window).invoke()
        self.widget(tk.Label, "已恢复 4.00 分钟", window=window)
        self.assertGreater(self.ledger.balance(), 0)
        self.app._restore_pseudo_work(record_id, block.start, block.end)
        text = self.note.read_text(encoding="utf-8")
        self.assertEqual(text.count(f"伪工作更正 #{record_id}"), 1)
        self.assertIn("- 长远 4.0 分钟（100%）", text)
        self.assertIn("- 隐性伪工作 0.0 分钟", text)

    def test_browse_plan_updates_countdown_opens_manager_and_ends(self):
        page = Context("chrome.exe", "本机网页", "browse", "chrome", local_page="http://localhost:8000/")
        self.app.windows.current_foreground = lambda browser: WindowRef(2, 2, page.app, page.title, browser)
        self.app._observe(Snapshot(self.now, [], page, True, False, True, None,
                                   browse_spans=[Span(self.now - 180, self.now, page)]))
        reminder = self.ui._browse_window
        self.assertIsNotNone(reminder)
        self.app._show_browse_manager()
        manager = self.ui._browse_manager_window
        self.widget(ttk.Entry, window=manager).insert(0, "看完这一集")
        self.widget(tk.Button, "开始计划内刷网页", window=manager).invoke()
        self.run_action()
        self.assertFalse(manager.winfo_exists())
        self.assertFalse(reminder.winfo_exists())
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
        self.assertFalse(any(isinstance(widget, tk.Button) and widget.cget("text") == "+15分"
                             for widget in self.widgets(manager)))
        self.assertEqual(self.ledger.checkpoint().intentional_until, self.now + 900)
        self.widget(tk.Button, "提前结束", window=self.ui._browse_manager_window).invoke()
        self.run_action()
        self.assertIsNone(self.ui._browse_manager_window)
        self.assertIsNone(self.ui._gap_window)
        self.assertEqual(self.ledger.checkpoint().intentional_until, 0)
        self.assertIn("看完这一集", self.note.read_text(encoding="utf-8"))

    def test_browse_manager_mutes_and_restores_reminders(self):
        page = Context("chrome.exe", "测试视频", "distraction", "chrome", "测试视频", "https://example.test/video")
        self.app.windows.current_foreground = lambda browser: WindowRef(
            2, 2, page.app, self.app.latest.current.title, browser)
        self.app._observe(Snapshot(self.now, [], page, True, False, True, None,
                                   browse_spans=[Span(self.now - 200, self.now, page)]))
        self.run_action()
        reminder = self.ui._browse_window
        self.widget(tk.Text, window=reminder).insert("1.0", "跟练")
        self.widget(tk.Button, "这是有目的的", window=reminder).invoke()
        self.run_action()
        self.assertIsNotNone(self.app.purpose_activity)
        self.clock.return_value += 180
        now = self.clock.return_value
        drift = replace(page, title="其他视频", page_title="其他视频", url="https://example.test/other")
        self.app._observe(Snapshot(now, [], drift, True, False, True, None,
                                   browse_spans=[Span(now - 180, now, drift)]))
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
                self.assertIsNone(self.app.purpose_activity)
                self.assertEqual(self.ledger.checkpoint().browse_muted_until, muted_until)

    def test_closeout_purpose_requires_a_note_and_can_continue_after_wrap_up(self):
        self.app._enter_wrap_up(notify=False)
        self.app._save_manual_browse_plan(15, "做完热身")
        self.clock.return_value = self.app.checkpoint.intentional_until
        now = self.clock.return_value
        page = Context("chrome.exe", "跟练视频", "distraction", "chrome", "跟练视频", "https://example.test/workout")
        self.app.windows.current_foreground = lambda browser: WindowRef(
            2, 2, page.app, self.app.latest.current.title, browser)
        self.app._observe(Snapshot(now, [], page, True, False, True, None, browse_spans=[Span(now - 180, now, page)]))
        reminder = self.ui._browse_window
        self.assertTrue(self.app.browse_prompt.closeout)
        self.assertNotIn("计划内刷网页", self.visible_text(reminder))
        declare = self.widget(tk.Button, "这是有目的的", window=reminder)
        declare.invoke()
        self.widget(tk.Label, "请写一句实际在做的事", window=reminder)
        editor = self.widget(tk.Text, window=reminder)
        editor.insert("1.0", "长" * 501)
        declare.invoke()
        self.widget(tk.Label, "最多 500 字", window=reminder)
        self.assertIsNone(self.app.purpose_activity)
        note = "跟帕梅拉做 HIIT，按视频提示放慢动作并做完整套拉伸，最后记录训练心率"
        editor.delete("1.0", "end")
        editor.insert("1.0", note)
        declare.invoke()
        self.run_action()
        activity = self.app.purpose_activity
        self.assertEqual(activity.pages, {page.page_key})
        self.assertFalse(reminder.winfo_exists())
        contents = self.note.read_text(encoding="utf-8")
        self.assertIn(note, contents)
        self.assertEqual(contents.count("有目的的生活活动"), 1)

        self.clock.return_value += 180
        now = self.clock.return_value
        private = Context("chrome.exe", "SillyTavern", "browse", "chrome", local_page="http://127.0.0.1:8000/")
        self.app._observe(Snapshot(now, [], private, True, False, True, None,
                                   browse_spans=[Span(now - 180, now, private)]))
        reminder = self.ui._browse_window
        self.assertIn("今日收工", self.app.browse_prompt.context)
        self.assertEqual(self.app.browse_prompt.trace, [])
        self.widget(tk.Text, window=reminder).insert("1.0", "长" * 501)
        keep = self.widget(tk.Button, "还是刚才这件事", window=reminder)
        self.assertEqual(keep.cget("text"), f"还是刚才这件事：{note[:29]}…")
        keep.invoke()
        self.run_action()
        self.assertIsNone(self.ui._browse_window)
        self.assertEqual(activity.pages, {page.page_key, private.page_key})
        self.assertEqual(self.note.read_text(encoding="utf-8"), contents)
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM work").fetchone()[0], 0)
        self.assertEqual((self.ledger.checkpoint().deduction, self.ledger.balance()), (0, 0))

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
            amount, _note = [widget for widget in self.widgets(window) if isinstance(widget, ttk.Entry)]
            self.assertIs(window.focus_get(), amount)
            self.assertNotIn("实付金额（¥）：", self.visible_text(window))
            self.assertNotIn("品类倍率：", self.visible_text(window))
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

    def test_reward_currency_conversion_respects_manual_edits_and_balance(self):
        self.app.settings = replace(
            self.app.settings, reward_points_per_yuan=Decimal(5), reward_rate_multipliers=(
                RateMultiplier("吃喝 / 默认", Decimal("1.0")),
                RateMultiplier("非饮食 / 体验", Decimal("0.8")),
            ),
        )
        self.ledger.add_bonus("35", "准备余额")

        def redeem(window):
            yuan, amount, note = [widget for widget in self.widgets(window) if isinstance(widget, ttk.Entry)]
            self.assertIs(window.focus_get(), yuan)
            default = self.widget(tk.Button, "吃喝 / 默认 1.0x", window=window)
            experience = self.widget(tk.Button, "非饮食 / 体验 0.8x", window=window)
            self.assertEqual((default.cget("bg"), experience.cget("bg")), (PANEL_GREEN, PANEL_CARD))
            self.widget(tk.Label, "（5 积分/元）", window=window)
            experience.invoke()
            self.widget(tk.Label, "（4 积分/元）", window=window)
            self.assertEqual((amount.get(), note.get()), ("", ""))
            default.invoke()

            yuan.insert(0, "7.9")
            self.assertEqual((amount.get(), note.get()), ("39.5", "消费 ¥7.9（吃喝 / 默认 1.0x）"))
            yuan.event_generate("<Return>")
            self.widget(tk.Label, "余额不足", window=window)
            self.assertEqual(self.ledger.balance(), 3500)

            experience.event_generate("<Enter>")
            self.assertEqual(experience.cget("bg"), PANEL_TINT)
            experience.invoke()
            experience.event_generate("<Leave>")
            self.assertEqual((default.cget("bg"), experience.cget("bg")), (PANEL_CARD, PANEL_GREEN))
            self.widget(tk.Label, "（4 积分/元）", window=window)
            self.assertEqual((amount.get(), note.get()), ("31.6", "消费 ¥7.9（非饮食 / 体验 0.8x）"))

            note.delete(0, "end")
            note.insert(0, "书亦烧仙草")
            default.invoke()
            self.assertEqual((amount.get(), note.get()), ("39.5", "书亦烧仙草"))
            yuan.delete(0, "end")
            yuan.insert(0, "8")
            self.assertEqual((amount.get(), note.get()), ("40", "书亦烧仙草"))
            amount.delete(0, "end")
            amount.insert(0, "29.90")
            yuan.event_generate("<Return>")

        self.run_dialog(self.app._redeem, redeem)
        self.assertEqual(self.ledger.balance(), 510)
        rows = self.ledger.db.execute("SELECT amount_cents, note FROM redemptions")
        self.assertEqual([tuple(row) for row in rows], [(2990, "书亦烧仙草")])

    def test_reward_currency_conversion_without_multipliers(self):
        self.app.settings = replace(self.app.settings, reward_points_per_yuan=Decimal("4.5"))
        self.ledger.add_bonus("10", "准备余额")

        def redeem(window):
            yuan, amount, note = [widget for widget in self.widgets(window) if isinstance(widget, ttk.Entry)]
            self.assertNotIn("品类倍率：", self.visible_text(window))
            self.widget(tk.Label, "（4.5 积分/元）", window=window)
            yuan.insert(0, "0.01")
            self.assertEqual((amount.get(), note.get()), ("0.05", "消费 ¥0.01"))
            yuan.event_generate("<Return>")

        self.run_dialog(self.app._redeem, redeem)
        self.assertEqual(self.ledger.balance(), 995)

        self.run_dialog(self.app._redeem, lambda window: self.widget(tk.Button, "买一份小零食", window=window).invoke())
        self.assertEqual(self.ledger.balance(), 495)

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
