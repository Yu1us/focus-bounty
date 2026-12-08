from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aw_tracker import Context, Span
from config import JournalSettings, ROOT, load_config
from focus import Block, Goal, build_block, parse_budget, subtract_intervals
from journal import (append_entry, append_todo, apply_focus_analysis, daily_note_path, read_focus_state,
                     toggle_todo_lightweight, update_todo_meta, upsert_time_flow_summary)
from ledger import Ledger, SCHEMA
from llm_client import FocusAnalysis, FocusContext, LLMClient, Question


EXAMPLE = ROOT / "config.example.json"
STAMP = datetime(2026, 12, 8, 12)
WORK = Context("Code.exe", "实验脚本", "work")
TRACE = [{"app": "chrome.exe", "title": "看看 GPT Pro 用不完", "url": "", "seconds": 480}]
QUESTION: Question = {"question": "这一段有意做了哪项短探索？", "focus": "工作目的", "answer_criteria": "说清实际内容"}


class GoalJournalTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.settings = JournalSettings(True, self.directory)
        self.note = daily_note_path(self.settings, STAMP)

    def test_config_ignores_legacy_concerns_file(self):
        raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.assertNotIn("concerns_file", raw["journal"])
        path = self.directory / "config.json"

        def load(**values):
            raw["journal"] = {"enabled": True, "directory": "Daily", **values}
            path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8-sig")
            return load_config(path).journal

        daily = self.directory / "Daily"
        self.assertEqual(load(), JournalSettings(True, daily))
        for legacy in ("长期关切.md", {"unused": True}):
            with self.subTest(legacy=legacy):
                self.assertEqual(load(concerns_file=legacy, flow_heading="### 时间去向"),
                                 JournalSettings(True, daily, flow_heading="### 时间去向"))

    def test_todo_meta_round_trip_normalizes_and_protects_external_edits(self):
        text = (
            "\ufeff## 今日待办\r\n- [ ] 🎯 实验脚本 #长远 @1.5h ^毕业论文\r\n"
            "  - 必要性：为消融实验准备\r\n  - [ ] 等设备 #等待\r\n"
            "- [ ] 修复回归 #紧急 @45m\r\n- [ ] 报销 #轻 #杂务 @15分钟\r\n"
            "- [ ] 看看 gpt pro 用不完 @10分 #探索\r\n"
            "- [ ] 保留 @0m、无效 @0m 和 #长远计划\r\n\r\n"
            "```md\r\n- [ ] 示例 #探索 @5m\r\n```\r\n## 其他\r\n原文\r\n"
        )
        self.note.write_bytes(text.encode())
        state = read_focus_state(self.settings, STAMP)
        self.assertEqual([item.quadrant for item in state.open_todos], ["long_term", "urgent", "chore", "explore", ""])
        self.assertEqual([item.budget_minutes for item in state.open_todos], [90, 45, 15, 10, None])
        self.assertEqual(state.current.goal, Goal("实验脚本", "long_term", 90))
        self.assertEqual(self.note.read_bytes(), text.encode())
        self.assertEqual(state.current.waiting_steps[0].text, "等设备")
        self.assertEqual(state.open_todos[-1].title, "保留 @0m、无效 @0m 和 #长远计划")
        self.assertTrue(state.open_todos[2].lightweight)
        toggle_todo_lightweight(self.settings, state.open_todos[2].line_index, STAMP, expected=state.open_todos[2])
        apply_focus_analysis(self.settings, verdict_label="现在做", reason="实验可运行", steps=("先跑样例",),
                             when=STAMP, expected=state.current)
        self.assertIsNone(update_todo_meta(self.settings, state.current.line_index, STAMP, expected=state.current,
                                           budget_minutes=30))
        updated = read_focus_state(self.settings, STAMP).current
        self.assertEqual(updated.goal, Goal("实验脚本", "long_term", 90))
        updated_bytes = self.note.read_bytes()
        self.assertIn("- [ ] 🎯 实验脚本 #长远 @90m\r\n".encode(), updated_bytes)
        self.assertIn("- [ ] 报销 #杂务 @15m\r\n".encode(), updated_bytes)
        update_todo_meta(self.settings, updated.line_index, STAMP, expected=updated, budget_minutes=None)
        append_todo(self.settings, "重跑样例 @1h #紧急 ^毕业论文 #轻", STAMP)
        final = self.note.read_bytes()
        self.assertTrue(final.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\n", final.replace(b"\r\n", b""))
        for preserved in ("  - [ ] 等设备 #等待", "- [ ] 重跑样例 #紧急 @60m #轻",
                          "- [ ] 🎯 实验脚本 #长远\r\n", "```md\r\n- [ ] 示例 #探索 @5m\r\n```\r\n## 其他"):
            self.assertIn(preserved.encode(), final)
        for raw, expected in (("1.50h", 90), ("00090m", 90), ("45分钟", 45), ("0.333h", None), ("0.0001h", None)):
            self.assertEqual(parse_budget(raw), expected)

    def test_time_flow_upsert_preserves_neighbouring_sections_and_is_idempotent(self):
        self.settings = replace(self.settings, flow_heading="## 今日流向")
        self.note.write_bytes(
            "\ufeff# 日记\r\n```md\r\n## 今日流向\r\n示例\r\n```\r\n"
            "## 今日流向\r\n\r\n旧汇总\r\n### 子节\r\n旧细节\r\n\r\n## 备注\r\n- 保留原文".encode()
        )
        upsert_time_flow_summary(self.settings, "新汇总\n- 长远 45 分钟", STAMP)
        expected = (
            "\ufeff# 日记\r\n```md\r\n## 今日流向\r\n示例\r\n```\r\n"
            "## 今日流向\r\n\r\n新汇总\r\n- 长远 45 分钟\r\n\r\n## 备注\r\n- 保留原文"
        ).encode()
        self.assertEqual(self.note.read_bytes(), expected)
        upsert_time_flow_summary(self.settings, "新汇总\n- 长远 45 分钟", STAMP)
        self.assertEqual(self.note.read_bytes(), expected)
        self.note.write_bytes(b"# Diary\r\n")
        upsert_time_flow_summary(self.settings, "- New", STAMP)
        self.assertEqual(self.note.read_bytes(), "# Diary\r\n\r\n## 今日流向\r\n\r\n- New\r\n".encode())
        self.note.write_bytes(b"\xef\xbb\xbf")
        upsert_time_flow_summary(self.settings, "", STAMP)
        empty = self.note.read_bytes()
        upsert_time_flow_summary(self.settings, "", STAMP)
        self.assertEqual(self.note.read_bytes(), empty)
        append_entry(self.settings, kind="专注复盘", trace=[], questions=[], answers=[], grade=None,
                     ended_at=STAMP.timestamp(), goal_attribution=Goal("实验脚本", "long_term", 45).description(52))
        self.assertIn("- **目标归属**：长远 · 已投入 52 / 45 分钟", self.note.read_text(encoding="utf-8"))


class GoalLedgerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite3"
        self.start = STAMP.replace(hour=4).timestamp()

    def test_subtract_intervals_overlapping_nested_touching_and_total(self):
        spans = [Span(10, 30, WORK), Span(35, 50, WORK), Span(55, 60, WORK)]
        cuts = [(40, 45), (15, 19), (0, 12), (16, 18), (19, 35), (45, 49),
                (52, 54), (55, 60), (61, 70), (38, 38), (39, 38)]
        self.assertEqual(subtract_intervals(spans, cuts), [
            Span(12, 15, WORK), Span(35, 40, WORK), Span(49, 50, WORK),
        ])
        self.assertEqual(subtract_intervals(spans, []), spans)
        self.assertEqual(subtract_intervals(spans, [(10, 60)]), [])
        self.assertEqual(subtract_intervals(spans, [(-3, 10), (60, 80)]), spans)

    def test_migration_persistent_exploration_and_legacy_flow(self):
        start = self.start
        with closing(sqlite3.connect(self.path)) as legacy, legacy:
            legacy.executescript(SCHEMA.split("CREATE TABLE IF NOT EXISTS focus_segments")[0])
            legacy.execute("INSERT INTO tracking (id, anchor) VALUES (1, ?)", (start,))
            legacy.execute(
                "INSERT INTO work (kind,trigger_type,status,started_at,ended_at,raw_seconds,deduction_seconds,main_app,trace,"
                "credited_seconds,reward_cents) VALUES ('settlement','manual','passed',?,?,60,0,'app','[]',60,10)",
                (start, start + 60),
            )
        with closing(Ledger(self.path, Decimal(6))) as ledger:
            self.assertEqual(ledger.checkpoint().explore_started_at, 0)
            self.assertEqual(ledger.balance(), 10)
            self.assertEqual(ledger.time_flow_data(start, start + 300)["quadrants"]["unclassified"], 60)
            self.assertEqual(ledger.db.execute("SELECT quadrant, pseudo_work FROM work").fetchone()[:], ("", 0))
            ledger.set_explore_state(start + 80, start + 680, "限时看看", 10, 2)
            self.assertEqual(ledger.db.execute("SELECT explore_concern FROM tracking").fetchone()[0], "")
            with ledger.db:
                ledger.db.execute("UPDATE tracking SET explore_concern = '旧归属' WHERE id = 1")
        with closing(Ledger(self.path, Decimal(6))) as ledger:
            state = ledger.checkpoint()
            self.assertEqual((state.anchor, state.explore_started_at, state.explore_until, state.explore_title,
                              state.explore_budget_minutes, state.explore_overruns),
                             (start, start + 80, start + 680, "限时看看", 10, 2))
            self.assertTrue(ledger.clear_explore_state(start + 190, expected_start=start + 80))
            self.assertFalse(ledger.clear_explore_state(start + 400, expected_start=start + 80))
            self.assertEqual(ledger.explore_intervals(start + 100), [(start + 100, start + 190)])
            self.assertEqual(ledger.checkpoint().explore_until, 0)
            flow = ledger.time_flow_data(start, start + 190)
            self.assertEqual(flow["quadrants"]["explore"], 110)
            self.assertEqual(flow["explore_overruns"], 2)

    def test_settles_legacy_pending_spans_and_ignores_legacy_grouping(self):
        start = self.start
        goal = Goal("完成实验", "long_term", 45)
        with closing(Ledger(self.path, Decimal(6))) as ledger:
            historical = ledger.record_focus_segment("work", start - 60, start, title="实验准备", quadrant="long_term")
            record = ledger.save_pending(Block(start, start + 180, 180, "app", []), "focus", goal=goal)
            spans = [[start, start + 60, goal.title, goal.quadrant, "旧归属", goal.budget_minutes],
                     [start + 60, start + 180, "修复回归", "urgent", "旧归属", 15]]
            with ledger.db:
                ledger.db.execute("UPDATE focus_segments SET concern = '旧归属' WHERE id = ?", (historical,))
                ledger.db.execute("UPDATE work SET concern = '旧归属', goal_spans = ? WHERE id = ?",
                                  (json.dumps(spans), record))

        with closing(Ledger(self.path, Decimal(6))) as ledger:
            self.assertEqual(ledger.pending(record).goal, goal)
            self.assertEqual(ledger.settle(record, "passed", 1), (180, 30))
            segments = ledger.db.execute("SELECT title, budget_minutes, concern FROM focus_segments ORDER BY id")
            self.assertEqual([tuple(row) for row in segments],
                             [("实验准备", 0, "旧归属"), ("完成实验", 45, ""), ("修复回归", 15, "")])
            self.assertEqual(ledger.db.execute("SELECT concern FROM work WHERE id = ?", (record,)).fetchone()[0], "旧归属")
            flow = ledger.time_flow_data(start - 60, start + 180)
            self.assertEqual((flow["quadrants"]["long_term"], flow["quadrants"]["urgent"]), (120, 120))
            self.assertNotIn("concerns", flow)
            self.assertNotIn("concern_percentages", flow)
            summary = ledger.time_flow_markdown(start - 60, start + 180)
            self.assertIn("- 长远 2.0 分钟（50%）", summary)
            self.assertNotIn("长期关切", summary)
            self.assertNotIn("旧归属", summary)

    def test_pseudo_restore_exact_spans_percentages_and_zero_exploration_reward(self):
        start = self.start
        with closing(Ledger(self.path, Decimal(6))) as ledger:
            goal = Goal("完成实验", "long_term", 45)
            work = build_block([Span(start, start + 120, WORK), Span(start + 300, start + 420, WORK)])
            record = ledger.save_pending(work, "focus", goal=goal)
            other = ledger.save_pending(Block(start + 420, start + 480, 60, "app", []), "focus")
            ledger.settle(other, "passed", 1, focus_title="报销", quadrant="chore", budget_minutes=15)
            exploration = ledger.save_pending(Block(start + 120, start + 300, 180, "app", []), "focus")
            self.assertEqual(ledger.settle(exploration, "passed", 1, focus_title="短探", quadrant="explore"), (0, 0))
            self.assertEqual(ledger.goal_spent_seconds("短探", start), 0)
            self.assertEqual(ledger.settle(record, "partial", 0.5, pseudo_work=True), (0, 0))
            self.assertEqual(ledger.pseudo_work_original(record), (120, 20))
            self.assertEqual(ledger.balance(), 10)
            self.assertEqual(ledger.goal_spent_seconds(goal.title, start), 0)
            pseudo = ledger.time_flow_data(start + 100, start + 360)
            self.assertEqual(pseudo["quadrants"]["pseudo_work"], 80)
            self.assertEqual(ledger.pending_count(), 0)

            def appeal(_worker):
                with closing(Ledger(self.path, Decimal(6))) as connection:
                    return connection.restore_pseudo_work(record)

            with ThreadPoolExecutor(max_workers=2) as executor:
                self.assertEqual(list(executor.map(appeal, range(2))), [(120, 20, 30), (120, 20, 30)])
            self.assertEqual(ledger.goal_spent_seconds(goal.title, start + 100), 140)
            self.assertEqual(ledger.db.execute("SELECT status, pseudo_work FROM work WHERE id=?", (record,)).fetchone()[:],
                             ("partial", 0))
            self.assertEqual(ledger.db.execute("SELECT DISTINCT kind FROM focus_segments WHERE work_id=?", (record,))
                             .fetchone()[0], "work")
            flow = ledger.time_flow_data(start, start + 480)
            self.assertEqual(flow["total_seconds"], 480)
            self.assertEqual(flow["quadrants"]["long_term"], 240)
            self.assertEqual(flow["quadrant_percentages"]["long_term"], 50)
            self.assertIn("- 探索 3.0 分钟", ledger.time_flow_markdown(start, start + 480))
            with patch("ledger.time", return_value=start + 480):
                self.assertIn("今日时间流向", ledger.stats("today", "积分"))


class GoalModelTests(unittest.TestCase):
    def setUp(self):
        config = load_config(EXAMPLE)
        self.settings = replace(config.llm, api_key="test-key")
        self.scoring = config.scoring

    def test_align_analyze_and_online_offline_review(self):
        reply = {"verdict": "defer", "reason": "留十分钟短试", "steps": ["记录一个实际发现"],
                 "suggested_quadrant": "explore", "suggested_budget_minutes": 10}
        prompts = []
        replies = [
            reply, {"questions": [QUESTION]},
            {"score": 91, "level": "passed", "comment": "说清了实际内容", "goal_status": "drifted",
             "pseudo_work": True, "pseudo_work_reason": "大部分时间都在讨论如何用完账号额度"},
        ]

        def respond(request, *, timeout):
            messages = json.loads(request.data)["messages"]
            prompts.append((messages[0]["content"], messages[-1]["content"]))
            return BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(replies.pop(0))}}]}).encode())

        focus: FocusContext = {"title": "完成实验脚本", "necessity": "", "next_step": "核对 baseline", "remaining_steps": [],
                               "quadrant": "long_term", "budget_minutes": 45, "spent_minutes": 52}
        client = LLMClient(self.settings)
        with patch("llm_client.urlopen", new=respond):
            analysis = client.analyze_focus("看看 GPT Pro 用不完", [], [], local_time="12:00",
                                            quadrant="chore", budget_minutes=30)
            self.assertEqual(analysis, FocusAnalysis("defer", reply["reason"], tuple(reply["steps"]), "explore", 10))
            self.assertEqual(client.generate(TRACE, (), False, focus=focus), [QUESTION])
            grade = client.grade([QUESTION], ["主要在用额度"], self.scoring, trace=TRACE, focus=focus)
        self.assertTrue(grade.pseudo_work)
        self.assertEqual((grade.level, grade.goal_status), ("passed", "drifted"))
        self.assertIn("额度", grade.pseudo_work_reason)
        for system, user in prompts:
            for removed in ("长期关切", "关联关切", "concern"):
                self.assertNotIn(removed, system + user)
        self.assertEqual(json.loads(prompts[0][1])["现有目标归属"], {"quadrant": "chore", "budget_minutes": 30})
        self.assertIn('"spent_minutes": 52', prompts[1][1])
        self.assertIn("有意短探", prompts[1][1])
        self.assertIn("另一项真实正经工作", prompts[2][1])
        offline = LLMClient(self.settings, offline=True)
        self.assertEqual(offline.analyze_focus("看看 GPT Pro 用不完", [], [], local_time="12:00").suggested_quadrant,
                         "explore")
        self.assertIn("收尾", offline.generate(TRACE, (), False, focus=focus)[0]["question"])
        self.assertFalse(offline.grade([QUESTION], ["进行真实测试"], self.scoring, focus=focus).pseudo_work)

    def test_pseudo_work_requires_flag_reason_and_non_recall(self):
        client = LLMClient(self.settings)
        base = {"score": 90, "level": "passed", "comment": "核对了另一个项目的结果"}
        for fields, recall in (
            ({"goal_status": "drifted", "pseudo_work": False}, False),
            ({"pseudo_work": "true", "pseudo_work_reason": "讨论额度"}, False),
            ({"pseudo_work": True}, False),
            ({"goal_status": "step_done", "pseudo_work": True, "pseudo_work_reason": "讨论额度"}, False),
            ({"pseudo_work": True, "pseudo_work_reason": "讨论额度"}, True),
        ):
            with self.subTest(fields=fields, recall=recall), patch.object(client, "_request", return_value=base | fields):
                grade = client.grade([QUESTION], ["修好另一个项目"], self.scoring, trace=TRACE, recall=recall)
                self.assertEqual(grade.level, "passed")
                self.assertFalse(grade.pseudo_work)
                self.assertEqual(grade.pseudo_work_reason, "")
