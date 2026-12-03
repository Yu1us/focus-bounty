from datetime import datetime
import logging
from pathlib import Path
import re

from config import JournalSettings
from ledger import amount_text
from llm_client import Grade, Question, summarize_trace


log = logging.getLogger(__name__)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


def daily_note_path(settings: JournalSettings, when: datetime | None = None) -> Path | None:
    if not settings.enabled or settings.directory is None:
        return None
    stamp = when or datetime.now()
    return settings.directory / stamp.strftime(settings.filename_format)


def _heading_level(heading: str) -> int:
    match = HEADING_RE.match(heading.strip())
    return len(match.group(1)) if match else 2


def _format_answer_lines(label: str, text: str) -> list[str]:
    lines = [line.rstrip() for line in text.strip().splitlines()]
    if len(lines) <= 1:
        return [f"- **{label}**：{lines[0] if lines else ''}"]
    result = [f"- **{label}**："]
    result.extend(f"  > {line}" if line else "  >" for line in lines)
    return result


def _insert_under_section(existing: str, section_heading: str, entry: str) -> str:
    heading_clean = section_heading.strip()
    target_level = _heading_level(heading_clean)
    lines = existing.splitlines()
    section_index = None
    for idx, line in enumerate(lines):
        if line.strip() == heading_clean:
            section_index = idx
            break
    if section_index is None:
        prefix = existing.rstrip()
        if prefix:
            return f"{prefix}\n\n{heading_clean}\n\n{entry}\n"
        return f"{heading_clean}\n\n{entry}\n"
    insert_at = len(lines)
    for idx in range(section_index + 1, len(lines)):
        match = HEADING_RE.match(lines[idx].strip())
        if match and len(match.group(1)) <= target_level:
            insert_at = idx
            break
    before = "\n".join(lines[:insert_at]).rstrip()
    after = "\n".join(lines[insert_at:]).lstrip("\n")
    if after:
        return f"{before}\n\n{entry}\n\n{after.rstrip()}\n"
    return f"{before}\n\n{entry}\n"


def _topic_summary(trace: list[dict[str, str | float]]) -> tuple[str, str]:
    summary = summarize_trace(trace)
    activities = summary.get("main_activities", [])
    apps: list[str] = []
    topics: list[str] = []
    for item in activities[:3]:
        app = str(item.get("app", "")).removesuffix(".exe").removesuffix(".EXE")
        title = str(item.get("title", "")).strip()
        if app and app not in apps:
            apps.append(app)
        if title and title not in topics:
            topics.append(title[:80])
    return " / ".join(apps), "；".join(topics)


def append_entry(
    settings: JournalSettings,
    *,
    kind: str,
    trace: list[dict[str, str | float]],
    questions: list[Question],
    answers: list[str],
    grade: Grade | None,
    started_at: float | None = None,
    ended_at: float | None = None,
    raw_seconds: float | None = None,
    reward_cents: int | None = None,
    reward_unit: str = "",
    status_label: str = "",
) -> Path | None:
    if not settings.enabled or settings.directory is None:
        return None
    if not any(answer.strip() for answer in answers):
        return None
    now = datetime.fromtimestamp(ended_at) if ended_at else datetime.now()
    note_path = daily_note_path(settings, now)
    if note_path is None:
        return None

    time_span = now.strftime("%H:%M")
    if started_at and ended_at and ended_at >= started_at:
        start_dt = datetime.fromtimestamp(started_at)
        end_dt = datetime.fromtimestamp(ended_at)
        if start_dt.date() == end_dt.date():
            time_span = f"{start_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M')}"

    apps_text, topics_text = _topic_summary(trace)
    duration_part = f" · {raw_seconds / 60:.1f} 分钟" if raw_seconds and raw_seconds > 0 else ""
    app_part = f"（{apps_text}）" if apps_text else ""
    heading_level = min(6, _heading_level(settings.section_heading) + 1)
    entry_lines = [f"{'#' * heading_level} {time_span} · {kind}{duration_part}{app_part}"]
    if topics_text:
        entry_lines.append(f"- **主题**：{topics_text}")

    multi = len(questions) > 1
    for idx, (question, answer) in enumerate(zip(questions, answers), start=1):
        if not answer.strip():
            continue
        q_label = f"问 {idx}" if multi else "问"
        a_label = f"答 {idx}" if multi else "答"
        entry_lines.append(f"- **{q_label}**：{question['question']}")
        entry_lines.extend(_format_answer_lines(a_label, answer))

    if grade is not None:
        meta_parts = [f"{grade.score:g} 分"]
        if status_label:
            meta_parts.append(status_label)
        if reward_cents is not None and reward_unit:
            meta_parts.append(f"+{amount_text(reward_cents)} {reward_unit}")
        comment = f" — {grade.comment}" if grade.comment else ""
        entry_lines.append(f"- **验收**：{' · '.join(meta_parts)}{comment}")

    entry_text = "\n".join(entry_lines)
    try:
        note_path.parent.mkdir(parents=True, exist_ok=True)
        existing = note_path.read_text(encoding="utf-8") if note_path.exists() else ""
        updated = _insert_under_section(existing, settings.section_heading, entry_text)
        note_path.write_text(updated, encoding="utf-8", newline="\n")
        log.info("已写入每日复盘笔记 | %s", note_path)
        return note_path
    except OSError as exc:
        log.warning("写入每日复盘笔记失败 | %s", exc)
        return None
