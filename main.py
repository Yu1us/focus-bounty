import argparse
from collections import deque
from collections.abc import Callable
from ctypes import WinDLL, get_last_error, wintypes
from dataclasses import dataclass, field, replace
from decimal import Decimal, ROUND_HALF_UP
from hashlib import blake2s
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
from queue import Queue
import re
import signal
import sqlite3
import sys
from threading import Event, Thread
from time import monotonic, time
import tkinter as tk
from typing import TypeVar

from aw_tracker import AWError, AWTracker, Context, Snapshot, Span
from config import BonusPreset, DEFAULT_CONFIG, RewardPreset, Settings, load_config
from focus import Block, build_block, logical_day, logical_day_start, recall_penalty, split_by_day
from journal import append_entry as append_journal_entry, daily_note_path
from ledger import Ledger, amount_text
from llm_client import Grade, LLMClient, LLMError, Question
from screen_capture import ScreenCapture, demo_frame, enable_dpi_awareness, native
from ui_popup import Desktop


log = logging.getLogger("work-ledger")
T = TypeVar("T")
RECALL_TITLE = {"afk_return": "回到任务 · AFK 返回", "distraction": "回到任务 · 娱乐停留"}
RESULT = {"passed": "通过", "partial": "部分通过", "failed": "未通过", "skipped": "已跳过", "fallback": "保底"}


@dataclass(frozen=True)
class Recall:
    trigger: str
    block: Block


@dataclass
class Quiz:
    title: str
    trace: list[dict[str, str | float]]
    record_id: int | None = None
    recall: Recall | None = None
    questions: list[Question] = field(default_factory=list)
    answers: list[str] = field(default_factory=list)
    show_loading: bool = False
    started_at: float | None = None
    ended_at: float | None = None
    raw_seconds: float | None = None


