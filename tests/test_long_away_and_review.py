from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import gc
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import patch
from urllib.parse import unquote

import main
from aw_tracker import AWError, AWTracker, Context, Event, Snapshot, Span, merged_afk_gaps
from config import JournalSettings, ROOT, load_config
from focus import build_block, find_long_away_split
from ledger import Ledger
from llm_client import LLMClient
from ui_popup import Desktop


EXAMPLE = ROOT / "config.example.json"
NOW = datetime(2026, 12, 7, 13, 38).timestamp()
WORK = Context("Antigravity.exe", "work-ledger", "work")
GAME = Context("VALORANT.exe", "VALORANT", "leisure")


class LongAwayConfigTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "config.json"
        self.data = json.loads(EXAMPLE.read_text(encoding="utf-8"))

    def load(self):
        self.path.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        return load_config(self.path)

    def test_defaults_overrides_and_validation(self):
        self.data["triggers"].pop("long_away_split_minutes", None)
        self.data["triggers"].pop("long_away_min_minutes", None)
        legacy = self.load()
        self.assertEqual(legacy.triggers.long_away_split_seconds, 2700.0)
        self.assertEqual(legacy.triggers.long_away_min_seconds, 300.0)

        self.data["triggers"]["long_away_split_minutes"] = 0
        self.data["triggers"]["long_away_min_minutes"] = 10
        custom = self.load()
        self.assertEqual(custom.triggers.long_away_split_seconds, 0.0)
        self.assertEqual(custom.triggers.long_away_min_seconds, 600.0)

        for field, bad in (("long_away_split_minutes", -1), ("long_away_split_minutes", 1441),
                           ("long_away_min_minutes", -0.5), ("long_away_min_minutes", True)):
            with self.subTest(field=field, bad=bad):
                self.data["triggers"][field] = bad
                with self.assertRaises(ValueError):
                    self.load()
                self.data["triggers"][field] = 45

    def test_distraction_ignore_timeout_defaults_and_range(self):
        triggers = self.data["triggers"]
        self.assertEqual(self.load().triggers.distraction_ignore_seconds, 90.0)
        del triggers["distraction_ignore_seconds"]
        self.assertEqual(self.load().triggers.distraction_ignore_seconds, 90.0)
        for value, expected in ((None, 90.0), (0, 0.0), (72.5, 72.5), (1800, 1800.0)):
            with self.subTest(value=value):
                triggers["distraction_ignore_seconds"] = value
                self.assertEqual(self.load().triggers.distraction_ignore_seconds, expected)
        for value in (-1, 1800.01, True, "90"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "distraction_ignore_seconds"):
                triggers["distraction_ignore_seconds"] = value
                self.load()


