from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time as wall_time, timedelta

from aw_tracker import Span
from config import Triggers


def logical_day(timestamp: float, day_start_hour: int) -> date:
    return (datetime.fromtimestamp(timestamp) - timedelta(hours=day_start_hour)).date()


def logical_day_start(day: date, day_start_hour: int) -> float:
    return datetime.combine(day, wall_time(hour=day_start_hour)).timestamp()


def split_by_day(work: list[Span], cutoff: float,
                 day_start_hour: int) -> tuple[list[tuple[date, float, list[Span]]], list[Span]]:
    previous: dict[date, tuple[float, list[Span]]] = {}
    current: list[Span] = []
    for span in work:
        if span.end <= span.start:
            continue
        cursor = span.start
        while cursor < span.end and cursor < cutoff:
            day = logical_day(cursor, day_start_hour)
            next_boundary = logical_day_start(day + timedelta(days=1), day_start_hour)
            if next_boundary <= cursor:
                break
            stop = min(span.end, cutoff, next_boundary)
            if stop > cursor:
                bucket = previous.setdefault(day, (min(cutoff, next_boundary), []))
                bucket[1].append(replace(span, start=cursor, end=stop))
            cursor = stop
        if span.end > cutoff:
            start = max(span.start, cutoff)
            if span.end > start:
                current.append(replace(span, start=start, end=span.end))
    ordered = [(day, boundary, spans) for day, (boundary, spans) in sorted(previous.items())]
    return ordered, current


@dataclass(frozen=True)
class Block:
    start: float
    end: float
    raw_seconds: float
    main_app: str
    trace: list[dict[str, str | float]]


def build_block(work: list[Span], limit: float = float("inf")) -> Block | None:
    if not work:
        return None
    total = 0.0
    end = work[0].start
    apps: Counter[str] = Counter()
    trace: list[dict[str, str | float]] = []
    for span in work:
        duration = min(span.end - span.start, limit - total)
        if duration <= 0:
            break
        context = span.context
        entry = {"app": context.app, "title": (context.page_title or context.title)[:240],
                 "url": context.url[:420], "seconds": duration}
        apps[context.app] += duration
        same_context = trace and all(trace[-1][key] == entry[key] for key in ("app", "title", "url"))
        if same_context and span.start <= end + 2:
            trace[-1]["seconds"] = float(trace[-1]["seconds"]) + duration
        if not same_context or span.start > end + 2:
            trace.append(entry)
        total += duration
        end = span.start + duration
    for row in trace[-40:]:
        row["seconds"] = round(float(row["seconds"]), 1)
    return Block(work[0].start, end, total, apps.most_common(1)[0][0], trace[-40:])


@dataclass(frozen=True)
class LongAwaySplit:
    gap_start: float
    gap_end: float
    block: Block
    net_seconds: float

    @property
    def key(self) -> str:
        return f"{self.gap_start:.3f}:{self.gap_end:.3f}"


def find_long_away_split(work: list[Span], afk_gaps: list[tuple[float, float]], deduction: float,
                         min_work_seconds: float) -> LongAwaySplit | None:
    if not work or not afk_gaps:
        return None
    for gap_start, gap_end in reversed(afk_gaps):
        if gap_end <= gap_start:
            continue
        pre_work = [replace(span, end=min(span.end, gap_start)) for span in work if span.start < gap_start]
        block = build_block(pre_work)
        if not block:
            continue
        net_seconds = max(0.0, block.raw_seconds - deduction)
        if net_seconds >= min_work_seconds:
            return LongAwaySplit(gap_start, gap_end, block, net_seconds)
    return None


def recall_penalty(progress: float, triggers: Triggers) -> float:
    deduction = (progress * triggers.penalty_value if triggers.penalty_mode == "ratio"
                 else triggers.penalty_value * 60)
    return min(progress, deduction)
