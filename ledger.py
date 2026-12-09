from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from pathlib import Path
import sqlite3
from time import time
from typing import TypedDict

from focus import QUADRANT_LABELS, Block, Goal, GoalSpan, logical_day, logical_day_start
from llm_client import Grade, Question


SCHEMA = """
CREATE TABLE IF NOT EXISTS work (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    raw_seconds REAL NOT NULL,
    deduction_seconds REAL NOT NULL,
    main_app TEXT NOT NULL,
    trace TEXT NOT NULL,
    questions TEXT NOT NULL DEFAULT '[]',
    answers TEXT NOT NULL DEFAULT '[]',
    score REAL,
    ratio REAL,
    credited_seconds REAL NOT NULL DEFAULT 0,
    reward_cents INTEGER NOT NULL DEFAULT 0,
    comment TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tracking (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    anchor REAL NOT NULL,
    deduction_seconds REAL NOT NULL DEFAULT 0,
    last_recall_at REAL NOT NULL DEFAULT 0,
    last_signal TEXT NOT NULL DEFAULT '',
    paused_until REAL NOT NULL DEFAULT 0,
    browse_muted_until REAL NOT NULL DEFAULT 0,
    intentional_until REAL NOT NULL DEFAULT 0,
    intentional_note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS redemptions (
    id INTEGER PRIMARY KEY,
    occurred_at REAL NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS focus_segments (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    duration_seconds REAL NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    quadrant TEXT NOT NULL DEFAULT '',
    concern TEXT NOT NULL DEFAULT '',
    budget_minutes INTEGER NOT NULL DEFAULT 0,
    overrun_count INTEGER NOT NULL DEFAULT 0,
    work_id INTEGER
);
CREATE INDEX IF NOT EXISTS focus_segments_end ON focus_segments(ended_at);
CREATE INDEX IF NOT EXISTS focus_segments_work ON focus_segments(work_id);
"""

TRACKING_COLUMNS = {
    "paused_until": "REAL NOT NULL DEFAULT 0",
    "browse_muted_until": "REAL NOT NULL DEFAULT 0",
    "intentional_until": "REAL NOT NULL DEFAULT 0",
    "intentional_note": "TEXT NOT NULL DEFAULT ''",
    "explore_started_at": "REAL NOT NULL DEFAULT 0",
    "explore_until": "REAL NOT NULL DEFAULT 0",
    "explore_title": "TEXT NOT NULL DEFAULT ''",
    "explore_budget_minutes": "INTEGER NOT NULL DEFAULT 0",
    "explore_overruns": "INTEGER NOT NULL DEFAULT 0",
    "explore_concern": "TEXT NOT NULL DEFAULT ''",
}
WORK_COLUMNS = {
    "focus_title": "TEXT NOT NULL DEFAULT ''",
    "quadrant": "TEXT NOT NULL DEFAULT ''",
    "concern": "TEXT NOT NULL DEFAULT ''",
    "budget_minutes": "INTEGER NOT NULL DEFAULT 0",
    "pseudo_work": "INTEGER NOT NULL DEFAULT 0",
    "original_status": "TEXT NOT NULL DEFAULT ''",
    "original_credited_seconds": "REAL NOT NULL DEFAULT 0",
    "original_reward_cents": "INTEGER NOT NULL DEFAULT 0",
    "goal_spans": "TEXT NOT NULL DEFAULT '[]'",
}
FLOW_LABELS = {
    **{name: QUADRANT_LABELS[name] for name in ("long_term", "urgent", "chore")},
    "unclassified": "未分类", "explore": "探索", "pseudo_work": "隐性伪工作",
}


class TimeFlowData(TypedDict):
    quadrants: dict[str, float]
    total_seconds: float
    explore_overruns: int
    quadrant_percentages: dict[str, float]


@dataclass(frozen=True)
class Checkpoint:
    anchor: float
    deduction: float
    last_recall_at: float
    last_signal: str
    paused_until: float = 0.0
    browse_muted_until: float = 0.0
    intentional_until: float = 0.0
    intentional_note: str = ""
    explore_started_at: float = 0.0
    explore_until: float = 0.0
    explore_title: str = ""
    explore_budget_minutes: int = 0
    explore_overruns: int = 0


@dataclass(frozen=True)
class Pending:
    id: int
    trace: list[dict[str, str | float]]
    questions: list[Question]
    answers: list[str]
    started_at: float
    ended_at: float
    raw_seconds: float
    goal: Goal = Goal()


