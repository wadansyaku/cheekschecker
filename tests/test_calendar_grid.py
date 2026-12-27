"""Use synthetic markup only. No participant names or source dumps are fixtures."""

import calendar
from dataclasses import dataclass, replace
from datetime import date, timedelta

import pytest

from src.calendar_grid import GridError, parse_grid


@dataclass(frozen=True)
class Settings:
    female_min: int = 3
    female_ratio_min: float = 0.4
    min_total: int | None = None
    include_dow: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()


SETTINGS = Settings()
TODAY = date(2026, 12, 27)


def month_html(year=2026, month=12, posts=None):
    posts = posts or {}
    cells = [f'<div class="weekday">{w}</div>' for w in "日月火水木金土"]
    weeks = calendar.Calendar(firstweekday=calendar.SUNDAY).monthdayscalendar(
        year, month
    )
    days = [d for week in weeks for d in week]
    for day in days + [0] * (42 - len(days)):
        if not day:
            cells.append('<div class="day empty">&nbsp;</div>')
            continue
        items = "".join(
            f'<a class="calitem {kind}" href="#DUMMY{index}" title="DUMMY_TITLE">{text}</a>'
            for index, (kind, text) in enumerate(posts.get(day, ()))
        )
        cells.append(f'<div class="day"><span class="daynum">{day}</span>{items}</div>')
    return (
        f'<div class="calnav"><a>←</a><strong>{year}年{month}月</strong><a>→</a></div>'
        f'<div class="calendar">{"".join(cells)}</div><!-- DUMMY_COMMENT -->'
    )


def test_categories_multiplicity_and_visible_signs_only(caplog):
    posts = {
        1: [("f", "♀DUMMY_A♀"), ("m", "♂DUMMY_B♂"), ("c", "♂♀DUMMY_C♂♀")],
        2: [("f", "♀♀DUMMY_A"), ("m", "♂♂DUMMY_B"), ("c", "♂♂♀♀DUMMY_C")],
        3: [("o", "DUMMY_D"), ("e", "DUMMY_E")],
        4: [("f", "♀DUMMY×5"), ("m", "♂DUMMY 3人")],
    }
    entries = parse_grid(month_html(posts=posts), SETTINGS, TODAY)
    assert [(d.single_female, d.female, d.male, d.total) for d in entries[:4]] == [
        (1, 2, 2, 4),
        (0, 4, 4, 8),
        (0, 0, 0, 0),
        (1, 1, 1, 2),
    ]
    assert "DUMMY" not in repr(entries) + caplog.text


@pytest.mark.parametrize("reverse", [False, True])
def test_deduplicate_conservatively_per_category_and_day(reverse):
    same = [("f", "♀Ａ 1"), ("f", "♀♀A1♀"), ("f", "♀A　1")]
    posts = {
        1: (same[::-1] if reverse else same)
        + [("c", "♂♀A1"), ("m", "♂A1"), ("f", "♀A2")],
        2: [("f", "♀A1"), ("f", "♀A1"), ("f", "♀A1 追記")],
        3: [("f", "♀"), ("f", "♀"), ("m", "♂"), ("m", "♂")],
    }
    entries = parse_grid(month_html(posts=posts), SETTINGS, TODAY)
    assert [(d.single_female, d.female, d.male, d.total) for d in entries[:3]] == [
        (1, 4, 2, 6),
        (2, 2, 0, 2),
        (2, 2, 2, 4),
    ]


def test_shared_thresholds_and_exclusions():
    group = [("f", "♀A"), ("f", "♀B"), ("f", "♀C")]
    html = month_html(posts={25: group, 26: group, 27: group})
    entries = parse_grid(html, SETTINGS, TODAY)
    assert [d.dow_en for d in entries[24:27]] == ["Fri", "Sat", "Sun"]
    assert [d.meets for d in entries[24:27]] == [False, False, True]
    settings = replace(SETTINGS, exclude_keywords=("b",))
    assert not parse_grid(html, settings, TODAY)[26].meets
    assert not parse_grid(html, replace(SETTINGS, min_total=4), TODAY)[26].considered


