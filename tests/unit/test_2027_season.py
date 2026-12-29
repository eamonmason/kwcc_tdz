"""End-to-end tests of the 2027 season, with ZwiftPower and AWS simulated."""

import json
from datetime import timedelta

import pytest
from bs4 import BeautifulSoup

from src.models.tour import Stage, TourConfig
from tests.unit.conftest import Season, utc

# Event names are as listed on zwift.com in December 2026
RIDE = "Stage 1 - Tour De Zwift 2027"
SHORT_RACE = "Stage 1 | Race (Short) | Tour de Zwift 2027"
WOMENS_SHORT_RACE = "Stage 1 | Race (Short) | Tour de Zwift 2027 | Women"
LONG_RACE = "Stage 1 | Race (Long) | Tour de Zwift 2027"


def test_stages_match_the_published_schedule() -> None:
    stages = TourConfig().stages
    assert [
        (s.number, s.display_route, s.courses[0].option_letter, s.start_datetime)
        for s in stages
    ] == [
        ("1a", "Figure 8", "B", utc(2027, 1, 4, 16)),
        ("1b", "Tempus Fugit", "C", utc(2027, 1, 4, 16)),
        ("2", "Libby Hill After Party", "B", utc(2027, 1, 11, 16)),
        ("3", "Turf N Surf", "C", utc(2027, 1, 18, 16)),
        ("4", "Climber's Gambit", "B", utc(2027, 1, 25, 16)),
        ("5", "R.G.V.", "C", utc(2027, 2, 1, 16)),
        ("6", "Three Little Sisters", "A", utc(2027, 2, 8, 16)),
    ]


def test_group_ride_letter_decides_the_stage(season: Season) -> None:
    season.set_riders()
    season.zp.add("10", RIDE, utc(2027, 1, 5, 18), ("1", "B", 2700), ("2", "C", 1700))
    season.run(2027, 1, 5, 19, 5)
    assert season.results("1a") == {"Ann": (2700, 0)}
    assert season.results("1b") == {"Bob": (1700, 0)}


def test_stage_1_races_do_not_count(season: Season) -> None:
    season.set_riders()
    start = utc(2027, 1, 5, 18, 30)
    season.zp.add("20", LONG_RACE, start, ("1", "B", 3500), ("2", "C", 3600))
    season.zp.add("21", SHORT_RACE, start, ("1", "B", 1600), ("2", "C", 1600))
    season.zp.add("22", WOMENS_SHORT_RACE, start, ("1", "C", 1650))
    season.zp.add("23", RIDE, utc(2027, 1, 5, 19), ("2", "C", 1700))
    season.run(2027, 1, 5, 20, 5)
    assert season.results("1a") == {}
    assert season.results("1b") == {"Bob": (1700, 0)}


@pytest.mark.parametrize("stage", TourConfig().stages, ids=lambda s: s.number)
def test_only_monday_5pm_and_6pm_rides_are_penalised(
    season: Season, stage: Stage
) -> None:
    name = f"Stage {stage.number[0]} - Tour De Zwift 2027"
    letter = stage.courses[0].option_letter
    monday = stage.start_datetime
    starts = {
        monday: 0,
        monday.replace(hour=17): 60,
        monday.replace(hour=18): 60,
        monday.replace(hour=19): 0,
        monday.replace(hour=17) + timedelta(days=1): 0,
        monday.replace(hour=18) + timedelta(days=1): 0,
    }
    riders = [
        {"name": f"R{i}", "zwiftpower_id": str(i), "handicap_group": "A3"}
        for i in range(len(starts))
    ]
    season.set_riders({"riders": riders})
    for i, start in enumerate(starts):
        season.zp.add(str(100 + i), name, start, (str(i), letter, 2700))
    now = monday + timedelta(days=2)
    season.run(now.year, now.month, now.day, 20, 5)
    assert season.results(stage.number) == {
        f"R{i}": (2700, penalty) for i, penalty in enumerate(starts.values())
    }


def test_races_do_not_count_after_stage_1(season: Season) -> None:
    season.set_riders()
    season.zp.add(
        "30",
        "Stage 3 | Race (Short) | Tour de Zwift 2027",
        utc(2027, 1, 19, 18, 30),
        ("1", "C", 2100),
    )
    season.zp.add(
        "31",
        "Stage 3 - Tour De Zwift 2027",
        utc(2027, 1, 20, 18),
        ("1", "C", 2200),
    )
    season.run(2027, 1, 20, 19, 5)
    assert season.results("3") == {"Ann": (2200, 0)}


def test_riders_added_late_are_scored_from_captured_events(season: Season) -> None:
    season.zp.add("10", RIDE, utc(2027, 1, 4, 19), ("1", "B", 2700))
    season.run(2027, 1, 5, 8, 5)
    assert season.results("1a") == {}
    assert "1a" in season.page("index.html")

    season.set_riders()
    season.zp.results_available = False
    season.run(2027, 1, 25, 8, 5, stage_override="all")
    assert season.results("1a") == {"Ann": (2700, 0)}