def amount_text(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"


def local_stamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")


def serialize(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class Ledger:
    def __init__(self, path: Path, reward_per_hour: Decimal):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.reward_per_hour = reward_per_hour
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for table, required in (("tracking", TRACKING_COLUMNS), ("work", WORK_COLUMNS)):
                columns = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
                for name, declaration in required.items():
                    if name not in columns:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")

    def close(self) -> None:
        self.db.close()

    def checkpoint(self) -> Checkpoint:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO tracking (id, anchor) VALUES (1, ?)", (time(),))
            row = self.db.execute(
                "SELECT anchor, deduction_seconds, last_recall_at, last_signal, paused_until, "
                "browse_muted_until, intentional_until, intentional_note, explore_started_at, explore_until, "
                "explore_title, explore_budget_minutes, explore_overruns FROM tracking"
            ).fetchone()
        return Checkpoint(*row)

    def set_browse_state(self, muted_until: float, intentional_until: float, intentional_note: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE tracking SET browse_muted_until = ?, intentional_until = ?, intentional_note = ? WHERE id = 1",
                (muted_until, intentional_until, intentional_note),
            )

    def set_explore_state(self, started_at: float, until: float, title: str, budget_minutes: int,
                          overruns: int = 0) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO tracking (id, anchor) VALUES (1, ?)", (started_at,))
            self.db.execute(
                "UPDATE tracking SET explore_started_at = ?, explore_until = ?, explore_title = ?, "
                "explore_budget_minutes = ?, explore_overruns = ?, explore_concern = '' WHERE id = 1",
                (started_at, until, title, budget_minutes, overruns),
            )

    def clear_explore_state(self, ended_at: float | None = None, *, expected_start: float | None = None) -> bool:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM tracking WHERE id = 1 AND explore_started_at > 0").fetchone()
            if row is None or (expected_start is not None and row["explore_started_at"] != expected_start):
                return False
            start = row["explore_started_at"]
            if ended_at is not None and ended_at > start:
                self._insert_focus_segment("explore", start, ended_at, ended_at - start,
                                           Goal(row["explore_title"], "explore", row["explore_budget_minutes"]),
                                           row["explore_overruns"])
            self.db.execute(
                "UPDATE tracking SET explore_started_at = 0, explore_until = 0, explore_title = '', "
                "explore_budget_minutes = 0, explore_overruns = 0, explore_concern = '' WHERE id = 1"
            )
        return True

    def _insert_focus_segment(self, kind: str, started_at: float, ended_at: float, duration_seconds: float,
                              goal: Goal, overrun_count: int = 0, work_id: int | None = None) -> int:
        return self.db.execute(
            "INSERT INTO focus_segments (kind, started_at, ended_at, duration_seconds, title, quadrant, "
            "budget_minutes, overrun_count, work_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, started_at, ended_at, duration_seconds, goal.title, goal.quadrant,
             goal.budget_minutes or 0, overrun_count, work_id),
        ).lastrowid

    def record_focus_segment(self, kind: str, started_at: float, ended_at: float, duration_seconds: float | None = None,
                             *, title: str = "", quadrant: str = "", budget_minutes: int | None = None,
                             overrun_count: int = 0, work_id: int | None = None) -> int:
        goal = Goal(title, quadrant or ("explore" if kind == "explore" else ""), budget_minutes)
        with self.db:
            return self._insert_focus_segment(kind, started_at, ended_at,
                                              ended_at - started_at if duration_seconds is None else duration_seconds,
                                              goal, overrun_count, work_id)

    def explore_intervals(self, since_ts: float) -> list[tuple[float, float]]:
        return [(max(row[0], since_ts), row[1]) for row in self.db.execute(
            "SELECT started_at, ended_at FROM focus_segments WHERE kind = 'explore' AND ended_at > ? "
            "ORDER BY started_at", (since_ts,),
        )]

    def goal_spent_seconds(self, title: str, since_ts: float) -> float:
        return self.db.execute(
            """SELECT COALESCE(SUM(duration_seconds * (ended_at - MAX(started_at, ?)) /
                                (ended_at - started_at)), 0)
               FROM focus_segments WHERE kind = 'work' AND title = ? AND ended_at > ?
               AND ended_at > started_at""", (since_ts, title, since_ts),
        ).fetchone()[0]

    def remember_recall(self, fired_at: float, signal: str) -> None:
        with self.db:
            self.db.execute("UPDATE tracking SET last_recall_at = ?, last_signal = ? WHERE id = 1", (fired_at, signal))

    def advance_anchor(self, checkpoint: Checkpoint, new_anchor: float) -> None:
        with self.db:
            update = self.db.execute("UPDATE tracking SET anchor = ?, deduction_seconds = 0 "
                                     "WHERE id = 1 AND anchor = ?", (new_anchor, checkpoint.anchor))
            if update.rowcount != 1:
                raise ValueError("追踪起点已被其他操作更新")

    def set_pause(self, checkpoint: Checkpoint, paused_until: float, new_anchor: float) -> None:
        with self.db:
            update = self.db.execute(
                "UPDATE tracking SET anchor = ?, deduction_seconds = 0, paused_until = ? "
                "WHERE id = 1 AND anchor = ?",
                (new_anchor, paused_until, checkpoint.anchor),
            )
            if update.rowcount != 1:
                raise ValueError("追踪起点已被其他操作更新")

    def clear_pause(self, checkpoint: Checkpoint, new_anchor: float) -> None:
        with self.db:
            update = self.db.execute(
                "UPDATE tracking SET anchor = ?, deduction_seconds = 0, paused_until = 0 "
                "WHERE id = 1 AND anchor = ?",
                (new_anchor, checkpoint.anchor),
            )
            if update.rowcount != 1:
                raise ValueError("追踪起点已被其他操作更新")

    def pending_count(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM work WHERE status = 'pending'").fetchone()[0])

    def save_pending(self, block: Block, trigger: str, checkpoint: Checkpoint | None = None,
                     questions: list[Question] | None = None, answers: list[str] | None = None,
                     *, next_anchor: float | None = None, comment: str = "", goal: Goal = Goal(),
                     goal_spans: tuple[GoalSpan, ...] = ()) -> int:
        with self.db:
            if checkpoint:
                target_anchor = block.end if next_anchor is None else next_anchor
                update = self.db.execute("UPDATE tracking SET anchor = ?, deduction_seconds = 0 "
                                         "WHERE id = 1 AND anchor = ?", (target_anchor, checkpoint.anchor))
                if update.rowcount != 1:
                    raise ValueError("该工作区块已结算")
            result = self.db.execute(
                """INSERT INTO work (kind, trigger_type, status, started_at, ended_at, raw_seconds,
                   deduction_seconds, main_app, trace, questions, answers, comment,
                   focus_title, quadrant, budget_minutes, goal_spans)
                   VALUES ('settlement', ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (trigger, block.start, block.end, block.raw_seconds, checkpoint.deduction if checkpoint else 0,
                 block.main_app, serialize(block.trace), serialize(questions or []), serialize(answers or []), comment,
                 goal.title, goal.quadrant, goal.budget_minutes or 0,
                 serialize([(start, end, meta.title, meta.quadrant, meta.budget_minutes)
                            for start, end, meta in goal_spans or tuple(
                                (start, end, goal) for start, end in block.intervals
                            )])),
            )
        return result.lastrowid

    def pending(self, record_id: int) -> Pending:
        row = self.db.execute(
            "SELECT id, trace, questions, answers, started_at, ended_at, raw_seconds, "
            "focus_title, quadrant, budget_minutes "
            "FROM work WHERE id = ? AND status = 'pending'",
            (record_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"找不到待验证账目 #{record_id}")
        return Pending(row["id"], json.loads(row["trace"]), json.loads(row["questions"]), json.loads(row["answers"]),
                       row["started_at"], row["ended_at"], row["raw_seconds"],
                       Goal(row["focus_title"], row["quadrant"], row["budget_minutes"] or None))

    def pending_text(self) -> str:
        rows = self.db.execute("SELECT id, ended_at, raw_seconds, main_app, comment FROM work "
                               "WHERE status = 'pending' ORDER BY id DESC").fetchall()
        if not rows:
            return "没有待验证账目。"
        return "\n".join(f"#{row['id']}  {local_stamp(row['ended_at'])}  {row['main_app']}  "
                         f"{row['raw_seconds'] / 60:.2f} 分钟  {row['comment']}" for row in rows)

    def save_questions(self, record_id: int, questions: list[Question]) -> None:
        with self.db:
            result = self.db.execute("UPDATE work SET questions = ? WHERE id = ? AND status = 'pending' "
                                     "AND questions = '[]'", (serialize(questions), record_id))
            if result.rowcount != 1:
                raise ValueError("该待验证账目已在另一窗口处理")

    def save_answers(self, record_id: int, answers: list[str]) -> None:
        with self.db:
            result = self.db.execute("UPDATE work SET answers = ? WHERE id = ? AND status = 'pending' "
                                     "AND answers = '[]'", (serialize(answers), record_id))
            if result.rowcount != 1:
                raise ValueError("该待验证账目已在另一窗口处理")

    def save_error(self, record_id: int, message: str) -> None:
        with self.db:
            self.db.execute("UPDATE work SET comment = ? WHERE id = ? AND status = 'pending'", (message, record_id))

    def save_fallback(self, block: Block, trigger: str, ratio: float, checkpoint: Checkpoint,
                      *, next_anchor: float | None = None, comment: str = "", goal: Goal = Goal(),
                      goal_spans: tuple[GoalSpan, ...] = ()) -> tuple[int, float, int]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            target_anchor = block.end if next_anchor is None else next_anchor
            update = self.db.execute("UPDATE tracking SET anchor = ?, deduction_seconds = 0 "
                                     "WHERE id = 1 AND anchor = ?", (target_anchor, checkpoint.anchor))
            if update.rowcount != 1:
                raise ValueError("该工作区块已结算")
            spans = goal_spans or tuple((start, end, goal) for start, end in block.intervals)
            segments = self._work_segments(block.start, block.end, block.raw_seconds, goal, spans)
            raw = sum(seconds for _, _, seconds, meta in segments if meta.quadrant != "explore")
            status = "explore" if not raw and goal.quadrant == "explore" else "fallback"
            credited, cents = self._credit(raw, checkpoint.deduction, ratio)
            result = self.db.execute(
                """INSERT INTO work (kind, trigger_type, status, started_at, ended_at, raw_seconds,
                   deduction_seconds, main_app, trace, questions, answers, ratio, credited_seconds,
                   reward_cents, comment, focus_title, quadrant, budget_minutes)
                   VALUES ('settlement', ?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', ?, ?, ?, ?, ?, ?, ?)""",
                (trigger, status, block.start, block.end, raw, checkpoint.deduction,
                 block.main_app, serialize(block.trace), ratio, credited, cents, comment,
                 goal.title, goal.quadrant, goal.budget_minutes or 0),
            )
            for start, end, seconds, meta in segments:
                self._insert_focus_segment("explore" if meta.quadrant == "explore" else "work",
                                           start, end, seconds, meta, work_id=result.lastrowid)
        return result.lastrowid, credited, cents

    def _credit(self, raw: float, deduction: float, ratio: float) -> tuple[float, int]:
        credited = max(0.0, raw - deduction) * ratio
        cents = int((Decimal(str(credited)) * self.reward_per_hour / 36).quantize(Decimal(1), ROUND_HALF_UP))
        return credited, cents

    @staticmethod
    def _work_segments(started_at: float, ended_at: float, raw: float, goal: Goal,
                       spans: tuple[GoalSpan, ...]) -> list[tuple[float, float, float, Goal]]:
        if not spans:
            return [(started_at, ended_at, raw, goal)]
        return [(start, end, end - start, meta) for start, end, meta in spans]

    def settle(self, record_id: int, status: str, ratio: float, grade: Grade | None = None,
               *, comment: str | None = None, focus_title: str | None = None, quadrant: str | None = None,
               budget_minutes: int | None = None, pseudo_work: bool = False) -> tuple[float, int]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM work WHERE id = ? AND status = 'pending'",
                                  (record_id,)).fetchone()
            if row is None:
                raise ValueError(f"找不到待验证账目 #{record_id}")

            def override(meta: Goal) -> Goal:
                return Goal(meta.title if focus_title is None else focus_title,
                            meta.quadrant if quadrant is None else quadrant,
                            meta.budget_minutes if budget_minutes is None else budget_minutes)

            goal = override(Goal(row["focus_title"], row["quadrant"], row["budget_minutes"] or None))
            # Older goal spans have a legacy field before the final budget value.
            spans = tuple((start, end, override(Goal(title, category, metadata[-1])))
                          for start, end, title, category, *metadata in json.loads(row["goal_spans"]))
            segments = self._work_segments(row["started_at"], row["ended_at"], row["raw_seconds"], goal, spans)
            raw = sum(seconds for _, _, seconds, meta in segments if meta.quadrant != "explore")
            if not raw and goal.quadrant == "explore":
                status, pseudo_work = "explore", False
            original_credited, original_cents = self._credit(raw, row["deduction_seconds"], ratio)
            credited, cents = (0.0, 0) if pseudo_work else (original_credited, original_cents)
            final_comment = comment if comment is not None else (grade.comment if grade else "")
            self.db.execute(
                "UPDATE work SET status = ?, score = ?, ratio = ?, raw_seconds = ?, credited_seconds = ?, "
                "reward_cents = ?, comment = ?, focus_title = ?, quadrant = ?, budget_minutes = ?, "
                "pseudo_work = ?, original_status = ?, original_credited_seconds = ?, original_reward_cents = ?, "
                "goal_spans = '[]' WHERE id = ?",
                ("pseudo_work" if pseudo_work else status, grade.score if grade else None, ratio, raw, credited,
                 cents, final_comment, goal.title, goal.quadrant, goal.budget_minutes or 0, int(pseudo_work),
                 status if pseudo_work else "", original_credited if pseudo_work else 0, original_cents if pseudo_work else 0,
                 record_id),
            )
            kind = "pseudo_work" if pseudo_work else "work"
            for start, end, seconds, meta in segments:
                self._insert_focus_segment("explore" if meta.quadrant == "explore" else kind,
                                           start, end, seconds, meta, work_id=record_id)
        return credited, cents

    def pseudo_work_original(self, record_id: int) -> tuple[float, int]:
        row = self.db.execute("SELECT original_credited_seconds, original_reward_cents FROM work WHERE id = ?",
                              (record_id,)).fetchone()
        return row[0], row[1]

    def adjust_settlement(self, record_id: int, status: str, ratio: float, grade: Grade | None = None,
                          *, comment: str | None = None) -> tuple[float, int, int]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT raw_seconds, deduction_seconds FROM work WHERE id = ? AND kind = 'settlement' "
                "AND status NOT IN ('pending', 'explore')", (record_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"找不到已结算账目 #{record_id}")
            credited, cents = self._credit(row["raw_seconds"], row["deduction_seconds"], ratio)
            final_comment = comment if comment is not None else (grade.comment if grade is not None else None)
            self.db.execute(
                "UPDATE work SET status = ?, ratio = ?, credited_seconds = ?, reward_cents = ?, pseudo_work = 0, "
                "score = COALESCE(?, score), comment = COALESCE(?, comment) WHERE id = ?",
                (status, ratio, credited, cents, grade.score if grade is not None else None, final_comment, record_id),
            )
            self._restore_pseudo_segments(record_id)
            return credited, cents, self.balance()

    def _restore_pseudo_segments(self, record_id: int) -> None:
        self.db.execute("UPDATE focus_segments SET kind = 'work' WHERE work_id = ? AND kind = 'pseudo_work'", (record_id,))

    def restore_pseudo_work(self, record_id: int) -> tuple[float, int, int]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT pseudo_work, original_status, original_credited_seconds, original_reward_cents, "
                                  "credited_seconds, reward_cents FROM work WHERE id = ?", (record_id,)).fetchone()
            if row is None or not row["original_status"]:
                raise ValueError(f"找不到可恢复的伪工作账目 #{record_id}")
            if not row["pseudo_work"]:
                return row["credited_seconds"], row["reward_cents"], self.balance()
            credited, cents = row["original_credited_seconds"], row["original_reward_cents"]
            self.db.execute("UPDATE work SET status = ?, credited_seconds = ?, reward_cents = ?, pseudo_work = 0 "
                            "WHERE id = ?", (row["original_status"], credited, cents, record_id))
            self._restore_pseudo_segments(record_id)
            return credited, cents, self.balance()

    def settle_orphaned_pending(self, ratio: float, comment: str = "异常中断自动保底入账") -> list[tuple[int, float, int]]:
        settled = []
        rows = self.db.execute("SELECT id FROM work WHERE status = 'pending' ORDER BY id").fetchall()
        for row in rows:
            credited, cents = self.settle(row["id"], "fallback", ratio, comment=comment)
            settled.append((row["id"], credited, cents))
        return settled

    def record_recall(self, block: Block, checkpoint: Checkpoint, trigger: str, deduction: float,
                      questions: list[Question], answers: list[str], grade: Grade | None,
                      *, status: str | None = None, comment: str | None = None) -> None:
        final_status = status if status is not None else (grade.level if grade else "skipped")
        final_comment = comment if comment is not None else (grade.comment if grade else "")
        with self.db:
            update = self.db.execute("UPDATE tracking SET deduction_seconds = deduction_seconds + ? "
                                     "WHERE id = 1 AND anchor = ?", (deduction, checkpoint.anchor))
            if update.rowcount != 1:
                raise ValueError("拉回提问所属的区块已结算")
            self.db.execute(
                """INSERT INTO work (kind, trigger_type, status, started_at, ended_at, raw_seconds,
                   deduction_seconds, main_app, trace, questions, answers, score, comment)
                   VALUES ('recall', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (trigger, final_status, block.start, block.end, block.raw_seconds, deduction,
                 block.main_app, serialize(block.trace), serialize(questions), serialize(answers),
                 grade.score if grade else None, final_comment),
            )

    def balance(self) -> int:
        return self.db.execute("SELECT (SELECT COALESCE(SUM(reward_cents), 0) FROM work) - "
                               "(SELECT COALESCE(SUM(amount_cents), 0) FROM redemptions)").fetchone()[0]

    def _parse_cents(self, amount: str) -> int:
        try:
            value = Decimal(amount.strip())
            rounded = value.quantize(Decimal("0.01"))
        except InvalidOperation:
            raise ValueError("数量须为正数，最多两位小数") from None
        if not value.is_finite() or value <= 0 or rounded != value:
            raise ValueError("数量须为正数，最多两位小数")
        return int(value * 100)

    def redeem(self, amount: str, note: str, *, allow_overdraft: bool = False) -> int:
        cents = self._parse_cents(amount)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            balance = self.balance()
            if not allow_overdraft and cents > balance:
                raise ValueError(f"余额不足，可用 {amount_text(balance)}")
            self.db.execute("INSERT INTO redemptions (occurred_at, amount_cents, note) VALUES (?, ?, ?)",
                            (time(), cents, note.strip() or ("超刷补扣" if allow_overdraft else "手动兑换")))
        return balance - cents

    def add_bonus(self, amount: str, note: str) -> int:
        cents = self._parse_cents(amount)
        now = time()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            balance = self.balance()
            self.db.execute(
                """INSERT INTO work (kind, trigger_type, status, started_at, ended_at, raw_seconds,
                   deduction_seconds, main_app, trace, reward_cents, comment)
                   VALUES ('bonus', 'manual', 'passed', ?, ?, 0, 0, 'bonus', '[]', ?, ?)""",
                (now, now, cents, note.strip() or "日常奖励加分"),
            )
        return balance + cents

    def redemptions_text(self, unit: str, limit: int = 15) -> str:
        rows = self.db.execute(
            """SELECT occurred_at, -amount_cents AS delta_cents, note FROM redemptions
               UNION ALL
               SELECT ended_at AS occurred_at, reward_cents AS delta_cents, comment AS note
               FROM work WHERE kind = 'bonus' AND reward_cents > 0
               ORDER BY occurred_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        balance = self.balance()
        suffix = "（待专注补回）" if balance < 0 else ""
        header = f"当前余额  {amount_text(balance)} {unit}{suffix}"
        if not rows:
            return f"{header}\n\n还没有兑换、补扣或加分记录。"
        lines = []
        for row in rows:
            delta = row["delta_cents"]
            sign = "+" if delta > 0 else "-"
            lines.append(f"{local_stamp(row['occurred_at'])}  {sign}{amount_text(abs(delta))} {unit}  {row['note']}")
        return f"{header}\n\n最近 {len(rows)} 笔记录：\n" + "\n".join(lines)

    def time_flow_data(self, start_ts: float, end_ts: float) -> TimeFlowData:
        quadrants = dict.fromkeys(FLOW_LABELS, 0.0)
        overruns = 0
        rows = self.db.execute(
            """SELECT kind, quadrant, started_at, ended_at, duration_seconds, overrun_count
               FROM focus_segments WHERE ended_at > :start AND started_at < :end
               UNION ALL
               SELECT 'work', '', started_at, ended_at, raw_seconds, 0 FROM work AS w
               WHERE kind = 'settlement' AND status NOT IN ('pending', 'explore')
               AND ended_at > :start AND started_at < :end
               AND NOT EXISTS (SELECT 1 FROM focus_segments WHERE work_id = w.id)
               UNION ALL
               SELECT 'explore', 'explore', explore_started_at, :now,
                      :now - explore_started_at, explore_overruns
               FROM tracking WHERE explore_started_at > 0 AND explore_started_at < :end AND :now > :start""",
            {"start": start_ts, "end": end_ts, "now": time()},
        )
        for kind, quadrant, start, end, seconds, count in rows:
            overlap = min(end, end_ts) - max(start, start_ts)
            if overlap <= 0:
                continue
            category = (quadrant if quadrant in FLOW_LABELS and quadrant not in ("pseudo_work", "explore")
                        else "unclassified") if kind == "work" else kind
            duration = seconds * overlap / (end - start)
            quadrants[category] += duration
            if kind == "explore" and start_ts < end <= end_ts:
                overruns += count
        total = sum(quadrants.values())
        return TimeFlowData(
            quadrants=quadrants, total_seconds=total, explore_overruns=overruns,
            quadrant_percentages={key: seconds * 100 / total if total else 0.0 for key, seconds in quadrants.items()},
        )

    def _time_flow_lines(self, start_ts: float, end_ts: float, prefix: str) -> list[str]:
        data = self.time_flow_data(start_ts, end_ts)
        lines = [f"已记录 {data['total_seconds'] / 60:.1f} 分钟", ""]
        for key, label in FLOW_LABELS.items():
            minutes = data["quadrants"][key] / 60
            share = data["quadrant_percentages"][key]
            suffix = f" · 超时续期 {data['explore_overruns']} 次" if key == "explore" else ""
            lines.append(f"{prefix}{label} {minutes:.1f} 分钟（{share:.0f}%）{suffix}")
        return lines

    def time_flow_text(self, start_ts: float, end_ts: float) -> str:
        return "\n".join(("今日时间流向", *self._time_flow_lines(start_ts, end_ts, "")))

    def time_flow_markdown(self, start_ts: float, end_ts: float) -> str:
        return "\n".join(self._time_flow_lines(start_ts, end_ts, "- "))

    def stats(self, period: str, unit: str, *, day_start_hour: int = 4) -> str:
        today = logical_day(time(), day_start_hour)
        ranges = {"today": ("今日统计", today), "week": ("本周汇总", today - timedelta(days=today.weekday()))}
        lines = []
        for key in ranges if period == "all" else (period,):
            if key not in ranges:
                continue
            title, begin = ranges[key]
            start = logical_day_start(begin, day_start_hour)
            totals = self.db.execute(
                """SELECT COUNT(*), COALESCE(SUM(raw_seconds), 0), COALESCE(SUM(deduction_seconds), 0),
                   COALESCE(SUM(credited_seconds), 0), COALESCE(SUM(reward_cents), 0),
                   (SELECT COALESCE(SUM(amount_cents), 0) FROM redemptions WHERE occurred_at >= ?),
                   (SELECT COALESCE(SUM(reward_cents), 0) FROM work WHERE ended_at >= ? AND kind = 'bonus')
                   FROM work WHERE ended_at >= ? AND kind = 'settlement' AND status NOT IN ('pending', 'explore')""",
                (start, start, start),
            ).fetchone()
            bonus_part = f" · 日常加分 +{amount_text(totals[6])} {unit}" if totals[6] > 0 else ""
            lines.append(f"{title}  {totals[0]} 笔 · 原始 {totals[1] / 60:.2f} 分钟 · "
                         f"拉回扣减 {totals[2] / 60:.2f} 分钟 · 入账 {totals[3] / 60:.2f} 分钟\n"
                         f"专注奖励 {amount_text(totals[4])} {unit}{bonus_part} · 兑换/补扣 {amount_text(totals[5])} {unit}")
            if key == "today":
                end = logical_day_start(today + timedelta(days=1), day_start_hour)
                lines.append(self.time_flow_text(start, end))
        if period in {"all", "balance"}:
            balance = self.balance()
            suffix = "（待专注补回）" if balance < 0 else ""
            lines.append(f"可用余额  {amount_text(balance)} {unit}{suffix}")
        if period == "all":
            count = self.pending_count()
            if count > 0:
                lines.append(f"待验证  {count} 笔")
        return "\n".join(lines)
