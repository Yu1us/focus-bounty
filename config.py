from dataclasses import dataclass, field
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
from sys import float_info
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.json"
DEFAULT_PANEL_HOTKEY = "Ctrl+Alt+W"
BROWSE_MAX_PLAN_MINUTES = 15
HOTKEY_MODIFIERS = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002, "shift": 0x0004, "win": 0x0008}
HOTKEY_KEYS = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "insert": 0x2D, "delete": 0x2E,
}


def parse_hotkey(text: str) -> tuple[int, int] | None:
    if not text.strip():
        return None
    *modifiers, key = (part.strip().lower() for part in text.split("+"))
    if not modifiers:
        raise ValueError("panel.hotkey 至少需要一个修饰键，例如 Ctrl+Alt+W")
    mask = 0
    for name in modifiers:
        flag = HOTKEY_MODIFIERS.get(name, 0)
        if not flag or mask & flag:
            raise ValueError(f"panel.hotkey 的修饰键无效或重复：{name or '（空）'}")
        mask |= flag
    if re.fullmatch(r"[a-z0-9]", key):
        return mask, ord(key.upper())
    if re.fullmatch(r"f(?:[1-9]|1[0-2])", key):
        return mask, 0x6F + int(key[1:])
    if key in HOTKEY_KEYS:
        return mask, HOTKEY_KEYS[key]
    raise ValueError(f"panel.hotkey 的主键无效：{key or '（空）'}")


@dataclass(frozen=True)
class WatchSettings:
    base_url: str
    hostname: str
    api_key: str
    timeout: float
    afk_timeout_seconds: float


@dataclass(frozen=True)
class Rules:
    work_apps: frozenset[str]
    work_domains: frozenset[str]
    work_titles: tuple[tuple[str, re.Pattern[str]], ...]
    distraction_apps: frozenset[str]
    distraction_domains: frozenset[str]
    excluded_apps: frozenset[str]
    excluded_domains: frozenset[str]
    browsers: dict[str, str]
    leisure_apps: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CaptureSettings:
    enabled: bool
    interval: float
    max_edge: int
    jpeg_quality: int
    ignore_overlay_processes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Triggers:
    focus_seconds: float
    away_seconds: float
    distraction_seconds: float
    cooldown: float
    penalty_mode: str
    penalty_value: float
    max_away_recall_seconds: float = 3600.0
    day_start_hour: int = 4
    day_rollover_min_seconds: float = 300.0
    warmup_seconds: float = 180.0
    followup_seconds: float = 150.0
    followup_max_count: int = 3
    long_away_split_seconds: float = 2700.0
    long_away_min_seconds: float = 300.0
    distraction_ignore_seconds: float = 90.0


@dataclass(frozen=True)
class LLMSettings:
    api_protocol: str
    base_url: str
    api_key: str
    model: str
    timeout: float
    user_agent: str
    fast_model: str = ""


@dataclass(frozen=True)
class BrowseGuardSettings:
    enabled: bool = True
    threshold_seconds: float = 180
    cooldown_minutes: float = 15
    post_leisure_window_minutes: float = 90
    min_leisure_minutes: float = 5
    continue_durations_minutes: tuple[int, ...] = (BROWSE_MAX_PLAN_MINUTES,)
    auto_end_work_seconds: float = 120


@dataclass(frozen=True)
class MotivationSettings:
    enabled: bool = True
    min_away_minutes: float = 30
    max_prompts_per_day: int = 1
    queue_timeout_minutes: float = 30


@dataclass(frozen=True)
class Scoring:
    pass_score: float
    partial_score: float
    pass_ratio: float
    partial_ratio: float
    fail_ratio: float
    skip_ratio: float
    fallback_ratio: float

    def result(self, score: float) -> tuple[str, float]:
        if score >= self.pass_score:
            return "passed", self.pass_ratio
        if score >= self.partial_score:
            return "partial", self.partial_ratio
        return "failed", self.fail_ratio