class App:
    def __init__(self, settings: Settings, ledger: Ledger, *, monitoring: bool, offline: bool = False):
        enable_dpi_awareness()
        self.settings = settings
        self.ledger = ledger
        self.ui = Desktop()
        self.llm = LLMClient(settings.llm, offline=offline)
        self.monitoring = monitoring
        self.tracker = AWTracker(settings) if monitoring else None
        self.capture = ScreenCapture(settings.capture) if monitoring and settings.capture.enabled else None
        self.checkpoint = ledger.checkpoint() if monitoring else None
        self.actions: Queue[Callable[[], None]] = Queue()
        self.capture_paused = Event()
        self.quit = False
        self.polling = False
        self.manual = False
        self.next_poll = 0.0
        self.next_capture = 0.0
        self.frames: deque[tuple[float, bytes]] = deque(maxlen=4)
        self.deferred_notices: list[tuple[str, str]] = []
        self.latest: Snapshot | None = None
        self.aw_problem = ""
        self.quiz: Quiz | None = None
        self.exit_code = 0
        self.timer: str | None = None

    def _background(self, task: Callable[[], T], complete: Callable[[T], None],
                    failure: Callable[[Exception], None]) -> None:
        def run():
            try:
                result = task()
            except Exception as exc:
                self.actions.put(lambda error=exc: failure(error))
                return
            self.actions.put(lambda: complete(result))

        Thread(target=run, daemon=True).start()

    def run(self) -> int:
        if self.monitoring:
            unit = self.settings.reward_unit
            quick_presets = [
                (f"{preset.name}（{preset.cost:g} {unit}）", lambda p=preset: self._quick_redeem(p))
                for preset in self.settings.reward_presets
            ]
            quick_bonuses = [
                (f"{preset.name}（+{preset.amount:g} {unit}）", lambda p=preset: self._quick_bonus(p))
                for preset in self.settings.bonus_presets
            ]
            menu_items = [
                ("立即结算", self._manual_settlement),
                *([("打开今日日记", self._open_journal)] if self.settings.journal.enabled else []),
                None,
                ("日常奖励加分...", self._bonus),
                *([("快捷加分", quick_bonuses)] if quick_bonuses else []),
                ("兑换奖励...", self._redeem),
                *([("快捷兑换", quick_presets)] if quick_presets else []),
                ("PC 外超刷补扣...", self._deduct),
                ("账本变动记录", lambda: self.ui.info("账本变动记录", self.ledger.redemptions_text(unit))),
                None,
                ("今日统计", lambda: self.ui.info("今日统计", self.ledger.stats("today", unit))),
                ("本周汇总", lambda: self.ui.info("本周汇总", self.ledger.stats("week", unit))),
                ("当前可用奖励余额", lambda: self.ui.info("奖励余额", self.ledger.stats("balance", unit))),
                None,
                ("待验证账目", lambda: self.ui.info("待验证账目", self.ledger.pending_text())),
                ("补测账目", self._ask_retry),
                ("保底入账", self._ask_fallback),
                None,
                ("退出", self.stop),
            ]
            self.ui.start_tray(menu_items, self.actions.put)
            log.info("托盘已启动，正在连接 ActivityWatch")
        previous = signal.signal(signal.SIGINT, lambda signum, frame: self.actions.put(self.stop))
        self.timer = self.ui.root.after(0, self._tick)
        try:
            self.ui.root.mainloop()
        finally:
            self.capture_paused.set()
            self.frames.clear()
            if self.timer is not None:
                self.ui.root.after_cancel(self.timer)
            signal.signal(signal.SIGINT, previous)
            self.ui.stop()
        return self.exit_code

    def stop(self) -> None:
        self.quit = True
        self.capture_paused.set()
        self.frames.clear()
        self.ui.root.quit()

    def _tick(self) -> None:
        self.timer = None
        while not self.actions.empty() and not self.quit:
            try:
                self.actions.get_nowait()()
            except (ValueError, sqlite3.Error) as exc:
                self.ui.notify("账本操作未完成", str(exc))
                if self.manual:
                    self.manual = False
                    self.ui.close_quiz_window()
                if self.quiz:
                    self._finish_quiz(error=True)
        if self.quit:
            return
        if self.monitoring and not self.polling and monotonic() >= self.next_poll:
            self._poll()
        self.timer = self.ui.root.after(125, self._tick)

    def _poll(self) -> None:
        checkpoint = self.checkpoint
        self.polling = True
        self.next_poll = monotonic() + self.settings.poll_seconds

        def read():
            snapshot = self.tracker.poll(checkpoint.anchor)
            eligible = (self.capture and snapshot.capture_ready and not self.capture_paused.is_set()
                        and monotonic() >= self.next_capture and time() - snapshot.now <= 5)
            frame = self.capture.capture(snapshot.current) if eligible else None
            return snapshot, (time(), frame) if frame else None, bool(eligible)

        def complete(result):
            self.polling = False
            snapshot, frame, attempted = result
            if checkpoint.anchor != self.checkpoint.anchor:
                self.next_poll = 0
                return
            if self.aw_problem:
                log.info("ActivityWatch 已重新连接")
                self.aw_problem = ""
            if frame and not self.capture_paused.is_set():
                self.frames.append(frame)
                self.next_capture = monotonic() + self.settings.capture.interval
                log.info("已缓存白名单关键帧 | %d/4", len(self.frames))
            elif attempted and not self.capture_paused.is_set():
                retry_delay = min(self.settings.capture.interval, max(self.settings.poll_seconds * 2, 20.0))
                self.next_capture = monotonic() + retry_delay
            self._observe(snapshot)

        def failure(error):
            self.polling = False
            message = str(error) if isinstance(error, AWError) else "ActivityWatch 事件读取失败，正在重连"
            if message != self.aw_problem:
                self.ui.notify("ActivityWatch", message)
                self.aw_problem = message
            self.ui.status(message)
            self.latest = None

        self._background(read, complete, failure)

    def _rollover_if_needed(self, snapshot: Snapshot) -> Snapshot:
        triggers = self.settings.triggers
        cutoff = logical_day_start(logical_day(snapshot.now, triggers.day_start_hour), triggers.day_start_hour)
        if self.checkpoint.anchor >= cutoff:
            return snapshot
        previous_days, current_work = split_by_day(snapshot.work, cutoff, triggers.day_start_hour)
        min_seconds = triggers.day_rollover_min_seconds
        for day, boundary, spans in previous_days:
            block = build_block(spans)
            if not block:
                continue
            net_seconds = max(0.0, block.raw_seconds - self.checkpoint.deduction)
            if net_seconds >= min_seconds:
                comment = f"跨日自动暂存（{day.isoformat()}），可补测或保底入账"
                record_id = self.ledger.save_pending(
                    block, "day_rollover", self.checkpoint, next_anchor=boundary, comment=comment
                )
                self.checkpoint = replace(self.checkpoint, anchor=boundary, deduction=0)
                notice = (
                    "跨日未结算已暂存",
                    f"#{record_id} {day.isoformat()} 残余 {net_seconds / 60:.1f} 分钟已存为待验证，可补测或保底入账。",
                )
                if snapshot.active:
                    self.ui.notify(*notice)
                else:
                    log.info("%s | %s", *notice)
                    self.deferred_notices.append(notice)
            else:
                self.ledger.advance_anchor(self.checkpoint, boundary)
                self.checkpoint = replace(self.checkpoint, anchor=boundary, deduction=0)
                log.info("跨日忽略短残余区块 | %s 净专注 %.1f 分钟（低于 %.1f 分钟阈值）",
                         day.isoformat(), net_seconds / 60, min_seconds / 60)
        if self.checkpoint.anchor < cutoff:
            self.ledger.advance_anchor(self.checkpoint, cutoff)
            self.checkpoint = replace(self.checkpoint, anchor=cutoff, deduction=0)
        self.frames = deque(((ts, frame) for ts, frame in self.frames if ts >= cutoff), maxlen=4)
        return replace(snapshot, work=current_work)

    def _observe(self, snapshot: Snapshot) -> None:
        if not self.quiz and not self.ui.modal:
            snapshot = self._rollover_if_needed(snapshot)
            if snapshot.active and self.deferred_notices:
                notices, self.deferred_notices = self.deferred_notices, []
                for title, message in notices:
                    self.ui.notify(title, message)
        self.latest = snapshot
        block = build_block(snapshot.work)
        progress = max(0, (block.raw_seconds if block else 0) - self.checkpoint.deduction)
        suffix = " · 等待浏览器扩展" if not snapshot.has_web else ""
        if not self.quiz:
            self.ui.status(f"区块 {progress / 60:.1f} 分钟{suffix}")
        if self.quiz or self.ui.modal:
            return
        if self.manual:
            self.manual = False
            if not block:
                self.ui.close_quiz_window()
                self.ui.notify("立即结算", "当前区块还没有可结算工时。")
                return
            self._start_block(block, "manual")
            return
        triggers = self.settings.triggers
        if snapshot.active and progress >= triggers.focus_seconds:
            self._start_block(build_block(snapshot.work, triggers.focus_seconds + self.checkpoint.deduction), "focus")
            return
        if not snapshot.recall or not block or progress <= 0:
            return
        trigger, since = snapshot.recall
        signal_key = f"{trigger}:{since:.3f}"
        if (signal_key == self.checkpoint.last_signal or block.start >= since
                or snapshot.now - self.checkpoint.last_recall_at < triggers.cooldown):
            return
        previous_work = [replace(span, end=min(span.end, since)) for span in snapshot.work if span.start < since]
        evidence = build_block(previous_work)
        chosen = self._frames_for(evidence.start, since, 1)
        self.ledger.remember_recall(snapshot.now, signal_key)
        self.checkpoint = replace(self.checkpoint, last_recall_at=snapshot.now, last_signal=signal_key)
        self._start_quiz(Quiz(RECALL_TITLE[trigger], evidence.trace, recall=Recall(trigger, block)), chosen)

    def _frames_for(self, start: float, end: float, count: int) -> tuple[bytes, ...]:
        return tuple(frame for captured_at, frame in self.frames if start <= captured_at <= end)[-count:]

    def _cancel_manual(self) -> None:
        self.manual = False

    def _manual_settlement(self) -> None:
        if self.quiz or self.manual:
            if not self.ui.focus_quiz_window():
                if self.quiz:
                    self.ui.show_busy(self.quiz.title, "正在处理当前验收，请稍候…")
                else:
                    self.ui.notify("立即结算", "正在处理当前结算请求。")
            return
        self.manual = True
        self.next_poll = 0
        if self.aw_problem:
            self.ui.show_busy(
                "立即结算",
                "正在等待 ActivityWatch 重连，恢复后将自动开始本次结算…",
                allow_cancel=True,
                on_cancel=self._cancel_manual,
            )
            return
        self.ui.show_busy(
            "立即结算",
            "正在读取 ActivityWatch 工作记录…",
            allow_cancel=True,
            on_cancel=self._cancel_manual,
        )
        if self.monitoring and not self.polling:
            self._poll()

    def _open_journal(self) -> None:
        note_path = daily_note_path(self.settings.journal)
        if note_path is None:
            self.ui.notify("每日复盘日记", "尚未启用日记写入功能。")
            return
        try:
            note_path.parent.mkdir(parents=True, exist_ok=True)
            if not note_path.exists():
                note_path.write_text(f"{self.settings.journal.section_heading}\n", encoding="utf-8", newline="\n")
            os.startfile(str(note_path))
        except OSError as exc:
            self.ui.notify("打开今日日记失败", str(exc))

    def _start_block(self, block: Block, trigger: str) -> None:
        frames = self._frames_for(block.start, block.end, 3)
        record_id = self.ledger.save_pending(block, trigger, self.checkpoint)
        self.checkpoint = replace(self.checkpoint, anchor=block.end, deduction=0)
        self.latest = None
        self._start_quiz(
            Quiz(
                "专注区块验收",
                block.trace,
                record_id=record_id,
                show_loading=(trigger == "manual"),
                started_at=block.start,
                ended_at=block.end,
                raw_seconds=block.raw_seconds,
            ),
            frames,
        )

    def _quiz_hint(self, recall: bool, frame_count: int) -> str:
        skip_reason = self.capture.last_skip if self.capture else ""
        if recall:
            source = f"{frame_count} 张截图 + 工作轨迹" if frame_count else "仅工作轨迹"
            return f"依据：{source} · 一两句话接回打断前的思路和下一步即可"
        if frame_count:
            return f"依据：{frame_count} 张屏幕截图 + 工作轨迹 · 结合刚才的工作内容作答"
        reason = f"未截到图：{skip_reason}" if skip_reason else "本段未截到图"
        return f"依据：仅工作轨迹（{reason}）· 简述刚才的具体收获、改动或进展即可"

    def _start_quiz(self, quiz: Quiz, frames: tuple[bytes, ...] = (), hint: str = "") -> None:
        self.quiz = quiz
        self.capture_paused.set()
        self.frames.clear()

        def generated(questions):
            quiz.questions = questions
            if quiz.record_id is not None:
                self.ledger.save_questions(quiz.record_id, questions)
            used_frames = len(frames) if frames and self.llm.images_allowed else 0
            self._show_quiz(quiz, hint or self._quiz_hint(quiz.recall is not None, used_frames))

        if quiz.answers:
            self._grade(quiz)
            return
        if quiz.questions:
            self._show_quiz(quiz, hint)
            return
        self.ui.status("正在生成验收题…")
        if quiz.show_loading or self.ui.quiz_window_visible():
            self.ui.show_busy(quiz.title, "正在根据最近工作记录生成验收题，请稍候…")
        self._background(lambda: self.llm.generate(quiz.trace, frames, quiz.recall is not None), generated, self._llm_failed)

    def _show_quiz(self, quiz: Quiz, hint: str) -> None:
        def answered(answers):
            self.actions.put(lambda: self._answered(quiz, answers))

        self.ui.quiz(quiz.title, quiz.questions, answered, hint)

    def _answered(self, quiz: Quiz, answers: list[str] | None) -> None:
        if answers is None:
            self._book(quiz)
            return
        quiz.answers = answers
        if quiz.record_id is not None:
            self.ledger.save_answers(quiz.record_id, answers)
        self._grade(quiz)

    def _grade(self, quiz: Quiz) -> None:
        self.ui.status("正在评阅作答…")
        self.ui.show_busy(quiz.title, "正在评阅你的作答，请稍候…")
        self._background(
            lambda: self.llm.grade(quiz.questions, quiz.answers, self.settings.scoring,
                                   trace=quiz.trace, recall=quiz.recall is not None),
            lambda grade: self._book(quiz, grade),
            self._llm_failed,
        )

    def _book(self, quiz: Quiz, grade: Grade | None = None) -> None:
        scoring = self.settings.scoring
        show_card = self.monitoring and grade is not None and self.ui.quiz_window_visible()
        result_title = ""
        result_message = ""
        status_label = ""
        settled_cents: int | None = None
        block_start = quiz.started_at
        block_end = quiz.ended_at
        block_raw = quiz.raw_seconds
        if quiz.recall:
            block = (build_block(self.latest.work) if self.latest else None) or quiz.recall.block
            block_start = block_start or block.start
            block_end = block_end or block.end
            block_raw = block_raw or block.raw_seconds
            deduction = (0.0 if grade and grade.score >= scoring.pass_score
                         else recall_penalty(max(0, block.raw_seconds - self.checkpoint.deduction), self.settings.triggers))
            self.ledger.record_recall(block, self.checkpoint, quiz.recall.trigger, deduction, quiz.questions, quiz.answers, grade)
            self.checkpoint = replace(self.checkpoint, deduction=self.checkpoint.deduction + deduction)
            status_label = RESULT.get(grade.level, "") if grade else "已跳过"
            score = f"得分 {grade.score:g}。{grade.comment}" if grade else "已跳过。"
            result_title = "拉回验收"
            result_message = f"{score}\n本区块扣减 {deduction / 60:.2f} 分钟。"
        if quiz.record_id is not None:
            status, ratio = scoring.result(grade.score) if grade else ("skipped", scoring.skip_ratio)
            minutes, cents = self.ledger.settle(quiz.record_id, status, ratio, grade)
            status_label = RESULT[status]
            settled_cents = cents
            message = (f"#{quiz.record_id} {status_label}，入账 {minutes / 60:.2f} 分钟，"
                       f"奖励 {amount_text(cents)} {self.settings.reward_unit}。")
            feedback = f"\n得分 {grade.score:g}：{grade.comment}" if grade else ""
            result_title = "工作区块已入账"
            result_message = message + feedback
        note_path = None
        if quiz.answers and (self.monitoring or quiz.title.startswith("补测")):
            note_path = append_journal_entry(
                self.settings.journal,
                kind="拉回回顾" if quiz.recall else "专注复盘",
                trace=quiz.trace,
                questions=quiz.questions,
                answers=quiz.answers,
                grade=grade,
                started_at=block_start,
                ended_at=block_end,
                raw_seconds=block_raw,
                reward_cents=settled_cents,
                reward_unit=self.settings.reward_unit,
                status_label=status_label,
            )
            if note_path is not None and result_message:
                result_message += f"\n已记入日记：{note_path.name}"
        if result_title:
            self.ui.notify(result_title, result_message.replace("\n", " "))
        self._finish_quiz(keep_window=show_card)
        if show_card and result_title:
            self.ui.show_result(result_title, result_message)

    def _llm_failed(self, error: Exception) -> None:
        quiz = self.quiz
        message = str(error) if isinstance(error, LLMError) else "Kimi 请求未完成"
        if quiz.recall:
            block = (build_block(self.latest.work) if self.latest else None) or quiz.recall.block
            quiz.record_id = self.ledger.save_pending(block, f"{quiz.recall.trigger}_deferred", self.checkpoint,
                                                      quiz.questions, quiz.answers)
            self.checkpoint = replace(self.checkpoint, anchor=block.end, deduction=0)
            self.latest = None
        self.ledger.save_error(quiz.record_id, message)
        self.ui.notify("区块已保存为待验证", f"#{quiz.record_id} {message}。可稍后补测或保底入账。")
        self._finish_quiz(error=True)

    def _finish_quiz(self, *, error: bool = False, keep_window: bool = False) -> None:
        self.quiz = None
        self.next_capture = 0.0
        self.capture_paused.clear()
        if not keep_window:
            self.ui.close_quiz_window()
        if not self.monitoring:
            self.exit_code = int(error)
            self.stop()

    def retry(self, record_id: int) -> None:
        if self.quiz:
            raise ValueError("先完成当前验收")
        pending = self.ledger.pending(record_id)
        self._start_quiz(
            Quiz(
                f"补测 · #{record_id}",
                pending.trace,
                pending.id,
                questions=pending.questions,
                answers=pending.answers,
                show_loading=True,
                started_at=pending.started_at,
                ended_at=pending.ended_at,
                raw_seconds=pending.raw_seconds,
            )
        )

    def _ask_retry(self) -> None:
        if self.quiz:
            raise ValueError("先完成当前验收")
        value = self.ui.ask("补测账目", f"请输入账目编号。\n{self.ledger.pending_text()}")
        if value is not None:
            self.retry(int(value.strip().removeprefix("#")))

    def _ask_fallback(self) -> None:
        if self.quiz:
            raise ValueError("先完成当前验收")
        value = self.ui.ask("保底入账", f"按 {self.settings.scoring.fallback_ratio:.0%} 折算。请输入账目编号。\n"
                            f"{self.ledger.pending_text()}")
        if value is not None:
            self.ui.notify("保底入账", fallback(self.ledger, self.settings, int(value.strip().removeprefix("#"))))

    def _quick_bonus(self, preset: BonusPreset) -> None:
        balance = self.ledger.add_bonus(f"{preset.amount:f}", preset.name)
        unit = self.settings.reward_unit
        self.ui.notify("加分已入账", f"{preset.name}（+{preset.amount:g} {unit}），当前可用 {amount_text(balance)} {unit}")

    def _bonus(self) -> None:
        unit = self.settings.reward_unit
        presets = [(preset.name, preset.amount) for preset in self.settings.bonus_presets]
        chosen = self.ui.redeem_dialog("日常奖励加分", self.ledger.balance(), unit, presets,
                                       is_bonus=True, default_note="日常奖励加分")
        if chosen is not None:
            amount, note = chosen
            balance = self.ledger.add_bonus(amount, note or "日常奖励加分")
            label = f"{note}（+{amount} {unit}），" if note else f"+{amount} {unit}，"
            self.ui.notify("加分已入账", f"{label}当前可用 {amount_text(balance)} {unit}")

    def _quick_redeem(self, preset: RewardPreset) -> None:
        balance = self.ledger.redeem(f"{preset.cost:f}", preset.name)
        unit = self.settings.reward_unit
        self.ui.notify("兑换已记录", f"{preset.name}（-{preset.cost:g} {unit}），当前可用 {amount_text(balance)} {unit}")

    def _redeem(self) -> None:
        unit = self.settings.reward_unit
        presets = [(preset.name, preset.cost) for preset in self.settings.reward_presets]
        chosen = self.ui.redeem_dialog("兑换奖励", self.ledger.balance(), unit, presets)
        if chosen is not None:
            amount, note = chosen
            balance = self.ledger.redeem(amount, note or "手动兑换")
            label = f"{note}（-{amount} {unit}），" if note else f"-{amount} {unit}，"
            self.ui.notify("兑换已记录", f"{label}当前可用 {amount_text(balance)} {unit}")

    def _deduct(self) -> None:
        unit = self.settings.reward_unit
        rate = self.settings.reward_per_hour if self.settings.reward_per_hour > 0 else Decimal(10)
        quick = [
            (f"PC外超刷 {mins} 分钟", (rate * Decimal(mins) / Decimal(60)).quantize(Decimal("0.01"), ROUND_HALF_UP))
            for mins in (30, 60, 120)
        ]
        quick.append(("单日封顶补扣（防债务失控）", Decimal("40")))
        chosen = self.ui.redeem_dialog("PC 外超刷补扣", self.ledger.balance(), unit, quick,
                                       allow_overdraft=True, default_note="PC外刷视频补扣", minutes_rate=rate)
        if chosen is not None:
            amount, note = chosen
            balance = self.ledger.redeem(amount, note or "PC外刷视频补扣", allow_overdraft=True)
            suffix = "（待专注补回）" if balance < 0 else ""
            self.ui.notify("超刷补扣已记录", f"-{amount} {unit}，当前余额 {amount_text(balance)} {unit}{suffix}")

    def demo(self) -> None:
        end = time()
        block = build_block([Span(end - 720, end, Context("Code.exe", "ledger.py — SQLite 兑换金额 SUM 汇总", "work"))])
        record_id = self.ledger.save_pending(block, "test")
        hint = "模拟工作 12 分钟。在 Code.exe 的 ledger.py 中用 SUM(amount_cents) 检查 SQLite 兑换汇总。"
        self._start_quiz(
            Quiz("联调验收 · 模拟工作轨迹", block.trace, record_id, show_loading=True),
            (demo_frame(self.settings.capture),),
            hint,
        )