def test_adjacent_months_and_stale_grids_are_never_relabelled():
    december = month_html()
    january = month_html(2027, 1)
    combined = f"<section>{january}</section><section>{december}</section>"
    days = parse_grid(combined, SETTINGS, date(2026, 12, 31))
    assert [e.business_day for e in days] == [
        date(2026, 12, 1) + timedelta(i) for i in range(62)
    ]
    assert days[30].raw_date == date(2026, 12, 31)
    assert days[31].day_of_month == 1
    stale = parse_grid(december, SETTINGS, date(2027, 1, 1))
    assert stale[0].business_day == date(2026, 12, 1)
    assert stale[-1].business_day == date(2026, 12, 31)


def test_all_shapes_including_leap_year():
    for year in range(2024, 2029):
        for month in range(1, 13):
            days = parse_grid(month_html(year, month), SETTINGS, TODAY)
            assert days[0].business_day == date(year, month, 1)
            assert (days[-1].business_day + timedelta(days=1)).day == 1
            assert len(days) == days[-1].business_day.day


@pytest.mark.parametrize(
    "kind,text",
    [
        ("unknown", "♀A"),
        ("m f", "♂A"),
        ("f", "♂A"),
        ("m", "A♂"),
        ("c", "♀♂A"),
        ("c", "♂♀♀A"),
        ("f", "♀♀♀A"),
        ("o", "♂A"),
        ("e", "♀A"),
        ("f", "<span>♀A</span>"),
    ],
)
def test_unknown_items_are_not_observed_zeros(kind, text):
    html = month_html(posts={27: [(kind, text + "DUMMY")]})
    with pytest.raises(GridError) as err:
        parse_grid(html, SETTINGS, TODAY)
    assert "DUMMY" not in str(err.value)


@pytest.mark.parametrize(
    "old,new",
    [
        ("2026年12月", "12月"),
        ("2026年12月", "2026年13月"),
        ("2026年12月", "2026年10月"),
        ("2026年12月", "2026年12月</strong><strong>2027年1月"),
        ('class="calnav"', 'class="unknown"'),
        ('class="calendar"', 'class="other"'),
        ('class="day empty"', 'class="day"'),
        ('class="day"', 'class="day closed"'),
        ('class="daynum"', 'class="other"'),
        ('class="weekday"', 'class="weekday unknown"'),
        (">日</div>", ">月</div>"),
        (">28</span>", ">27</span>"),
        (">28</span>", ">30</span>"),
        ('<div class="day"><span class="daynum">28</span></div>', ""),
        (
            '<div class="day"><span class="daynum">28</span></div>',
            '<div class="day empty"></div>',
        ),
        ("</span>", "</span>未分類DUMMY"),
        ("</span>", "</span><div>DUMMY</div>"),
        ("#DUMMY1", "#DUMMY0"),
        ("#DUMMY1", ""),
    ],
)
def test_structural_errors_reject_the_entire_month(old, new):
    html = month_html(posts={27: [("f", "♀A"), ("m", "♂B")]})
    assert old in html
    with pytest.raises(GridError) as err:
        parse_grid(html.replace(old, new, 1), SETTINGS, TODAY)
    assert "DUMMY" not in str(err.value)


def test_disallow_ambiguous_month_boundaries_and_partial_results():
    month = month_html()
    next_month = month_html(2027, 1)
    bad = next_month.replace(">27</span>", ">28</span>")
    for html in (
        "",
        month + next_month,
        f"<section>{month}</section><section>{month}</section>",
        f"<section>{month}</section><section>{bad}</section>",
        f"<section>{month}{next_month}</section>",
        month.replace('<div class="calendar">', '<section><div class="calendar">')
        + "</section>",
    ):
        with pytest.raises(GridError):
            parse_grid(html, SETTINGS, TODAY)
