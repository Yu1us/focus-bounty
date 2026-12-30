import argparse
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from ctypes import WinDLL, get_last_error, wintypes
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from hashlib import blake2s
import logging
from logging.handlers import RotatingFileHandler
from math import ceil
import os
from pathlib import Path
from queue import Queue
import re
import signal
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from time import monotonic, time
import tkinter as tk
from typing import TypedDict, TypeVar
from urllib.parse import quote

from aw_tracker import BROWSE_WINDOW_SECONDS, AWError, AWTracker, Context, Snapshot, Span
from config import BROWSE_MAX_PLAN_MINUTES, DEFAULT_CONFIG, Settings, load_config
from focus import (Block, Goal, GoalSpan, LongAwaySplit, build_block, find_long_away_split, logical_day, logical_day_start,
                   recall_penalty, split_by_day, subtract_intervals)
from hotkey import HotkeyListener
from journal import (FocusState, TodoItem, append_browse_note, append_exploration_note, append_motivation_moment,
                     append_settlement_correction, append_todo, complete_todo, daily_note_path,
                     read_daily_context_excerpt, read_focus_state, set_focus, toggle_focus_step,
                     toggle_focus_step_waiting, update_todo_meta, upsert_time_flow_summary)
from journal import append_entry as append_journal_entry
from ledger import Checkpoint, Ledger, amount_text
from llm_client import (NOISE_TITLES, FocusAnalysis, FocusContext, FocusQuestion, Grade, LLMClient, LLMError,
                        MotivationFollowup, Question, summarize_trace)
from screen_capture import ScreenCapture, demo_frame, enable_dpi_awareness, native
from ui_popup import (BROWSE_TITLE, FOCUS_WRITE_ERROR, TITLE, BrowseAction, BrowseStatus, ChoreAction, Desktop,
                      ExploreAction, FocusRefinement, LongAwayAction)
from window_control import WindowController, WindowRef


log = logging.getLogger("work-ledger")
T = TypeVar("T")
RECALL_TITLE = {"afk_return": "回到任务 · AFK 返回", "distraction": "回到任务 · 娱乐停留"}
RESULT = {"passed": "通过", "partial": "部分通过", "failed": "未通过", "skipped": "已跳过", "fallback": "保底",
          "explore": "限时探索", "pseudo_work": "待确认伪工作"}
BudgetKey = tuple[date, str, int]
PURPOSE_AWAY_SECONDS = 20 * 60


class _FocusRequestContext(TypedDict):
    title: str
    steps: list[tuple[str, bool]]
    todos: list[str]
    local_time: str
    trace: list[dict[str, str | float]] | None
    current_window: dict[str, str] | None
    daily_note: str
    quadrant: str
    budget_minutes: int | None


@dataclass(frozen=True)
class Recall:
    trigger: str
    block: Block
    work_window: WindowRef | None = None
    distraction_window: WindowRef | None = None
    work_app: str = ""
    work_title: str = ""
    work_browser: str = ""


@dataclass
class DistractionFollowup:
    next_step: str
    is_user_step: bool
    work_app: str
    work_title: str
    work_browser: str
    work_window: WindowRef | None
    distraction_window: WindowRef | None
    started_at: float
    last_observed_at: float
    distraction_accum: float = 0.0
    work_accum: float = 0.0
    afk_accum: float = 0.0
    attempts: int = 0


@dataclass
class LeisureSession:
    app: str
    started_at: float
    active_seconds: float
    last_seen_at: float
    counted_until: float


@dataclass(frozen=True)
class BrowsePrompt:
    trace: list[dict[str, str | float]]
    context: str
    banner: str
    page_key: tuple[str, str, str]
    closeout: bool = False


@dataclass
class PurposeActivity:
    note: str
    pages: set[tuple[str, str, str]]
    started_at: float
    last_seen_at: float
    work_since: float | None = None


@dataclass(frozen=True)
class MotivationReturn:
    started_at: float
    returned_at: float
    queued_at: float


def obsidian_open_uri(path: Path) -> str | None:
    resolved = path.resolve()
    for parent in resolved.parents:
        if (parent / ".obsidian").is_dir():
            return f"obsidian://open?path={quote(resolved.as_posix(), safe='')}"
    return None


def _last_work_context(spans: list[Span]) -> tuple[str, str, str]:
    if not spans:
        return "", "", ""
    ctx = spans[-1].context
    return ctx.app, ctx.title, ctx.browser


def _focus_context(state: FocusState, filler: TodoItem | None = None, *, goal: Goal | None = None,
                   spent_minutes: float = 0.0) -> FocusContext | None:
    item = state.current
    target = goal if goal is not None else (item.goal if item is not None else Goal())
    if not target.title:
        return None
    if item is not None and item.title != target.title:
        item = None
    actionable = [step.text for step in item.actionable_steps] if item is not None else []
    return dict(title=target.title, necessity=item.necessity if item is not None else "",
                next_step=actionable[0] if actionable else "",
                remaining_steps=[step.text for step in item.steps if not step.done] if item is not None else [],
                waiting_steps=[step.text for step in item.waiting_steps] if item is not None else [],
                actionable_steps=actionable, quadrant=target.quadrant,
                budget_minutes=target.budget_minutes, spent_minutes=round(spent_minutes, 1),
                lightweight_todos=[todo.title for todo in state.lightweight_todos],
                active_filler=filler.title if filler is not None else "")


def _fallback_topic(trace: list[dict[str, str | float]], focus: TodoItem | None = None) -> str:
    if focus is not None:
        return focus.anchor
    summary = summarize_trace(trace)
    activities = summary.get("main_activities", [])
    if activities:
        top = activities[0]
        title = str(top.get("title", "")).strip()
        app = str(top.get("app", "")).removesuffix(".exe").removesuffix(".EXE")
        if title:
            return title[:120]
        if app:
            return app
    return "上一个工作任务"


@dataclass
class Quiz:
    title: str
    trace: list[dict[str, str | float]]
    record_id: int | None = None
    recall: Recall | None = None
    questions: list[Question] = field(default_factory=list)
    answers: list[str] = field(default_factory=list)
    show_loading: bool = False
    ignore_observed_at: float | None = None
    ignored_seconds: float = 0.0
    started_at: float | None = None
    ended_at: float | None = None
    raw_seconds: float | None = None
    silent_grading: bool = False
    focus: FocusState | None = None
    away_minutes: float | None = None
    goal: Goal | None = None
    spent_minutes: float = 0.0
    focus_context: FocusContext | None = None


