from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from pathlib import Path
import sqlite3
from time import time

from focus import Block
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
"""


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


@dataclass(frozen=True)
class Pending:
    id: int
    trace: list[dict[str, str | float]]
    questions: list[Question]
    answers: list[str]
    started_at: float
    ended_at: float
    raw_seconds: float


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
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(tracking)")}
            for name, declaration in (
                ("paused_until", "REAL NOT NULL DEFAULT 0"),
                ("browse_muted_until", "REAL NOT NULL DEFAULT 0"),
                ("intentional_until", "REAL NOT NULL DEFAULT 0"),
                ("intentional_note", "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE tracking ADD COLUMN {name} {declaration}")

    def close(self) -> None:
        self.db.close()

    def checkpoint(self) -> Checkpoint:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO tracking (id, anchor) VALUES (1, ?)", (time(),))
            row = self.db.execute(
                "SELECT anchor, deduction_seconds, last_recall_at, last_signal, paused_until, "
                "browse_muted_until, intentional_until, intentional_note FROM tracking"
            ).fetchone()
        return Checkpoint(*row)

    def set_browse_state(self, muted_until: float, intentional_until: float, intentional_note: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE tracking SET browse_muted_until = ?, intentional_until = ?, intentional_note = ? WHERE id = 1",
                (muted_until, intentional_until, intentional_note),
            )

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
                     *, next_anchor: float | None = None, comment: str = "") -> int:
        with self.db:
            if checkpoint:
                target_anchor = block.end if next_anchor is None else next_anchor
                update = self.db.execute("UPDATE tracking SET anchor = ?, deduction_seconds = 0 "
                                         "WHERE id = 1 AND anchor = ?", (target_anchor, checkpoint.anchor))
                if update.rowcount != 1:
                    raise ValueError("该工作区块已结算")
            result = self.db.execute(
                """INSERT INTO work (kind, trigger_type, status, started_at, ended_at, raw_seconds,
                   deduction_seconds, main_app, trace, questions, answers, comment)
                   VALUES ('settlement', ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (trigger, block.start, block.end, block.raw_seconds, checkpoint.deduction if checkpoint else 0,
                 block.main_app, serialize(block.trace), serialize(questions or []), serialize(answers or []), comment),
            )
        return result.lastrowid

    def pending(self, record_id: int) -> Pending:
        row = self.db.execute(
            "SELECT id, trace, questions, answers, started_at, ended_at, raw_seconds "
            "FROM work WHERE id = ? AND status = 'pending'",
            (record_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"找不到待验证账目 #{record_id}")
        return Pending(row["id"], json.loads(row["trace"]), json.loads(row["questions"]), json.loads(row["answers"]),
                       row["started_at"], row["ended_at"], row["raw_seconds"])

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
                      *, next_anchor: float | None = None, comment: str = "") -> tuple[int, float, int]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            target_anchor = block.end if next_anchor is None else next_anchor
            update = self.db.execute("UPDATE tracking SET anchor = ?, deduction_seconds = 0 "
                                     "WHERE id = 1 AND anchor = ?", (target_anchor, checkpoint.anchor))
            if update.rowcount != 1:
                raise ValueError("该工作区块已结算")
            credited = max(0.0, block.raw_seconds - checkpoint.deduction) * ratio
            cents = int((Decimal(str(credited)) * self.reward_per_hour / 36).quantize(Decimal(1), ROUND_HALF_UP))
            result = self.db.execute(
                """INSERT INTO work (kind, trigger_type, status, started_at, ended_at, raw_seconds,
                   deduction_seconds, main_app, trace, questions, answers, ratio, credited_seconds,
                   reward_cents, comment)
                   VALUES ('settlement', ?, 'fallback', ?, ?, ?, ?, ?, ?, '[]', '[]', ?, ?, ?, ?)""",
                (trigger, block.start, block.end, block.raw_seconds, checkpoint.deduction,
                 block.main_app, serialize(block.trace), ratio, credited, cents, comment),
            )
        return result.lastrowid, credited, cents

    def settle(self, record_id: int, status: str, ratio: float, grade: Grade | None = None,
               *, comment: str | None = None) -> tuple[float, int]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT raw_seconds, deduction_seconds FROM work WHERE id = ? AND status = 'pending'",
                                  (record_id,)).fetchone()
            if row is None:
                raise ValueError(f"找不到待验证账目 #{record_id}")
            credited = max(0, row["raw_seconds"] - row["deduction_seconds"]) * ratio
            cents = int((Decimal(str(credited)) * self.reward_per_hour / 36).quantize(Decimal(1), ROUND_HALF_UP))
            final_comment = comment if comment is not None else (grade.comment if grade else "")
            self.db.execute("UPDATE work SET status = ?, score = ?, ratio = ?, credited_seconds = ?, "
                            "reward_cents = ?, comment = ? WHERE id = ?",
                            (status, grade.score if grade else None, ratio, credited, cents,
                             final_comment, record_id))
        return credited, cents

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

    def stats(self, period: str, unit: str) -> str:
        today = date.today()
        ranges = {"today": ("今日统计", today), "week": ("本周汇总", today - timedelta(days=today.weekday()))}
        lines = []
        for key in ranges if period == "all" else (period,):
            if key not in ranges:
                continue
            title, begin = ranges[key]
            start = datetime.combine(begin, wall_time.min).timestamp()
            totals = self.db.execute(
                """SELECT COUNT(*), COALESCE(SUM(raw_seconds), 0), COALESCE(SUM(deduction_seconds), 0),
                   COALESCE(SUM(credited_seconds), 0), COALESCE(SUM(reward_cents), 0),
                   (SELECT COALESCE(SUM(amount_cents), 0) FROM redemptions WHERE occurred_at >= ?),
                   (SELECT COALESCE(SUM(reward_cents), 0) FROM work WHERE ended_at >= ? AND kind = 'bonus')
                   FROM work WHERE ended_at >= ? AND kind = 'settlement' AND status != 'pending'""",
                (start, start, start),
            ).fetchone()
            bonus_part = f" · 日常加分 +{amount_text(totals[6])} {unit}" if totals[6] > 0 else ""
            lines.append(f"{title}  {totals[0]} 笔 · 原始 {totals[1] / 60:.2f} 分钟 · "
                         f"拉回扣减 {totals[2] / 60:.2f} 分钟 · 入账 {totals[3] / 60:.2f} 分钟\n"
                         f"专注奖励 {amount_text(totals[4])} {unit}{bonus_part} · 兑换/补扣 {amount_text(totals[5])} {unit}")
        if period in {"all", "balance"}:
            balance = self.balance()
            suffix = "（待专注补回）" if balance < 0 else ""
            lines.append(f"可用余额  {amount_text(balance)} {unit}{suffix}")
        if period == "all":
            count = self.pending_count()
            if count > 0:
                lines.append(f"待验证  {count} 笔")
        return "\n".join(lines)
