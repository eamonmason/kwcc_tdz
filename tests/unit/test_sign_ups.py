"""Tests for showing who has signed up for the rides to come."""

import json

import pytest
from bs4 import BeautifulSoup

from src.fetcher import sign_ups as sign_ups_module
from src.fetcher.client import ZwiftPowerClient
from tests.unit.conftest import DATA, Season, utc

RIDERS = {
    "riders": [
        {"name": "Pat", "zwiftpower_id": "11", "handicap_group": "B4"},
        {"name": "Lee", "zwiftpower_id": "22", "handicap_group": "A3"},
    ]
}
TIMER = {"source": "aws.events"}


def going(season: Season, page: str) -> list[str]:
    """Get each line of "Who's going"."""
    items = BeautifulSoup(season.page(page), "lxml").select(".going-list li")
    return [" ".join(item.get_text(" ").split()).replace(" ,", ",") for item in items]


def requests(season: Season) -> list[str]:
    """Get the IDs of the rides that the last run asked about."""
    return [
        path.split("/")[-1].removesuffix("_signups.json")
        for path in season.zp.requests
        if path.endswith("_signups.json")
    ]


def test_only_our_riders_are_shown_and_kept(season: Season) -> None:
    season.set_riders(RIDERS)
    # 1000 is the first ride of Stage 1, at 7pm on Monday 4 January
    season.zp.sign_ups = {"1000": {"11": 2, "22": 3, "99": 2}, "1001": {"99": 2}}
    season.run(2027, 1, 4, 9)
    for page in ("index.html", "stage_1a.html", "stage_1b.html"):
        assert going(season, page) == ["Mon 4 Jan, 7pm Lee (C), Pat (B)"]
        ride = BeautifulSoup(season.page(page), "lxml").select_one(".ride")
        assert ride
        assert "2 going" in ride.get_text(" ")
        assert str(ride["data-signed-up"]).split() == ["22:C", "11:B"]
        assert ride["data-letters"] == "BC"
    assert "going-list" not in season.page("stage_2.html")
    body = season.s3.get_object(Bucket=DATA, Key="schedule/tdz-2027/sign_ups.json")
    stored = json.loads(body["Body"].read())
    assert stored["rides"] == {"1000": {"11": "B", "22": "C"}}


def test_category_that_does_not_count_is_pointed_out(season: Season) -> None:
    season.set_riders(RIDERS)
    season.zp.sign_ups = {"2000": {"11": 1, "22": 2}, "2001": {"11": 7}}
    season.run(2027, 1, 11, 17)
    assert going(season, "stage_2.html") == [
        "Mon 11 Jan, 7pm Lee (B), Pat (A, does not count)",
        "Tue 12 Jan, 7pm Pat",
    ]


def test_leaving_a_ride(season: Season) -> None:
    season.set_riders(RIDERS)
    season.zp.sign_ups = {"1000": {"11": 2}}
    season.run(2027, 1, 4, 9)
    season.zp.sign_ups = {"1000": {}}
    season.run(2027, 1, 4, 10)
    assert "going-list" not in season.page("index.html")


def test_a_rider_taken_off_the_list_is_not_shown(season: Season) -> None:
    season.set_riders(RIDERS)
    season.zp.sign_ups = {"1000": {"11": 2, "22": 3}}
    season.run(2027, 1, 4, 9)
    season.set_riders({"riders": RIDERS["riders"][:1]})
    season.publish()
    assert going(season, "index.html") == ["Mon 4 Jan, 7pm Pat (B)"]


def test_reading_stops_when_there_are_no_more_lists(season: Season) -> None:
    season.set_riders(RIDERS)
    season.zp.sign_ups = {"1000": {"11": 2}, "1002": {"22": 3}}
    season.run(2027, 1, 4, 9)
    # One ride with no list does not hide the next
    assert requests(season) == ["1000", "1001", "1002", "1003", "1004", "1005"]
    assert len(going(season, "stage_1a.html")) == 2


def test_soonest_rides_are_read_more_often(season: Season) -> None:
    season.set_riders(RIDERS)
    season.zp.sign_ups = {str(1000 + day): {"11": 2} for day in range(7)}
    season.run(2027, 1, 4, 16, 30, **TIMER)
    assert len(requests(season)) > 7
    season.run(2027, 1, 4, 16, 36, **TIMER)
    assert requests(season) == []
    season.run(2027, 1, 4, 16, 42, **TIMER)
    assert requests(season) == ["1000"]
    # The rides that were not read again are still shown
    assert len(going(season, "stage_1a.html")) == 7
    season.run(2027, 1, 4, 17, 30, **TIMER)
    assert len(requests(season)) > 7


@pytest.mark.parametrize("when", [(2027, 1, 4, 10), (2027, 1, 5, 9)])
def test_a_fault_keeps_the_last_list_and_the_results(
    season: Season, when: tuple[int, ...]
) -> None:
    season.set_riders(RIDERS)
    season.zp.sign_ups = {"1001": {"11": 2}}
    season.run(2027, 1, 4, 9)
    season.zp.add(
        "5", "Stage 1 - Tour De Zwift 2027", utc(2027, 1, 4, 19), ("11", "B", 3000)
    )
    season.zp.sign_ups = {}
    season.zp.sign_ups_status = 503
    season.run(*when)
    assert going(season, "stage_1a.html") == ["Tue 5 Jan, 7pm Pat (B)"]
    if when[2] == 5:
        assert season.results("1a") == {"Pat": (3000, 0)}


def test_a_failed_sign_in_before_the_tour_is_not_a_failure(
    season: Season, monkeypatch: pytest.MonkeyPatch
) -> None:
    season.set_riders(RIDERS)
    monkeypatch.setattr(ZwiftPowerClient, "authenticate", lambda _: False)
    season.run(2027, 1, 4, 9)
    assert requests(season) == []
    assert "Next rides" in season.page("index.html")


def test_nothing_is_read_without_riders(season: Season) -> None:
    season.run(2027, 1, 4, 9)
    assert requests(season) == []


def test_time_limit(season: Season, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sign_ups_module, "MAX_SECONDS", -1)
    season.set_riders(RIDERS)
    season.zp.sign_ups = {"1000": {"11": 2}}
    season.run(2027, 1, 4, 9)
    assert requests(season) == []


def test_rides_that_have_started_are_forgotten(season: Season) -> None:
    season.set_riders(RIDERS)
    season.zp.sign_ups = {"1000": {"11": 2}, "1001": {"11": 2}}
    season.run(2027, 1, 4, 9)
    season.run(2027, 1, 4, 19, 1)
    body = season.s3.get_object(Bucket=DATA, Key="schedule/tdz-2027/sign_ups.json")
    assert b'"1000"' not in body["Body"].read()
