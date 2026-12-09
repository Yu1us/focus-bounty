from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
import logging
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from types import EllipsisType

from config import JournalSettings
from focus import BUDGET_TOKEN, QUADRANT_LABELS, Goal, logical_day, parse_budget
from ledger import amount_text
from llm_client import Grade, MotivationFollowup, Question, summarize_trace


log = logging.getLogger(__name__)
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*)$")
TODO_RE = re.compile(r"^(?:([ \t]+)[-*+]|[-*])[ \t]+\[([ xX-])\](?:[ \t]+([^\r\n]*))?(?=[\r\n]|$)")
NECESSITY_RE = re.compile(r"^([ \t]+)[-*+][ \t]+必要性[：:][ \t]*([^\r\n]*)")
FOCUS_PREFIX = re.compile(r"^(?:🎯(?:[ \t]+|$))+")
WAITING_TAG = re.compile(r"(?:^|[ \t]+)#等待(?:[ \t]+#等待)*$")
LIGHTWEIGHT_TAG = re.compile(r"(?:^|[ \t]+)#轻(?:[ \t]+#轻)*$")
FENCE_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})(.*)$")
LIST_RE = re.compile(r"^(?:[-*+]|\d{1,9}[.)])[ \t]+")
QUADRANT_TAGS = {label: name for name, label in QUADRANT_LABELS.items()}
# Ignore caret tags from older journal entries so they stay out of task titles.
GOAL_TAG = re.compile(
    r"(?:^|[ \t]+)(?:#(?P<quadrant>" + "|".join(QUADRANT_TAGS)
    + rf")|(?P<budget>@{BUDGET_TOKEN})|\^\S+)(?=$|[ \t])"
)
WRITE_LOCK = Lock()


@dataclass(frozen=True)
class FocusStep:
    text: str
    done: bool
    line_index: int
    waiting: bool = False


@dataclass(frozen=True)
class TodoItem:
    title: str
    status: str
    focused: bool
    line_index: int
    body_end: int
    necessity: str
    necessity_index: int | None
    steps: tuple[FocusStep, ...]
    lightweight: bool = False
    quadrant: str = ""
    budget_minutes: int | None = None

    def same_snapshot(self, other: "TodoItem | None") -> bool:
        def snapshot(item: TodoItem):
            return (
                item.goal, item.status, item.focused, item.necessity, item.lightweight,
                item.body_end - item.line_index,
                item.necessity_index - item.line_index if item.necessity_index is not None else None,
                tuple((step.text, step.done, step.waiting, step.line_index - item.line_index) for step in item.steps),
            )

        return other is not None and snapshot(self) == snapshot(other)

    @property
    def goal(self) -> Goal:
        return Goal(self.title, self.quadrant, self.budget_minutes)

    @property
    def quadrant_label(self) -> str:
        return QUADRANT_LABELS.get(self.quadrant, "")

    @property
    def waiting_steps(self) -> tuple[FocusStep, ...]:
        return tuple(step for step in self.steps if not step.done and step.waiting)

    @property
    def actionable_steps(self) -> tuple[FocusStep, ...]:
        return tuple(step for step in self.steps if not step.done and not step.waiting)

    @property
    def next_step(self) -> FocusStep | None:
        return next(iter(self.actionable_steps), None)

    @property
    def anchor(self) -> str:
        step = self.next_step
        return step.text if step is not None else self.title

    @property
    def summary(self) -> str:
        step = self.next_step
        if step is not None:
            return f"{self.title} · 下一步：{step.text}"
        return f"{self.title} · 等待推进中" if self.waiting_steps else self.title


@dataclass(frozen=True)
class FocusState:
    when: datetime
    items: tuple[TodoItem, ...]

    @property
    def open_todos(self) -> tuple[TodoItem, ...]:
        return tuple(item for item in self.items if item.status == " " and item.title)

    @property
    def lightweight_todos(self) -> tuple[TodoItem, ...]:
        return tuple(item for item in self.open_todos if item.lightweight and not item.focused
                     and item.quadrant != "explore")

    @property
    def current(self) -> TodoItem | None:
        return next((item for item in self.items if item.focused and item.status == " " and item.title), None)


