from dataclasses import dataclass, field
from datetime import datetime, timezone
from bisect import bisect_right
import json
import math
from ntpath import basename
import re
from time import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from config import Rules, Settings


class AWError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Event:
    start: float
    end: float
    data: dict[str, object]


@dataclass(frozen=True)
class Context:
    app: str
    title: str
    kind: str
    browser: str = ""
    page_title: str = ""
    url: str = ""
    capture_url: str = ""
    local_page: str = ""

    @property
    def is_browsing(self) -> bool:
        return bool(self.browser) and self.kind in {"browse", "distraction"}

    @property
    def page_key(self) -> tuple[str, str, str]:
        title = re.sub(r"^(?:\(\d+\)\s*)+", "", self.page_title or self.title)
        return self.browser, self.local_page or self.url, title

    @property
    def is_desktop_distraction(self) -> bool:
        return self.kind == "distraction" and not self.browser


@dataclass(frozen=True)
class Span:
    start: float
    end: float
    context: Context


@dataclass(frozen=True)
class Snapshot:
    now: float
    work: list[Span]
    current: Context | None
    active: bool
    capture_ready: bool
    has_web: bool
    recall: tuple[str, float] | None
    distraction_trace: list[dict[str, str | float]] = field(default_factory=list)
    leisure_events: list[Span] = field(default_factory=list)
    leisure_since: float | None = None
    afk_gaps: list[tuple[float, float]] = field(default_factory=list)
    motivation_gap: tuple[float, float] | None = None
    browse_spans: list[Span] = field(default_factory=list)


BROWSER_TITLES = (
    "Google Chrome", "Chromium", "Microsoft Edge", "Mozilla Firefox", "Firefox",
    "Brave", "Opera", "Opera GX", "Vivaldi", "Zen", "Zen Browser", "Floorp",
)
AFK_GLITCH_SECONDS = 10
BROWSE_WINDOW_SECONDS = 300


def domain_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def browser_title_matches(window: str, page: str) -> bool:
    if not page:
        return False
    if window == page:
        return True
    return any(window == f"{page}{separator}{suffix}" for separator in (" - ", " — ", " – ")
               for suffix in BROWSER_TITLES)


def classify(data: dict[str, object], rules: Rules, tab: Event | None = None) -> Context:
    app = basename(str(data.get("app", "")))
    name = app.casefold()
    title = str(data.get("title", ""))
    browser = rules.browsers.get(name, "")
    unknown = Context(app, title, "neutral", browser)
    if name in rules.excluded_apps:
        return unknown
    if not browser:
        if name in rules.work_apps:
            return Context(app, title, "work")
        if name in rules.leisure_apps:
            return Context(app, title, "leisure")
        if name in rules.distraction_apps:
            return Context(app, title, "distraction")
        return unknown
    if not tab or tab.data.get("incognito") is not False:
        return unknown
    page = str(tab.data.get("title", ""))
    if not browser_title_matches(title, page):
        return unknown
    raw_url = str(tab.data.get("url", ""))
    try:
        url = urlsplit(raw_url)
        host = (url.hostname or "").casefold().rstrip(".")
    except ValueError:
        return unknown
    if url.scheme not in {"http", "https"} or not host or url.username is not None:
        return unknown
    if any(domain_matches(host, domain) for domain in rules.excluded_domains):
        return unknown
    safe_url = urlunsplit((url.scheme, url.netloc, url.path, "", ""))
    if (any(domain_matches(host, domain) for domain in rules.work_domains)
            or any((not domain or domain_matches(host, domain)) and pattern.search(page)
                   for domain, pattern in rules.work_titles)):
        return Context(app, title, "work", browser, page, safe_url, raw_url)
    if name in rules.leisure_apps:
        return Context(app, title, "leisure", browser, page, safe_url)
    if name in rules.distraction_apps or any(domain_matches(host, domain) for domain in rules.distraction_domains):
        return Context(app, title, "distraction", browser, page, safe_url)
    return Context(app, title, "browse", browser, local_page=safe_url)


def bounded(events: list[Event], start: float, end: float) -> list[Event]:
    result = []
    for index, event in enumerate(events):
        left = max(start, event.start)
        next_start = events[index + 1].start if index + 1 < len(events) else end
        right = min(end, event.end, next_start)
        if right > left:
            result.append(Event(left, right, event.data))
    return result


def contexts(windows: list[Event], web: dict[str, list[Event]], rules: Rules) -> list[Span]:
    result = []
    for window in windows:
        desktop = classify(window.data, rules)
        if not desktop.browser:
            result.append(Span(window.start, window.end, desktop))
            continue
        tabs = web.get(desktop.browser, [])
        index = bisect_right(tabs, window.start, key=lambda item: item.end)
        while index < len(tabs) and tabs[index].start < window.end:
            tab = tabs[index]
            result.append(Span(max(window.start, tab.start), min(window.end, tab.end),
                               classify(window.data, rules, tab)))
            index += 1
    return result


