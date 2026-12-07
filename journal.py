from collections.abc import Iterator
from contextlib import suppress
from datetime import datetime
import logging
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from config import JournalSettings
from ledger import amount_text
from llm_client import Grade, Question, summarize_trace


log = logging.getLogger(__name__)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
TODO_RE = re.compile(r"^[ \t]*[-*][ \t]+\[([ xX])\][ \t]+(.+?)\s*$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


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


def _markdown_lines(lines: list[str]) -> Iterator[tuple[int, str]]:
    offset = 0
    if lines and lines[0].strip().lstrip("\ufeff") == "---":
        offset = next((index + 1 for index in range(1, len(lines)) if lines[index].strip() in {"---", "..."}), 0)
    fence = ""
    for index in range(offset, len(lines)):
        line = lines[index]
        mark = FENCE_RE.match(line.rstrip("\r\n"))
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
            continue
        if mark:
            fence = mark[1]
            continue
        yield index, line.lstrip("\ufeff")


def _section(lines: list[tuple[int, str]], heading: str, end: int) -> tuple[int, int] | None:
    level = _heading_level(heading)
    start = None
    for index, line in lines:
        if start is None:
            if line.strip() == heading:
                start = index
            continue
        match = HEADING_RE.match(line.strip())
        if match and len(match[1]) <= level:
            return start, index
    return (start, end) if start is not None else None


def _insert_under_section(existing: str, section_heading: str, entry: str, *, task: bool = False) -> str:
    heading = section_heading.strip()
    newline = "\r\n" if "\r\n" in existing else "\n"
    lines = existing.splitlines(keepends=True)
    markdown = list(_markdown_lines(lines))
    section = _section(markdown, heading, len(lines))
    adjacent = False
    insert_at = len(lines)
    entry = f"{heading}\n\n{entry}" if section is None else entry
    if section is not None:
        start, insert_at = section
        if task:
            last_task = None
            for index, line in markdown:
                if index <= start:
                    continue
                if index >= insert_at or HEADING_RE.match(line.strip()):
                    insert_at = index
                    break
                if TODO_RE.match(line):
                    last_task = index
            if last_task is not None:
                next_heading = insert_at
                insert_at = last_task + 1
                while insert_at < next_heading and (not lines[insert_at].strip() or lines[insert_at].startswith((" ", "\t"))):
                    insert_at += 1
                adjacent = True
        while insert_at > start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
    before = "".join(lines[:insert_at])
    after = "".join(lines[insert_at:])
    prefix = newline if before and not before.endswith(("\r", "\n")) else ""
    if before and not adjacent and lines[insert_at - 1].strip():
        prefix += newline
    suffix = newline if after and lines[insert_at].strip() and not adjacent else ""
    return before + prefix + entry.replace("\n", newline) + newline + suffix + after


def _append(note_path: Path, heading: str, entry: str, *, task: bool = False) -> Path | None:
    temporary = None
    try:
        target = note_path.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = target.read_bytes().decode("utf-8") if target.exists() else ""
        updated = _insert_under_section(existing, heading, entry, task=task)
        with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=target.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(updated)
        temporary.replace(target)
    except (OSError, UnicodeError) as exc:
        log.warning("写入每日笔记失败 | %s", exc)
        return None
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    log.info("已写入每日笔记 | %s", note_path)
    return note_path


def read_open_todos(settings: JournalSettings, when: datetime | None = None, *, limit: int = 6) -> list[str]:
    path = daily_note_path(settings, when)
    if path is None or limit <= 0:
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    markdown = list(_markdown_lines(lines))
    section = _section(markdown, settings.todo_heading.strip(), len(lines))
    if section is None:
        return []
    start, end = section
    todos = []
    for index, line in markdown:
        match = TODO_RE.match(line) if start < index < end else None
        if match and match[1] == " " and match[2].strip():
            todos.append(match[2].strip())
            if len(todos) == limit:
                break
    return todos


def append_todo(settings: JournalSettings, text: str, when: datetime | None = None) -> Path | None:
    path = daily_note_path(settings, when)
    clean = " ".join(text.split())
    return _append(path, settings.todo_heading, f"- [ ] {clean}", task=True) if path is not None and clean else None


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


def append_browse_note(settings: JournalSettings, *, action: str, trace: list[dict[str, str | float]],
                       context_note: str, question: str, answer: str, when: datetime | None = None) -> Path | None:
    now = when or datetime.now()
    path = daily_note_path(settings, now)
    if path is None:
        return None
    level = min(6, _heading_level(settings.section_heading) + 1)
    lines = [f"{'#' * level} {now:%H:%M} · {action}"]
    _, topics = _topic_summary(trace)
    for label, text in (("背景", context_note), ("网页", topics), ("问", question)):
        if text:
            lines.append(f"- **{label}**：{' '.join(text.split())}")
    if answer.strip():
        lines.extend(_format_answer_lines("答", answer))
    return _append(path, settings.section_heading, "\n".join(lines))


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

    return _append(note_path, settings.section_heading, "\n".join(entry_lines))