def daily_note_path(settings: JournalSettings, when: datetime | None = None) -> Path | None:
    if not settings.enabled or settings.directory is None:
        return None
    stamp = when or datetime.now()
    return settings.directory / stamp.strftime(settings.filename_format)


def read_daily_context_excerpt(settings: JournalSettings, when: datetime | None = None, *, limit: int = 1000) -> str:
    path = daily_note_path(settings, when)
    if path is None or limit <= 0:
        return ""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return ""
    body = "\n".join(lines[_frontmatter_end(lines):]).strip()
    return re.sub(r"\n(?:[ \t]*\n)+", "\n\n", body)[:limit].rstrip()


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


def _frontmatter_end(lines: list[str]) -> int:
    if not lines or lines[0].lstrip("\ufeff").rstrip() != "---":
        return 0
    return next((index + 1 for index in range(1, len(lines)) if lines[index].rstrip() in {"---", "..."}), 0)


def _markdown_lines(lines: list[str]) -> tuple[list[tuple[int, str]], int, set[int]]:
    markdown: list[tuple[int, str]] = []
    open_list_fences: set[int] = set()
    fence = ""
    fence_base = list_indent = 0
    list_at = 0
    end = len(lines)
    for index in range(_frontmatter_end(lines), len(lines)):
        line = lines[index].lstrip("\ufeff").rstrip("\r\n")
        indent_text = line[:len(line) - len(line.lstrip(" \t"))]
        indent = len(indent_text.expandtabs(4))
        mark = FENCE_RE.match(line)
        if fence:
            if fence_base == 0 or indent >= fence_base or not line.strip():
                if mark and indent <= fence_base + 3 and mark[2].startswith(fence) and not mark[3].strip():
                    fence = ""
                    end = len(lines)
                continue
            open_list_fences.add(list_at)
            fence = ""
        if line.strip() and indent < list_indent:
            list_indent = 0
        bullet = LIST_RE.match(line)
        if bullet:
            list_indent = len(bullet[0].expandtabs(4))
            list_at = index
        if mark and indent <= list_indent + 3:
            fence, fence_base = mark[2], list_indent
            if fence_base == 0:
                end = index
                markdown.append((index, line.lstrip()))
            continue
        if not (list_indent and HEADING_RE.match(line)):
            markdown.append((index, line))
    if fence and fence_base:
        open_list_fences.add(list_at)
    return markdown, end, open_list_fences


def _section(lines: list[tuple[int, str]], heading: str, end: int) -> tuple[int, int] | None:
    level = _heading_level(heading)
    start = None
    for index, line in lines:
        if start is None:
            if line.strip() == heading and not line.startswith("    ") and not line.lstrip(" ").startswith("\t"):
                start = index
            continue
        match = HEADING_RE.match(line)
        if match and len(match[1]) <= level:
            return start, index
    return (start, end) if start is not None else None


def _insert_under_section(existing: str, section_heading: str, entry: str, *, task: bool = False) -> str:
    heading = section_heading.strip()
    newline = "\r\n" if "\r\n" in existing else "\n"
    lines = existing.splitlines(keepends=True)
    markdown, end, _ = _markdown_lines(lines)
    section = _section(markdown, heading, end)
    adjacent = False
    insert_at = end
    if section is None:
        entry = f"{heading}\n\n{entry}" if entry else heading
    if section is not None:
        start, insert_at = section
        if task:
            last_task = None
            task_end = None
            for index, line in markdown:
                if index <= start:
                    continue
                if index >= insert_at or HEADING_RE.match(line):
                    insert_at = min(index, insert_at)
                    break
                match = TODO_RE.match(line)
                if match and not match[1]:
                    last_task = index
                    task_end = None
                elif last_task is not None and task_end is None and line.strip() and not line.startswith((" ", "\t")):
                    task_end = index
            if last_task is not None:
                insert_at = _todo_end(lines, last_task, task_end if task_end is not None else insert_at)
                adjacent = True
        while insert_at > start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
    before = "".join(lines[:insert_at])
    after = "".join(lines[insert_at:])
    prefix = newline if before and not before.endswith(("\r", "\n")) else ""
    if before and not adjacent and lines[insert_at - 1].strip():
        prefix += newline
    suffix = newline if after and lines[insert_at].strip() and not adjacent else ""
    bom = "\ufeff" if not before and after.startswith("\ufeff") else ""
    return bom + before + prefix + entry.replace("\n", newline) + newline + suffix + after[len(bom):]