def active_spans(spans: list[Span], afk: list[Event], anchor: float, *kinds: str) -> list[Span]:
    result = []
    index = 0
    active = [event for event in afk if event.data.get("status") == "not-afk"]
    for span in spans:
        if span.context.kind not in kinds or span.end <= anchor:
            continue
        while index < len(active) and active[index].end <= span.start:
            index += 1
        candidate = index
        while candidate < len(active) and active[candidate].start < span.end:
            start = max(span.start, active[candidate].start, anchor)
            end = min(span.end, active[candidate].end)
            if end > start:
                result.append(Span(start, end, span.context))
            candidate += 1
    return result


def _merged_afk_intervals(afk: list[Event], spans: list[Span] | None) -> list[tuple[float, float]]:
    work = [span for span in spans if span.context.kind == "work"] if spans is not None else []
    merged: list[tuple[float, float]] = []
    for event in afk:
        if event.data.get("status") != "afk" or event.end <= event.start:
            continue
        if merged:
            start, end = merged[-1]
            gap = event.start - end
            merge = gap <= AFK_GLITCH_SECONDS
            if not merge and gap < 60 and spans is not None:
                index = bisect_right(work, end, key=lambda span: span.end)
                merge = index == len(work) or work[index].start >= event.start
            if merge:
                merged[-1] = (start, max(end, event.end))
                continue
        merged.append((event.start, event.end))
    return merged


def merged_afk_gaps(afk: list[Event], min_duration: float, spans: list[Span] | None = None) -> list[tuple[float, float]]:
    if min_duration <= 0:
        return []
    return [(start, end) for start, end in _merged_afk_intervals(afk, spans) if end - start >= min_duration]


def _preceding_afk_start(events: list[Event], start: float, spans: list[Span] | None = None) -> float:
    gaps = _merged_afk_intervals([event for event in events if event.start < start], spans)
    return gaps[-1][0] if gaps and start <= gaps[-1][1] + AFK_GLITCH_SECONDS else start


def distraction_start(spans: list[Span], since: float) -> float:
    for span in reversed(spans):
        if span.end <= since - 1.5 or not span.context.is_desktop_distraction:
            break
        since = min(since, span.start)
    return since


