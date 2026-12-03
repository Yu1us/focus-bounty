from collections import Counter
from dataclasses import dataclass

from aw_tracker import Span
from config import Triggers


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


def recall_penalty(progress: float, triggers: Triggers) -> float:
    deduction = (progress * triggers.penalty_value if triggers.penalty_mode == "ratio"
                 else triggers.penalty_value * 60)
    return min(progress, deduction)