def _read_note(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write(note_path: Path, edit: Callable[[str], str | None], *, create: bool = False) -> Path | None:
    with WRITE_LOCK:
        temporary = None
        try:
            target = note_path.resolve()
            original = _read_note(target)
            if original is None and not create:
                return None
            existing = (original or b"").decode("utf-8")
            updated = edit(existing)
            if updated is None:
                return None
            if updated == existing:
                return note_path
            target.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=target.parent, delete=False) as file:
                temporary = Path(file.name)
                file.write(updated)
            if _read_note(target) != original:
                log.warning("每日笔记在写入期间已被修改 | %s", note_path)
                return None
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


def _append(note_path: Path, settings: JournalSettings, now: datetime, entry: str) -> Path | None:
    def edit(existing: str) -> str:
        lines = existing.splitlines(keepends=True)
        state = FocusState(now, _todo_items(lines, settings.todo_heading))
        current = state.current
        _mark_focus(lines, state.items, current.line_index if current is not None else None)
        return _insert_under_section("".join(lines), settings.section_heading, entry)

    return _write(note_path, edit, create=True)


def _todo_end(lines: list[str], index: int, end: int) -> int:
    offset = index + 1
    while offset < end and (not lines[offset].strip() or lines[offset].startswith((" ", "\t"))):
        offset += 1
    while offset > index + 1 and not lines[offset - 1].strip():
        offset -= 1
    return offset


def _parse_todo_meta(text: str) -> tuple[Goal, bool]:
    quadrant = ""
    budget = None

    def extract(match: re.Match[str]) -> str:
        nonlocal quadrant, budget
        if match["quadrant"]:
            quadrant = QUADRANT_TAGS[match["quadrant"]]
        if match["budget"]:
            value = parse_budget(match["budget"])
            if value is None:
                return match[0]
            budget = value
        return ""

    title, light = LIGHTWEIGHT_TAG.subn("", GOAL_TAG.sub(extract, text).rstrip())
    return Goal(title.strip(), quadrant, budget), bool(light)


def _todo_text(goal: Goal, lightweight: bool) -> str:
    tags = [goal.title]
    if goal.quadrant in QUADRANT_LABELS:
        tags.append(f"#{QUADRANT_LABELS[goal.quadrant]}")
    if goal.budget_minutes is not None and goal.budget_minutes > 0:
        tags.append(f"@{goal.budget_minutes}m")
    if lightweight:
        tags.append("#轻")
    return " ".join(tags)


def _todo_items(lines: list[str], heading: str) -> tuple[TodoItem, ...]:
    markdown, last, open_list_fences = _markdown_lines(lines)
    section = _section(markdown, heading.strip(), last)
    if section is None:
        return ()
    start, end = section
    rows = [(index, line) for index, line in markdown if start < index < end and line.strip()]
    items = []
    for position, (index, line) in enumerate(rows):
        match = TODO_RE.match(line)
        if not match or match[1]:
            continue
        raw = match[3] or ""
        prefix = FOCUS_PREFIX.match(raw)
        goal, lightweight = _parse_todo_meta(FOCUS_PREFIX.sub("", raw).strip())
        necessity = ""
        necessity_index = None
        steps = []
        boundary = end
        for offset in range(position + 1, len(rows)):
            child_index, child = rows[offset]
            if not child.startswith((" ", "\t")) or HEADING_RE.match(child):
                boundary = child_index
                break
            step = TODO_RE.match(child)
            if step and step[2] != "-":
                text, waiting = WAITING_TAG.subn("", (step[3] or "").strip())
                if text:
                    steps.append(FocusStep(text, step[2] != " ", child_index, bool(waiting) and step[2] == " "))
            detail = NECESSITY_RE.match(child)
            if detail and necessity_index is None:
                necessity, necessity_index = detail[2].strip(), child_index
        # Insert before the children of a malformed fence so its code stays with its original list item.
        body_end = index + 1 if index in open_list_fences else _todo_end(lines, index, boundary)
        items.append(TodoItem(goal.title, match[2], bool(prefix), index, body_end, necessity, necessity_index,
                              tuple(steps), lightweight, goal.quadrant, goal.budget_minutes))
    return tuple(items)


