"""Tests for the words and pictures that templates ask for."""

from datetime import UTC, datetime, time
from pathlib import Path

import pytest

from src.generator.render import (
    SCENES,
    _describe_penalties,
    _format_clock,
    _format_clock_day,
    create_jinja_env,
)
from src.models.penalty import PenaltyEvent
from src.models.tour import TourConfig


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (time(16), "4pm"),
        (time(16, 30), "4:30pm"),
        (time(0), "12am"),
        (time(12), "12pm"),
        (time(10), "10am"),
    ],
)
def test_clock(value: time, expected: str) -> None:
    assert _format_clock(value) == expected


def test_clock_and_day() -> None:
    opens = datetime(2027, 1, 4, 16, tzinfo=UTC)
    assert _format_clock_day(opens) == "4pm on Monday 4 January"


def _penalty(hour: int, day: int, seconds: int) -> PenaltyEvent:
    return PenaltyEvent(
        event_time_utc=time(hour), day_of_week=day, penalty_seconds=seconds
    )


def test_penalties_are_grouped_by_day_and_length() -> None:
    events = [_penalty(17, 0, 60), _penalty(18, 0, 60), _penalty(9, 5, 90)]
    assert _describe_penalties(events) == (
        "Rides that start at about 5pm or 6pm GMT on a Monday have 1 minute added. "
        "Rides that start at about 9am GMT on a Saturday have 90 seconds added."
    )
    assert _describe_penalties([]) == ""


def test_every_world_this_year_has_a_scene() -> None:
    styles = Path("static/css/styles.css").read_text()
    worlds = {stage.name for stage in TourConfig().stages}
    assert worlds <= SCENES.keys()
    for name in SCENES.values():
        assert Path(f"static/images/{name}.svg").is_file()
        assert f".world-{name}" in styles


def test_world_with_no_scene_has_a_plain_sky() -> None:
    template = create_jinja_env().from_string(
        '{% import "_parts.html" as parts with context %}'
        "{% call parts.scene(world) %}Hello{% endcall %}"
    )
    page = template.render(world="Neokyo", assets="assets/1")
    assert "Hello" in page
    assert "<img" not in page
    assert "world-" not in page
    assert 'src="assets/1/images/france.svg"' in template.render(
        world="France", assets="assets/1"
    )