def test_last_event_is_captured_after_the_stage_closes(season: Season) -> None:
    season.set_riders()
    season.zp.add("10", RIDE, utc(2027, 1, 11, 15), ("1", "B", 2700))
    season.run(2027, 1, 11, 16, 20)
    assert season.results("1a") == {"Ann": (2700, 0)}
    # Late results can still arrive, so it is provisional for another 24 hours
    assert "PROVISIONAL" in season.page("stage_1a.html").upper()
    season.run(2027, 1, 12, 16, 5)
    assert "PROVISIONAL" not in season.page("stage_1a.html").upper()


def test_settled_events_are_not_fetched_again(season: Season) -> None:
    season.set_riders()
    season.zp.add("10", RIDE, utc(2027, 1, 5, 6), ("1", "B", 2700))
    season.run(2027, 1, 5, 19, 5)
    assert any("results/10_view.json" in p for p in season.zp.requests)
    season.run(2027, 1, 5, 19, 20)
    assert not any("results/10_view.json" in p for p in season.zp.requests)
    assert season.results("1a") == {"Ann": (2700, 0)}


def test_corrections_to_recent_events_are_picked_up(season: Season) -> None:
    season.set_riders()
    start = utc(2027, 1, 5, 18)
    season.zp.add("10", RIDE, start, ("1", "B", 2700))
    season.run(2027, 1, 5, 19, 5)
    season.zp.add("10", RIDE, start, ("1", "B", 2690))
    season.run(2027, 1, 5, 19, 20)
    assert season.results("1a") == {"Ann": (2690, 0)}


def test_zwiftpower_outage_is_reported_and_keeps_results(season: Season) -> None:
    season.set_riders()
    season.zp.add("10", RIDE, utc(2027, 1, 5, 18), ("1", "B", 2700))
    season.run(2027, 1, 5, 19, 5)
    season.zp.list_available = season.zp.live_list_available = False
    season.zp.results_available = False
    with pytest.raises(RuntimeError, match="discovery failed"):
        season.run(2027, 1, 5, 19, 20)
    assert season.results("1a") == {"Ann": (2700, 0)}


def test_events_missed_for_days_are_still_found(season: Season) -> None:
    """The live list has only the last 3 days, so the 7-day list is needed."""
    season.set_riders()
    season.zp.add("10", RIDE, utc(2027, 1, 5, 18), ("1", "B", 2700))
    season.run(2027, 1, 10, 9, 5)
    assert season.results("1a") == {"Ann": (2700, 0)}


def test_new_event_is_found_before_the_7_day_list_has_it(season: Season) -> None:
    season.set_riders()
    season.zp.add("10", RIDE, utc(2027, 1, 5, 18, 10), ("1", "B", 2700))
    season.run(2027, 1, 5, 18, 50)
    assert season.results("1a") == {"Ann": (2700, 0)}


@pytest.mark.parametrize("missing", ["list_available", "live_list_available"])
def test_one_event_list_is_enough(season: Season, missing: str) -> None:
    season.set_riders()
    season.zp.add("10", RIDE, utc(2027, 1, 5, 18), ("1", "B", 2700))
    setattr(season.zp, missing, False)
    season.run(2027, 1, 5, 19, 5)
    assert season.results("1a") == {"Ann": (2700, 0)}


def test_event_in_both_lists_is_counted_once(season: Season) -> None:
    season.zp.add("10", RIDE, utc(2026, 12, 29, 18))
    season.zp.add("11", RIDE, utc(2026, 12, 24, 18))
    body = json.loads(season.run(2026, 12, 30, 9, 5, check_only=True)["body"])
    assert body["events_with_results"] == 2


def test_results_feed_failure_alone_is_reported(season: Season) -> None:
    """The event list can work while every results feed is refused."""
    season.set_riders()
    season.zp.add("10", RIDE, utc(2027, 1, 5, 18), ("1", "B", 2700))
    season.zp.results_available = False
    with pytest.raises(RuntimeError, match="No event results"):
        season.run(2027, 1, 5, 19, 5)


def test_website_before_the_tour_starts(season: Season) -> None:
    season.run(2026, 12, 30, 9, 5)
    index = season.page("index.html")
    text = " ".join(BeautifulSoup(index, "lxml").get_text(" ").split())
    assert "First stop: Watopia" in text
    assert (
        "Tempus Fugit 19.7 km with 34 m of climbing Choose category C Opens at 4pm"
        in text
    )
    assert "4pm on Monday 4 January" in text
    rule = "Rides that start at about 5pm or 6pm GMT on a Monday have 1 minute added."
    assert rule in text
    assert "No results yet" not in text
    assert "Finished" not in text
    assert "Tour de Zwift 2026" not in index


def test_check_only_reports_sign_in_without_changing_results(season: Season) -> None:
    season.zp.add("9", "Some other event", utc(2026, 12, 29, 18))
    body = json.loads(season.run(2026, 12, 30, 9, 5, check_only=True)["body"])
    assert body == {"signed_in": True, "events_with_results": 1}