def read_focus_state(settings: JournalSettings, when: datetime | None = None) -> FocusState:
    now = when or datetime.now()
    path = daily_note_path(settings, now)
    try:
        original = path.read_bytes() if path is not None else b""
        return FocusState(now, _todo_items(original.decode("utf-8").splitlines(keepends=True), settings.todo_heading))
    except (OSError, UnicodeError):
        return FocusState(now, ())


def read_open_todos(settings: JournalSettings, when: datetime | None = None, *, limit: int = 6) -> list[str]:
    return [item.title for item in read_focus_state(settings, when).open_todos[:limit]] if limit > 0 else []


def _mark_focus(lines: list[str], items: tuple[TodoItem, ...], target: int | None) -> None:
    for item in items:
        if not item.focused and item.line_index != target:
            continue
        index = item.line_index
        original = lines[index]
        line = original.lstrip("\ufeff")
        match = TODO_RE.match(line)
        start, end = match.span(3)
        marker = "🎯 " if index == target else ""
        bom = original[:len(original) - len(line)]
        lines[index] = bom + line[:start] + marker + FOCUS_PREFIX.sub("", match[3]) + line[end:]


def _resolve_open_target(state: FocusState, line_index: int | None, expected: TodoItem | None) -> TodoItem | None:
    if line_index is None:
        target = state.current
        return target if expected is None or expected.same_snapshot(target) else None

    todos = state.open_todos
    exact = next((item for item in todos if item.line_index == line_index), None)
    if expected is None or expected.same_snapshot(exact):
        return exact

    # The item at this line may have been completed since the snapshot.
    at_line = next((item for item in state.items if item.line_index == line_index), None)
    if at_line is not None and at_line.title == expected.title:
        return None

    matches = [item for item in todos if item.same_snapshot(expected)]
    return matches[0] if len(matches) == 1 else None


def set_focus(settings: JournalSettings, line_index: int, when: datetime | None = None, *,
              expected: TodoItem | None = None) -> Path | None:
    now = when or datetime.now()
    path = daily_note_path(settings, now)
    if path is None:
        return None

    def edit(existing: str) -> str | None:
        lines = existing.splitlines(keepends=True)
        state = FocusState(now, _todo_items(lines, settings.todo_heading))
        target = _resolve_open_target(state, line_index, expected)
        if target is None:
            return None
        _mark_focus(lines, state.items, target.line_index)
        return "".join(lines)

    return _write(path, edit)


def append_todo(settings: JournalSettings, text: str, when: datetime | None = None, *,
                set_as_focus: bool = False, lightweight: bool = False, quadrant: str | None = None,
                budget_minutes: int | None = None) -> Path | None:
    now = when or datetime.now()
    path = daily_note_path(settings, now)
    goal, tagged = _parse_todo_meta(FOCUS_PREFIX.sub("", " ".join(text.split())))
    if path is None or not goal.title:
        return None
    content = _todo_text(Goal(goal.title, goal.quadrant if quadrant is None else quadrant,
                              goal.budget_minutes if budget_minutes is None else budget_minutes), lightweight or tagged)

    def edit(existing: str) -> str:
        lines = existing.splitlines(keepends=True)
        state = FocusState(now, _todo_items(lines, settings.todo_heading))
        current = state.current
        _mark_focus(lines, state.items, current.line_index if current is not None and not set_as_focus else None)
        marker = "🎯 " if set_as_focus else ""
        return _insert_under_section("".join(lines), settings.todo_heading, f"- [ ] {marker}{content}", task=True)

    return _write(path, edit, create=True)


def _edit_open_todo(settings: JournalSettings, when: datetime | None, expected: TodoItem | None,
                    edit: Callable[[list[str], TodoItem], bool], *, line_index: int | None = None,
                    clear: bool = False, normalize_focus: bool = True) -> Path | None:
    now = when or datetime.now()
    path = daily_note_path(settings, now)
    if path is None:
        return None

    def update(existing: str) -> str | None:
        lines = existing.splitlines(keepends=True)
        state = FocusState(now, _todo_items(lines, settings.todo_heading))
        target = _resolve_open_target(state, line_index, expected)
        if target is None:
            return None
        if normalize_focus:
            current = state.current
            keep_focus = current is not None and not (clear and current == target)
            _mark_focus(lines, state.items, current.line_index if keep_focus else None)
        if clear and not normalize_focus:
            _mark_focus(lines, (target,), None)
        return "".join(lines) if edit(lines, target) else None

    return _write(path, update)