@dataclass(frozen=True)
class RewardPreset:
    name: str
    cost: Decimal


@dataclass(frozen=True)
class BonusPreset:
    name: str
    amount: Decimal


@dataclass(frozen=True)
class RateMultiplier:
    name: str
    multiplier: Decimal


@dataclass(frozen=True)
class JournalSettings:
    enabled: bool = False
    directory: Path | None = None
    filename_format: str = "%Y-%m-%d.md"
    section_heading: str = "## 工作复盘"
    todo_heading: str = "## 今日待办"
    flow_heading: str = "## 时间流向"
    motivation_heading: str = "## 启动记录"


@dataclass(frozen=True)
class PanelSettings:
    hotkey: str = DEFAULT_PANEL_HOTKEY
    binding: tuple[int, int] | None = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "binding", parse_hotkey(self.hotkey))


@dataclass(frozen=True)
class Settings:
    database: Path
    aw: WatchSettings
    poll_seconds: float
    rules: Rules
    capture: CaptureSettings
    triggers: Triggers
    llm: LLMSettings
    scoring: Scoring
    reward_unit: str
    reward_per_hour: Decimal
    reward_presets: tuple[RewardPreset, ...] = ()
    bonus_presets: tuple[BonusPreset, ...] = ()
    journal: JournalSettings = JournalSettings()
    browse_guard: BrowseGuardSettings = BrowseGuardSettings()
    panel: PanelSettings = PanelSettings()
    motivation: MotivationSettings = MotivationSettings()
    reward_points_per_yuan: Decimal | None = None
    reward_rate_multipliers: tuple[RateMultiplier, ...] = ()


def object_value(value: object, key: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{key} 必须是 JSON 对象")
    return value


def string(data: dict[str, object], key: str, *, empty: bool = False) -> str:
    value = data[key]
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ValueError(f"{key} 必须是字符串")
    return value.strip()


def header(data: dict[str, object], key: str) -> str:
    value = string(data, key, empty=True)
    if any(not 32 <= ord(char) <= 126 for char in value):
        raise ValueError(f"{key} 必须是单行 ASCII 文本")
    return value


def number(data: dict[str, object], key: str, low: float, high: float) -> float:
    value = data[key]
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        raise ValueError(f"{key} 必须在 {low:g} 至 {high:g} 之间")
    return float(value)


def integer(data: dict[str, object], key: str, low: int, high: int) -> int:
    value = data[key]
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{key} 必须是 {low} 至 {high} 之间的整数")
    return value


def names(data: dict[str, object], key: str) -> frozenset[str]:
    values = data[key]
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError(f"{key} 必须是非空字符串组成的数组")
    return frozenset(v.strip().casefold().rstrip(".") for v in values)


def endpoint(data: dict[str, object], *, loopback: bool = False) -> str:
    value = string(data, "base_url").rstrip("/")
    parsed = urlsplit(value)
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment or parsed.port == 0
            or (loopback and not local)
            or (parsed.scheme != "https" and not (local and parsed.scheme == "http"))):
        raise ValueError("base_url 必须使用 HTTPS 或本机 HTTP，ActivityWatch 必须使用本机地址")
    return value