def fallback(ledger: Ledger, settings: Settings, record_id: int) -> str:
    credited, cents = ledger.settle(record_id, "fallback", settings.scoring.fallback_ratio)
    return f"#{record_id} 入账 {credited / 60:.2f} 分钟，奖励 {amount_text(cents)} {settings.reward_unit}。"


def run_monitor(settings: Settings, ledger: Ledger) -> int:
    kernel = WinDLL("kernel32", use_last_error=True)
    create_mutex = native(kernel, "CreateMutexW", wintypes.HANDLE, wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    key = blake2s(str(settings.database).casefold().encode(), digest_size=12).hexdigest()
    handle = create_mutex(None, False, f"Local\\WorkLedger-{key}")
    error = get_last_error()
    if not handle:
        raise OSError(f"无法创建实例锁（Win32 错误 {error}）")
    try:
        if error == 183:
            raise ValueError("此账本已有运行中的托盘实例")
        return App(settings, ledger, monitoring=True).run()
    finally:
        native(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)(handle)


def setup_logging(log_file: Path | None = None) -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(log_file, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers or None,
        force=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Windows 工作记账与注意力验收助手")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="配置文件路径")
    parser.add_argument("--test-ledger", action="store_true", help="对独立联调账本执行账本命令")
    parser.add_argument("--offline", action="store_true", help="--test-quiz 使用本地样例出题和判分")
    parser.add_argument("--note", default="", help="兑换或补扣说明")
    command = parser.add_mutually_exclusive_group()
    command.add_argument("--stats", nargs="?", const="all", choices=("all", "today", "week", "balance"))
    command.add_argument("--bonus", metavar="金额", help="日常奖励加分（如锻炼、白天守门）")
    command.add_argument("--redeem", metavar="金额")
    command.add_argument("--deduct", metavar="金额", help="PC外超刷补扣（允许透支）")
    command.add_argument("--redemptions", action="store_true", help="查看最近兑换、补扣与加分记录")
    command.add_argument("--pending", action="store_true")
    command.add_argument("--retry", metavar="编号", type=int)
    command.add_argument("--fallback", metavar="编号", type=int)
    command.add_argument("--test-quiz", action="store_true")
    args = parser.parse_args()
    if args.offline and not args.test_quiz:
        parser.error("--offline 仅与 --test-quiz 一起使用")
    if args.test_ledger and not any((args.test_quiz, args.stats, args.bonus, args.redeem, args.deduct, args.redemptions,
                                     args.pending, args.retry is not None, args.fallback is not None)):
        parser.error("--test-ledger 需要搭配账本命令")
    setup_logging()
    try:
        settings = load_config(args.config.resolve())
        database = settings.database
        if args.test_quiz or args.test_ledger:
            database = database.with_name(f"{database.stem}.test{database.suffix}")
        ledger = Ledger(database, settings.reward_per_hour)
        try:
            if args.stats:
                print(ledger.stats(args.stats, settings.reward_unit))
                return 0
            if args.bonus is not None:
                balance = ledger.add_bonus(args.bonus, args.note or "日常奖励加分")
                print(f"加分已入账，可用 {amount_text(balance)} {settings.reward_unit}")
                return 0
            if args.redeem is not None:
                print(f"兑换已记录，可用 {amount_text(ledger.redeem(args.redeem, args.note))} {settings.reward_unit}")
                return 0
            if args.deduct is not None:
                balance = ledger.redeem(args.deduct, args.note or "PC外刷视频补扣", allow_overdraft=True)
                suffix = "（待专注补回）" if balance < 0 else ""
                print(f"超刷补扣已记录，当前余额 {amount_text(balance)} {settings.reward_unit}{suffix}")
                return 0
            if args.redemptions:
                print(ledger.redemptions_text(settings.reward_unit))
                return 0
            if args.pending:
                print(ledger.pending_text())
                return 0
            if args.fallback is not None:
                print(fallback(ledger, settings, args.fallback))
                return 0
            if args.test_quiz or args.retry is not None:
                if args.retry is not None:
                    ledger.pending(args.retry)
                app = App(settings, ledger, monitoring=False, offline=args.offline)
                app.actions.put(app.demo if args.test_quiz else lambda: app.retry(args.retry))
                return app.run()
            setup_logging(database.parent / "work-ledger.log")
            return run_monitor(settings, ledger)
        finally:
            ledger.close()
    except (ValueError, KeyError, re.error, OSError, sqlite3.Error, tk.TclError) as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