def _set_status(lines: list[str], index: int, status: str) -> None:
    line = lines[index]
    visible = line.lstrip("\ufeff")
    start = TODO_RE.match(visible).start(2) + len(line) - len(visible)
    lines[index] = line[:start] + status + line[start + 1:]


def _set_tag(lines: list[str], index: int, tag: re.Pattern[str], suffix: str) -> None:
    original = lines[index]
    visible = original.lstrip("\ufeff")
    match = TODO_RE.match(visible)
    text = match[3].rstrip(" \t")
    start = match.start(3) + len(original) - len(visible)
    lines[index] = original[:start] + tag.sub("", text) + suffix + original[start + len(text):]


def _set_todo_meta(lines: list[str], item: TodoItem, *, quadrant: str | None = None,
                   budget_minutes: int | None | EllipsisType = ..., lightweight: bool | None = None) -> None:
    index = item.line_index
    original = lines[index]
    visible = original.lstrip("\ufeff")
    match = TODO_RE.match(visible)
    text = match[3].rstrip(" \t")
    prefix = FOCUS_PREFIX.match(text)
    start = match.start(3) + len(original) - len(visible)
    goal = Goal(item.title, item.quadrant if quadrant is None else quadrant,
                item.budget_minutes if budget_minutes is ... else budget_minutes)
    content = _todo_text(goal, item.lightweight if lightweight is None else lightweight)
    lines[index] = original[:start] + (prefix[0] if prefix else "") + content + original[start + len(text):]


def update_todo_meta(settings: JournalSettings, line_index: int, when: datetime | None = None, *,
                     expected: TodoItem | None = None, quadrant: str | None = None,
                     budget_minutes: int | None | EllipsisType = ..., clear_focus: bool = False) -> Path | None:
    def edit(lines: list[str], item: TodoItem) -> bool:
        _set_todo_meta(lines, item, quadrant=quadrant, budget_minutes=budget_minutes)
        return True

    return _edit_open_todo(settings, when, expected, edit, line_index=line_index, clear=clear_focus)


def toggle_todo_lightweight(settings: JournalSettings, line_index: int, when: datetime | None = None, *,
                            expected: TodoItem | None = None) -> Path | None:
    def edit(lines: list[str], item: TodoItem) -> bool:
        _set_todo_meta(lines, item, lightweight=not item.lightweight)
        return True

    return _edit_open_todo(settings, when, expected, edit, line_index=line_index)


def complete_todo(settings: JournalSettings, line_index: int, when: datetime | None = None, *,
                  expected: TodoItem | None = None) -> Path | None:
    return _resolve_todo(settings, when, expected, "x", line_index=line_index)


def toggle_focus_step(settings: JournalSettings, step_index: int, when: datetime | None = None, *,
                      expected: TodoItem | None = None) -> Path | None:
    def edit(lines: list[str], current: TodoItem) -> bool:
        if not 0 <= step_index < len(current.steps):
            return False
        step = current.steps[step_index]
        _set_status(lines, step.line_index, " " if step.done else "x")
        if step.waiting:
            _set_tag(lines, step.line_index, WAITING_TAG, "")
        return True

    return _edit_open_todo(settings, when, expected, edit)


def toggle_focus_step_waiting(settings: JournalSettings, step_index: int, when: datetime | None = None, *,
                              expected: TodoItem | None = None) -> Path | None:
    def edit(lines: list[str], current: TodoItem) -> bool:
        if not 0 <= step_index < len(current.steps) or current.steps[step_index].done:
            return False
        step = current.steps[step_index]
        _set_tag(lines, step.line_index, WAITING_TAG, "" if step.waiting else " #等待")
        return True

    return _edit_open_todo(settings, when, expected, edit)