def load_config(path: Path = DEFAULT_CONFIG) -> Settings:
    source = ROOT / "config.example.json" if path == DEFAULT_CONFIG and not path.exists() else path
    data = object_value(json.loads(source.read_text(encoding="utf-8-sig")), "config")
    aw = object_value(data["activitywatch"], "activitywatch")
    work = object_value(data["work"], "work")
    distraction = object_value(data["distraction"], "distraction")
    leisure = {"exempt_processes": []} | object_value(data.get("leisure", {}), "leisure")
    defaults = BrowseGuardSettings()
    browse = {
        "enabled": defaults.enabled,
        "threshold_seconds": defaults.threshold_seconds,
        "cooldown_minutes": defaults.cooldown_minutes,
        "post_leisure_window_minutes": defaults.post_leisure_window_minutes,
        "min_leisure_minutes": defaults.min_leisure_minutes,
        "continue_durations_minutes": list(defaults.continue_durations_minutes),
        "auto_end_work_seconds": defaults.auto_end_work_seconds,
    } | object_value(data.get("browse_guard", {}), "browse_guard")
    if not isinstance(browse["enabled"], bool):
        raise ValueError("browse_guard.enabled 必须是布尔值")
    durations = browse["continue_durations_minutes"]
    if not isinstance(durations, list) or not durations or not all(type(v) is int and v > 0 for v in durations):
        raise ValueError("browse_guard.continue_durations_minutes 必须是非空的正整数数组")
    durations = tuple(dict.fromkeys(min(minutes, BROWSE_MAX_PLAN_MINUTES) for minutes in durations))
    motivation_defaults = MotivationSettings()
    motivation = {
        "enabled": motivation_defaults.enabled,
        "min_away_minutes": motivation_defaults.min_away_minutes,
        "max_prompts_per_day": motivation_defaults.max_prompts_per_day,
        "queue_timeout_minutes": motivation_defaults.queue_timeout_minutes,
    } | object_value(data.get("motivation", {}), "motivation")
    if not isinstance(motivation["enabled"], bool):
        raise ValueError("motivation.enabled 必须是布尔值")
    privacy = object_value(data["privacy"], "privacy")
    browsers = object_value(privacy["browser_processes"], "browser_processes")
    title_rules = work["title_rules"]
    if not isinstance(title_rules, list):
        raise ValueError("work.title_rules 必须是数组")
    titles = []
    for value in title_rules:
        rule = object_value(value, "title_rules")
        titles.append((string(rule, "domain", empty=True).casefold().rstrip("."),
                       re.compile(string(rule, "pattern"), re.IGNORECASE)))
    capture = object_value(data["capture"], "capture")
    if not isinstance(capture["enabled"], bool):
        raise ValueError("capture.enabled 必须是布尔值")
    excluded_apps = names(privacy, "exclude_processes")
    ignore_overlays = (
        names(capture, "ignore_overlay_processes")
        if "ignore_overlay_processes" in capture and capture["ignore_overlay_processes"] is not None
        else frozenset()
    )
    if ignore_overlays & excluded_apps:
        raise ValueError("capture.ignore_overlay_processes 不能包含 privacy.exclude_processes 中的隐私进程")
    triggers = object_value(data["triggers"], "triggers")
    penalty = string(triggers, "recall_penalty_mode")
    if penalty not in {"minutes", "ratio"}:
        raise ValueError("recall_penalty_mode 必须为 minutes 或 ratio")
    max_away_recall = (
        number(triggers, "max_away_recall_minutes", 0, 1440) * 60
        if "max_away_recall_minutes" in triggers and triggers["max_away_recall_minutes"] is not None
        else 3600.0
    )
    day_start_hour = (
        integer(triggers, "day_start_hour", 0, 23)
        if "day_start_hour" in triggers and triggers["day_start_hour"] is not None
        else 4
    )
    day_rollover_min = (
        number(triggers, "day_rollover_min_minutes", 0, 1440) * 60
        if "day_rollover_min_minutes" in triggers and triggers["day_rollover_min_minutes"] is not None
        else 300.0
    )
    warmup_seconds = (
        number(triggers, "warmup_minutes", 0.5, 30) * 60
        if "warmup_minutes" in triggers and triggers["warmup_minutes"] is not None
        else 180.0
    )
    followup_seconds = (
        number(triggers, "distraction_followup_seconds", 15, 1800)
        if "distraction_followup_seconds" in triggers and triggers["distraction_followup_seconds"] is not None
        else 150.0
    )
    distraction_ignore = (number(triggers, "distraction_ignore_seconds", 0, 1800)
                          if triggers.get("distraction_ignore_seconds") is not None else 90.0)
    followup_max_count = (
        integer(triggers, "distraction_followup_max", 0, 10)
        if "distraction_followup_max" in triggers and triggers["distraction_followup_max"] is not None
        else 3
    )
    long_away_split = (
        number(triggers, "long_away_split_minutes", 0, 1440) * 60
        if "long_away_split_minutes" in triggers and triggers["long_away_split_minutes"] is not None
        else 2700.0
    )
    long_away_min = (
        number(triggers, "long_away_min_minutes", 0, 1440) * 60
        if "long_away_min_minutes" in triggers and triggers["long_away_min_minutes"] is not None
        else 300.0
    )
    llm = object_value(data["llm"], "llm")
    protocol = string(llm, "api_protocol").casefold()
    if protocol not in {"openai", "anthropic"}:
        raise ValueError("api_protocol 必须为 openai 或 anthropic")
    scoring = object_value(data["scoring"], "scoring")
    passing = number(scoring, "pass_score", 1, 100)
    partial = number(scoring, "partial_score", 0, 100)
    if partial >= passing:
        raise ValueError("partial_score 必须小于 pass_score")
    reward = object_value(data["reward"], "reward")
    points_per_yuan = (
        Decimal(str(number(reward, "points_per_yuan", 0.01, 1_000_000)))
        if reward.get("points_per_yuan") is not None else None
    )
    if points_per_yuan is not None and points_per_yuan.quantize(Decimal("0.01")) != points_per_yuan:
        raise ValueError("reward.points_per_yuan 最多两位小数")
    raw_multipliers = reward.get("rate_multipliers", [])
    if not isinstance(raw_multipliers, list):
        raise ValueError("reward.rate_multipliers 必须是数组")
    multipliers = []
    for item in raw_multipliers:
        entry = object_value(item, "reward.rate_multipliers")
        if not {"name", "multiplier"} <= entry.keys():
            raise ValueError("reward.rate_multipliers[] 必须包含 name 和 multiplier")
        multiplier = Decimal(str(number(entry, "multiplier", 0.01, 100)))
        if multiplier.quantize(Decimal("0.01")) != multiplier:
            raise ValueError("reward.rate_multipliers[].multiplier 最多两位小数")
        multipliers.append(RateMultiplier(string(entry, "name"), multiplier))
    raw_presets = reward.get("presets", [])
    if not isinstance(raw_presets, list):
        raise ValueError("reward.presets 必须是数组")
    presets = []
    for item in raw_presets:
        entry = object_value(item, "reward.presets")
        cost = Decimal(str(number(entry, "cost", 0.01, 1_000_000)))
        if cost.quantize(Decimal("0.01")) != cost:
            raise ValueError("reward.presets[].cost 最多两位小数")
        presets.append(RewardPreset(string(entry, "name"), cost))
    raw_bonuses = reward.get("bonus_presets", [])
    if not isinstance(raw_bonuses, list):
        raise ValueError("reward.bonus_presets 必须是数组")
    bonuses = []
    for item in raw_bonuses:
        entry = object_value(item, "reward.bonus_presets")
        amount = Decimal(str(number(entry, "amount", 0.01, 1_000_000)))
        if amount.quantize(Decimal("0.01")) != amount:
            raise ValueError("reward.bonus_presets[].amount 最多两位小数")
        bonuses.append(BonusPreset(string(entry, "name"), amount))
    journal = JournalSettings()
    if "journal" in data and data["journal"] is not None:
        raw_journal = object_value(data["journal"], "journal")
        if not isinstance(raw_journal.get("enabled", False), bool):
            raise ValueError("journal.enabled 必须是布尔值")
        j_enabled = bool(raw_journal.get("enabled", False))
        raw_dir = string(raw_journal, "directory", empty=not j_enabled) if "directory" in raw_journal else ""
        if j_enabled and not raw_dir:
            raise ValueError("启用 journal 时必须填写 journal.directory")
        j_dir = (path.parent / raw_dir).resolve() if raw_dir else None
        j_fmt = string(raw_journal, "filename_format") if "filename_format" in raw_journal else "%Y-%m-%d.md"
        j_heading = string(raw_journal, "section_heading") if "section_heading" in raw_journal else "## 工作复盘"
        todo_heading = string(raw_journal, "todo_heading") if "todo_heading" in raw_journal else journal.todo_heading
        flow = string(raw_journal, "flow_heading") if "flow_heading" in raw_journal else journal.flow_heading
        motivation_heading = (string(raw_journal, "motivation_heading") if "motivation_heading" in raw_journal
                              else journal.motivation_heading)
        journal = JournalSettings(j_enabled, j_dir, j_fmt, j_heading, todo_heading, flow, motivation_heading)
    panel = object_value(data.get("panel", {}), "panel")
    hotkey = panel.get("hotkey", DEFAULT_PANEL_HOTKEY)
    if not isinstance(hotkey, str):
        raise ValueError("panel.hotkey 必须是字符串")
    return Settings(
        (path.parent / string(data, "database")).resolve(),
        WatchSettings(endpoint(aw, loopback=True), string(aw, "hostname", empty=True),
                      header(aw, "api_key"), number(aw, "timeout", 0.1, 60),
                      number(aw, "afk_timeout_seconds", 1, 3600)),
        number(data, "poll_seconds", 1, 120),
        Rules(names(work, "processes"), names(work, "domains"), tuple(titles),
              names(distraction, "processes"), names(distraction, "domains"),
              excluded_apps, names(privacy, "exclude_domains"),
              {key.casefold(): string(browsers, key).casefold() for key in browsers}, names(leisure, "exempt_processes")),
        CaptureSettings(capture["enabled"], number(capture, "interval_minutes", 0.01, 1440) * 60,
                        int(number(capture, "max_edge", 128, 4096)),
                        int(number(capture, "jpeg_quality", 1, 95)),
                        ignore_overlays),
        Triggers(number(triggers, "focus_minutes", 0.01, 1440) * 60,
                 number(triggers, "away_minutes", 0.01, 1440) * 60,
                 number(triggers, "distraction_seconds", 1, 86400),
                 number(triggers, "recall_cooldown_minutes", 0, 1440) * 60,
                 penalty, number(triggers, "recall_penalty_value", 0, 1 if penalty == "ratio" else 1440),
                 max_away_recall, day_start_hour, day_rollover_min,
                 warmup_seconds, followup_seconds, followup_max_count,
                 long_away_split, long_away_min, distraction_ignore),
        LLMSettings(protocol, endpoint(llm), header(llm, "api_key") or os.getenv("KIMI_API_KEY", ""),
                    string(llm, "model"), number(llm, "timeout", 0.1, 600),
                    header(llm, "user_agent") if "user_agent" in llm else "",
                    string(llm, "fast_model", empty=True) if "fast_model" in llm else ""),
        Scoring(passing, partial, *(number(scoring, f"{tier}_ratio", 0, 1)
                                   for tier in ("pass", "partial", "fail", "skip", "fallback"))),
        string(reward, "unit"), Decimal(str(number(reward, "amount_per_hour", 0, 1_000_000))),
        tuple(presets),
        tuple(bonuses),
        journal,
        BrowseGuardSettings(browse["enabled"], number(browse, "threshold_seconds", 15, 7200),
                            number(browse, "cooldown_minutes", 0, 1440),
                            number(browse, "post_leisure_window_minutes", 0, 720),
                            number(browse, "min_leisure_minutes", 0, 240), durations,
                            number(browse, "auto_end_work_seconds", 0, float_info.max)),
        PanelSettings(hotkey.strip()),
        MotivationSettings(motivation["enabled"], number(motivation, "min_away_minutes", 0.01, 1440),
                           integer(motivation, "max_prompts_per_day", 1, 1440),
                           number(motivation, "queue_timeout_minutes", 0.01, 1440)),
        reward_points_per_yuan=points_per_yuan,
        reward_rate_multipliers=tuple(multipliers),
    )
