from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import unquote

import main
from aw_tracker import AWTracker, Context, Event, Snapshot, Span, classify
from config import BrowseGuardSettings, JournalSettings, ROOT, load_config
from journal import append_browse_note, append_todo, daily_note_path, read_focus_state, read_open_todos
from ledger import Ledger
from llm_client import LLMClient
from window_control import WindowRef


EXAMPLE = ROOT / "config.example.json"
NOW = datetime(2026, 12, 6, 22, 0).timestamp()
PAGE = Context("chrome.exe", "手柄体验测评 - Google Chrome", "distraction", "chrome", "手柄体验测评",
               "https://www.bilibili.com/video/demo")
TRACE = [{"app": PAGE.app, "title": PAGE.page_title, "url": PAGE.url, "seconds": 210.0}]
WORK = Context("Code.exe", "focus.py", "work")
GAME = Context("VALORANT.exe", "VALORANT", "leisure")
TODO = "寄出快递"


def web_snapshot(now: float, *, stayed: float = 210, work: list[Span] | None = None) -> Snapshot:
    return Snapshot(now, work or [], PAGE, True, False, True, ("distraction", now - stayed),
                    TRACE, now - stayed, True)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "config.json"
        self.data = json.loads(EXAMPLE.read_text(encoding="utf-8"))

    def load(self):
        self.path.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        return load_config(self.path)

    def test_legacy_and_explicit_defaults(self):
        self.data.pop("leisure")
        self.data.pop("browse_guard")
        self.data["llm"].pop("fast_model")
        self.data.pop("journal")
        legacy = self.load()
        self.assertEqual(legacy.browse_guard, BrowseGuardSettings(True, 180, 15, 90, 5, (15, 30, 45)))
        self.assertEqual(legacy.rules.leisure_apps, frozenset())
        self.assertEqual(legacy.llm.fast_model, "")
        self.assertEqual(legacy.journal.todo_heading, "## 今日待办")
        self.data.update(leisure={"exempt_processes": [" VALORANT.exe "]}, journal={"todo_heading": "### 任务"})
        self.data["llm"]["fast_model"] = " fast-id "
        self.data["browse_guard"] = dict(enabled=False, threshold_seconds=15, cooldown_minutes=0,
                                         post_leisure_window_minutes=720, min_leisure_minutes=240,
                                         continue_durations_minutes=[1, 20])
        settings = self.load()
        self.assertEqual(settings.browse_guard, BrowseGuardSettings(False, 15, 0, 720, 240, (1, 20)))
        self.assertEqual(settings.browse_guard.auto_end_work_seconds, 120)
        self.assertEqual(settings.rules.leisure_apps, {"valorant.exe"})
        self.assertEqual(settings.journal.todo_heading, "### 任务")
        self.assertEqual(settings.llm.fast_model, "fast-id")

    def test_auto_end_work_seconds_overrides(self):
        for seconds in (0, 37.5):
            with self.subTest(seconds=seconds):
                self.data["browse_guard"]["auto_end_work_seconds"] = seconds
                self.assertEqual(self.load().browse_guard.auto_end_work_seconds, seconds)

    def test_validation_boundaries(self):
        for field, values in {
            "enabled": [1, None], "threshold_seconds": [14.9, 7200.1, True, float("nan")],
            "cooldown_minutes": [-1, 1441], "post_leisure_window_minutes": [-1, 721],
            "min_leisure_minutes": [-1, 241], "continue_durations_minutes": [[], [0], [True], [15.0], "15"],
            "auto_end_work_seconds": [-1, True, None, "120", float("nan"), float("inf")],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.data["browse_guard"] = {field: value}
                    with self.assertRaises(ValueError):
                        self.load()
        for section, field, value in (("leisure", "exempt_processes", [""]), ("llm", "fast_model", 7),
                                      ("journal", "todo_heading", " ")):
            with self.subTest(field=field):
                self.data["browse_guard"] = {}
                original = self.data[section][field]
                self.data[section][field] = value
                with self.assertRaises(ValueError):
                    self.load()
                self.data[section][field] = original


class ReplayTracker(AWTracker):
    def __init__(self, settings, window: list[Event], web: list[Event]):
        super().__init__(settings)
        self.buckets = {"aw-watcher-window_test": window, "aw-watcher-web-chrome_test": web,
                        "aw-watcher-afk_test": [Event(NOW - 500, NOW, {"status": "not-afk"})]}

    def _get(self, path: str):
        if path == "info":
            return {"hostname": "test"}
        if path == "buckets/":
            return self.buckets
        bucket = unquote(path.split("?")[0].split("/")[1])
        return [{"timestamp": datetime.fromtimestamp(event.start, timezone.utc).isoformat(),
                 "duration": event.end - event.start, "data": event.data} for event in self.buckets[bucket]]


class TrackerTests(unittest.TestCase):
    def test_classification_priority(self):
        rules = load_config(EXAMPLE).rules
        game = {"app": r"C:\Games\VaLoRaNt.exe", "title": "VALORANT"}
        matches = replace(rules, distraction_apps=rules.distraction_apps | {"valorant.exe"})
        self.assertEqual(classify(game, matches).kind, "leisure")
        matches = replace(matches, work_apps=matches.work_apps | {"valorant.exe"})
        self.assertEqual(classify(game, matches).kind, "work")
        self.assertEqual(classify(game, replace(matches, excluded_apps={"valorant.exe"})).kind, "neutral")
        tab = Event(NOW - 100, NOW, {"title": "字幕教程", "url": PAGE.url + "?private=value#frag", "incognito": False})
        browser = {"app": PAGE.app, "title": tab.data["title"]}
        matches = replace(rules, leisure_apps={PAGE.app})
        self.assertEqual(classify(browser, matches, tab).kind, "work")
        hidden = classify(browser, replace(matches, excluded_domains={"bilibili.com"}), tab)
        self.assertEqual((hidden.kind, hidden.url, hidden.capture_url), ("neutral", "", ""))
        entertainment = replace(tab, data=tab.data | {"title": PAGE.page_title})
        self.assertEqual(classify(browser | {"title": PAGE.title}, matches, entertainment).kind, "leisure")

    def test_poll_separates_web_stay_and_sanitizes_trace(self):
        settings = load_config(EXAMPLE)
        settings = replace(settings, rules=replace(settings.rules, excluded_domains={"private.example"}))
        window = [
            Event(NOW - 380, NOW - 350, {"app": WORK.app, "title": WORK.title}),
            Event(NOW - 350, NOW - 325, {"app": PAGE.app, "title": "私人表格"}),
            Event(NOW - 325, NOW - 300, {"app": PAGE.app, "title": "隐身视频"}),
            Event(NOW - 300, NOW - 280, {"app": GAME.app, "title": GAME.title}),
            Event(NOW - 280, NOW - 150, {"app": "Steam.exe", "title": "商城"}),
            Event(NOW - 150, NOW, {"app": PAGE.app, "title": PAGE.title}),
        ]
        tabs = [
            Event(NOW - 350, NOW - 325, {"url": "https://private.example", "title": "私人表格", "incognito": False}),
            Event(NOW - 325, NOW - 300, {"url": PAGE.url, "title": "隐身视频", "incognito": True}),
            Event(NOW - 150, NOW, {"url": PAGE.url + "?token=example#comment", "title": PAGE.page_title,
                                   "incognito": False}),
        ]
        tracker = ReplayTracker(settings, window, tabs)
        with patch("aw_tracker.time", return_value=NOW):
            normal = tracker.poll(NOW - 500)
            guard = tracker.poll(NOW - 500, guard_only=True)
            tracker.buckets["aw-watcher-window_test"] = [*window[:-2], Event(NOW - 280, NOW, window[-2].data)]
            desktop = tracker.poll(NOW - 500)
        self.assertEqual(normal.current, PAGE)
        self.assertTrue(normal.distraction_is_web)
        self.assertEqual(normal.distraction_since, NOW - 150)
        self.assertEqual(normal.recall, ("distraction", NOW - 280))
        self.assertEqual(normal.distraction_trace[-1], TRACE[0] | {"seconds": 150.0})
        self.assertEqual([row["title"] for row in normal.distraction_trace], ["商城", PAGE.page_title])
        self.assertEqual(normal.leisure_events, [Span(NOW - 300, NOW - 280, GAME)])
        self.assertEqual(len(normal.work), 1)
        self.assertFalse(guard.work or guard.capture_ready or guard.recall)
        self.assertEqual(guard.distraction_since, normal.distraction_since)
        self.assertFalse(desktop.distraction_is_web)
        self.assertEqual(desktop.distraction_since, NOW - 280)


class JournalTests(unittest.TestCase):
    def test_read_and_append_preserve_existing_markdown(self):
        when = datetime.fromtimestamp(NOW)
        settings = JournalSettings(True, Path(self.enterContext(TemporaryDirectory())), todo_heading="## 待办")
        path = daily_note_path(settings, when)
        self.assertEqual(read_open_todos(settings, when), [])
        original = ("---\r\ntags: [daily]\r\n---\r\n# 日记\r\n\r\n## 待办\r\n\r\n"
                    "- [x] 完成\r\n* [ ] 寄出快递\r\n  - 补充说明\r\n\r\n### 可选\r\n- [ ] 散步\r\n"
                    "```md\r\n- [ ] 示例\r\n```\r\n\r\n## 工作复盘\r\n\r\n### 早上\r\n记录  \r\n"
                    "\r\n## 随记\r\n- [ ] 别处的待办\r\n\r\n").encode()
        path.write_bytes(original)
        self.assertEqual(read_open_todos(settings, when, limit=1), [TODO])
        self.assertEqual(append_todo(settings, "回邮件\n  附上附件", when), path)
        self.assertEqual(read_open_todos(settings, when), [TODO, "回邮件 附上附件", "散步"])
        entry = "- [ ] 回邮件 附上附件\r\n".encode()
        updated = path.read_bytes()
        self.assertIn("  - 补充说明\r\n".encode() + entry + b"\r\n", updated)
        self.assertEqual(updated.replace(entry, b""), original)
        self.assertEqual(append_browse_note(settings, action="计划内刷网页 20 分钟", trace=TRACE,
                                           context_note="刚结束 VALORANT", question="看完哪一段？",
                                           answer="看完对比\n就关掉", when=when), path)
        text = path.read_text(encoding="utf-8")
        for snippet in ("22:00 · 计划内刷网页 20 分钟", "刚结束 VALORANT", PAGE.page_title, "看完哪一段？", "> 就关掉"):
            self.assertIn(snippet, text.split("## 工作复盘")[1].split("## 随记")[0])
        self.assertEqual(read_open_todos(replace(settings, enabled=False), when), [])
        self.assertIsNone(append_todo(settings, "\n ", when))
        self.assertEqual(read_open_todos(replace(settings, todo_heading="## 缺失"), when), [])


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.settings = replace(load_config(EXAMPLE).llm, api_key="unit-test-key", fast_model="fast-id")

    def test_protocols_route_fast_model_and_parse_questions(self):
        question = {"question": "看完哪段手柄测评就去寄快递？", "suggestions": ["看完延迟对比", "先找快递单"]}
        for protocol, fast in (("openai", "fast-id"), ("anthropic", "fast-id"), ("openai", "")):
            def respond(request, *, timeout):
                body = json.loads(request.data)
                self.assertEqual(body["model"], fast or self.settings.model)
                self.assertLessEqual(timeout, 25)
                prompt = json.loads(body["messages"][-1]["content"])
                self.assertEqual(prompt["当前网页"]["title"], PAGE.page_title)
                self.assertEqual(prompt["复检次数"], 2)
                self.assertEqual(prompt["未完成待办"], [TODO] * 5)
                self.assertIn("65 分钟", prompt["前置上下文"])
                reply = "```json\n" + json.dumps(question, ensure_ascii=False) + "\n```"
                wire = {"content": [{"type": "text", "text": reply}]} if protocol == "anthropic" else {
                    "choices": [{"message": {"content": reply}}],
                }
                return BytesIO(json.dumps(wire).encode())

            with self.subTest(protocol=protocol, fast=fast), patch("llm_client.urlopen", new=respond):
                client = LLMClient(replace(self.settings, api_protocol=protocol, fast_model=fast))
                result = client.generate_browse_checkin(TRACE, "刚结束 VALORANT，65 分钟", [TODO] * 6, renewal_count=2)
                self.assertEqual(result["question"], question["question"])
                self.assertEqual(result["suggestions"], question["suggestions"])

    def test_offline_network_and_bad_json_fall_back_to_concrete_topics(self):
        offline = LLMClient(self.settings, offline=True).generate_browse_checkin(TRACE, "", [TODO])
        self.assertIn(PAGE.page_title, offline["question"])
        self.assertIn(TODO, offline["question"])
        with patch("llm_client.urlopen", side_effect=TimeoutError):
            self.assertEqual(LLMClient(self.settings).generate_browse_checkin(TRACE, "", [TODO]), offline)
        for invalid in ("没有 JSON", '{"question": "收在哪里？", "suggestions": ["只有一项"]}',
                        '{"question": "你现在在看什么？", "suggestions": ["看完再关", "结束"]}'):
            response = {"choices": [{"message": {"content": invalid}}]}
            with self.subTest(invalid=invalid), patch("llm_client.urlopen", return_value=BytesIO(json.dumps(response).encode())):
                self.assertEqual(LLMClient(self.settings).generate_browse_checkin(TRACE, "", [TODO]), offline)
        self.assertLessEqual(len(offline["question"]), 50)
        self.assertTrue(all(len(line) <= 28 for line in offline["suggestions"]))


class LedgerTests(unittest.TestCase):
    def test_migrates_legacy_tracking_and_persists_new_state(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite3"
        with closing(sqlite3.connect(path)) as old:
            old.executescript("""
                CREATE TABLE tracking (id INTEGER PRIMARY KEY, anchor REAL, deduction_seconds REAL,
                                       last_recall_at REAL, last_signal TEXT);
                INSERT INTO tracking VALUES (1, 100, 20, 200, 'distraction:190');
            """)
        ledger = Ledger(path, Decimal(10))
        with closing(ledger):
            before = ledger.checkpoint()
            self.assertEqual((before.anchor, before.deduction, before.last_recall_at, before.last_signal),
                             (100, 20, 200, "distraction:190"))
            self.assertEqual((before.paused_until, before.browse_muted_until, before.intentional_until,
                              before.intentional_note), (0, 0, 0, ""))
            ledger.set_browse_state(4800, 900, "看完这期测评")
        with closing(Ledger(path, Decimal(10))) as reopened:
            self.assertEqual(reopened.checkpoint(), replace(before, browse_muted_until=4800, intentional_until=900,
                                                            intentional_note="看完这期测评"))


class DesktopStub:
    modal = False

    def __init__(self):
        self.root = self
        self.cards = []
        self.gap = None
        self.gap_detail = ""
        self.status_text = ""
        self.notices = []

    def after(self, delay, callback):
        return "timer"

    def status(self, text):
        self.status_text = text

    def notify(self, title, message):
        self.notices.append((title, message))

    def show_browse_guard(self, question, background, todos, durations, complete, *, return_to_work):
        self.cards.append((question, background, todos, durations, complete, return_to_work))

    def close_browse_guard(self):
        pass

    def update_gap_anchor(self, title, waiting, cue, actions, *, wake=False, detail="", exploration=False,
                          compact=False, on_click=None):
        self.gap = (title, waiting, cue)
        self.gap_detail = detail

    def close_gap_anchor(self):
        self.gap = None
        self.gap_detail = ""

    def quiz_window_visible(self):
        return False

    def quiz(self, title, questions, answered, hint, **kwargs):
        pass

    def close_quiz_window(self):
        pass

    def refresh_menu(self):
        pass


class AppTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.enterContext(patch.object(main, "time", new=lambda: self.now))
        self.enterContext(patch.object(main, "Desktop", new=DesktopStub))
        folder = Path(self.enterContext(TemporaryDirectory()))
        settings = load_config(EXAMPLE)
        settings = replace(settings, journal=JournalSettings(True, folder), capture=replace(settings.capture, enabled=False))
        self.ledger = self.enterContext(closing(Ledger(folder / "ledger.sqlite3", Decimal(10))))
        self.ledger.checkpoint()
        self.ledger.db.execute("UPDATE tracking SET anchor = ?", (NOW - 1000,))
        self.ledger.db.commit()
        self.app = main.App(settings, self.ledger, monitoring=True, offline=True)
        self.app._background = lambda task, complete, failure: complete(task())
        self.app.windows.current_foreground = lambda browser: None

    def choose(self, action, answer="", minutes=15):
        self.app.ui.cards[-1][4](action, minutes, answer)
        self.app.actions.get_nowait()()

    def assert_uncharged(self):
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM work").fetchone()[0], 0)
        self.assertEqual(self.ledger.checkpoint().deduction, 0)
        self.assertEqual(self.ledger.balance(), 0)

    def test_nonwork_threshold_close_cooldown_and_todos(self):
        append_todo(self.app.settings.journal, TODO, datetime.fromtimestamp(self.now))
        desktop = Context("Steam.exe", "商城", "distraction")
        self.app._observe(replace(web_snapshot(self.now), current=desktop, distraction_is_web=False))
        self.app._observe(web_snapshot(self.now, stayed=179))
        self.assertFalse(self.app.ui.cards)
        self.now += 1
        self.app._observe(web_snapshot(self.now, stayed=180))
        question, banner, todos, durations, _, _ = self.app.ui.cards[0]
        self.assertIn("3.0 分钟", banner)
        self.assertIn(PAGE.page_title, question["question"])
        self.assertEqual(todos, [TODO])
        self.assertEqual(durations, (15, 30, 45))
        self.choose("dismiss")
        self.now += 60
        self.app._observe(web_snapshot(self.now))
        self.assertEqual(len(self.app.ui.cards), 1)
        self.assert_uncharged()

    def test_wrap_up_keeps_guard_polling_without_capture_or_work(self):
        self.app._enter_wrap_up(notify=False)
        frozen = self.ledger.checkpoint()
        calls = []
        snapshot = web_snapshot(self.now, work=[Span(self.now - 3600, self.now, WORK)])

        class Tracker:
            def poll(self, anchor, *, guard_only):
                calls.append((anchor, guard_only))
                return replace(snapshot, capture_ready=True)

        class Capture:
            def capture(self, context):
                raise AssertionError("收工后不得截屏")

        self.app.tracker = Tracker()
        self.app.capture = Capture()
        self.app.windows.capture_matching_window = lambda context: None
        self.app._tick()
        self.assertEqual(calls, [(frozen.anchor, True)])
        self.assertTrue(self.app.capture_paused.is_set())
        self.assertFalse(self.app.frames)
        self.assertIn("今日收工", self.app.browse_prompt.context)
        self.assertEqual(len(self.app.ui.cards), 1)
        self.choose("finish", "看完这段，准备睡觉")
        self.assertIn("收尾切换", daily_note_path(self.app.settings.journal, datetime.fromtimestamp(self.now)).read_text(encoding="utf-8"))
        self.assertEqual(self.ledger.checkpoint(), frozen)
        self.assert_uncharged()

    def test_long_leisure_silent_and_context_follows_after_exit(self):
        start = self.now
        for elapsed in range(0, 65 * 60 + 1, 10):
            self.now = start + elapsed
            events = [Span(self.now - 10, self.now, GAME)] if elapsed else []
            active = Snapshot(self.now, [Span(start - 3600, start, WORK)], GAME, True, False, True, None,
                              leisure_events=events, leisure_since=start)
            self.app._observe(active)
        self.assertFalse(self.app.ui.cards)
        self.assertEqual(self.app.leisure_session.active_seconds, 65 * 60)
        self.now += 8 * 60
        self.app._observe(web_snapshot(self.now))
        self.assertIsNone(self.app.leisure_session)
        self.assertEqual(self.app.recent_leisure.last_seen_at, start + 65 * 60)
        self.assertIn("刚结束 VALORANT（约 65 分钟，8 分钟前结束）", self.app.ui.cards[0][1])
        self.assert_uncharged()

    def test_intentional_window_suppresses_work_recall_and_renews_once(self):
        self.app._observe(web_snapshot(self.now))
        self.choose("continue", "看完这期测评")
        first_until = self.now + 15 * 60
        self.assertEqual(self.ledger.checkpoint().intentional_until, first_until)
        self.assertIn("计划内刷网页至 22:15 · 区块", self.app.ui.status_text)
        self.assertEqual(self.app._browse_menu_text(), "计划内刷网页（至 22:15）")
        self.assertEqual(self.app.ui.gap_detail, "计划内刷网页 · 15:00")
        note = daily_note_path(self.app.settings.journal, datetime.fromtimestamp(self.now))
        self.assertIn("22:00 · 计划内刷网页 15 分钟", note.read_text(encoding="utf-8"))
        work = [Span(self.now - 600, self.now - 240, WORK)]
        self.now += 60
        self.app._observe(web_snapshot(self.now, work=work))
        self.assertEqual(len(self.app.ui.cards), 1)
        self.assertIsNone(self.app.quiz)
        self.now = first_until
        self.app._observe(web_snapshot(self.now, work=work))
        self.assertIsNone(self.app.ui.gap)
        self.assertIn("上一轮计划内刷网页已到时间，此前写下：看完这期测评", self.app.browse_prompt.context)
        self.assertTrue(self.app.ui.cards[-1][1].startswith("上一轮计划内刷网页已到时间"))
        self.assertEqual(self.app.browse_renewals, 1)
        self.app._observe(web_snapshot(self.now + 1, work=work))
        self.assertEqual(len(self.app.ui.cards), 2)
        self.choose("continue", "只看完对比片段")
        self.assertEqual(self.app.ui.gap, ("计划内刷网页", (), "目标：只看完对比片段"))
        self.now += 15 * 60
        self.app._observe(Snapshot(self.now, [], WORK, True, True, True, None))
        self.assertEqual(len(self.app.ui.cards), 2)
        self.assertEqual(self.ledger.checkpoint().intentional_note, "")
        self.assert_uncharged()

    def test_continuous_work_ends_browse_plan_and_starts_settlement_in_same_poll(self):
        settings = self.app.settings
        self.app.settings = replace(settings, triggers=replace(settings.triggers, focus_seconds=300))
        self.app._save_manual_browse_plan(15, "看完这期", False)
        self.app.browse_renewals = 1
        start = self.now
        work = [Span(start - 600, start - 210, WORK)]

        for elapsed, current, active, since in (
            (0, WORK, True, 0), (119, WORK, True, 0), (120, PAGE, True, None),
            (121, WORK, True, 121), (240, WORK, False, None), (241, WORK, True, 241), (360, WORK, True, 241),
        ):
            with self.subTest(elapsed=elapsed):
                self.now = start + elapsed
                self.app._observe(Snapshot(self.now, work, current, active, False, True, None,
                                           distraction_is_web=current == PAGE))
                self.assertEqual(self.app.intentional_work_since, None if since is None else start + since)
                self.assertEqual(self.ledger.checkpoint().intentional_until, start + 900)
                self.assertIsNone(self.app.quiz)
                self.assert_uncharged()

        self.now = start + 361
        self.app._observe(Snapshot(self.now, work, WORK, True, True, True, None))
        state = self.ledger.checkpoint()
        self.assertEqual((state.intentional_until, state.intentional_note), (0, ""))
        self.assertEqual(self.app.browse_renewals, 0)
        self.assertIsNone(self.app.intentional_work_since)
        self.assertEqual(self.app.distraction_resume_at, self.now)
        self.assertEqual(self.app.ui.notices, [("刷网页提醒", "检测到已连续回到工作，已自动结束计划内刷网页。")])
        self.assertNotIn("计划内刷网页", self.app.ui.status_text)
        self.assertIsNone(self.app.ui.gap)
        self.assertEqual(tuple(self.ledger.db.execute("SELECT trigger_type, status FROM work").fetchone()),
                         ("focus", "pending"))
        self.assertEqual(self.app.quiz.raw_seconds, 300)

    def test_wrap_up_resets_work_timer_and_zero_disables_automatic_end(self):
        self.app._save_manual_browse_plan(15, "", False)
        self.app._observe(Snapshot(self.now, [], WORK, True, False, True, None))
        self.assertEqual(self.app.intentional_work_since, self.now)
        self.app._enter_wrap_up(notify=False)
        self.assertIsNone(self.app.intentional_work_since)
        self.now += 120
        self.app._observe(Snapshot(self.now, [], WORK, True, False, True, None))
        self.assertIsNone(self.app.intentional_work_since)
        self.app._resume_tracking()
        settings = self.app.settings
        self.app.settings = replace(settings, browse_guard=replace(settings.browse_guard, auto_end_work_seconds=0))
        for _ in range(2):
            self.now += 120
            self.app._observe(Snapshot(self.now, [], WORK, True, False, True, None))
        self.assertIsNone(self.app.intentional_work_since)
        self.assertGreater(self.ledger.checkpoint().intentional_until, self.now)

    def test_mute_persists_at_wrap_up_and_clears_at_day_boundary(self):
        self.app._enter_wrap_up(notify=False)
        self.app._observe(web_snapshot(self.now))
        self.choose("mute", "今晚到这里")
        self.assertEqual(self.ledger.checkpoint().browse_muted_until, datetime(2026, 12, 7, 4).timestamp())
        self.assertEqual(self.app._browse_menu_text(), "刷网页提醒（已免打扰）")
        self.now += 3600
        self.app._observe(web_snapshot(self.now))
        self.assertEqual(len(self.app.ui.cards), 1)
        self.app.tracker = None
        self.app._tick()
        self.app._save_manual_browse_plan(500, "读一篇文章", False)
        self.assertEqual(self.ledger.checkpoint().intentional_until, datetime(2026, 12, 7, 4).timestamp())
        self.assertEqual(self.app.ui.gap_detail, "计划内刷网页 · 300:00")
        note = daily_note_path(self.app.settings.journal, datetime.fromtimestamp(self.now))
        self.assertIn("23:00 · 计划内刷网页至 04:00", note.read_text(encoding="utf-8"))
        self.now = datetime(2026, 12, 7, 4).timestamp()
        self.app.polling = True
        self.app._tick()
        state = self.ledger.checkpoint()
        self.assertEqual((state.paused_until, state.browse_muted_until, state.intentional_until, state.intentional_note),
                         (0, 0, 0, ""))
        self.assertIsNone(self.app.ui.gap)
        self.assert_uncharged()

    def test_legacy_recall_keeps_priority_with_work_progress(self):
        recalls = []
        self.app._start_quiz = lambda quiz, frames: recalls.append(quiz)
        work = [Span(self.now - 600, self.now - 240, WORK)]
        self.app._observe(web_snapshot(self.now, stayed=90, work=work))
        self.assertFalse(self.app.ui.cards)
        self.assertEqual(recalls[0].title, main.RECALL_TITLE["distraction"])

    def test_leisure_cancels_pending_recall_and_late_browse_result(self):
        jobs = []
        self.app._background = lambda task, complete, failure: jobs.append((task, complete, failure))
        work = [Span(self.now - 600, self.now - 240, WORK)]
        self.app._observe(web_snapshot(self.now, work=work))
        self.assertIsNotNone(self.app.quiz)
        self.app._observe(Snapshot(self.now, work, GAME, True, False, True, None, leisure_since=self.now))
        self.assertIsNone(self.app.quiz)
        task, complete, _ = jobs.pop()
        complete(task())
        self.app._observe(web_snapshot(self.now))
        task, complete, _ = jobs.pop()
        self.app.windows.current_foreground = lambda browser: WindowRef(3, 3, GAME.app, GAME.title)
        complete(task())
        self.assertFalse(self.app.ui.cards)
        self.assertIsNone(self.app.browse_prompt)
        self.assert_uncharged()

    def test_finish_can_return_to_last_work_window(self):
        work = WindowRef(1, 1, WORK.app, WORK.title)
        distraction = WindowRef(2, 2, PAGE.app, PAGE.title, PAGE.browser)
        self.app.last_work_window = work
        self.app.last_distraction_window = distraction
        self.app.windows.is_valid = lambda reference: True
        switched = []

        def return_to_work(target, source):
            switched.append((target, source))
            return True

        self.app.windows.return_to_work = return_to_work
        self.app._observe(web_snapshot(self.now))
        self.assertTrue(self.app.ui.cards[0][5])
        self.choose("finish", "打开代码")
        self.assertEqual(switched, [(work, distraction)])
        self.assert_uncharged()

    def test_gap_poll_tracks_external_edits_and_clears_completed_or_removed_fillers(self):
        settings = self.app.settings.journal
        when = datetime.fromtimestamp(self.now)
        note = daily_note_path(settings, when)
        source = "## 今日待办\n- [ ] 🎯 主线任务\n  - [ ] 等构建\n- [ ] 发回执 #轻\n"
        note.write_text(source, encoding="utf-8")

        class Tracker:
            def poll(_, anchor, *, guard_only):
                return Snapshot(self.now, [], None, False, False, True, None)

        self.app.tracker = Tracker()
        self.app._poll()
        self.assertIsNone(self.app.ui.gap)
        waiting = source.replace("等构建", "等构建 #等待")
        note.write_text(waiting, encoding="utf-8")
        self.app._poll()
        self.assertEqual(self.app.ui.gap, ("主线任务", ("等构建",), "可填缝：发回执"))
        state = read_focus_state(settings, when)
        self.app._sync_gap_anchor(state, state.lightweight_todos[0])
        note.write_text("# 外部插入行\n" + source, encoding="utf-8")
        self.app._poll()
        self.assertEqual(self.app.ui.gap, ("主线任务", (), "填缝中：发回执"))
        for replacement in ("- [x] 发回执 #轻\n", "", "- [ ] 发回执\n"):
            note.write_text(source.replace("- [ ] 发回执 #轻\n", replacement), encoding="utf-8")
            self.app._poll()
            self.assertIsNone(self.app.active_filler)
            self.assertIsNone(self.app.ui.gap)
            note.write_text(source, encoding="utf-8")
            state = read_focus_state(settings, when)
            self.app._sync_gap_anchor(state, state.lightweight_todos[0])
        note.write_text(source + "- [ ] 发回执 #轻\n", encoding="utf-8")
        state = read_focus_state(settings, when)
        self.app._sync_gap_anchor(state, state.lightweight_todos[0])
        self.assertIsNotNone(self.app.active_filler)
        note.write_text(source, encoding="utf-8")
        self.app._poll()
        self.assertIsNone(self.app.active_filler)
        self.assertIsNone(self.app.ui.gap)
        self.assert_uncharged()

    def test_gap_anchor_hides_at_wrap_up_and_resets_at_note_day_boundary(self):
        settings = self.app.settings.journal
        source = "## 今日待办\n- [ ] 🎯 主线任务\n  - [ ] 等构建 #等待\n- [ ] 发回执 #轻\n"
        when = datetime.fromtimestamp(self.now)
        daily_note_path(settings, when).write_text(source, encoding="utf-8")
        state = read_focus_state(settings, when)
        self.app._sync_gap_anchor(state, state.lightweight_todos[0])
        self.assertIsNotNone(self.app.ui.gap)
        self.app._enter_wrap_up(notify=False)
        self.app._sync_gap_anchor()
        self.assertIsNone(self.app.ui.gap)
        self.app._resume_tracking()
        self.assertEqual(self.app.ui.gap[2], "填缝中：发回执")
        tomorrow = datetime(2026, 12, 7)
        daily_note_path(settings, tomorrow).write_text(source.replace("等构建 #等待", "等构建"), encoding="utf-8")
        self.now = tomorrow.timestamp()
        self.app.polling = True
        self.app._tick()
        self.assertIsNone(self.app.ui.gap)
        self.assertIsNone(self.app.active_filler)

    def test_anchor_priority_restores_waiting_and_filler_at_browse_expiry(self):
        settings = self.app.settings.journal
        when = datetime.fromtimestamp(self.now)
        daily_note_path(settings, when).write_text(
            "## 今日待办\n- [ ] 🎯 主线任务\n  - [ ] 等构建 #等待\n- [ ] 发回执 #轻\n", encoding="utf-8"
        )
        state = read_focus_state(settings, when)
        self.app._sync_gap_anchor(state, state.lightweight_todos[0])
        work_anchor = ("主线任务", ("等构建",), "填缝中：发回执")
        self.assertEqual(self.app.ui.gap, work_anchor)

        self.app._save_manual_browse_plan(15, "看完测评", False)
        self.assertEqual(self.app.ui.gap_detail, "计划内刷网页 · 15:00")
        self.assertTrue(self.app._start_exploration("查一个问题"))
        self.app._save_manual_browse_plan(15, "只看完对比片段", False)
        self.assertEqual(self.app.ui.gap[0], "查一个问题")
        self.app.polling = True
        self.now += 60
        self.app._tick()
        self.assertIn("限时探索：查一个问题（剩 09:00）", self.app.ui.gap_detail)

        self.app._finish_exploration(self.app.checkpoint.explore_started_at, return_window=False)
        self.assertEqual(self.app.ui.gap, ("计划内刷网页", (), "目标：只看完对比片段"))
        self.assertEqual(self.app.ui.gap_detail, "计划内刷网页 · 14:00")
        self.now += 14 * 60
        self.app._tick()
        self.assertEqual(self.app.ui.gap, work_anchor)
        self.app._observe(web_snapshot(self.now))
        self.assertIn("上一轮计划内刷网页已到时间", self.app.ui.cards[-1][1])
        self.assertEqual(self.app.ui.gap, work_anchor)

    def test_browse_countdown_survives_wrap_up_and_restarts_from_ledger(self):
        self.app._save_manual_browse_plan(15, "读两页", False)
        self.app._enter_wrap_up(notify=False)
        self.assertEqual(self.app.ui.gap_detail, "计划内刷网页 · 15:00")
        self.now += 28
        restarted = main.App(self.app.settings, self.ledger, monitoring=True, offline=True)
        restarted.polling = True
        self.assertTrue(restarted._is_paused())
        self.assertIsNone(restarted.ui.gap)
        restarted._tick()
        self.assertEqual(restarted.ui.gap, ("计划内刷网页", (), "目标：读两页"))
        self.assertEqual(restarted.ui.gap_detail, "计划内刷网页 · 14:32")
        self.now += 1
        restarted._tick()
        self.assertEqual(restarted.ui.gap_detail, "计划内刷网页 · 14:31")
        self.now = restarted.checkpoint.intentional_until
        restarted._tick()
        self.assertIsNone(restarted.ui.gap)

    def test_browse_and_recall_keep_primary_anchor_with_tiered_gaps(self):
        settings = self.app.settings.journal
        when = datetime.fromtimestamp(self.now)
        note = daily_note_path(settings, when)
        source = ("## 今日待办\n- [ ] 🎯 主线任务\n  - [ ] 等构建 #等待\n  - [ ] 核对日志\n"
                  "- [ ] 发回执 #轻\n- [ ] 改日程 #轻\n")
        note.write_text(source, encoding="utf-8")
        state = read_focus_state(settings, when)
        filler = state.lightweight_todos[1]
        self.app._sync_gap_anchor(state, filler)
        context = main._focus_context(state, filler)
        self.assertEqual(context["waiting_steps"], ["等构建"])
        self.assertEqual(context["actionable_steps"], ["核对日志"])
        self.assertEqual(context["lightweight_todos"], ["发回执", "改日程"])
        self.assertEqual(context["active_filler"], "改日程")
        self.app._observe(web_snapshot(self.now))
        question, _, todos, *_ = self.app.ui.cards[-1]
        self.assertEqual(todos[:2], ["🎯 主线任务 · 下一步：核对日志", "填缝中：改日程"])
        self.assertEqual(question["suggestions"], ["先做：核对日志", "填缝：改日程", "核对「主线任务」的进度"])
        self.assertEqual(self.app._recall_anchor("等构建", is_user_step=True), "🎯 主线任务 · 此刻可做：核对日志")
        note.write_text(source.replace("[ ] 核对日志", "[x] 核对日志"), encoding="utf-8")
        self.assertEqual(self.app._recall_anchor("", is_user_step=False), "🎯 主线任务 · 填缝中：改日程")
        state = read_focus_state(settings, when)
        self.app._sync_gap_anchor(state, state.lightweight_todos[1])
        self.assertEqual(self.app._recall_anchor("", is_user_step=False), "🎯 主线任务 · 可填缝：发回执")

if __name__ == "__main__":
    unittest.main()