def _resolve_todo(settings: JournalSettings, when: datetime | None, expected: TodoItem | None,
                  status: str, *, line_index: int | None = None) -> Path | None:
    def edit(lines: list[str], current: TodoItem) -> bool:
        _set_status(lines, current.line_index, status)
        return True

    return _edit_open_todo(settings, when, expected, edit, line_index=line_index, clear=True)


def complete_focus(settings: JournalSettings, when: datetime | None = None, *,
                   expected: TodoItem | None = None) -> Path | None:
    return _resolve_todo(settings, when, expected, "x")


def defer_focus(settings: JournalSettings, when: datetime | None = None, *,
                expected: TodoItem | None = None) -> Path | None:
    return _resolve_todo(settings, when, expected, " ")


def drop_focus(settings: JournalSettings, when: datetime | None = None, *,
               expected: TodoItem | None = None) -> Path | None:
    return _resolve_todo(settings, when, expected, "-")


def _todo_newline(lines: list[str], index: int) -> str:
    parent = lines[index]
    return "\r\n" if parent.endswith("\r\n") or (not parent.endswith("\n") and any(
        line.endswith("\r\n") for line in lines
    )) else "\n"


def _step_indent(lines: list[str], item: TodoItem, default: str = "  ") -> str:
    return TODO_RE.match(lines[item.steps[0].line_index].lstrip("\ufeff"))[1] if item.steps else default


def _insert_steps(lines: list[str], end: int, additions: list[str], newline: str) -> None:
    if not lines[end - 1].endswith(("\r", "\n")):
        lines[end - 1] += newline
    lines[end:end] = additions


def append_focus_step(settings: JournalSettings, text: str, when: datetime | None = None, *,
                      waiting: bool = False, expected: TodoItem | None = None) -> Path | None:
    clean, tagged = WAITING_TAG.subn("", " ".join(text.split()))
    if not clean:
        return None

    def edit(lines: list[str], current: TodoItem) -> bool:
        newline = _todo_newline(lines, current.line_index)
        indent = _step_indent(lines, current)
        suffix = " #等待" if waiting or tagged else ""
        _insert_steps(lines, current.body_end, [f"{indent}- [ ] {clean}{suffix}{newline}"], newline)
        return True

    return _edit_open_todo(settings, when, expected, edit)


def _clean_focus_steps(steps: list[str] | tuple[str, ...], known: set[str]) -> list[str]:
    cleaned = []
    for step in steps:
        clean, tagged = WAITING_TAG.subn("", " ".join(step.split()))
        key = clean.casefold()
        if clean and key not in known:
            known.add(key)
            cleaned.append(f"{clean} #等待" if tagged else clean)
    return cleaned


def _append_new_focus_steps(lines: list[str], current: TodoItem, steps: list[str] | tuple[str, ...],
                            indent: str, newline: str) -> None:
    known = {" ".join(step.text.split()).casefold() for step in current.steps}
    additions = [f"{indent}- [ ] {text}{newline}" for text in _clean_focus_steps(steps, known)]
    if additions:
        _insert_steps(lines, current.body_end, additions, newline)


def append_focus_steps(settings: JournalSettings, steps: list[str] | tuple[str, ...], when: datetime | None = None, *,
                       expected: TodoItem | None = None) -> Path | None:
    def edit(lines: list[str], current: TodoItem) -> bool:
        fallback = NECESSITY_RE.match(lines[current.necessity_index])[1] if current.necessity_index is not None else "  "
        _append_new_focus_steps(lines, current, steps, _step_indent(lines, current, fallback),
                                _todo_newline(lines, current.line_index))
        return True

    return _edit_open_todo(settings, when, expected, edit, normalize_focus=False)