class AWTracker:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self._last_motivation_interval: tuple[float, float] | None = None

    def _get(self, path: str):
        aw = self.settings.aw
        request = Request(f"{aw.base_url}/api/0/{path}", headers={"Accept": "application/json"})
        if aw.api_key:
            request.add_header("Authorization", f"Bearer {aw.api_key}")
        try:
            with self.opener.open(request, timeout=aw.timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            exc.close()
            detail = "请检查本机 API Key，正在重连" if exc.code in {401, 403} else "正在等待重连"
            raise AWError(f"ActivityWatch HTTP {exc.code}，{detail}") from None
        except (URLError, OSError, ValueError):
            raise AWError("ActivityWatch 无响应，正在等待重连") from None

    def _events(self, bucket: str, start: float | None, end: float, *, limit: int | None = None) -> list[Event]:
        query = {"end": datetime.fromtimestamp(end, timezone.utc).isoformat()}
        if start is not None:
            query["start"] = datetime.fromtimestamp(start, timezone.utc).isoformat()
        if limit is not None:
            query["limit"] = str(limit)
        rows = self._get(f"buckets/{quote(bucket, safe='')}/events?{urlencode(query)}")
        try:
            result = []
            for row in rows:
                timestamp = datetime.fromisoformat(row["timestamp"])
                duration = float(row["duration"])
                if timestamp.tzinfo is None or duration < 0 or not math.isfinite(duration):
                    raise ValueError("invalid AW interval")
                if not isinstance(row["data"], dict):
                    raise ValueError("invalid AW event data")
                result.append(Event(timestamp.timestamp(), timestamp.timestamp() + duration, row["data"]))
            return sorted(result, key=lambda event: event.start)
        except (ValueError, TypeError, KeyError, OverflowError):
            raise AWError("ActivityWatch 返回了无法解析的事件") from None

    def _recent_motivation_gap(self, bucket: str, events: list[Event], now: float,
                               spans: list[Span]) -> tuple[float, float] | None:
        motivation = self.settings.motivation
        journal = self.settings.journal
        returned = events[-1].start
        if (not motivation.enabled or not journal.enabled or journal.directory is None
                or not 0 <= now - returned <= self.settings.poll_seconds * 2 + 5):
            return None

        interval = self._last_motivation_interval
        if interval is None or interval[1] != returned:
            start = _preceding_afk_start(events, returned, spans)
            if start < returned and start - events[0].start <= AFK_GLITCH_SECONDS:
                # ActivityWatch clips the first event at the query boundary. Read its predecessors without a start bound.
                limit = 16
                while True:
                    try:
                        previous = self._events(bucket, None, start, limit=limit)
                    except AWError:
                        return None
                    boundary = start
                    start = _preceding_afk_start(previous, boundary)
                    if len(previous) < limit or start == boundary or start - previous[0].start > AFK_GLITCH_SECONDS:
                        break
            interval = self._last_motivation_interval = (start, returned)
        return interval if returned - interval[0] >= motivation.min_away_minutes * 60 else None

    def poll(self, anchor: float, *, guard_only: bool = False) -> Snapshot:
        rules = self.settings.rules
        host = self.settings.aw.hostname or str(self._get("info")["hostname"])
        buckets = {key.casefold(): key for key in self._get("buckets/")}
        window_id = buckets.get(f"aw-watcher-window_{host}".casefold())
        afk_id = buckets.get(f"aw-watcher-afk_{host}".casefold())
        if not window_id or not afk_id:
            raise AWError("ActivityWatch 已连接，正在等待窗口及 AFK watcher 产生数据")

        now = time()
        triggers = self.settings.triggers
        recent_start = now - max(BROWSE_WINDOW_SECONDS, self.settings.poll_seconds * 3)
        lookback = recent_start if guard_only else min(
            anchor, recent_start, now - triggers.away_seconds - 30, now - triggers.distraction_seconds - 30,
        )
        raw_windows = self._events(window_id, lookback, now)
        raw_afk = self._events(afk_id, lookback, now)
        web = {}
        for browser in set(rules.browsers.values()):
            bucket = buckets.get(f"aw-watcher-web-{browser}_{host}".casefold())
            if bucket:
                web[browser] = self._events(bucket, lookback, now)

        spans = contexts(bounded(raw_windows, lookback, now),
                         {key: bounded(events, lookback, now) for key, events in web.items()}, rules)
        # A zero-duration heartbeat can share a timestamp with the AFK event it would truncate.
        afk_spans = bounded([event for event in raw_afk if event.end > event.start], lookback, now)
        gap_threshold = min(seconds for seconds in (triggers.away_seconds, triggers.long_away_split_seconds,
                                                    triggers.max_away_recall_seconds) if seconds > 0)
        afk_gaps = [] if guard_only else merged_afk_gaps(afk_spans, gap_threshold, spans)
        work = [] if guard_only else active_spans(spans, afk_spans, anchor, "work")
        leisure_events = active_spans(spans, afk_spans, recent_start, "leisure")
        browse_spans = [span for span in active_spans(spans, afk_spans, now - BROWSE_WINDOW_SECONDS,
                                                      "browse", "distraction") if span.context.is_browsing]
        distraction_trace = [
            {"app": span.context.app, "title": (span.context.page_title or span.context.title)[:240],
             "url": span.context.url[:420], "seconds": round(span.end - span.start, 1)}
            for span in active_spans(spans, afk_spans, recent_start, "distraction")[-40:]
        ]
        if not raw_afk:
            return Snapshot(now, work, None, False, False, bool(web), None,
                            distraction_trace=distraction_trace, leisure_events=leisure_events, afk_gaps=afk_gaps,
                            browse_spans=browse_spans)
        afk = raw_afk[-1]
        active = (afk.data.get("status") == "not-afk"
                  and now - afk.end <= self.settings.aw.afk_timeout_seconds + 5)
        motivation_gap = self._recent_motivation_gap(afk_id, raw_afk, now, spans) if active and not guard_only else None
        if not raw_windows or now - raw_windows[-1].end > 6:
            return Snapshot(now, work, None, active and bool(raw_windows), False, bool(web), None,
                            distraction_trace=distraction_trace, leisure_events=leisure_events,
                            afk_gaps=afk_gaps, motivation_gap=motivation_gap, browse_spans=browse_spans)

        window = raw_windows[-1]
        browser = rules.browsers.get(basename(str(window.data.get("app", ""))).casefold(), "")
        recent_tabs = web.get(browser, [])
        latest_tab = recent_tabs[-1] if recent_tabs and now - recent_tabs[-1].end <= 95 else None
        current = classify(window.data, rules, latest_tab)
        since = max(window.start, latest_tab.start) if latest_tab else window.start
        leisure_since = None
        recall = None
        if not guard_only and current.is_desktop_distraction and active:
            recall_since = max(distraction_start(spans, since), afk.start)
            if now - recall_since >= triggers.distraction_seconds:
                recall = ("distraction", recall_since)
        if current.kind == "leisure":
            leisure_since = since
            for span in reversed(spans):
                if (span.end <= leisure_since - 1.5 or span.context.kind != "leisure"
                        or span.context.app.casefold() != current.app.casefold()):
                    break
                leisure_since = min(leisure_since, span.start)

        if not guard_only and current.kind == "work" and active and len(raw_afk) > 1:
            away = raw_afk[-2]
            away_duration = afk.start - away.start
            within_max_away = (triggers.max_away_recall_seconds <= 0
                               or away_duration < triggers.max_away_recall_seconds)
            if (away.data.get("status") == "afk" and away_duration >= triggers.away_seconds and within_max_away
                    and away.end >= afk.start - 6 and now - afk.start <= self.settings.poll_seconds * 2 + 5
                    and since <= away.start + 1.5):
                recall = ("afk_return", away.start)
        ready = not guard_only and active and now - afk.end <= 15 and current.kind == "work"
        return Snapshot(now, work, current, active, ready, bool(web), recall, distraction_trace=distraction_trace,
                        leisure_events=leisure_events, leisure_since=leisure_since, afk_gaps=afk_gaps,
                        motivation_gap=motivation_gap, browse_spans=browse_spans)
