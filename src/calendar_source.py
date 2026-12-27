"""Bounded, read-only retrieval of the public calendar, excluding board entries."""

from __future__ import annotations

import re
import time
from datetime import date, timedelta
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from src.calendar_grid import GridError

FRAME = "/tboard/tboard1.cgi"
LIMIT = 256 * 1024
_STOP = re.compile(rb"""<form\b|<div\s+class=["']entries["']""", re.I)


def is_grid_source(url: str) -> bool:
    target = urlsplit(url)
    return (
        target.scheme in ("http", "https")
        and target.netloc == "cheeks.nagoya"
        and target.path in ("/yoyaku.shtml", FRAME)
    )


def month_starts(day: date, summary_days: int = 0) -> list[date]:
    if summary_days not in (0, 7, 30):
        raise ValueError("Unexpected observation window")
    start = day - timedelta(days=2 * summary_days - 1) if summary_days else day
    end = day if summary_days else day + timedelta(days=1)
    return sorted(
        {
            (start + timedelta(days=i)).replace(day=1)
            for i in range((end - start).days + 1)
        }
    )


class IncompleteCalendar(GridError):
    """The stream ended before the marker separating the grid and form."""


def _read(url: str, user_agent: str, *, frame: bool) -> bytes:
    # One retry for a dropped read. Never retry a refusal or invalid markup.
    try:
        return _read_once(url, user_agent, frame=frame)
    except (
        IncompleteCalendar,
        requests.Timeout,
        requests.ConnectionError,
        requests.exceptions.ChunkedEncodingError,
    ):
        time.sleep(1)
        return _read_once(url, user_agent, frame=frame)


def _read_once(url: str, user_agent: str, *, frame: bool) -> bytes:
    """Read at most the calendar prefix. Never follow links in user content."""
    with requests.get(
        url,
        headers={"User-Agent": user_agent, "Accept-Language": "ja"},
        stream=True,
        timeout=(8, 20),
        allow_redirects=False,
    ) as response:
        if response.status_code != 200:
            raise requests.HTTPError(f"Calendar HTTP status {response.status_code}")
        buf = bytearray()
        for part in response.iter_content(chunk_size=8192):
            buf.extend(part)
            if len(buf) > LIMIT:
                raise GridError("Calendar size limit exceeded")
            if frame:
                end = _STOP.search(buf)
                if end:
                    return bytes(buf[: end.start()])
        # A transfer cut in the middle of the grid must not produce synthetic
        # closing tags via the HTML parser.
        if frame:
            raise IncompleteCalendar("Missing end of calendar")
        return bytes(buf)


def fetch_grid(url: str, day: date, user_agent: str, *, summary_days: int = 0) -> str:
    if not is_grid_source(url):
        raise GridError("Unknown calendar site")
    endpoint = urljoin(url, FRAME)
    if urlsplit(url).path != FRAME:
        parent = BeautifulSoup(_read(url, user_agent, frame=False), "lxml")
        frames = [
            t
            for t in parent.select("iframe[src]")
            if urljoin(url, str(t.get("src"))) == endpoint
        ]
        if len(frames) != 1:
            raise GridError("Expected calendar frame missing or ambiguous")
    sections = []
    for month in month_starts(day, summary_days):
        # Generate only the same-origin year/month links shown in the month
        # navigation. No form values, individual links or free text are sent.
        page = f"{endpoint}?year={month.year}&month={month.month}"
        raw = _read(page, user_agent, frame=True)
        try:
            html = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise GridError("Calendar encoding changed") from None
        soup = BeautifulSoup(html, "lxml")
        nav = soup.select(".calnav")
        calendars = soup.select(".calendar")
        if (
            len(nav) != 1
            or len(calendars) != 1
            or nav[0].parent is not calendars[0].parent
        ):
            raise GridError("Calendar markup changed")
        label = nav[0].select_one("strong")
        if label is None or not re.fullmatch(
            rf"{month.year}\s*年\s*0?{month.month}\s*月", label.get_text(strip=True)
        ):
            raise GridError("Calendar month does not match request")
        sections.append(f"<section>{nav[0]}{calendars[0]}</section>")
    return "".join(sections)