def sync_focus_steps(settings: JournalSettings, steps: list[str] | tuple[str, ...], when: datetime | None = None, *,
                     expected: TodoItem | None = None, quadrant: str | None = None,
                     budget_minutes: int | None | EllipsisType = ..., clear_focus: bool = False) -> Path | None:
    cleaned = _clean_focus_steps(steps, set())

    def edit(lines: list[str], current: TodoItem) -> bool:
        if ((quadrant is not None and quadrant != current.quadrant)
                or (budget_minutes is not ... and budget_minutes != current.budget_minutes)):
            _set_todo_meta(lines, current, quadrant=quadrant, budget_minutes=budget_minutes)

        start = current.line_index
        markdown, _, _ = _markdown_lines(lines[start:])
        open_rows = []
        for offset, line in markdown[1:]:
            if line.strip() and (not line.startswith((" ", "\t")) or HEADING_RE.match(line)):
                break
            match = TODO_RE.match(line)
            if match and match[1] and match[2] == " ":
                open_rows.append((start + offset, match[1]))

        for (index, indent), text in zip(open_rows, cleaned):
            newline = lines[index][len(lines[index].rstrip("\r\n")):]
            lines[index] = f"{indent}- [ ] {text}{newline}"
        for index, _ in reversed(open_rows[len(cleaned):]):
            del lines[index]

        if len(cleaned) > len(open_rows):
            if open_rows:
                index, indent = open_rows[-1]
                end = index + 1
            if not open_rows:
                index, end = start, current.body_end
                fallback = NECESSITY_RE.match(lines[current.necessity_index])[1] if current.necessity_index is not None else "  "
                indent = _step_indent(lines, current, fallback)
            newline = _todo_newline(lines, index)
            _insert_steps(lines, end, [f"{indent}- [ ] {text}{newline}" for text in cleaned[len(open_rows):]], newline)
        return True

    return _edit_open_todo(settings, when, expected, edit, clear=clear_focus, normalize_focus=False)


def apply_focus_analysis(settings: JournalSettings, *, verdict_label: str, reason: str, steps: list[str] | tuple[str, ...],
                         when: datetime | None = None, expected: TodoItem | None = None, quadrant: str | None = None,
                         budget_minutes: int | None | EllipsisType = ..., clear_focus: bool = False) -> Path | None:
    detail = " ".join(f"{verdict_label} — {reason}".split())

    def edit(lines: list[str], current: TodoItem) -> bool:
        index = current.line_index
        newline = _todo_newline(lines, index)
        if current.goal != Goal(current.title) or quadrant is not None or budget_minutes is not ...:
            _set_todo_meta(lines, current, quadrant=quadrant, budget_minutes=budget_minutes)
        indent = "  "
        if current.necessity_index is not None:
            detail_index = current.necessity_index
            original = lines[detail_index]
            match = NECESSITY_RE.match(original)
            indent = match[1]
            content_end = match.start(2) + len(match[2].rstrip(" \t"))
            lines[detail_index] = original[:match.start(2)] + detail + original[content_end:]
        indent = _step_indent(lines, current, indent)
        _append_new_focus_steps(lines, current, steps, indent, newline)
        if current.necessity_index is None:
            if not lines[index].endswith(("\r", "\n")):
                lines[index] += newline
            lines.insert(index + 1, f"{indent}- 必要性：{detail}{newline}")
        return True

    return _edit_open_todo(settings, when, expected, edit, clear=clear_focus)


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
    return _append(path, settings, now, "\n".join(lines))


def append_motivation_moment(settings: JournalSettings, *, when: datetime, day_start_hour: int, moment: str,
                             away_range: str = "", away_minutes: float | None = None,
                             followup: MotivationFollowup | None = None,
                             options_chosen: tuple[str, ...] = (), extra: str = "") -> Path | None:
    day = logical_day(when.timestamp(), day_start_hour)
    path = daily_note_path(settings, datetime.combine(day, when.time()))
    if path is None:
        return None
    label = followup.label if followup is not None else "?"
    lines = [f"- {when:%H:%M} `[{label}]` {' '.join(moment.split())}"]
    if away_range and away_minutes is not None:
        lines.append(f"  - 离开：{away_range}（约 {away_minutes:.0f} 分钟）")
    if followup is not None:
        options = " / ".join(followup.options)
        lines.append(f"  - 追问：{followup.question}（选项：{options}）")
        parts = list(options_chosen)
        if extra.strip():
            parts.append(f"补充：{' '.join(extra.split())}")
        lines.append(f"  - 回答：{'；'.join(parts) or '（未回答）'}")
    entry = "\n".join(lines)
    return _write(path, lambda existing: _insert_under_section(existing, settings.motivation_heading, entry),
                  create=True)