class LongAwayDetectionTests(unittest.TestCase):
    def test_afk_merge_respects_duration_and_work_overlap(self):
        for gap, spans, merge in ((0, None, True), (10, None, True), (10, [Span(100, 110, WORK)], True),
                                  (11, None, False), (59, [], True), (60, [], False),
                                  (44, [Span(143, 150, WORK)], False),
                                  (44, [Span(80, 100, WORK), Span(144, 150, WORK)], True)):
            with self.subTest(gap=gap, spans=spans):
                afk = [Event(0, 100, {"status": "afk"}), Event(100, 100 + gap, {"status": "not-afk"}),
                       Event(100 + gap, 250, {"status": "afk"})]
                expected = [(0, 250)] if merge else [(0, 100), (100 + gap, 250)]
                self.assertEqual(merged_afk_gaps(afk, 1, spans), expected)

    def test_merged_afk_gaps_and_find_split_preserves_post_break_work(self):
        anchor = datetime(2026, 12, 7, 10, 29, 15).timestamp()
        pre_end = datetime(2026, 12, 7, 11, 11, 42).timestamp()
        post_start = datetime(2026, 12, 7, 13, 35, 4).timestamp()
        now = datetime(2026, 12, 7, 13, 38, 0).timestamp()

        afk = [
            Event(anchor, pre_end, {"status": "not-afk"}),
            Event(pre_end, pre_end + 3600, {"status": "afk"}),
            Event(pre_end + 3603, post_start, {"status": "afk"}),  # 3s heartbeat gap merges cleanly
            Event(post_start, now, {"status": "not-afk"}),
        ]
        gaps = merged_afk_gaps(afk, 45 * 60)
        self.assertEqual(gaps, [(pre_end, post_start)])
        self.assertEqual(merged_afk_gaps(afk, 0), [])

        work = [
            Span(anchor, anchor + 1894, WORK),   # 31.57 min before lunch
            Span(post_start + 7, now, WORK),     # ~2.8 min after lunch
        ]
        split = find_long_away_split(work, gaps, deduction=0.0, min_work_seconds=300.0)
        self.assertIsNotNone(split)
        self.assertEqual((split.gap_start, split.gap_end), (pre_end, post_start))
        self.assertAlmostEqual(split.block.raw_seconds, 1894.0, places=1)
        self.assertAlmostEqual(split.net_seconds, 1894.0, places=1)

        # Too short after deduction -> no prompt
        self.assertIsNone(find_long_away_split(work, gaps, deduction=1700.0, min_work_seconds=300.0))

        # Already after anchor -> no pre-work spans
        post_only = [Span(post_start + 7, now, WORK)]
        self.assertIsNone(find_long_away_split(post_only, gaps, deduction=0.0, min_work_seconds=300.0))

    def test_tracker_poll_reports_afk_gaps_except_in_guard_only(self):
        settings = load_config(EXAMPLE)
        anchor = NOW - 9000
        gap_start = NOW - 6000
        gap_end = NOW - 180
        buckets = {
            "aw-watcher-window_test": [
                Event(anchor, gap_start, {"app": WORK.app, "title": WORK.title}),
                Event(gap_end, NOW, {"app": WORK.app, "title": WORK.title}),
            ],
            "aw-watcher-afk_test": [
                Event(anchor, gap_start, {"status": "not-afk"}),
                Event(gap_start, gap_end, {"status": "afk"}),
                Event(gap_end, NOW, {"status": "not-afk"}),
            ],
        }

        class FakeTracker(AWTracker):
            def _get(self, path: str):
                if path == "info":
                    return {"hostname": "test"}
                if path == "buckets/":
                    return buckets
                bucket = unquote(path.split("?")[0].split("/")[1])
                return [{"timestamp": datetime.fromtimestamp(e.start, timezone.utc).isoformat(),
                         "duration": e.end - e.start, "data": e.data} for e in buckets[bucket]]

        tracker = FakeTracker(settings)
        with patch("aw_tracker.time", return_value=NOW):
            normal = tracker.poll(anchor)
            guard = tracker.poll(anchor, guard_only=True)
        self.assertEqual(normal.afk_gaps, [(gap_start, gap_end)])
        self.assertEqual(guard.afk_gaps, [])


class StubDesktop:
    modal = False

    def __init__(self):
        self.root = self
        self.long_away_prompts = []
        self.busy_calls = []
        self.notices = []
        self.quiz_calls = []
        self.status_text = ""
        self.quiz_open = False

    def after(self, delay, callback):
        return "timer"

    def status(self, text):
        self.status_text = text

    def notify(self, title, message):
        self.notices.append((title, message))

    def show_busy(self, title, message, *, allow_cancel=False, on_cancel=None):
        self.busy_calls.append((title, message, allow_cancel, on_cancel))
        self.quiz_open = True

    def quiz(self, title, questions, complete, hint="", *, submit_label="提交答案", focus_summary=""):
        self.quiz_calls.append((title, questions, complete, hint, submit_label))
        self.quiz_open = True

    def show_result(self, title, message, **kwargs):
        pass

    def show_long_away_split(self, **kwargs):
        self.long_away_prompts.append(kwargs)

    def close_long_away_split(self):
        pass

    def show_browse_guard(self, *args, **kwargs):
        pass

    def close_browse_guard(self):
        pass

    def update_gap_anchor(self, *args, **kwargs):
        pass

    def close_gap_anchor(self):
        pass

    def quiz_window_visible(self):
        return self.quiz_open

    def focus_quiz_window(self):
        return self.quiz_open

    def close_quiz_window(self):
        self.quiz_open = False

    def refresh_menu(self):
        pass


class LongAwayAndHardeningAppTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.enterContext(patch.object(main, "time", new=lambda: self.now))
        self.enterContext(patch.object(main, "Desktop", new=StubDesktop))
        folder = Path(self.enterContext(TemporaryDirectory()))
        settings = load_config(EXAMPLE)
        settings = replace(settings, journal=JournalSettings(False, None),
                           capture=replace(settings.capture, enabled=False))
        self.ledger = self.enterContext(closing(Ledger(folder / "ledger.sqlite3", Decimal(10))))
        self.ledger.checkpoint()
        self.anchor = NOW - 11000
        self.ledger.db.execute("UPDATE tracking SET anchor = ?", (self.anchor,))
        self.ledger.db.commit()
        self.app = main.App(settings, self.ledger, monitoring=True, offline=True)
        self.app._background = lambda task, complete, failure: complete(task())
        self.app.windows.current_foreground = lambda browser: None

    def _lunch_snapshot(self, *, active: bool = True, current: Context = WORK,
                        pre_seconds: float = 2400, post_seconds: float = 480) -> Snapshot:
        gap_start = self.anchor + pre_seconds + 100
        gap_end = self.now - post_seconds
        work = [
            Span(self.anchor, self.anchor + pre_seconds, WORK),
            Span(gap_end, self.now, WORK),
        ]
        return Snapshot(self.now, work, current, active, active and current.kind == "work",
                        True, None, afk_gaps=[(gap_start, gap_end)])

    def test_long_away_split_precedes_focus_threshold_and_fallback_preserves_post_work(self):
        # 40 min pre-lunch + 8 min post-lunch = 48 min > 45 min focus threshold
        snap = self._lunch_snapshot(pre_seconds=2400, post_seconds=480)
        gap_start, gap_end = snap.afk_gaps[0]
        self.app.frames.append((self.anchor + 100, b"pre-frame"))
        self.app.frames.append((gap_end + 10, b"post-frame"))

        self.app._observe(snap)
        self.assertTrue(self.app.long_away_open)
        self.assertIsNone(self.app.quiz)
        self.assertEqual(len(self.app.ui.long_away_prompts), 1)
        prompt = self.app.ui.long_away_prompts[0]
        self.assertAlmostEqual(prompt["work_minutes"], 40.0, places=1)

        prompt["complete"]("fallback")
        self.app.actions.get_nowait()()
        self.assertFalse(self.app.long_away_open)
        self.assertEqual(self.ledger.checkpoint().anchor, gap_end)
        self.assertEqual([ts for ts, _ in self.app.frames], [gap_end + 10])
        row = self.ledger.db.execute(
            "SELECT trigger_type, status, raw_seconds, credited_seconds FROM work WHERE kind='settlement'"
        ).fetchone()
        self.assertEqual((row["trigger_type"], row["status"]), ("long_away", "fallback"))
        self.assertAlmostEqual(row["raw_seconds"], 2400.0, places=1)
        self.assertAlmostEqual(row["credited_seconds"], 2400.0 * self.app.settings.scoring.fallback_ratio, places=1)

    def test_long_away_split_replaces_followup_after_unobserved_afk(self):
        snap = self._lunch_snapshot()
        self.now = snap.afk_gaps[0][0] - 30
        block = build_block(snap.work[:1])
        quiz = main.Quiz("分心拉回", block.trace, recall=main.Recall("distraction", block))
        self.app._start_distraction_followup(quiz, "核对日志", is_user_step=True)
        self.now = snap.now

        self.app._observe(snap)

        self.assertIsNone(self.app.followup)
        self.assertTrue(self.app.long_away_open)
        self.assertEqual(len(self.app.ui.long_away_prompts), 1)

    def test_long_away_review_settles_only_pre_break_and_dismiss_does_not_repeat(self):
        snap = self._lunch_snapshot(pre_seconds=1894, post_seconds=180)
        _, gap_end = snap.afk_gaps[0]

        # Inactive or in leisure -> does not pop up
        self.app._observe(self._lunch_snapshot(active=False))
        self.assertFalse(self.app.ui.long_away_prompts)
        self.app._observe(self._lunch_snapshot(current=GAME))
        self.assertFalse(self.app.ui.long_away_prompts)

        # Dismiss remembers this gap key
        self.app._observe(snap)
        self.app.ui.long_away_prompts[-1]["complete"]("dismiss")
        self.app.actions.get_nowait()()
        self.assertFalse(self.app.long_away_open)
        self.app._observe(snap)
        self.assertEqual(len(self.app.ui.long_away_prompts), 1)

        # Fresh gap -> review settles pre-break only and uses open-book hint
        self.app.dismissed_long_away_key = ""
        self.app._observe(snap)
        self.app.ui.long_away_prompts[-1]["complete"]("review")
        self.app.actions.get_nowait()()
        self.assertIsNotNone(self.app.quiz)
        self.assertEqual(self.ledger.checkpoint().anchor, gap_end)
        title, _, complete, hint, submit_label = self.app.ui.quiz_calls[-1]
        self.assertEqual(title, "离开前工时复盘")
        self.assertIn("开卷复盘", hint)
        self.assertEqual(submit_label, "提交答案")

        complete(["用 SUM 汇总了账本兑换金额并确认边界"])
        self.app.actions.get_nowait()()
        self.assertIsNone(self.app.quiz)
        row = self.ledger.db.execute(
            "SELECT trigger_type, status, raw_seconds FROM work WHERE kind='settlement'"
        ).fetchone()
        self.assertEqual((row["trigger_type"], row["status"]), ("long_away", "passed"))
        self.assertAlmostEqual(row["raw_seconds"], 1894.0, places=1)

    def test_manual_settlement_guards_modal_and_reports_poll_failure(self):
        self.app.ui.modal = True
        with self.assertLogs("work-ledger", "INFO"):
            self.app._settle_now()
        self.assertFalse(self.app.manual)
        self.assertEqual(self.app.ui.notices[-1][0], "立即结算")
        self.assertIn("关闭当前弹窗", self.app.ui.notices[-1][1])

        self.app.ui.modal = False

        class FailingTracker:
            def poll(self, anchor, *, guard_only=False):
                raise AWError("ActivityWatch 无响应，正在等待重连")

        self.app.tracker = FailingTracker()
        self.app._background = lambda task, complete, failure: (
            (lambda: self._run_bg(task, complete, failure))()
        )
        with self.assertLogs("work-ledger", "WARNING"):
            self.app._settle_now()
        self.assertTrue(self.app.manual)
        self.assertIn("ActivityWatch 无响应", self.app.ui.busy_calls[-1][1])

    def _run_bg(self, task, complete, failure):
        try:
            res = task()
        except Exception as exc:
            failure(exc)
        else:
            complete(res)

    def test_tk_exception_hook_logs_traceback(self):
        with self.assertLogs("work-ledger", "ERROR") as logs:
            try:
                raise RuntimeError("boom-ui")
            except RuntimeError as exc:
                self.app._report_tk_exception(type(exc), exc, exc.__traceback__)
        self.assertTrue(any("boom-ui" in line for line in logs.output))


