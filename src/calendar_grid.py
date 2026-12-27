"""Validate explicitly dated calendar grids and return day-level aggregates only."""

from __future__ import annotations

import calendar
import re
from datetime import date
from unicodedata import normalize

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from src.calendar_parser import (
    CalendarParseSettings,
    build_daily_entry,
    should_exclude_text,
)
from src.domain import DailyEntry

_WEEKDAYS = "日月火水木金土"
_MONTH = re.compile(r"([1-9][0-9]{3})\s*年\s*(0?[1-9]|1[0-2])\s*月")
# A plural posting supplies only a lower bound, never an exact headcount.
_MINIMUM = {
    "f": {"♀": 1, "♀♀": 2},
    "m": {"♂": 1, "♂♂": 2},
    "c": {"♂♀": 1, "♂♂♀♀": 2},
    "o": {"": 0},
    "e": {"": 0},
}
_PREFIX = re.compile(r"[♀♂]*")
_DECORATION = re.compile(r"[\s♀♂\ufe0e\ufe0f\u200b\u200d\ufeff]+")


class GridError(ValueError):
    """A structural mismatch. Never include source text or attributes in errors."""


def _children(node: Tag) -> list[Tag]:
    children = []
    for child in node.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString) and not child.strip():
            continue
        if not isinstance(child, Tag):
            raise GridError("Unexpected calendar content")
        children.append(child)
    return children


def _matches(node: Tag, name: str, *classes: str) -> bool:
    return node.name == name and sorted(node.get("class", [])) == sorted(classes)


def _text(node: Tag) -> str:
    if node.find(True) is not None:
        raise GridError("Unsupported nested calendar content")
    return node.get_text(strip=True)


def _counts(items: list[Tag], settings: CalendarParseSettings) -> dict[str, int]:
    # Link targets and labels are transient, scoped to this cell, never returned.
    links: set[str] = set()
    groups: dict[tuple[str, str | int], int] = {}
    for index, item in enumerate(items):
        kind = next((k for k in _MINIMUM if _matches(item, "a", "calitem", k)), None)
        if kind is None:
            raise GridError("Unknown calendar category")
        text = _text(item)
        prefix = _PREFIX.match(text)
        size = _MINIMUM[kind].get(prefix.group() if prefix else "")
        if size is None:
            raise GridError("Calendar category and symbols disagree")
        link = item.get("href")
        if link is not None:
            if not isinstance(link, str) or not link.strip() or link in links:
                raise GridError("Missing or duplicate calendar link")
            links.add(link)
        if size == 0 or should_exclude_text(text, settings.exclude_keywords):
            continue

        # Collapse only whole normalized labels within a single category.
        # Numeric indices cannot collide with named labels and keep anonymous
        # posts separate. A later plural post supersedes a singleton.
        label = _DECORATION.sub("", normalize("NFKC", text))
        key = (kind, label or index)
        groups[key] = max(size, groups.get(key, 0))

    female = sum(size for (kind, _), size in groups.items() if kind in ("f", "c"))
    male = sum(size for (kind, _), size in groups.items() if kind in ("m", "c"))
    single = sum(kind == "f" and size == 1 for (kind, _), size in groups.items())
    return {
        "female": female,
        "male": male,
        "single_female": single,
        "total": female + male,
    }


def _month(nav: Tag) -> date:
    headings = nav.find_all("strong")
    if len(headings) != 1 or headings[0].parent is not nav:
        raise GridError("Ambiguous calendar month")
    match = _MONTH.fullmatch(normalize("NFKC", _text(headings[0])))
    if match is None:
        raise GridError("Invalid calendar month")
    year, month = map(int, match.groups())
    return date(year, month, 1)


def _parse_month(
    first: date, grid: Tag, settings: CalendarParseSettings
) -> list[DailyEntry]:
    nodes = _children(grid)
    if len(nodes) != 7 + 42:
        raise GridError("Incomplete calendar grid")
    for node, expected in zip(nodes[:7], _WEEKDAYS):
        if not _matches(node, "div", "weekday") or _text(node) != expected:
            raise GridError("Invalid weekday header")

    monday_offset, length = calendar.monthrange(first.year, first.month)
    offset = (monday_offset + 1) % 7
    entries = []
    for position, cell in enumerate(nodes[7:]):
        day = position - offset + 1
        parts = _children(cell)
        if not 1 <= day <= length:
            if not _matches(cell, "div", "day", "empty") or parts:
                raise GridError("Invalid calendar padding")
            continue
        if not _matches(cell, "div", "day") or not parts:
            raise GridError("Missing calendar day")
        if not _matches(parts[0], "span", "daynum") or _text(parts[0]) != str(day):
            raise GridError("Calendar day and position disagree")
        entries.append(
            build_daily_entry(
                first.replace(day=day), day, _counts(parts[1:], settings), settings
            )
        )
    return entries


def parse_grid(
    html: str, settings: CalendarParseSettings, reference_date: date
) -> list[DailyEntry]:
    """Parse one frame or one section per month. The caller checks date coverage.

    Never infer dates from reference_date. A missing adjacent month remains absent.
    Reject the complete batch on any ambiguity, including duplicate months.
    """
    doc = BeautifulSoup(html, "lxml")
    nodes = doc.select(".calnav, .calendar")
    if not nodes or len(nodes) % 2:
        raise GridError("Missing calendar month or grid")
    months: set[date] = set()
    entries = []
    for nav, grid in zip(nodes[::2], nodes[1::2]):
        if not _matches(nav, "div", "calnav") or not _matches(grid, "div", "calendar"):
            raise GridError("Invalid calendar pair")
        if nav.parent is not grid.parent:
            raise GridError("Unpaired calendar grid")
        if len(nodes) > 2:
            section = nav.find_parent("section")
            if section is None or len(section.select(".calnav, .calendar")) != 2:
                raise GridError("Ambiguous calendar section")
        first = _month(nav)
        if first in months:
            raise GridError("Duplicate calendar month")
        months.add(first)
        entries.extend(_parse_month(first, grid, settings))
    return sorted(entries, key=lambda entry: entry.business_day)