def upsert_time_flow_summary(settings: JournalSettings, body_markdown: str, when: datetime | None = None) -> Path | None:
    path = daily_note_path(settings, when)
    if path is None:
        return None
    heading = settings.flow_heading.strip()
    body = "\n".join(body_markdown.splitlines()).strip("\n")

    def edit(existing: str) -> str:
        if existing == "\ufeff":
            return existing + _insert_under_section("", heading, body)
        newline = "\r\n" if "\r\n" in existing else "\n"
        lines = existing.splitlines(keepends=True)
        markdown, end, _ = _markdown_lines(lines)
        section = _section(markdown, heading, end)
        if section is None:
            return _insert_under_section(existing, heading, body)
        start, end = section
        tail = end
        while tail > start + 1 and not lines[tail - 1].strip():
            tail -= 1
        prefix = "".join(lines[:start + 1])
        suffix = "".join(lines[tail if tail > start + 1 else end:])
        if not prefix.endswith(("\n", "\r")):
            prefix += newline
        if (tail == end or tail == start + 1) and end < len(lines):
            suffix = newline + suffix
        formatted = newline + body.replace("\n", newline) + newline if body else ""
        return prefix + formatted + suffix

    return _write(path, edit, create=True)


def append_exploration_note(settings: JournalSettings, *, title: str, started_at: float, ended_at: float,
                            budget_minutes: int, overruns: int, conclusion: str) -> Path | None:
    now = datetime.fromtimestamp(ended_at)
    path = daily_note_path(settings, now)
    if path is None:
        return None
    level = min(6, _heading_level(settings.section_heading) + 1)
    lines = [f"{'#' * level} {now:%H:%M} · 限时探索 · {' '.join(title.split())}",
             f"- 用时 {(ended_at - started_at) / 60:.1f} / {budget_minutes} 分钟 · "
             f"超时续期 {overruns} 次 · 0 积分"]
    if conclusion.strip():
        lines.extend(_format_answer_lines("结论", conclusion))
    return _append(path, settings, now, "\n".join(lines))


def append_pseudo_work_correction(settings: JournalSettings, *, record_id: int, credited_seconds: float,
                                  reward_cents: int, reward_unit: str, when: datetime | None = None) -> Path | None:
    return append_settlement_correction(settings, record_id=record_id, credited_seconds=credited_seconds,
                                        reward_cents=reward_cents, reward_unit=reward_unit, reason="手动确认正常工时",
                                        when=when, pseudo=True)


def append_settlement_correction(settings: JournalSettings, *, record_id: int, credited_seconds: float,
                                 reward_cents: int, reward_unit: str, reason: str,
                                 when: datetime | None = None, pseudo: bool = False) -> Path | None:
    path = daily_note_path(settings, when)
    if path is None:
        return None
    level = min(6, _heading_level(settings.section_heading) + 1)
    label = "伪工作更正" if pseudo else "工时更正"
    heading = f"{'#' * level} {label} #{record_id}"
    body = (f"- 入账调整为 {credited_seconds / 60:.2f} 分钟，"
            f"奖励 {amount_text(reward_cents)} {reward_unit}（{reason}）。")

    def edit(existing: str) -> str:
        lines = existing.splitlines(keepends=True)
        markdown, end, _ = _markdown_lines(lines)
        correction = _section(markdown, heading, end)
        if correction is None:
            return _insert_under_section(existing, settings.section_heading, f"{heading}\n{body}")
        start, end = correction
        newline = "\r\n" if "\r\n" in existing else "\n"
        body_at = start + 1
        if body_at < end and lines[body_at].startswith(("- 入账调整为 ", "- 已按正常工时恢复 ")):
            lines[body_at] = body + newline
            return "".join(lines)
        lines[start:body_at] = [heading + newline, body + newline]
        return "".join(lines)

    return _write(path, edit, create=True)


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
    focus_summary: str = "",
    goal_attribution: str = "",
) -> Path | None:
    if not settings.enabled or settings.directory is None:
        return None
    if not goal_attribution.strip() and not any(answer.strip() for answer in answers):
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
    if focus_summary.strip():
        entry_lines.append(f"- **聚焦目标**：{' '.join(focus_summary.split())}")
    if goal_attribution.strip():
        entry_lines.extend(_format_answer_lines("目标归属", goal_attribution))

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

    return _append(note_path, settings, now, "\n".join(entry_lines))