class OpenBookPromptTests(unittest.TestCase):
    def test_open_book_review_prompts_and_grading(self):
        settings = replace(load_config(EXAMPLE).llm, api_key="unit-test-key")
        scoring = load_config(EXAMPLE).scoring
        trace = [{"app": "Antigravity.exe", "title": "修改今日收工选项 - work-ledger", "seconds": 1800.0}]
        captured = []

        def fake_urlopen(request, *, timeout):
            body = json.loads(request.data)
            captured.append(body)
            if len(captured) <= 2:
                payload = {"questions": [{"question": "刚才改长离开截断时，最核心的取舍是什么？",
                                          "focus": "方案取舍", "answer_criteria": "说出具体取舍或下一步即可"}]}
            else:
                payload = {"comment": "清晰说明了截断阈值和保底策略", "level": "passed", "score": 90}
            wire = {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
            return BytesIO(json.dumps(wire).encode())

        client = LLMClient(settings)
        with patch("llm_client.urlopen", new=fake_urlopen):
            q1 = client.generate(trace, (b"frame",), False, away_minutes=140.0)
            q2 = client.generate(trace, (), False)
            grade = client.grade(q1, ["定了 45 分钟 AFK 截断，并保留保底和验收两个选项"], scoring, trace=trace)
        self.assertEqual(grade.level, "passed")
        # System + user prompts reflect open-book review & AI collaboration guidance
        self.assertIn("开卷复盘", captured[0]["messages"][0]["content"])
        frame_text = captured[0]["messages"][1]["content"][0]["text"]
        self.assertIn("开卷复盘", frame_text)
        self.assertIn("140 分钟", frame_text)
        self.assertIn("AI 工具", frame_text)
        self.assertIn("开卷复盘", captured[1]["messages"][1]["content"])
        grade_prompt = captured[2]["messages"][1]["content"]
        self.assertIn("开卷复盘", grade_prompt)
        self.assertIn("对照材料", grade_prompt)
        self.assertIn("按出题角度抠分", grade_prompt)
        self.assertIn("passed（70-100 分）", grade_prompt)
        offline = LLMClient(settings, offline=True)
        self.assertEqual(offline.grade(q1, [""], scoring, supplement="核对了 AFK 截断").score, 100)


class LongAwayDialogUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from test_panel import _ensure_hidden_desktop
        except ImportError:
            from tests.test_panel import _ensure_hidden_desktop
        _ensure_hidden_desktop()

    def setUp(self):
        self.ui = Desktop()
        self.addCleanup(gc.collect)
        self.addCleanup(self.ui.stop)

    def _find_button(self, window, text):
        queue = [window]
        while queue:
            widget = queue.pop(0)
            if isinstance(widget, tk.Button) and text in widget.cget("text"):
                return widget
            queue.extend(widget.winfo_children())
        raise AssertionError(f"missing button {text}")

    def test_long_away_dialog_buttons_and_escape(self):
        chosen = []
        self.ui.show_long_away_split(
            away_range="11:11 – 13:35",
            away_minutes=143,
            work_range="10:29 – 11:11",
            work_minutes=31.6,
            main_activity="修改今日收工选项",
            fallback_ratio=0.5,
            complete=chosen.append,
        )
        window = self.ui._long_away_window
        self.assertIsNotNone(window)
        self._find_button(window, "按保底直接入账（50%）").invoke()
        self.assertEqual(chosen, ["fallback"])
        self.assertIsNone(self.ui._long_away_window)

        self.ui.show_long_away_split(
            away_range="11:11 – 13:35",
            away_minutes=143,
            work_range="10:29 – 11:11",
            work_minutes=31.6,
            main_activity="修改今日收工选项",
            fallback_ratio=0.5,
            complete=chosen.append,
        )
        window = self.ui._long_away_window
        self._find_button(window, "立即验收结算").invoke()
        self.assertEqual(chosen, ["fallback", "review"])

        self.ui.show_long_away_split(
            away_range="11:11 – 13:35",
            away_minutes=143,
            work_range="10:29 – 11:11",
            work_minutes=31.6,
            main_activity="修改今日收工选项",
            fallback_ratio=0.5,
            complete=chosen.append,
        )
        window = self.ui._long_away_window
        window.event_generate("<Escape>")
        self.ui.root.update()
        self.assertEqual(chosen, ["fallback", "review", "dismiss"])
        self.assertIsNone(self.ui._long_away_window)


if __name__ == "__main__":
    unittest.main()