class App:
    def __init__(self, settings: Settings, ledger: Ledger, *, monitoring: bool, offline: bool = False):
        enable_dpi_awareness()
        self.settings = settings
        self.ledger = ledger
        self.ui = Desktop()
        if hasattr(self.ui.root, "report_callback_exception"):
            self.ui.root.report_callback_exception = self._report_tk_exception
        self.llm = LLMClient(settings.llm, offline=offline)
        self.monitoring = monitoring
        self.tracker = AWTracker(settings) if monitoring else None
        self.capture = ScreenCapture(settings.capture) if monitoring and settings.capture.enabled else None
        self.windows = WindowController()
        self.ui.activate_window = self.windows.activate
        self.checkpoint = ledger.checkpoint() if monitoring else None
        self.actions: Queue[Callable[[], None]] = Queue()
        self.active_filler: TodoItem | None = None
        self._filler_title_count = 0
        self._gap_day = datetime.fromtimestamp(time()).date()
        self._browse_anchor_active = False
        self.capture_paused = Event()
        self.capture_lock = Lock()
        if self._is_paused() or (self.checkpoint is not None and self.checkpoint.explore_started_at):
            self.capture_paused.set()
        self.quit = False
        self.polling = False
        self.manual = False
        self.pending_wrap_up = False
        self.switch_after_settlement = False
        self.goal_changes: list[tuple[float, Goal]] = []
        self.budget_extensions: dict[BudgetKey, int | None] = {}
        self.chore_prompt: BudgetKey | None = None
        self.explore_revision = 0
        self.explore_open = False
        self.explore_remind_at = 0.0
        self.explore_conclusion = ""
        self.next_poll = 0.0
        self.next_capture = 0.0
        self.frames: deque[tuple[float, bytes]] = deque(maxlen=4)
        self.deferred_notices: list[tuple[str, str]] = []
        self.latest: Snapshot | None = None
        self.aw_problem = ""
        self.tracking_text = "正在连接 ActivityWatch"
        self.hotkey: HotkeyListener | None = None
        self.quiz: Quiz | None = None
        self.last_work_window: WindowRef | None = None
        self.last_distraction_window: WindowRef | None = None
        self.followup: DistractionFollowup | None = None
        self.followup_open = False
        self.long_away_open = False
        self.dismissed_long_away_key = ""
        self.motivation_queue: deque[MotivationReturn] = deque()
        self.motivation_after = 0.0
        self.motivation_last_start: float | None = None
        self.motivation_open = False
        self.leisure_session: LeisureSession | None = None
        self.recent_leisure: LeisureSession | None = None
        self.browse_prompt: BrowsePrompt | None = None
        self.browse_open = False
        self.browse_cooldown_until = 0.0
        self.browse_resume_at = 0.0
        self.purpose_activity: PurposeActivity | None = None
        self.intentional_work_since: float | None = None
        self.distraction_resume_at = 0.0
        self.exit_code = 0
        self.timer: str | None = None

    def _background(self, task: Callable[[], T], complete: Callable[[T], None],
                    failure: Callable[[Exception], None], *,
                    dispatch: Callable[[Callable[[], None]], None] | None = None) -> None:
        post = self.actions.put if dispatch is None else dispatch

        def run():
            try:
                result = task()
            except Exception as exc:
                post(lambda error=exc: failure(error))
                return
            post(lambda: complete(result))

        Thread(target=run, daemon=True).start()

    def run(self) -> int:
        if self.monitoring:
            unit = self.settings.reward_unit
            for rid, credited, cents in self.ledger.settle_orphaned_pending(self.settings.scoring.fallback_ratio):
                log.info("异常中断区块已自动保底入账 | #%d 入账 %.2f 分钟，奖励 %s %s",
                         rid, credited / 60, amount_text(cents), unit)
            ledger_submenu = [
                ("兑换奖励...", self._redeem),
                ("日常奖励加分...", self._bonus),
                ("PC 外超刷补扣...", self._deduct),
                None,
                ("账本变动记录", self._show_redemptions),
            ]
            menu_items = [
                (self._settle_menu_text, self._settle_now),
                (self._wrap_up_menu_text, self._toggle_wrap_up),
                ("记一条待办...", self._add_todo),
                (self._browse_menu_text, self._show_browse_manager),
                ("打开今日日记", self._open_today_journal),
                ("启动记录...", self._open_motivation_moment),
                None,
                ("积分账本", ledger_submenu),
                ("查看统计", self._show_stats),
                None,
                ("退出", self.stop),
            ]
            self.ui.start_tray(menu_items, self.actions.put, request_panel=self._request_panel,
                               ready=self._start_panel_hotkey)
            if self._is_paused():
                self._tracking_status()
                self.ui.refresh_menu()
                log.info("托盘已启动（当前处于今日收工状态，%s 自动恢复）", self._resume_label())
            else:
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
            if self.hotkey is not None:
                self.hotkey.stop()
            self.ui.stop()
        return self.exit_code

    def _report_tk_exception(self, exc, val, tb) -> None:
        log.error("界面回调发生未捕获异常", exc_info=(exc, val, tb))

    def stop(self) -> None:
        if self.monitoring and not self.quit:
            log.info("托盘正在退出")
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
                    self.pending_wrap_up = False
                    self.switch_after_settlement = False
                    self.ui.refresh_menu()
                    self.ui.close_quiz_window()
                if self.quiz:
                    self._finish_quiz(error=True)
        if self.quit:
            return
        if self.monitoring:
            now = time()
            if self._gap_day != datetime.fromtimestamp(now).date():
                self._sync_gap_anchor()
            self._expire_browse_day(now)
            if 0 < self.checkpoint.paused_until <= now:
                self._resume_tracking(automatic=True)
            if self.checkpoint.explore_started_at:
                self._observe_exploration(now)
            elif self.checkpoint.intentional_until > now:
                self._show_browse_anchor(now)
            elif self._browse_anchor_active:
                self._sync_gap_anchor()
            paused = self._is_paused(now)
            if paused:
                self.capture_paused.set()
                self.frames.clear()
                if not self.quiz:
                    self._tracking_status(now=now)
            if (not paused or self._browse_allowed(now)) and not self.polling and monotonic() >= self.next_poll:
                self._poll()
            if not self.polling:
                self._show_queued_motivation(now)
        self.timer = self.ui.root.after(125, self._tick)

    def _poll(self) -> None:
        checkpoint = self.checkpoint
        guard_only = self._is_paused()
        revision = self.explore_revision
        self.polling = True
        self.next_poll = monotonic() + self.settings.poll_seconds
        self._sync_gap_anchor()

        def read():
            snapshot = self.tracker.poll(checkpoint.anchor, guard_only=guard_only)
            work_win: WindowRef | None = None
            dist_win: WindowRef | None = None
            if snapshot.active and snapshot.current and not checkpoint.explore_started_at:
                if snapshot.current.kind == "work" and not guard_only:
                    work_win = self.windows.capture_matching_window(snapshot.current)
                elif snapshot.current.is_desktop_distraction:
                    dist_win = self.windows.capture_matching_window(snapshot.current)
            with self.capture_lock:
                eligible = (not guard_only and self.capture and snapshot.capture_ready
                            and revision == self.explore_revision and not self.capture_paused.is_set()
                            and monotonic() >= self.next_capture and time() - snapshot.now <= 5)
                frame = self.capture.capture(snapshot.current) if eligible else None
            return snapshot, (time(), frame) if frame else None, bool(eligible), work_win, dist_win

        def complete(result):
            self.polling = False
            snapshot, frame, attempted, work_win, dist_win = result
            if (checkpoint.anchor != self.checkpoint.anchor or guard_only != self._is_paused()
                    or revision != self.explore_revision):
                self.next_poll = 0
                return
            if self.aw_problem:
                log.info("ActivityWatch 已重新连接")
                self.aw_problem = ""
            if work_win is not None:
                self.last_work_window = work_win
            if dist_win is not None:
                self.last_distraction_window = dist_win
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
            self.intentional_work_since = None
            if self.purpose_activity is not None:
                self.purpose_activity.work_since = None
            message = str(error) if isinstance(error, AWError) else "ActivityWatch 事件读取失败，正在重连"
            if self.manual:
                log.warning("手动结算等待 ActivityWatch 失败 | %s", message)
            if message != self.aw_problem:
                if not self._is_paused() and self.leisure_session is None:
                    self.ui.notify("ActivityWatch", message)
                self.aw_problem = message
            if self.manual:
                title = "今日收工" if self.pending_wrap_up else "立即结算"
                self.ui.show_busy(
                    title,
                    f"{message}，恢复后将自动开始本次结算…",
                    allow_cancel=True,
                    on_cancel=self._cancel_manual,
                )
            self._tracking_status()
            self.latest = None

        self._background(read, complete, failure)

    def _remember_goal(self, state: FocusState, now: float) -> None:
        item = state.current
        if self.checkpoint is None or (item is not None and item.quadrant == "explore"):
            return
        goal = item.goal if item is not None else Goal()
        changes = self.goal_changes
        if not changes:
            midnight = datetime.combine(state.when.date(), datetime.min.time()).timestamp()
            changes.append((max(self.checkpoint.anchor, midnight), goal))
            return
        while len(changes) > 1 and changes[1][0] <= self.checkpoint.anchor:
            del changes[0]
        since, previous = changes[-1]
        if previous == goal or now < since:
            return
        if previous.title == goal.title:
            changes[-1] = since, goal
            return
        changes.append((now, goal))

    def _block_goals(self, block: Block) -> tuple[Goal, tuple[GoalSpan, ...]]:
        changes = self.goal_changes
        if not changes or block.start < changes[0][0]:
            state = read_focus_state(self.settings.journal, datetime.fromtimestamp(block.start))
            item = state.current
            initial = item.goal if item is not None and item.quadrant != "explore" else Goal()
            changes = [(block.start, initial), *changes]
        planned: list[GoalSpan] = []
        index = 0
        for start, end in block.intervals:
            while index + 1 < len(changes) and changes[index + 1][0] < end:
                boundary, _ = changes[index + 1]
                if boundary > start:
                    planned.append((start, boundary, changes[index][1]))
                    start = boundary
                index += 1
            planned.append((start, end, changes[index][1]))
        return changes[index][1], tuple(planned)

    def _goal_minutes(self, goal: Goal, now: float, spans: tuple[GoalSpan, ...] = ()) -> float:
        if not goal.title:
            return 0.0
        hour = self.settings.triggers.day_start_hour
        start = logical_day_start(logical_day(now, hour), hour)
        unbooked = sum(end - max(begin, start) for begin, end, target in spans
                       if target.title == goal.title and target.quadrant != "explore" and end > start)
        return (self.ledger.goal_spent_seconds(goal.title, start) + unbooked) / 60

    def _focus_minutes(self, item: TodoItem) -> float:
        block = build_block(self.latest.work) if self.latest is not None else None
        return self._goal_minutes(item.goal, time(), self._block_goals(block)[1] if block else ())

    def _write_time_flow(self, day: date) -> Path | None:
        journal = self.settings.journal
        if not journal.enabled:
            return None
        hour = self.settings.triggers.day_start_hour
        start = logical_day_start(day, hour)
        end = logical_day_start(day + timedelta(days=1), hour)
        when = datetime.combine(day, datetime.min.time())
        return upsert_time_flow_summary(journal, self.ledger.time_flow_markdown(start, end), when)

    def _without_exploration(self, snapshot: Snapshot) -> Snapshot:
        excluded = self.ledger.explore_intervals(min(self.checkpoint.anchor, snapshot.now - BROWSE_WINDOW_SECONDS))
        started = self.checkpoint.explore_started_at
        if started and started < snapshot.now:
            excluded.append((started, snapshot.now))
        if not excluded:
            return snapshot

        def overlaps(start: float, end: float) -> bool:
            return any(left < end and right > start for left, right in excluded)

        recall = snapshot.recall
        if recall and recall[0] == "afk_return" and overlaps(recall[1], snapshot.now):
            recall = None
        if not started:
            self.distraction_resume_at = max(self.distraction_resume_at, *(end for _, end in excluded))
        return replace(snapshot, work=subtract_intervals(snapshot.work, excluded), recall=recall,
                       browse_spans=subtract_intervals(snapshot.browse_spans, excluded),
                       afk_gaps=[(start, end) for start, end in snapshot.afk_gaps if not overlaps(start, end)])

    def _rollover_if_needed(self, snapshot: Snapshot) -> Snapshot:
        triggers = self.settings.triggers
        cutoff = logical_day_start(logical_day(snapshot.now, triggers.day_start_hour), triggers.day_start_hour)
        if self.checkpoint.anchor >= cutoff:
            return snapshot
        old_day = logical_day(self.checkpoint.anchor, triggers.day_start_hour)
        previous_days, current_work = split_by_day(snapshot.work, cutoff, triggers.day_start_hour)
        min_seconds = triggers.day_rollover_min_seconds
        for day, boundary, spans in previous_days:
            block = build_block(spans)
            if not block:
                continue
            net_seconds = max(0.0, block.raw_seconds - self.checkpoint.deduction)
            if net_seconds >= min_seconds:
                ratio = self.settings.scoring.fallback_ratio
                comment = f"跨日自动保底入账（{day.isoformat()}）"
                goal, spans = self._block_goals(block)
                record_id, credited, cents = self.ledger.save_fallback(
                    block, "day_rollover", ratio, self.checkpoint, next_anchor=boundary, comment=comment,
                    goal=goal, goal_spans=spans,
                )
                self.checkpoint = replace(self.checkpoint, anchor=boundary, deduction=0)
                notice = (
                    "跨日自动保底入账",
                    f"#{record_id} {day.isoformat()} 残余 {net_seconds / 60:.1f} 分钟已按 {ratio:.0%} 自动入账 "
                    f"{credited / 60:.1f} 分钟，奖励 {amount_text(cents)} {self.settings.reward_unit}。",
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
        days = {old_day, logical_day(cutoff, triggers.day_start_hour) - timedelta(days=1)}
        days.update(day for day, _, _ in previous_days)
        for day in sorted(days):
            self._write_time_flow(day)
        previous_day = max(days)
        self.budget_extensions = {key: value for key, value in self.budget_extensions.items() if key[0] > previous_day}
        self._clear_followup()
        self.frames = deque(((ts, frame) for ts, frame in self.frames if ts >= cutoff), maxlen=4)
        return replace(snapshot, work=current_work)

    def _start_exploration(self, title: str, budget_minutes: int | None = None) -> bool:
        title = " ".join(title.split())
        if not title or not self.monitoring:
            return False
        if self.checkpoint.explore_started_at:
            self.ui.notify("限时探索", "请先结束正在进行的探索。")
            return False
        if self.quiz or self.manual:
            self.ui.notify("限时探索", "请先完成当前区块的结算。")
            return False
        now = time()
        budget = budget_minutes or 10
        until = now + budget * 60
        with self.capture_lock:
            self.ledger.set_explore_state(now, until, title, budget)
            self.checkpoint = replace(self.checkpoint, explore_started_at=now, explore_until=until, explore_title=title,
                                      explore_budget_minutes=budget, explore_overruns=0)
            self.capture_paused.set()
            self.explore_revision += 1
        self.explore_conclusion = ""
        self.explore_remind_at = 0.0
        self.next_poll = 0.0
        self.intentional_work_since = None
        self._clear_followup()
        self._close_long_away_split()
        self._close_chore_prompt()
        if self.browse_prompt is not None:
            self._close_browse()
        self._show_exploration_anchor(now)
        return True

    def _exploration_status(self, now: float | None = None) -> str:
        cp = self.checkpoint
        if cp is None or not cp.explore_started_at:
            return ""
        remaining = cp.explore_until - (time() if now is None else now)
        minutes, seconds = divmod(ceil(abs(remaining)), 60)
        label = "限时探索" if remaining > 0 else "限时探索已超时"
        sign = "剩 " if remaining > 0 else "+"
        title = f"{cp.explore_title[:34]}…" if len(cp.explore_title) > 35 else cp.explore_title
        return f"⏳ {label}：{title}（{sign}{minutes:02d}:{seconds:02d}）"

    def _show_exploration_anchor(self, now: float) -> None:
        self._browse_anchor_active = False
        start = self.checkpoint.explore_started_at
        overdue = now >= self.checkpoint.explore_until
        actions = [("立即收口", self._open_explore_closeout)] if overdue else [
            ("结束回主线", lambda: self._finish_exploration(start)), ("面板", self._open_panel)
        ]
        self.ui.update_gap_anchor(self.checkpoint.explore_title, (), "",
                                  [(label, lambda run=run: self.actions.put(run)) for label, run in actions],
                                  detail=self._exploration_status(now), exploration=True)

    def _observe_exploration(self, now: float) -> None:
        self._show_exploration_anchor(now)
        if now >= max(self.checkpoint.explore_until, self.explore_remind_at):
            self._open_explore_closeout()

    def _open_panel(self) -> None:
        if self.ui._panel_window is None:
            self._toggle_panel()

    def _open_explore_closeout(self) -> None:
        cp = self.checkpoint
        if not cp.explore_started_at or self.explore_open or self.ui.modal or self.quiz or self.manual:
            return
        self.explore_open = True

        def chosen(action: ExploreAction, conclusion: str) -> None:
            self.actions.put(lambda: self._explore_choice(cp.explore_started_at, action, conclusion))

        self.ui.show_explore_closeout(cp.explore_title, cp.explore_budget_minutes, cp.explore_overruns,
                                      self.explore_conclusion, chosen)

    def _explore_choice(self, start: float, action: ExploreAction, conclusion: str) -> None:
        cp = self.checkpoint
        if cp.explore_started_at != start:
            return
        self.explore_open = False
        now = time()
        self.explore_conclusion = conclusion
        if action == "dismiss":
            self.explore_remind_at = now + 180
            return
        if action in ("extend_5", "extend_10"):
            until = max(cp.explore_until, now) + (300 if action == "extend_5" else 600)
            count = cp.explore_overruns + 1
            self.ledger.set_explore_state(start, until, cp.explore_title, cp.explore_budget_minutes, count)
            self.checkpoint = replace(cp, explore_until=until, explore_overruns=count)
            self.explore_remind_at = 0.0
            self._show_exploration_anchor(now)
            return
        self._finish_exploration(start, return_window=action == "finish")
        if action == "wrap_up" and not self._is_paused():
            self._toggle_wrap_up()

    def _finish_exploration(self, start: float, *, return_window: bool = True) -> None:
        cp = self.checkpoint
        if not start or cp.explore_started_at != start:
            return
        now = time()
        if not self.ledger.clear_explore_state(now, expected_start=start):
            return
        self.checkpoint = replace(cp, explore_started_at=0.0, explore_until=0.0, explore_title="",
                                  explore_budget_minutes=0, explore_overruns=0)
        self.explore_revision += 1
        if self.explore_open:
            self.ui.close_timebox()
            self.explore_open = False
        self.explore_remind_at = 0.0
        self.distraction_resume_at = max(self.distraction_resume_at, now)
        self.next_poll = 0.0
        if not self.quiz and not self._is_paused(now):
            self.capture_paused.clear()
        append_exploration_note(self.settings.journal, title=cp.explore_title, started_at=start, ended_at=now,
                                budget_minutes=cp.explore_budget_minutes, overruns=cp.explore_overruns,
                                conclusion=self.explore_conclusion)
        hour = self.settings.triggers.day_start_hour
        day, today = logical_day(start, hour), logical_day(now, hour)
        while day < today:
            self._write_time_flow(day)
            day += timedelta(days=1)
        if self._is_paused(now):
            self._write_time_flow(today)
        self._sync_gap_anchor()
        if return_window:
            app, title, browser = _last_work_context(self.latest.work if self.latest is not None else [])
            self.windows.return_to_work(self.last_work_window, fallback_app=app, fallback_title=title,
                                        fallback_browser=browser)

    def _close_chore_prompt(self) -> None:
        if self.chore_prompt is not None:
            self.chore_prompt = None
            self.ui.close_timebox()

    def _observe_chore(self, item: TodoItem | None, snapshot: Snapshot, block: Block | None) -> bool:
        if not snapshot.active or block is None or item is None or item.quadrant != "chore" or item.budget_minutes is None:
            return False
        day = logical_day(snapshot.now, self.settings.triggers.day_start_hour)
        key = (day, item.title, item.budget_minutes)
        extra = self.budget_extensions.get(key, 0)
        spent = self._goal_minutes(item.goal, snapshot.now, self._block_goals(block)[1])
        if extra is None or spent < item.budget_minutes + extra:
            return False
        self.chore_prompt = key
        self.ui.show_chore_budget(item.title, spent, item.budget_minutes + extra,
                                  lambda action: self.actions.put(lambda: self._finish_chore_prompt(key, action)))
        return True

    def _finish_chore_prompt(self, key: BudgetKey, action: ChoreAction) -> None:
        if key != self.chore_prompt:
            return
        self._close_chore_prompt()
        if action == "settle":
            self.budget_extensions[key] = None
            self.switch_after_settlement = True
            self._settle_now()
            return
        self.budget_extensions[key] = None if action == "mute" else (self.budget_extensions.get(key) or 0) + 15

    def _clear_followup(self) -> None:
        self.followup = None
        if self.followup_open:
            self.followup_open = False
            self.ui.close_quiz_window()

    def _observe_followup_away(self, snapshot: Snapshot) -> float:
        fu = self.followup
        if fu is None or snapshot.now <= fu.last_observed_at:
            return 0.0
        elapsed = snapshot.now - fu.last_observed_at
        if not snapshot.active:
            fu.afk_accum += elapsed
        away_seconds = fu.afk_accum
        dt = elapsed if not fu.afk_accum else 0.0
        for start, end in snapshot.afk_gaps:
            if start >= fu.started_at and end > fu.last_observed_at:
                away_seconds = max(away_seconds, end - start)
                dt = min(dt, snapshot.now - end)
        fu.last_observed_at = snapshot.now
        if snapshot.active:
            fu.afk_accum = 0.0
        triggers = self.settings.triggers
        if any(0 < limit <= away_seconds for limit in (triggers.long_away_split_seconds,
                                                       triggers.max_away_recall_seconds)):
            log.info("离开 %.1f 分钟，结束旧的娱乐停留跟进", away_seconds / 60)
            self._clear_followup()
            return 0.0
        if away_seconds >= triggers.away_seconds and 0 < fu.work_accum < triggers.warmup_seconds:
            log.info("离开 %.1f 分钟，重置娱乐停留跟进的工作累计", away_seconds / 60)
            fu.work_accum = 0.0
        return min(dt, self.settings.poll_seconds * 3)

    def _observe_followup(self, snapshot: Snapshot, block: Block | None, progress: float, dt: float) -> bool:
        fu = self.followup
        if fu is None:
            return False
        if not block or progress <= 0:
            self._clear_followup()
            return False
        triggers = self.settings.triggers
        if snapshot.active and snapshot.current and snapshot.current.kind == "work":
            fu.work_accum += dt
            if self.last_work_window is not None:
                fu.work_window = self.last_work_window
                fu.work_app = snapshot.current.app
                fu.work_title = snapshot.current.title
                fu.work_browser = snapshot.current.browser
            if fu.work_accum >= triggers.warmup_seconds:
                log.info("已稳定回到工作 %.1f 分钟，结束娱乐停留跟进", fu.work_accum / 60)
                self.followup = None
            return False
        if snapshot.active and snapshot.current and snapshot.current.is_desktop_distraction:
            fu.distraction_accum += dt
            if self.last_distraction_window is not None:
                fu.distraction_window = self.last_distraction_window
            if triggers.followup_max_count <= 0:
                self.followup = None
                return False
            if fu.distraction_accum >= triggers.followup_seconds:
                stayed = fu.distraction_accum
                fu.attempts += 1
                fu.distraction_accum = 0.0
                deduction = recall_penalty(progress, triggers)
                self.ledger.record_recall(
                    block,
                    self.checkpoint,
                    "distraction_followup",
                    deduction,
                    [],
                    [],
                    None,
                    status="followup",
                    comment=f"轻量二次拉回第 {fu.attempts} 次",
                )
                self.checkpoint = replace(self.checkpoint, deduction=self.checkpoint.deduction + deduction)
                log.info("触发娱乐停留轻量二次拉回 | 第 %d/%d 次，扣减 %.2f 分钟",
                         fu.attempts, triggers.followup_max_count, deduction / 60)
                self._show_followup_card(fu, stayed, deduction)
                return True
        return False

    def _show_followup_card(self, fu: DistractionFollowup, stayed_seconds: float, deduction: float) -> None:
        self.followup_open = True
        max_attempts = self.settings.triggers.followup_max_count
        step_text = self._recall_anchor(fu.next_step, is_user_step=fu.is_user_step)

        def handle_return():
            self.windows.return_to_work(
                fu.work_window,
                fu.distraction_window or self.last_distraction_window,
                fallback_app=fu.work_app,
                fallback_title=fu.work_title,
                fallback_browser=fu.work_browser,
            )
            self.ui.close_quiz_window()
            self.followup_open = False
            if self.followup is fu:
                if fu.attempts >= max_attempts:
                    self.followup = None
                else:
                    fu.distraction_accum = 0.0

        def handle_dismiss():
            self.followup_open = False
            if self.followup is fu:
                if fu.attempts >= max_attempts:
                    log.info("轻量二次拉回已达上限（%d 次），暂停本次跟进", fu.attempts)
                    self.followup = None
                else:
                    fu.distraction_accum = 0.0

        self.ui.show_followup(
            attempt=fu.attempts,
            max_attempts=max_attempts,
            stayed_minutes=stayed_seconds / 60,
            step_text=step_text,
            is_user_step=fu.is_user_step,
            deduction_minutes=deduction / 60,
            on_return=handle_return,
            on_dismiss=handle_dismiss,
        )

    def _count_leisure(self, session: LeisureSession, events: list[Span], until: float) -> None:
        for span in events:
            end = min(span.end, until)
            start = max(span.start, session.counted_until)
            if end > start and span.context.app.casefold() == session.app.casefold():
                session.active_seconds += end - start
                session.counted_until = end
                session.last_seen_at = max(session.last_seen_at, end)

    def _observe_leisure(self, snapshot: Snapshot) -> bool:
        current = snapshot.current
        app = current.app if current and current.kind == "leisure" else ""
        since = snapshot.leisure_since if snapshot.leisure_since is not None else snapshot.now
        session = self.leisure_session
        new_session = bool(app) and (session is None or session.app.casefold() != app.casefold()
                                     or (snapshot.leisure_since is not None and since > session.last_seen_at + 1.5))
        if session is not None and current is not None and (not app or new_session):
            self._count_leisure(session, snapshot.leisure_events, since if new_session else snapshot.now)
            if session.active_seconds >= self.settings.browse_guard.min_leisure_minutes * 60:
                self.recent_leisure = session
            self.leisure_session = None
        if new_session:
            self.leisure_session = LeisureSession(app, since, 0.0, snapshot.now, since)
        if self.leisure_session is not None:
            self._count_leisure(self.leisure_session, snapshot.leisure_events, snapshot.now)
            if app:
                self.leisure_session.last_seen_at = snapshot.now
        return bool(app)

    def _browse_allowed(self, now: float) -> bool:
        return self.settings.browse_guard.enabled and self.checkpoint.browse_muted_until <= now

    def _next_day_boundary(self, now: float) -> float:
        hour = self.settings.triggers.day_start_hour
        return logical_day_start(logical_day(now, hour) + timedelta(days=1), hour)

    def _save_browse_state(self, checkpoint: Checkpoint) -> None:
        self.ledger.set_browse_state(checkpoint.browse_muted_until, checkpoint.intentional_until, checkpoint.intentional_note)
        self.checkpoint = checkpoint
        self.ui.refresh_menu()

    def _expire_browse_day(self, now: float) -> None:
        self._active_purpose(now)
        checkpoint = self.checkpoint
        muted = checkpoint.browse_muted_until if checkpoint.browse_muted_until > now else 0.0
        until = min(checkpoint.intentional_until, now + BROWSE_MAX_PLAN_MINUTES * 60)
        if 0 < until <= now:
            hour = self.settings.triggers.day_start_hour
            cutoff = logical_day_start(logical_day(now, hour), hour)
            if until <= cutoff or (self._is_paused(now) and not self._browse_allowed(now)):
                until = 0.0
                self.intentional_work_since = None
        if muted != checkpoint.browse_muted_until or until != checkpoint.intentional_until:
            self._save_browse_state(replace(checkpoint, browse_muted_until=muted, intentional_until=until,
                                            intentional_note=checkpoint.intentional_note if until else ""))
        if until != checkpoint.intentional_until:
            self._sync_gap_anchor()

    def _tracking_label(self, now: float) -> str:
        text = self.aw_problem or self.tracking_text
        if self._is_paused(now):
            text = self._pause_status_text()
            if self.aw_problem:
                text += f" · {self.aw_problem}"
        return text

    def _tracking_status(self, text: str | None = None, now: float | None = None) -> None:
        if text is not None:
            self.tracking_text = text
        now = time() if now is None else now
        status = self._tracking_label(now)
        until = self.checkpoint.intentional_until
        if until > now:
            status = f"计划内刷网页至 {datetime.fromtimestamp(until):%H:%M} · {status}"
        self.ui.status(status)

    def _active_purpose(self, now: float) -> PurposeActivity | None:
        activity = self.purpose_activity
        if activity is not None:
            hour = self.settings.triggers.day_start_hour
            if (now - activity.last_seen_at > PURPOSE_AWAY_SECONDS
                    or logical_day(activity.started_at, hour) != logical_day(now, hour)):
                self.purpose_activity = None
        return self.purpose_activity

    def _browse_work_since(self, snapshot: Snapshot, since: float | None) -> float | None:
        if (self.settings.browse_guard.auto_end_work_seconds <= 0 or self._is_paused(snapshot.now)
                or not snapshot.active or snapshot.current is None or snapshot.current.kind != "work"):
            return None
        return snapshot.now if since is None else since

    def _observe_purpose_activity(self, snapshot: Snapshot) -> None:
        activity = self.purpose_activity
        if activity is None:
            return
        current = snapshot.current
        if current is not None and current.is_browsing and current.page_key in activity.pages:
            activity.last_seen_at = snapshot.now
        activity.work_since = self._browse_work_since(snapshot, activity.work_since)
        if (activity.work_since is not None
                and snapshot.now - activity.work_since >= self.settings.browse_guard.auto_end_work_seconds):
            self.purpose_activity = None

    def _browse_seconds(self, snapshot: Snapshot, now: float) -> float:
        activity = self.purpose_activity
        since = max(self.browse_resume_at, now - BROWSE_WINDOW_SECONDS, activity.started_at if activity else 0.0)
        return sum(span.end - max(span.start, since) for span in snapshot.browse_spans
                   if span.end > since and (activity is None or span.context.page_key not in activity.pages))

    def _observe_browse(self, snapshot: Snapshot, progress: float) -> bool:
        now = snapshot.now
        current = snapshot.current
        activity = self.purpose_activity
        browsing = current is not None and current.is_browsing
        purpose_page = browsing and activity is not None and current.page_key in activity.pages
        web = snapshot.active and browsing and not purpose_page
        allowed = self._browse_allowed(now)
        if self.browse_prompt is not None:
            if not allowed or (not self.browse_open and (not web or current.page_key != self.browse_prompt.page_key)):
                self._close_browse()
            if self.browse_prompt is not None:
                return True
        if purpose_page:
            return True
        until = self.checkpoint.intentional_until
        if until > now:
            self.intentional_work_since = self._browse_work_since(snapshot, self.intentional_work_since)
            if self.intentional_work_since is None:
                return web
            if now - self.intentional_work_since < self.settings.browse_guard.auto_end_work_seconds:
                return True
            self._clear_browse_plan(now)
            self.ui.notify(BROWSE_TITLE, "检测到已连续回到工作，已自动结束计划内刷网页。")
            self._tracking_status(now=now)
            return False
        if until:
            note = self.checkpoint.intentional_note
            self._clear_browse_plan(until)
            self._tracking_status(now=now)
            if allowed and web:
                self._start_browse(snapshot, progress=progress, closeout_note=note)
                return True
        if (allowed and web and now >= self.browse_cooldown_until
                and self._browse_seconds(snapshot, now) >= self.settings.browse_guard.threshold_seconds):
            self._start_browse(snapshot, progress=progress)
            return True
        return False

    def _close_browse(self, *, cooldown: bool = True) -> None:
        if self.browse_open:
            self.browse_cooldown_until = time() + self.settings.browse_guard.cooldown_minutes * 60 if cooldown else 0.0
        self.browse_prompt = None
        self.browse_open = False
        self.ui.close_browse_guard()

    def _start_browse(self, snapshot: Snapshot, *, progress: float = 0.0,
                      closeout_note: str | None = None) -> None:
        now = snapshot.now
        closeout = closeout_note is not None
        paused = self._is_paused(now)
        trace: list[dict[str, str | float]] = []
        banner = [f"最近 5 分钟累计浏览 {self._browse_seconds(snapshot, now) / 60:.1f} 分钟"]
        context = []
        current = snapshot.current
        if not closeout and current is not None and current.is_browsing and current.url:
            trace = [item for item in snapshot.distraction_trace if item["url"]]
            title = (current.page_title or current.title)[:240]
            url = current.url[:420]
            if not trace or trace[-1]["title"] != title or trace[-1]["url"] != url:
                trace.append({"app": current.app, "title": title, "url": url, "seconds": 1.0})
        recent = self.recent_leisure
        if recent and 0 <= now - recent.last_seen_at < self.settings.browse_guard.post_leisure_window_minutes * 60:
            app = recent.app.rsplit(".", 1)[0]
            leisure = f"刚结束 {app}（约 {recent.active_seconds / 60:.0f} 分钟，{(now - recent.last_seen_at) / 60:.0f} 分钟前结束）"
            banner.append(leisure)
            context.append(leisure)
        if closeout_note is not None:
            expired = "上一轮计划内刷网页已到时间"
            previous = " ".join(closeout_note.split())
            banner = [f"{expired} · 收尾目标：{previous[:80]}" if previous else expired]
            context.append(f"{expired}，此前写下：{previous}" if previous else expired)
        work_state = "当前仍有未结算工时" if progress > 0 else "当前尚未开始工作区块"
        context.append("当前处于今日收工状态" if paused else work_state)
        prompt = BrowsePrompt(trace, " · ".join(context), " · ".join(banner), current.page_key, closeout)
        self.browse_prompt = prompt
        activity = self.purpose_activity

        todos = []
        focus_context = None
        if not closeout and not paused:
            state = read_focus_state(self.settings.journal, datetime.fromtimestamp(now))
            focus = state.current
            filler = self._filler_for(state)
            focus_context = _focus_context(state, filler)
            if focus is not None:
                todos.append(f"🎯 {focus.summary}")
            light = filler or (next(iter(state.lightweight_todos), None) if focus and focus.waiting_steps else None)
            if light is not None:
                prefix = "填缝中" if filler is not None else "可填缝"
                todos.append(f"{prefix}：{light.title}")
            todos.extend(item.title for item in state.open_todos if item != focus and item != light)
            todos = todos[:5]

        def local_question() -> Question:
            return LLMClient(self.settings.llm, offline=True).generate_browse_checkin(
                prompt.trace, prompt.context, todos, focus=focus_context,
            )

        def generated(question: Question | None) -> None:
            if self.browse_prompt is not prompt:
                return
            checked_at = time()
            active_purpose = self._active_purpose(checked_at)
            distraction_window = None
            if self.monitoring:
                latest = self.latest
                if (not self._browse_allowed(checked_at) or latest is None or latest.current is None
                        or not latest.active or not latest.current.is_browsing
                        or latest.current.page_key != prompt.page_key
                        or (active_purpose is not None and prompt.page_key in active_purpose.pages)
                        or (not closeout and self._browse_seconds(latest, checked_at) < self.settings.browse_guard.threshold_seconds)
                        or self.quiz or self.manual or self.ui.modal or self.followup_open
                        or self.checkpoint.explore_started_at or self.checkpoint.intentional_until > checked_at):
                    self._close_browse()
                    return
                distraction_window = self.windows.current_foreground(latest.current.browser)
                if (distraction_window is None or distraction_window.app.casefold() != latest.current.app.casefold()
                        or distraction_window.title != latest.current.title):
                    self._close_browse()
                    return
            if question is None:
                if active_purpose is not None and active_purpose is activity:
                    active_purpose.pages.add(prompt.page_key)
                    active_purpose.last_seen_at = checked_at
                    self._close_browse(cooldown=False)
                    return
                question = local_question()
            work = None if self._is_paused(checked_at) else self.last_work_window
            if work is not None and (not self.windows.is_valid(work)
                                     or (distraction_window is not None and work.hwnd == distraction_window.hwnd)):
                work = None
            self.browse_open = True

            def complete(action: BrowseAction, minutes: int, answer: str) -> None:
                self.actions.put(lambda: self._finish_browse(prompt, question, action, minutes, answer,
                                                             work, distraction_window))

            self.ui.show_browse_guard(question, prompt.banner, todos, self.settings.browse_guard.continue_durations_minutes,
                                      complete, return_to_work=work is not None, closeout=closeout,
                                      purpose_note=active_purpose.note if active_purpose is not None else "")

        if closeout:
            generated(dict(question="计划时间到了，现在可以收尾了。", focus="休息意图", answer_criteria="",
                           suggestions=[]))
            return
        if not prompt.trace:
            generated(local_question())
            return

        def prepare() -> Question | None:
            if (activity is not None and not self.llm.offline
                    and self.llm.continues_purpose(activity.note, prompt.trace[-1])):
                return None
            return self.llm.generate_browse_checkin(prompt.trace, prompt.context, todos, focus=focus_context)

        def failure(_error: Exception) -> None:
            if self.browse_prompt is prompt:
                generated(local_question())

        self._background(prepare, generated, failure)

    def _finish_browse(self, prompt: BrowsePrompt, question: Question, action: BrowseAction, minutes: int, answer: str,
                       work: WindowRef | None, distraction: WindowRef | None) -> None:
        if self.browse_prompt is not prompt or (prompt.closeout and action == "continue"):
            return
        self._close_browse(cooldown=action not in {"purpose", "purpose_continue"})
        if not self.monitoring:
            self.stop()
            return
        if action == "dismiss":
            return
        now = time()
        if action == "purpose":
            append_browse_note(self.settings.journal, action="有目的的生活活动", trace=[], context_note="",
                               question="实际在做什么？", answer=answer, when=datetime.fromtimestamp(now))
            self.purpose_activity = PurposeActivity(answer, {prompt.page_key}, now, now)
            self.next_poll = 0
            return
        if action == "purpose_continue":
            activity = self._active_purpose(now)
            if activity is not None:
                activity.pages.add(prompt.page_key)
                activity.last_seen_at = now
            self.next_poll = 0
            return
        label = "收尾切换"
        if action == "continue":
            until = self._set_browse_plan(now, minutes, answer)
            label = self._browse_plan_label(now, until, minutes)
        if action == "mute":
            self._set_browse_muted(now, True)
            label = "今晚免打扰"
        if action == "finish":
            self.purpose_activity = None
            if work is not None and not self._is_paused(now) and self.windows.return_to_work(work, distraction):
                label = "切回工作"
        append_browse_note(self.settings.journal, action=label, trace=prompt.trace, context_note=prompt.context,
                           question=question["question"], answer=answer, when=datetime.fromtimestamp(now))
        self.next_poll = 0
        self._tracking_status(now=now)

    def _close_long_away_split(self) -> None:
        self.long_away_open = False
        if hasattr(self.ui, "close_long_away_split"):
            self.ui.close_long_away_split()

    def _observe_long_away(self, snapshot: Snapshot) -> bool:
        triggers = self.settings.triggers
        if not snapshot.active or triggers.long_away_split_seconds <= 0 or not snapshot.afk_gaps:
            return False
        gaps = [(start, end) for start, end in snapshot.afk_gaps if end - start >= triggers.long_away_split_seconds]
        split = find_long_away_split(snapshot.work, gaps, self.checkpoint.deduction,
                                     triggers.long_away_min_seconds)
        if split is None or split.key == self.dismissed_long_away_key:
            return False
        away_minutes = (split.gap_end - split.gap_start) / 60
        log.info("检测到长离开后返回 | 离开 %.1f 分钟，离开前未结算 %.2f 分钟", away_minutes, split.net_seconds / 60)
        self._show_long_away_split(split)
        return True

    def _show_long_away_split(self, split: LongAwaySplit) -> None:
        self.long_away_open = True
        away_range = (f"{datetime.fromtimestamp(split.gap_start):%H:%M} – "
                      f"{datetime.fromtimestamp(split.gap_end):%H:%M}")
        work_range = (f"{datetime.fromtimestamp(split.block.start):%H:%M} – "
                      f"{datetime.fromtimestamp(split.block.end):%H:%M}")
        main_activity = _fallback_topic(split.block.trace)
        self.ui.show_long_away_split(
            away_range=away_range,
            away_minutes=(split.gap_end - split.gap_start) / 60,
            work_range=work_range,
            work_minutes=split.net_seconds / 60,
            main_activity=main_activity,
            fallback_ratio=self.settings.scoring.fallback_ratio,
            complete=lambda action: self.actions.put(lambda: self._finish_long_away_split(split, action)),
        )

    def _finish_long_away_split(self, split: LongAwaySplit, action: LongAwayAction) -> None:
        self.long_away_open = False
        if hasattr(self.ui, "close_long_away_split"):
            self.ui.close_long_away_split()
        if not self.monitoring or self._is_paused() or self.checkpoint.anchor >= split.gap_end:
            return
        away_minutes = (split.gap_end - split.gap_start) / 60
        if action == "dismiss":
            self.dismissed_long_away_key = split.key
            log.info("已暂缓长离开截断提示 | %s", split.key)
            return
        if action == "fallback":
            ratio = self.settings.scoring.fallback_ratio
            comment = f"长离开前未结算保底入账（离开 {away_minutes:.0f} 分钟）"
            goal, spans = self._block_goals(split.block)
            record_id, credited, cents = self.ledger.save_fallback(
                split.block, "long_away", ratio, self.checkpoint, next_anchor=split.gap_end, comment=comment,
                goal=goal, goal_spans=spans,
            )
            self.checkpoint = replace(self.checkpoint, anchor=split.gap_end, deduction=0)
            self._clear_followup()
            self.frames = deque(((ts, frame) for ts, frame in self.frames if ts >= split.gap_end), maxlen=4)
            self.latest = None
            self.next_poll = 0
            self._tracking_status("区块 0.0 分钟")
            self.ui.notify(
                "离开前工时已保底入账",
                f"#{record_id} 离开前 {split.net_seconds / 60:.1f} 分钟已按 {ratio:.0%} 入账 "
                f"{credited / 60:.1f} 分钟，奖励 {amount_text(cents)} {self.settings.reward_unit}，已开启新区块。",
            )
            return
        if action == "review":
            self._start_block(split.block, "long_away", next_anchor=split.gap_end, away_minutes=away_minutes)

    def _queue_motivation(self, snapshot: Snapshot) -> None:
        journal = self.settings.journal
        if (snapshot.motivation_gap is None or not self.monitoring or self._is_paused(snapshot.now)
                or not self.settings.motivation.enabled or not journal.enabled or journal.directory is None):
            return
        start, returned = snapshot.motivation_gap
        if (returned < self.motivation_after
                or (self.motivation_last_start is not None and start <= self.motivation_last_start)):
            return
        self.motivation_last_start = start
        self.motivation_queue.append(MotivationReturn(start, returned, snapshot.now))
        log.info("检测到启动记录候选 | 离开 %.1f 分钟", (returned - start) / 60)

    def _reserve_motivation_prompt(self, now: float, gap_start: float) -> bool:
        day = logical_day(now, self.settings.triggers.day_start_hour).isoformat()
        database = self.settings.database
        path = database.with_name(f"{database.name}.motivation-count")
        temporary = None
        try:
            count = 0
            if path.exists():
                saved_day, saved_count, last_gap_start = path.read_text(encoding="ascii").split()
                if gap_start <= float(last_gap_start):
                    log.info("已跳过启动记录 | 已显示过这段离开")
                    return False
                if saved_day == day:
                    count = int(saved_count)
            if count >= self.settings.motivation.max_prompts_per_day:
                log.info("已跳过启动记录 | 达到逻辑日弹窗上限")
                return False
            with NamedTemporaryFile("w", encoding="ascii", dir=path.parent, delete=False) as file:
                temporary = Path(file.name)
                file.write(f"{day} {count + 1} {gap_start}\n")
            temporary.replace(path)
        except (OSError, ValueError) as exc:
            log.warning("已跳过启动记录 | 无法更新弹窗次数 (%s)", type(exc).__name__)
            return False
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
        return True

    def _show_queued_motivation(self, now: float) -> None:
        queue = self.motivation_queue
        if not queue:
            return
        if self._is_paused(now):
            queue.clear()
            log.info("已跳过启动记录 | 计时已暂停")
            return
        timeout = self.settings.motivation.queue_timeout_minutes * 60
        while queue and now - queue[0].queued_at > timeout:
            queue.popleft()
            log.info("已跳过启动记录 | 排队超时")
        latest = self.latest
        if (not queue or latest is None or not (latest.active or latest.motivation_gap is not None)
                or self.motivation_open or self.quiz or self.manual or self.pending_wrap_up
                or self.followup_open or self.long_away_open or self.chore_prompt is not None or self.explore_open
                or self.browse_prompt is not None or self.browse_open or self.ui.modal or self.ui.has_popup()):
            return
        pending = queue.popleft()
        if self._reserve_motivation_prompt(now, pending.started_at):
            self._show_motivation(pending)

    def _open_motivation_moment(self) -> None:
        journal = self.settings.journal
        if not journal.enabled or journal.directory is None:
            self.ui.notify("启动记录", "启用 Obsidian 日记后即可使用启动记录。")
            return
        if self.motivation_open:
            return
        if self.quiz or self.manual or self.ui.modal or self.ui.has_popup():
            self.ui.notify("启动记录", "请先处理当前弹窗，再打开启动记录。")
            return
        self._show_motivation()

    def _show_motivation(self, pending: MotivationReturn | None = None) -> None:
        self.motivation_open = True
        when = datetime.fromtimestamp(pending.returned_at if pending is not None else time())
        away_range = ""
        away_minutes = None
        if pending is not None:
            away_range = f"{datetime.fromtimestamp(pending.started_at):%H:%M} – {when:%H:%M}"
            away_minutes = (pending.returned_at - pending.started_at) / 60
        moment = ""
        finished = False

        def finish(followup: MotivationFollowup | None = None, chosen: tuple[str, ...] = (),
                   extra: str = "", *, llm_failed: bool = False) -> None:
            nonlocal finished
            if finished:
                return
            finished = True
            self.motivation_open = False
            self.ui.close_motivation_moment()
            if not moment:
                log.info("已跳过启动记录 | 用户未填写")
                return
            path = append_motivation_moment(
                self.settings.journal, when=when, day_start_hour=self.settings.triggers.day_start_hour,
                away_range=away_range, away_minutes=away_minutes, moment=moment,
                followup=followup, options_chosen=chosen, extra=extra,
            )
            if path is None:
                log.warning("启动记录写入失败 | 原话 %d 字", len(moment))
                self.ui.notify("启动记录", "日记写入失败")
                return
            log.info("已写入启动记录 | 原话 %d 字", len(moment))
            if llm_failed:
                self.ui.notify("启动记录", "已记下（追问生成失败）")

        def generated(followup: MotivationFollowup) -> None:
            if not finished:
                show_followup(followup, lambda chosen, extra: finish(followup, chosen, extra))

        def failed(error: Exception) -> None:
            if not finished:
                log.warning("启动记录追问生成失败 | %s: %s，原话 %d 字", type(error).__name__, error, len(moment))
                finish(llm_failed=True)

        def submit(text: str) -> None:
            nonlocal moment
            moment = text
            self._background(lambda: self.llm.generate_motivation_followup(
                text, local_time=when.strftime("%Y-%m-%d %H:%M"), away_range=away_range, away_minutes=away_minutes,
            ), generated, failed)

        show_followup = self.ui.show_motivation_moment(
            away_range=away_range, away_minutes=away_minutes, when=when, submit=submit, dismiss=finish,
        )
        log.info("已显示启动记录弹窗 | %s", f"离开 {away_minutes:.1f} 分钟" if away_minutes is not None else "手动")

    def _observe(self, snapshot: Snapshot) -> None:
        self._queue_motivation(snapshot)
        self._observe_tracking(snapshot)
        self._show_queued_motivation(snapshot.now)

    def _observe_tracking(self, snapshot: Snapshot) -> None:
        self._expire_browse_day(snapshot.now)
        self._observe_purpose_activity(snapshot)
        state = read_focus_state(self.settings.journal, datetime.fromtimestamp(snapshot.now))
        item = state.current
        if (item is not None and item.quadrant == "explore" and not self.checkpoint.explore_started_at
                and not (self.quiz or self.manual or self.ui.modal)):
            if update_todo_meta(self.settings.journal, item.line_index, state.when, expected=item, clear_focus=True):
                self._start_exploration(item.title, item.budget_minutes)
                state = read_focus_state(self.settings.journal, state.when)
                item = state.current
        self._remember_goal(state, snapshot.now)
        exploring = bool(self.checkpoint.explore_started_at)
        snapshot = self._without_exploration(snapshot)
        if exploring:
            if 0 < self.checkpoint.intentional_until <= snapshot.now:
                self._clear_browse_plan(snapshot.now)
            self._observe_exploration(snapshot.now)
        if self.chore_prompt is not None and not (
            item is not None and (item.title, item.budget_minutes) == self.chore_prompt[1:] and item.quadrant == "chore"
        ):
            self._close_chore_prompt()
        was_in_leisure = self.leisure_session is not None
        leisure = not exploring and self._observe_leisure(snapshot)
        if leisure:
            if self.browse_prompt is not None:
                self._close_browse()
            if not was_in_leisure:
                self._dismiss_distraction_quiz()
                self._clear_followup()
        if snapshot.active and snapshot.current and snapshot.current.is_browsing:
            self._dismiss_distraction_quiz()
            if self.followup_open:
                self._clear_followup()
        self.latest = snapshot
        if self._is_paused(snapshot.now):
            self.capture_paused.set()
            self._tracking_status(now=snapshot.now)
            if not self.ui.modal and not exploring:
                self._observe_browse(snapshot, 0.0)
            return
        followup_dt = self._observe_followup_away(snapshot)
        if not self.quiz and not self.ui.modal and not self.followup_open and not self.long_away_open and (not leisure or self.manual):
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
            self._tracking_status(f"区块 {progress / 60:.1f} 分钟{suffix}", snapshot.now)
        if self.quiz is not None:
            self._observe_distraction_quiz(self.quiz, snapshot)
            return
        if self.ui.modal or self.followup_open or self.long_away_open or self.chore_prompt is not None:
            return
        if self.manual:
            self.manual = False
            log.info("处理手动结算请求 | has_block=%s raw=%.2f 分钟 wrap_up=%s",
                     bool(block), (block.raw_seconds / 60) if block else 0.0, self.pending_wrap_up)
            if not block:
                self.ui.close_quiz_window()
                if self.pending_wrap_up:
                    self._enter_wrap_up(reason="当前区块无未结算工时，")
                else:
                    self.ui.notify("立即结算", "当前区块还没有可结算工时。")
                    self._after_settlement()
                return
            self._start_block(block, "manual")
            return
        if exploring or self._observe_browse(snapshot, progress) or leisure:
            return
        if self._observe_long_away(snapshot):
            return
        if self._observe_chore(item, snapshot, block):
            return
        triggers = self.settings.triggers
        if snapshot.active and progress >= triggers.focus_seconds:
            self._start_block(build_block(snapshot.work, triggers.focus_seconds + self.checkpoint.deduction), "focus")
            return
        if self._observe_followup(snapshot, block, progress, followup_dt):
            return
        if not snapshot.recall or not block or progress <= 0:
            return
        trigger, since = snapshot.recall
        if trigger == "distraction" and (self.followup is not None or snapshot.current is None
                                         or not snapshot.current.is_desktop_distraction):
            return
        if trigger == "distraction" and self.distraction_resume_at > since:
            since = self.distraction_resume_at
            if snapshot.now - since < triggers.distraction_seconds:
                return
        signal_key = f"{trigger}:{since:.3f}"
        if (signal_key == self.checkpoint.last_signal or block.start >= since
                or snapshot.now - self.checkpoint.last_recall_at < triggers.cooldown):
            return
        previous_work = [replace(span, end=min(span.end, since)) for span in snapshot.work if span.start < since]
        evidence = build_block(previous_work)
        if evidence is None:
            return
        chosen = self._frames_for(evidence.start, since, 1)
        work_app, work_title, work_browser = _last_work_context(previous_work)
        self.ledger.remember_recall(snapshot.now, signal_key)
        self.checkpoint = replace(self.checkpoint, last_recall_at=snapshot.now, last_signal=signal_key)
        recall = Recall(
            trigger,
            block,
            work_window=self.last_work_window,
            distraction_window=self.last_distraction_window if trigger == "distraction" else None,
            work_app=work_app,
            work_title=work_title,
            work_browser=work_browser,
        )
        self._start_quiz(Quiz(RECALL_TITLE[trigger], evidence.trace, recall=recall), chosen)

    def _frames_for(self, start: float, end: float, count: int) -> tuple[bytes, ...]:
        return tuple(frame for captured_at, frame in self.frames if start <= captured_at <= end)[-count:]

    def _is_paused(self, now: float | None = None) -> bool:
        return bool(self.checkpoint and self.checkpoint.paused_until > (time() if now is None else now))

    def _resume_label(self) -> str:
        return f"{self.settings.triggers.day_start_hour:02d}:00"

    def _pause_status_text(self) -> str:
        return f"今日已收工（{self._resume_label()} 自动恢复）"

    def _start_panel_hotkey(self) -> None:
        binding = self.settings.panel.binding
        if binding is None:
            return
        listener = HotkeyListener(binding, self._request_panel,
                                  lambda error: self.actions.put(lambda: self._panel_hotkey_failed(error)))
        listener.start()
        self.hotkey = listener

    def _panel_hotkey_failed(self, error: int) -> None:
        key = self.settings.panel.hotkey
        log.warning("快捷面板热键 %s 不可用（Win32 错误 %s）", key, error)
        self.ui.notify("快捷面板热键不可用", f"无法使用 {key}。可左键点击托盘图标，或修改 panel.hotkey 后重启。")

    def _panel_summary(self) -> tuple[str, int, str]:
        key = self.settings.panel.hotkey if self.hotkey is not None and self.hotkey.registered else ""
        return self._tracking_label(time()), self.ledger.balance(), key

    def _request_panel(self) -> None:
        if not self.quit and not self.ui.modal:
            self.actions.put(self._toggle_panel)

    def _filler_for(self, state: FocusState) -> TodoItem | None:
        active = self.active_filler
        if active is None or state.when.date() != self._gap_day or state.current is None:
            return None
        matches = [item for item in state.items if item.title == active.title]
        if len(matches) != self._filler_title_count:
            return None
        item = next((item for item in matches if item.line_index == active.line_index),
                    matches[0] if len(matches) == 1 else None)
        return item if item in state.lightweight_todos else None

    def _sync_gap_anchor(self, state: FocusState | None = None, pick: TodoItem | None = None,
                         wake: bool = False) -> TodoItem | None:
        now = time()
        today = datetime.fromtimestamp(now)
        new_day = today.date() != self._gap_day
        if new_day:
            self._gap_day = today.date()
            self.active_filler = None
        journal = self.settings.journal
        if state is None or state.when.date() != today.date():
            state = read_focus_state(journal, today)
            pick = None
        self._remember_goal(state, now)
        focus = state.current
        filler = self._filler_for(state)
        if focus is not None and pick is not None and pick in state.lightweight_todos:
            filler = None if pick == filler else pick
            self._filler_title_count = sum(item.title == pick.title for item in state.items)
            wake = True
        self.active_filler = filler
        if self.checkpoint is not None and self.checkpoint.explore_started_at:
            self._show_exploration_anchor(now)
            return filler
        if self.monitoring and self.checkpoint.intentional_until > now:
            self._show_browse_anchor(now)
            return filler
        self._browse_anchor_active = False
        waiting = focus.waiting_steps if focus is not None else ()
        if not self.monitoring or self._is_paused(now) or focus is None or not (waiting or filler):
            self.ui.close_gap_anchor()
            return filler

        def edit_note(edit: Callable[[], Path | None]) -> None:
            if datetime.fromtimestamp(time()).date() == state.when.date() and not self._is_paused():
                if edit() is None:
                    self.ui.notify("焦点", FOCUS_WRITE_ERROR)
            self._sync_gap_anchor()

        def finish_filler(complete: bool) -> None:
            if self.active_filler != filler:
                return
            if complete:
                edit_note(lambda: complete_todo(journal, filler.line_index, state.when, expected=filler))
                return
            self.active_filler = None
            self._sync_gap_anchor()

        actions = []
        light = next(iter(state.lightweight_todos), None)
        cue = f"可填缝：{light.title}" if light is not None else "等待推进中 · 可在面板加子步或挑一条 #轻 小事"
        step = focus.next_step
        if step is not None:
            cue = f"此刻可做：{step.text}"
        if filler is not None:
            cue = f"填缝中：{filler.title}"
            actions.extend((("完成填缝", lambda: finish_filler(True)), ("回主线", lambda: finish_filler(False))))
        if waiting:
            index = focus.steps.index(waiting[0])
            for text, edit in (("结束等待", toggle_focus_step_waiting), ("完成等待", toggle_focus_step)):
                actions.append((text, lambda edit=edit: edit_note(lambda: edit(journal, index, state.when, expected=focus))))
        actions.append(("面板", self._open_panel))
        detail = focus.goal.description(self._focus_minutes(focus)) if focus.budget_minutes else focus.goal.description()
        self.ui.update_gap_anchor(focus.title, tuple(step.text for step in waiting), cue,
                                  [(text, lambda run=run: self.actions.put(run)) for text, run in actions],
                                  wake=wake or new_day, **({"detail": detail} if detail else {}))
        return filler

    def _toggle_panel(self) -> None:
        journal = self.settings.journal
        focus_assistance = self.llm.offline or bool(self.settings.llm.api_key)
        self.ui.toggle_panel(
            ((self._settle_menu_text, self._settle_now),
             (self._browse_menu_text, self._show_browse_manager),
             ("打开今日日记", self._open_today_journal),
             ("兑换奖励", self._redeem), ("日常奖励加分", self._bonus), ("PC 外超刷补扣", self._deduct)),
            ((self._wrap_up_menu_text, self._toggle_wrap_up),
             ("查看统计", self._show_stats), ("账本变动记录", self._show_redemptions),
             ("启动记录...", self._open_motivation_moment), ("退出", self.stop)),
            summary=self._panel_summary, unit=self.settings.reward_unit, enqueue=self.actions.put,
            browse_status=self._browse_status, manage_browse=self._show_browse_manager,
            end_browse_plan=self._end_browse_plan, restore_browse=lambda: self._set_browse_muted(time(), False),
            todo=self._record_todo if journal.enabled else None, activate=self.windows.activate,
            focus_settings=journal if journal.enabled else None,
            analyze_focus=self._analyze_focus if focus_assistance else None,
            ask_focus_questions=self._ask_focus_questions if focus_assistance else None,
            extract_focus_steps=self._extract_focus_steps, sync_focus=self._sync_gap_anchor,
            focus_minutes=self._focus_minutes, start_exploration=self._start_exploration,
            allow_focus_exploration=lambda: self.monitoring and not (self.quiz or self.manual),
            exploration_status=self._exploration_status,
            finish_exploration=lambda: self._finish_exploration(self.checkpoint.explore_started_at),
        )

    def _show_stats(self) -> None:
        self.ui.info("工作与奖励统计", self.ledger.stats("all", self.settings.reward_unit,
                                                         day_start_hour=self.settings.triggers.day_start_hour))

    def _show_redemptions(self) -> None:
        self.ui.info("账本变动记录", self.ledger.redemptions_text(self.settings.reward_unit))

    @staticmethod
    def _open_note(path: Path) -> None:
        uri = obsidian_open_uri(path)
        if uri is not None:
            try:
                os.startfile(uri)
                return
            except OSError as exc:
                log.warning("Obsidian 打开日记失败 | %s | %s", path.name, exc)
        os.startfile(path)

    def _open_today_journal(self) -> None:
        journal = self.settings.journal
        title = "打开今日日记"
        if not journal.enabled:
            self.ui.notify(title, "启用 Obsidian 日记后即可打开今日日记。")
            return
        path = daily_note_path(journal, datetime.fromtimestamp(time()))
        if path is None:
            self.ui.notify(title, "未找到今日日记的保存位置，请检查日记配置。")
            return
        try:
            if not path.is_file():
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8"):
                    pass
            self._open_note(path)
        except OSError as exc:
            self.ui.notify(title, f"无法打开今日日记 {path.name}。{exc}")

    def _add_todo(self) -> None:
        if not self.settings.journal.enabled:
            self.ui.notify("记一条待办", "启用 Obsidian 日记后即可记待办。")
            return
        text = self.ui.ask("记一条待办", "写入今天的 Obsidian 日记")
        if text is not None:
            self._record_todo(text)

    def _record_todo(self, text: str, *, quadrant: str | None = None, budget_minutes: int | None = None) -> bool:
        if not text.strip():
            return False
        path = append_todo(self.settings.journal, text, quadrant=quadrant, budget_minutes=budget_minutes)
        message = f"已记入 {path.name}" if path is not None else "未能写入今天的 Obsidian 日记。"
        self.ui.notify("记一条待办", message)
        if path is not None:
            self._sync_gap_anchor()
        return path is not None

    def _focus_request_context(self, state: FocusState, focus: TodoItem) -> _FocusRequestContext:
        now = time()
        local_time = datetime.fromtimestamp(now)
        latest = self.latest
        block = build_block(latest.work) if latest is not None else None
        current = (latest.current if latest is not None and 0 <= now - latest.now <= self.settings.poll_seconds * 2
                   else None)
        current_window = None
        if current is not None and current.app.casefold() not in self.settings.rules.excluded_apps:
            if current.browser and current.url:
                current_window = {"app": current.app, "title": current.page_title or current.title, "url": current.url}
            if not current.browser:
                title = current.title.strip()
                if title and title.casefold() not in NOISE_TITLES and title not in {
                    "快捷面板", "理一下这件事", "从文本整理步骤", "整理出来的步骤", TITLE
                }:
                    current_window = {"app": current.app, "title": title}
        return {
            "title": focus.title,
            "steps": [(f"{step.text} #等待" if step.waiting else step.text, step.done) for step in focus.steps],
            "todos": [item.title for item in state.open_todos if item != focus],
            "local_time": f"{local_time:%H:%M}",
            "trace": block.trace if block else None,
            "current_window": current_window,
            "daily_note": read_daily_context_excerpt(self.settings.journal, local_time),
            "quadrant": focus.quadrant,
            "budget_minutes": focus.budget_minutes,
        }

    def _ask_focus_questions(self, state: FocusState, draft_steps: tuple[str, ...],
                             complete: Callable[[tuple[FocusQuestion, ...] | str], None]) -> None:
        focus = state.current
        if focus is None:
            return
        self._background(
            lambda: self.llm.ask_focus_questions(**self._focus_request_context(state, focus), draft_steps=draft_steps),
            complete,
            lambda error: complete(str(error) if isinstance(error, LLMError) else "暂时没想出问题，请稍后再试。"),
            dispatch=lambda callback: callback(),
        )

    def _analyze_focus(self, state: FocusState, complete: Callable[[FocusAnalysis | str], None],
                       refinement: FocusRefinement) -> None:
        focus = state.current
        if focus is None:
            return
        self._background(
            lambda: self.llm.analyze_focus(**self._focus_request_context(state, focus), user_note=refinement.feedback,
                                           kept_steps=refinement.kept_steps, discarded_steps=refinement.discarded_steps,
                                           clarifications=refinement.clarifications),
            complete,
            lambda error: complete(str(error) if isinstance(error, LLMError) else "暂时没理出来，请稍后再试。"),
            dispatch=lambda callback: callback(),
        )

    def _extract_focus_steps(self, state: FocusState, source_text: str, complete: Callable[[tuple[str, ...] | str], None],
                             refinement: FocusRefinement | None = None) -> None:
        focus = state.current
        if focus is None:
            return
        details = refinement or FocusRefinement("", (), ())
        self._background(
            lambda: self.llm.extract_focus_steps(focus.title, [(step.text, step.done) for step in focus.steps],
                                                 source_text, user_note=details.feedback, kept_steps=details.kept_steps,
                                                 discarded_steps=details.discarded_steps),
            complete,
            lambda error: complete(str(error) if isinstance(error, LLMError) else "暂时没整理出来，请稍后再试。"),
            dispatch=None if refinement is None else lambda callback: callback(),
        )

    def _browse_menu_text(self, _item=None) -> str:
        now = time()
        until = self.checkpoint.intentional_until
        if until > now:
            return f"计划内刷网页（至 {datetime.fromtimestamp(until):%H:%M}）"
        return "刷网页提醒（已免打扰）" if self.checkpoint.browse_muted_until > now else BROWSE_TITLE

    def _browse_status(self) -> BrowseStatus:
        now = time()
        checkpoint = self.checkpoint
        until = checkpoint.intentional_until
        muted = checkpoint.browse_muted_until
        plan = f"计划内刷网页至 {datetime.fromtimestamp(until):%H:%M}（剩 {ceil((until - now) / 60)} 分）" if until > now else ""
        return BrowseStatus(plan, checkpoint.intentional_note if plan else "",
                            f"{datetime.fromtimestamp(muted):%H:%M}" if muted > now else "")

    def _show_browse_manager(self) -> None:
        self.ui.show_browse_manager(
            self.settings.browse_guard, self._resume_label(), self._browse_status, self._save_manual_browse_plan,
            self._end_browse_plan, lambda muted: self._set_browse_muted(time(), muted), enqueue=self.actions.put,
        )

    def _show_browse_anchor(self, now: float, *, wake: bool = False) -> None:
        self._browse_anchor_active = True
        minutes, seconds = divmod(ceil(self.checkpoint.intentional_until - now), 60)
        title = "计划内刷网页"
        note = self.checkpoint.intentional_note
        self.ui.update_gap_anchor(title, (), f"目标：{note}" if note else "", [],
                                  wake=wake, detail=f"{title} · {minutes}:{seconds:02d}",
                                  compact=True, on_click=self._show_browse_manager)

    def _set_browse_plan(self, now: float, minutes: int, note: str) -> float:
        until = self.checkpoint.intentional_until
        if until <= now:
            until = min(now + min(minutes, BROWSE_MAX_PLAN_MINUTES) * 60, self._next_day_boundary(now))
            self.intentional_work_since = None
        self._save_browse_state(replace(self.checkpoint, intentional_until=until, intentional_note=note))
        self.purpose_activity = None
        if not self.checkpoint.explore_started_at:
            self._show_browse_anchor(now, wake=True)
        return until

    @staticmethod
    def _browse_plan_label(now: float, until: float, minutes: int) -> str:
        minutes = min(minutes, BROWSE_MAX_PLAN_MINUTES)
        if until == now + minutes * 60:
            return f"计划内刷网页 {minutes} 分钟"
        return f"计划内刷网页至 {datetime.fromtimestamp(until):%H:%M}"

    def _save_manual_browse_plan(self, minutes: int, note: str) -> str | None:
        now = time()
        previous = self.checkpoint.intentional_until
        if 0 < previous <= now or (self.browse_prompt is not None and self.browse_prompt.closeout):
            return "本轮计划已到时间，可以收尾了。"
        until = self._set_browse_plan(now, minutes, note)
        if self.browse_prompt is not None:
            self._close_browse()
        label = "更新收尾目标" if previous > now else self._browse_plan_label(now, until, minutes)
        append_browse_note(self.settings.journal, action=label, trace=[],
                           context_note="", question="", answer=note, when=datetime.fromtimestamp(now))
        self.next_poll = 0
        self._tracking_status(now=now)
        return None

    def _clear_browse_plan(self, now: float) -> None:
        self._save_browse_state(replace(self.checkpoint, intentional_until=0.0, intentional_note=""))
        self.intentional_work_since = None
        self.browse_resume_at = now
        self.distraction_resume_at = max(self.distraction_resume_at, now)
        self._sync_gap_anchor()

    def _end_browse_plan(self) -> str:
        now = time()
        self._clear_browse_plan(now)
        self.purpose_activity = None
        if self.browse_prompt is not None:
            self._close_browse()
        self.browse_cooldown_until = now + self.settings.browse_guard.cooldown_minutes * 60
        self.next_poll = 0
        self._tracking_status(now=now)
        if self.checkpoint.browse_muted_until > now:
            return "已结束计划内刷网页，今晚仍免打扰"
        return "已结束计划内刷网页，恢复提醒" if self.settings.browse_guard.enabled else "已结束计划内刷网页"

    def _set_browse_muted(self, now: float, muted: bool) -> str:
        until = self._next_day_boundary(now) if muted else 0.0
        self._save_browse_state(replace(self.checkpoint, browse_muted_until=until))
        if muted:
            self.purpose_activity = None
        if self.browse_prompt is not None:
            self._close_browse()
        self.next_poll = 0
        return f"已开启今晚免打扰（至 {datetime.fromtimestamp(until):%H:%M}）" if muted else "已恢复刷网页提醒"

    def _settle_menu_text(self, _item=None) -> str:
        if self._is_paused():
            return "立即结算（已收工）"
        return "立即结算"

    def _settle_now(self) -> None:
        if self._is_paused():
            self._manual_settlement(wrap_up=False)
            return
        if self.browse_prompt is not None:
            self._close_browse()
        if self.followup_open:
            self._clear_followup()
        if self.long_away_open:
            self._close_long_away_split()
        self._close_chore_prompt()
        self._manual_settlement(wrap_up=False)

    def _wrap_up_menu_text(self, _item=None) -> str:
        if self._is_paused():
            return "恢复计时（已收工）"
        if self.pending_wrap_up:
            return "今日收工（结算后生效）"
        return "今日收工"

    def _enter_wrap_up(self, *, notify: bool = True, reason: str = "") -> str:
        if self.checkpoint.explore_started_at:
            self._finish_exploration(self.checkpoint.explore_started_at, return_window=False)
        self._clear_followup()
        self._close_long_away_split()
        self._close_chore_prompt()
        self.pending_wrap_up = False
        self.switch_after_settlement = False
        now = time()
        resume_at = self._next_day_boundary(now)
        new_anchor = max(self.checkpoint.anchor, now)
        self.ledger.set_pause(self.checkpoint, resume_at, new_anchor)
        self.checkpoint = replace(self.checkpoint, anchor=new_anchor, deduction=0, paused_until=resume_at)
        self._sync_gap_anchor()
        self.intentional_work_since = None
        if self.purpose_activity is not None:
            self.purpose_activity.work_since = None
        self.latest = None
        self.capture_paused.set()
        self.frames.clear()
        self._tracking_status(self._pause_status_text(), now)
        self.ui.refresh_menu()
        self._write_time_flow(logical_day(now, self.settings.triggers.day_start_hour))
        resume_text = datetime.fromtimestamp(resume_at).strftime("%m-%d %H:%M")
        summary = f"已进入今日收工，将在 {resume_text} 自动恢复计时（期间可随时在托盘手动恢复）。"
        if notify:
            self.ui.notify("今日收工", f"{reason}{summary}")
        else:
            log.info("今日收工 | %s%s", reason, summary)
        return summary

    def _resume_tracking(self, *, automatic: bool = False) -> None:
        self._clear_followup()
        self._close_long_away_split()
        now = time()
        new_anchor = (
            max(self.checkpoint.anchor, self.checkpoint.paused_until)
            if automatic
            else max(self.checkpoint.anchor, now)
        )
        self.ledger.clear_pause(self.checkpoint, new_anchor)
        self.motivation_after = max(self.motivation_after, self.checkpoint.paused_until if automatic else now)
        self.checkpoint = replace(self.checkpoint, anchor=new_anchor, deduction=0, paused_until=0.0)
        self._sync_gap_anchor()
        self.latest = None
        self.frames.clear()
        if not self.quiz and not self.checkpoint.explore_started_at:
            self.capture_paused.clear()
        self.next_poll = 0.0
        self.next_capture = 0.0
        self.ui.refresh_menu()
        self._tracking_status("区块 0.0 分钟", now)
        if automatic:
            log.info("已到达 %s，自动恢复工作计时", self._resume_label())
        else:
            self.ui.notify("恢复计时", "已提前结束收工状态，从现在起重新开始记录专注工时。")

    def _toggle_wrap_up(self) -> None:
        if self.checkpoint.explore_started_at:
            self._finish_exploration(self.checkpoint.explore_started_at, return_window=False)
        if self.browse_prompt is not None:
            self._close_browse()
        if self._is_paused():
            self._resume_tracking(automatic=False)
            return
        if self.quiz or self.manual:
            if self.pending_wrap_up:
                if not self.ui.focus_quiz_window():
                    self.ui.notify("今日收工", "正在等待当前结算完成后进入今日收工。")
                return
            if self.quiz and (self.quiz.recall is not None or self.quiz.title.startswith("补测")):
                self.ui.focus_quiz_window()
                self.ui.notify("今日收工", "请先完成当前弹窗验收，再点击今日收工。")
                return
            self.pending_wrap_up = True
            self.ui.refresh_menu()
            self.ui.focus_quiz_window()
            self.ui.notify("今日收工", "当前结算完成后将自动进入今日收工。")
            return
        if self.followup_open:
            self._clear_followup()
        if self.long_away_open:
            self._close_long_away_split()
        self._close_chore_prompt()
        self.pending_wrap_up = True
        self.ui.refresh_menu()
        self._manual_settlement(wrap_up=True)

    def _cancel_manual(self) -> None:
        log.info("已取消手动结算请求 | wrap_up=%s", self.pending_wrap_up)
        self.manual = False
        self.switch_after_settlement = False
        if self.pending_wrap_up:
            self.pending_wrap_up = False
            self.ui.refresh_menu()

    def _manual_settlement(self, *, wrap_up: bool = False) -> None:
        title = "今日收工" if wrap_up else "立即结算"
        log.info("收到手动结算请求 | title=%s paused=%s quiz=%s manual=%s modal=%s polling=%s aw_problem=%s",
                 title, self._is_paused(), bool(self.quiz), self.manual, self.ui.modal, self.polling,
                 bool(self.aw_problem))
        if self._is_paused() and not wrap_up:
            self.ui.notify("今日已收工", f"当前处于今日收工状态（{self._resume_label()} 自动恢复），如需重新计时请先点击「恢复计时」。")
            return
        if self.ui.modal:
            self.ui.notify(title, "请先关闭当前弹窗，再进行结算。")
            return
        if self.quiz or self.manual:
            if not self.ui.focus_quiz_window():
                if self.quiz:
                    self.ui.show_busy(self.quiz.title, "正在处理当前验收，请稍候…")
                else:
                    self.ui.notify(title, "正在处理当前结算请求。")
            return
        self.manual = True
        self.next_poll = 0
        if self.aw_problem:
            self.ui.show_busy(
                title,
                "正在等待 ActivityWatch 重连，恢复后将自动开始本次结算…",
                allow_cancel=True,
                on_cancel=self._cancel_manual,
            )
            return
        self.ui.show_busy(
            title,
            "正在读取工作记录并结算当前区块…" if wrap_up else "正在读取 ActivityWatch 工作记录…",
            allow_cancel=True,
            on_cancel=self._cancel_manual,
        )
        if self.monitoring and not self.polling:
            self._poll()

    def _start_block(self, block: Block, trigger: str, *, next_anchor: float | None = None,
                     away_minutes: float | None = None) -> None:
        self._clear_followup()
        self._close_long_away_split()
        frames = self._frames_for(block.start, block.end, 3)
        target_anchor = block.end if next_anchor is None else next_anchor
        goal, spans = self._block_goals(block)
        spent = self._goal_minutes(goal, block.start, spans)
        record_id = self.ledger.save_pending(block, trigger, self.checkpoint, next_anchor=target_anchor,
                                             goal=goal, goal_spans=spans)
        self.checkpoint = replace(self.checkpoint, anchor=target_anchor, deduction=0)
        self.latest = None
        log.info("开始区块复盘 | #%d trigger=%s 原始 %.2f 分钟，锚点推进至 %s",
                 record_id, trigger, block.raw_seconds / 60, datetime.fromtimestamp(target_anchor).strftime("%H:%M:%S"))
        self._start_quiz(
            Quiz(
                "离开前工时复盘" if trigger == "long_away" else "专注区块复盘",
                block.trace,
                record_id=record_id,
                show_loading=(trigger in {"manual", "long_away"}),
                started_at=block.start,
                ended_at=block.end,
                raw_seconds=block.raw_seconds,
                away_minutes=away_minutes,
                goal=goal,
                spent_minutes=spent,
            ),
            frames,
        )

    def _quiz_hint(self, recall: bool, frame_count: int, recall_trigger: str = "",
                   away_minutes: float | None = None) -> str:
        skip_reason = self.capture.last_skip if self.capture else ""
        if recall and recall_trigger == "distraction":
            source = f"{frame_count} 张截图 + 工作轨迹" if frame_count else "仅工作轨迹"
            return f"依据：{source} · 点选或写下立刻能动手的最小一步，提交后自动切回工作窗口"
        if recall:
            source = f"{frame_count} 张截图 + 工作轨迹" if frame_count else "仅工作轨迹"
            return f"依据：{source} · 一两句话接回打断前的思路和下一步即可"
        open_book = (
            f"离开约 {away_minutes:.0f} 分钟后开卷复盘（可翻看当时材料用自己的话答）"
            if away_minutes is not None and away_minutes > 0 else
            "开卷复盘（可对照材料用自己的话作答）"
        )
        if frame_count:
            return f"{open_book} · 依据：{frame_count} 张截图 + 工作轨迹 · 说清核心推进、取舍或卡点即可"
        reason = f"未截到图：{skip_reason}" if skip_reason else "本段未截到图"
        return f"{open_book} · 依据：仅工作轨迹（{reason}）· 说清核心推进、取舍或卡点即可"

    def _start_quiz(self, quiz: Quiz, frames: tuple[bytes, ...] = (), hint: str = "") -> None:
        self.quiz = quiz
        self.capture_paused.set()
        self.frames.clear()
        quiz.focus = read_focus_state(self.settings.journal, datetime.fromtimestamp(quiz.ended_at or time()))
        if quiz.goal is None and quiz.focus.current is not None:
            quiz.goal = quiz.focus.current.goal
            quiz.spent_minutes = self._focus_minutes(quiz.focus.current)
        quiz.focus_context = _focus_context(quiz.focus, self._filler_for(quiz.focus), goal=quiz.goal,
                                            spent_minutes=quiz.spent_minutes)
        recall_trigger = quiz.recall.trigger if quiz.recall else ""

        def generated(questions):
            if self.quiz is not quiz:
                return
            quiz.questions = questions
            if quiz.record_id is not None:
                self.ledger.save_questions(quiz.record_id, questions)
            used_frames = len(frames) if frames and self.llm.images_allowed else 0
            self._show_quiz(quiz, hint or self._quiz_hint(quiz.recall is not None, used_frames, recall_trigger,
                                                          away_minutes=quiz.away_minutes))

        if quiz.answers:
            self._grade(quiz)
            return
        if quiz.questions:
            self._show_quiz(quiz, hint)
            return
        self.ui.status("正在生成验收题…")
        if quiz.show_loading or self.ui.quiz_window_visible():
            self.ui.show_busy(quiz.title, "正在根据最近工作记录生成验收题，请稍候…")
        self._background(
            lambda: self.llm.generate(quiz.trace, frames, quiz.recall is not None, recall_trigger=recall_trigger,
                                      focus=quiz.focus_context, away_minutes=quiz.away_minutes),
            generated,
            lambda error: self._llm_failed(error) if self.quiz is quiz else None,
        )

    def _dismiss_distraction_quiz(self) -> None:
        quiz = self.quiz
        if quiz and quiz.recall and quiz.recall.trigger == "distraction" and not quiz.answers:
            self._finish_quiz()

    def _observe_distraction_quiz(self, quiz: Quiz, snapshot: Snapshot) -> None:
        limit = self.settings.triggers.distraction_ignore_seconds
        observed_at = quiz.ignore_observed_at
        if (limit <= 0 or quiz.recall is None or quiz.recall.trigger != "distraction" or quiz.answers
                or observed_at is None or snapshot.now <= observed_at or not self.ui.quiz_window_visible()):
            return
        quiz.ignore_observed_at = snapshot.now
        if snapshot.active and snapshot.current is not None and snapshot.current.is_desktop_distraction:
            quiz.ignored_seconds += min(snapshot.now - observed_at, self.settings.poll_seconds * 3)
            if quiz.ignored_seconds >= limit:
                log.info("娱乐停留弹窗长时间未处理，视同跳过并转入轻量二次拉回")
                self._answered(quiz, None)

    def _show_quiz(self, quiz: Quiz, hint: str) -> None:
        def answered(answers):
            quiz.ignore_observed_at = None
            self.actions.put(lambda: self._answered(quiz, answers))

        is_distraction = bool(quiz.recall and quiz.recall.trigger == "distraction")
        submit_label = "提交并切回工作" if is_distraction else "提交答案"
        focus = quiz.focus.current if quiz.focus else None
        summary = focus.summary if focus is not None and (quiz.goal is None or focus.title == quiz.goal.title) else (
            quiz.goal.title if quiz.goal is not None else ""
        )
        if not quiz.recall and quiz.goal is not None:
            summary = " · ".join(part for part in (summary, quiz.goal.description(quiz.spent_minutes)) if part)
        self.ui.quiz(quiz.title, quiz.questions, answered, hint, submit_label=submit_label,
                     focus_summary=summary)
        if is_distraction:
            quiz.ignore_observed_at = time()

    def _recall_anchor(self, step_text: str, *, is_user_step: bool) -> str:
        state = read_focus_state(self.settings.journal, datetime.fromtimestamp(time()))
        focus = state.current
        if focus is None:
            return step_text
        waiting = focus.waiting_steps
        filler = self._filler_for(state)
        if waiting or filler is not None:
            light = filler or next(iter(state.lightweight_todos), None)
            cue = f"{'填缝中' if filler is not None else '可填缝'}：{light.title}" if light is not None else "核对主线进度"
            step = focus.next_step
            if step is not None:
                cue = f"此刻可做：{step.text}"
            anchor = f"🎯 {focus.title} · {cue}"
            if is_user_step and step_text and not any(step.text in step_text for step in waiting):
                return f"{anchor} · 起步：{step_text}" if step_text != focus.anchor else anchor
            return anchor
        anchor = focus.anchor
        return f"{anchor} · 起步：{step_text}" if is_user_step and step_text != anchor else anchor

    def _start_distraction_followup(self, quiz: Quiz, step_text: str, *, is_user_step: bool) -> None:
        if not self.monitoring or not quiz.recall:
            return
        now = time()
        self.followup = DistractionFollowup(
            next_step=step_text,
            is_user_step=is_user_step,
            work_app=quiz.recall.work_app,
            work_title=quiz.recall.work_title,
            work_browser=quiz.recall.work_browser,
            work_window=quiz.recall.work_window,
            distraction_window=quiz.recall.distraction_window or self.last_distraction_window,
            started_at=now,
            last_observed_at=now,
        )

    def _answered(self, quiz: Quiz, answers: list[str] | None) -> None:
        if self.quiz is not quiz:
            return
        is_distraction = bool(quiz.recall and quiz.recall.trigger == "distraction")
        if answers is None:
            if is_distraction:
                focus = read_focus_state(self.settings.journal, datetime.fromtimestamp(time())).current
                self._start_distraction_followup(quiz, _fallback_topic(quiz.trace, focus), is_user_step=False)
            self._book(quiz)
            return
        quiz.answers = answers
        if quiz.record_id is not None:
            self.ledger.save_answers(quiz.record_id, answers)
        if is_distraction and quiz.recall is not None:
            step_text = answers[0].strip()
            self.windows.return_to_work(
                quiz.recall.work_window,
                quiz.recall.distraction_window or self.last_distraction_window,
                fallback_app=quiz.recall.work_app,
                fallback_title=quiz.recall.work_title,
                fallback_browser=quiz.recall.work_browser,
            )
            self.ui.close_quiz_window()
            self._start_distraction_followup(quiz, step_text, is_user_step=True)
            quiz.silent_grading = True
        self._grade(quiz)

    def _grade(self, quiz: Quiz) -> None:
        recall_trigger = quiz.recall.trigger if quiz.recall else ""
        self.ui.status("正在评阅作答…")
        if not quiz.silent_grading:
            self.ui.show_busy(quiz.title, "正在评阅你的作答，请稍候…")
        self._background(
            lambda: self.llm.grade(quiz.questions, quiz.answers, self.settings.scoring,
                                   trace=quiz.trace, recall=quiz.recall is not None,
                                   recall_trigger=recall_trigger, focus=quiz.focus_context),
            lambda grade: self._book(quiz, grade) if self.quiz is quiz else None,
            lambda error: self._llm_failed(error) if self.quiz is quiz else None,
        )

    def _book(self, quiz: Quiz, grade: Grade | None = None) -> None:
        scoring = self.settings.scoring
        focus = quiz.focus.current if quiz.focus else None
        if focus is not None and quiz.goal is not None and focus.title != quiz.goal.title:
            focus = None
        pseudo = bool(quiz.record_id is not None and grade is not None and grade.pseudo_work)
        show_card = pseudo or (self.monitoring and grade is not None
                               and not quiz.silent_grading and self.ui.quiz_window_visible())
        low_grade = False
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
            current_deduction = self.checkpoint.deduction if self.checkpoint else 0.0
            deduction = (0.0 if grade and grade.score >= scoring.pass_score
                         else recall_penalty(max(0, block.raw_seconds - current_deduction), self.settings.triggers))
            if self.checkpoint is not None:
                self.ledger.record_recall(block, self.checkpoint, quiz.recall.trigger, deduction, quiz.questions, quiz.answers, grade)
                self.checkpoint = replace(self.checkpoint, deduction=self.checkpoint.deduction + deduction)
            status_label = RESULT.get(grade.level, "") if grade else "已跳过"
            score = f"得分 {grade.score:g}。{grade.comment}" if grade else "已跳过。"
            result_title = "拉回验收"
            result_message = f"{score}\n本区块扣减 {deduction / 60:.2f} 分钟。"
        if quiz.record_id is not None:
            status, ratio = scoring.result(grade.score) if grade else ("skipped", scoring.skip_ratio)
            low_grade = grade is not None and status in {"partial", "failed"}
            show_card = show_card or low_grade
            credited, cents = self.ledger.settle(quiz.record_id, status, ratio, grade, pseudo_work=pseudo)
            status_label = RESULT["pseudo_work" if pseudo else status]
            settled_cents = cents
            message = self._settlement_message(quiz.record_id, status_label, credited, cents)
            feedback = f"\n得分 {grade.score:g}：{grade.comment}" if grade else ""
            result_title = "请确认这段工时" if pseudo or low_grade else "工作区块已入账"
            if pseudo:
                original_seconds, original_cents = self.ledger.pseudo_work_original(quiz.record_id)
                original_message = (f"本段默认按伪工作记 0 积分。原评阅可入账 {original_seconds / 60:.2f} 分钟 / "
                                    f"{amount_text(original_cents)} {self.settings.reward_unit}。")
                feedback += f"\n{grade.pseudo_work_reason}\n{original_message}"
            result_message = message + feedback
        note_path = None
        attribution = quiz.goal.description(quiz.spent_minutes) if quiz.goal is not None else ""
        if pseudo:
            attribution = " · ".join(part for part in (attribution, f"隐性伪工作（待确认） · {grade.pseudo_work_reason}")
                                     if part)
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
                focus_summary=focus.summary if focus is not None else "",
                goal_attribution=attribution,
            )
            if note_path is not None and result_message:
                result_message += f"\n已记入日记：{note_path.name}"
        if self.monitoring and quiz.record_id is not None and not quiz.title.startswith("补测"):
            if self.pending_wrap_up:
                wrap_summary = self._enter_wrap_up(notify=False)
                result_message = f"{result_message}\n{wrap_summary}" if result_message else wrap_summary
            elif not self._is_paused():
                self._tracking_status("区块 0.0 分钟")
        if result_title:
            self.ui.notify(result_title, result_message.replace("\n", " "))
        self._finish_quiz(keep_window=show_card)
        self._after_settlement()
        if not show_card or not result_title:
            return

        restore_pseudo = None
        restore_work = None
        regrade = None
        if pseudo:
            restore_pseudo = lambda: self._restore_pseudo_work(quiz.record_id, block_start, block_end)
        if low_grade and not pseudo:
            restore_work = lambda: self._restore_work(quiz.record_id, block_start, block_end)
            best_score = grade.score
            correction = ""

            def request_regrade(supplement: str, complete: Callable[[str, bool], None],
                                failure: Callable[[str], None]) -> None:
                def reviewed(review: Grade) -> None:
                    nonlocal best_score, ratio, credited, cents, correction
                    score = max(best_score, review.score)
                    status, new_ratio = scoring.result(score)
                    if new_ratio > ratio:
                        try:
                            credited, cents, balance = self.ledger.adjust_settlement(
                                quiz.record_id, status, new_ratio, replace(review, score=score, level=status),
                            )
                        except (ValueError, sqlite3.Error) as error:
                            failure(str(error))
                            return
                        ratio = new_ratio
                        correction = f"\n当前余额 {amount_text(balance)} {self.settings.reward_unit}。"
                        correction += self._write_work_correction(
                            quiz.record_id, block_start, block_end, credited, cents, reason="补答重判",
                        )
                    best_score = score
                    message = self._settlement_message(quiz.record_id, RESULT[status], credited, cents)
                    complete(f"{message}\n得分 {score:g}：{review.comment}{correction}", status == "passed")

                self._background(
                    lambda: self.llm.grade(quiz.questions, quiz.answers, scoring, trace=quiz.trace,
                                           focus=quiz.focus_context, supplement=supplement),
                    reviewed,
                    lambda _error: failure("重新评阅未完成，请重试。"),
                )

            regrade = request_regrade
        self.ui.show_result(result_title, result_message,
                            focus=quiz.focus if quiz.recall is None and focus is not None else None, grade=grade,
                            focus_settings=self.settings.journal, focus_changed=self._sync_gap_anchor,
                            restore_pseudo=restore_pseudo, restore_work=restore_work, regrade=regrade,
                            on_close=self.stop if not self.monitoring else None)

    def _settlement_message(self, record_id: int, status_label: str, credited: float, cents: int) -> str:
        return (f"#{record_id} {status_label}，入账 {credited / 60:.2f} 分钟，"
                f"奖励 {amount_text(cents)} {self.settings.reward_unit}。")

    def _restore_pseudo_work(self, record_id: int, started_at: float | None, ended_at: float | None) -> str:
        return self._restore_work(record_id, started_at, ended_at, pseudo=True)

    def _restore_work(self, record_id: int, started_at: float | None, ended_at: float | None,
                      *, pseudo: bool = False) -> str:
        reason = "手动确认正常工时"
        credited, cents, balance = self.ledger.adjust_settlement(
            record_id, "passed", self.settings.scoring.pass_ratio,
        )
        correction = self._write_work_correction(record_id, started_at, ended_at, credited, cents,
                                                 reason=reason, pseudo=pseudo)
        unit = self.settings.reward_unit
        return (f"#{record_id} 已恢复 {credited / 60:.2f} 分钟，奖励 {amount_text(cents)} {unit}。"
                f"\n当前余额 {amount_text(balance)} {unit}。{correction}")

    def _write_work_correction(self, record_id: int, started_at: float | None, ended_at: float | None,
                               credited: float, cents: int, *, reason: str, pseudo: bool = False) -> str:
        when = datetime.fromtimestamp(ended_at or time())
        path = append_settlement_correction(
            self.settings.journal, record_id=record_id, credited_seconds=credited,
            reward_cents=cents, reward_unit=self.settings.reward_unit, reason=reason, when=when, pseudo=pseudo,
        )
        day = logical_day(started_at or when.timestamp(), self.settings.triggers.day_start_hour)
        flow_path = self._write_time_flow(day)
        if self.settings.journal.enabled and (path is None or flow_path is None):
            if pseudo:
                raise ValueError("工时已恢复，日记更正未能写完。可点同一按钮重试。")
            return "\n工时已入账，日记更正未能写完。"
        return f"\n更正已记入 {path.name}" if path is not None else ""

    def _after_settlement(self) -> None:
        if self.switch_after_settlement:
            self.switch_after_settlement = False
            self.actions.put(self._choose_next_focus)

    def _choose_next_focus(self) -> None:
        state = read_focus_state(self.settings.journal, datetime.fromtimestamp(time()))
        if not any(item != state.current for item in state.open_todos):
            self.ui.notify("切换焦点", "今天没有其他未完成待办。")
            return
        item = self.ui._choose_focus(state)
        if item is None or state.when.date() != datetime.fromtimestamp(time()).date():
            return
        if item.quadrant == "explore":
            self._start_exploration(item.title, item.budget_minutes)
            return
        if set_focus(self.settings.journal, item.line_index, state.when, expected=item) is None:
            self.ui.notify("切换焦点", FOCUS_WRITE_ERROR)
        self._sync_gap_anchor()

    def _llm_failed(self, error: Exception) -> None:
        quiz = self.quiz
        message = str(error) if isinstance(error, LLMError) else "Kimi 请求未完成"
        if quiz.recall:
            log.warning("拉回提问请求失败，已跳过本次拉回且不扣分 | %s", message)
            if quiz.silent_grading:
                self.ui.notify("拉回验收", "后台评阅未完成，本次不扣减。")
            self._finish_quiz(error=True)
            return
        ratio = self.settings.scoring.fallback_ratio
        credited, cents = self.ledger.settle(
            quiz.record_id, "fallback", ratio, comment=f"{message}（自动保底入账）"
        )
        notice = (
            f"#{quiz.record_id} {message}，已按 {ratio:.0%} 自动保底入账 "
            f"{credited / 60:.2f} 分钟，奖励 {amount_text(cents)} {self.settings.reward_unit}。"
        )
        if self.monitoring and not (quiz and quiz.title.startswith("补测")):
            if self.pending_wrap_up:
                wrap_summary = self._enter_wrap_up(notify=False)
                notice = f"{notice} {wrap_summary}"
            elif not self._is_paused():
                self._tracking_status("区块 0.0 分钟")
        self.ui.notify("验收异常，已自动保底入账", notice)
        self._finish_quiz(error=True)
        self._after_settlement()

    def _finish_quiz(self, *, error: bool = False, keep_window: bool = False) -> None:
        self.quiz = None
        self.next_capture = 0.0
        if self._is_paused() or (self.checkpoint is not None and self.checkpoint.explore_started_at):
            self.capture_paused.set()
        else:
            self.capture_paused.clear()
            self.next_poll = 0.0
        if not keep_window:
            self.ui.close_quiz_window()
        if not self.monitoring and not keep_window:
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
                goal=pending.goal if pending.goal.title else None,
                spent_minutes=self._goal_minutes(pending.goal, pending.started_at) + pending.raw_seconds / 60,
            )
        )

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

    def _redeem(self) -> None:
        unit = self.settings.reward_unit
        presets = [(preset.name, preset.cost) for preset in self.settings.reward_presets]
        chosen = self.ui.redeem_dialog(
            "兑换奖励", self.ledger.balance(), unit, presets,
            currency_rate=self.settings.reward_points_per_yuan,
            rate_multipliers=[(m.name, m.multiplier) for m in self.settings.reward_rate_multipliers],
        )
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

    def demo_distraction(self) -> None:
        end = time()
        block = build_block([Span(end - 720, end, Context("Code.exe", "ledger.py — SQLite 兑换金额 SUM 汇总", "work"))])
        recall = Recall("distraction", block, work_app="Code.exe", work_title="ledger.py")
        self._start_quiz(
            Quiz(RECALL_TITLE["distraction"], block.trace, recall=recall, show_loading=True),
            (demo_frame(self.settings.capture),),
        )

    def demo_browse(self) -> None:
        now = time()
        ended = now - 8 * 60
        self.recent_leisure = LeisureSession("VALORANT.exe", ended - 65 * 60, 65 * 60, ended, ended)
        page = Context("chrome.exe", "手柄体验测评", "distraction", "chrome", "手柄体验测评",
                       "https://www.bilibili.com/video/demo")
        trace = [
            {"app": page.app, "title": "周末怎么安排短途徒步", "url": "https://www.zhihu.com/question/demo", "seconds": 45},
            {"app": page.app, "title": page.page_title, "url": page.url, "seconds": 165},
        ]
        self._start_browse(Snapshot(now, [], page, True, False, True, None, distraction_trace=trace,
                                    browse_spans=[Span(now - 210, now, page)]))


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
    parser.add_argument("--offline", action="store_true", help="联调时使用本地提问与判分")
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
    command.add_argument("--test-distraction", action="store_true", help="联调娱乐停留破冰提问")
    command.add_argument("--test-browse", action="store_true", help="联调刷网页提醒弹窗")
    args = parser.parse_args()
    demo = args.test_quiz or args.test_distraction or args.test_browse
    if args.offline and not demo:
        parser.error("--offline 仅与 --test-quiz、--test-distraction 或 --test-browse 一起使用")
    if args.test_ledger and not any((demo, args.stats, args.bonus, args.redeem,
                                     args.deduct, args.redemptions, args.pending, args.retry is not None,
                                     args.fallback is not None)):
        parser.error("--test-ledger 需要搭配账本命令")
    setup_logging()
    try:
        settings = load_config(args.config.resolve())
        database = settings.database
        if demo or args.test_ledger:
            database = database.with_name(f"{database.stem}.test{database.suffix}")
        ledger = Ledger(database, settings.reward_per_hour)
        try:
            if args.stats:
                print(ledger.stats(args.stats, settings.reward_unit, day_start_hour=settings.triggers.day_start_hour))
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
            if demo or args.retry is not None:
                if args.retry is not None:
                    ledger.pending(args.retry)
                app = App(settings, ledger, monitoring=False, offline=args.offline)
                if args.test_browse:
                    app.actions.put(app.demo_browse)
                    return app.run()
                if args.test_distraction:
                    app.actions.put(app.demo_distraction)
                elif args.test_quiz:
                    app.actions.put(app.demo)
                else:
                    app.actions.put(lambda: app.retry(args.retry))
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
