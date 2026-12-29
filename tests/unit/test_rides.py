"""Tests for the rides to come, and the numbers for rides that have been held."""

import json
from datetime import datetime, timedelta

import httpx
import pytest
from bs4 import BeautifulSoup

from src.fetcher.schedule import ScheduleError, fetch_schedule
from src.models.rides import RideTimes, summarise_rides
from src.models.tour import TourConfig
from tests.unit.conftest import DATA, Season, utc

RIDE = "Stage 1 - Tour De Zwift 2027"
TOGETHER = "Stage {} - Ride Together - Tour de Zwift 2027"


def riders(**groups: str) -> dict[str, object]:
    return {
        "riders": [
            {"name": name, "zwiftpower_id": name, "handicap_group": group}
            for name, group in groups.items()
        ]
    }


def ride_links(season: Season, page: str, section: str) -> dict[str, str]:
    """Get {address: text} for the rides in part of a page."""
    found = BeautifulSoup(season.page(page), "lxml").select(f"#{section} a.ride")
    return {str(a["href"]): " ".join(a.get_text(" ").split()) for a in found}


def stored_ids(season: Season, stage: str) -> list[str]:
    body = season.s3.get_object(Bucket=DATA, Key="schedule/tdz-2027/rides.json")
    rides = json.loads(body["Body"].read())["rides"]
    return [ride["event_id"] for ride in rides[stage]]


def url(event_id: int) -> str:
    return f"https://www.zwift.com/events/view/{event_id}"


class TestSchedule:
    def test_shown_before_the_tour_starts(self, season: Season) -> None:
        season.zwift.add(1, 1, utc(2027, 1, 4, 17))
        season.run(2027, 1, 1, 9)
        for page, section in (("index.html", "next-rides"), ("stage_1b.html", "rides")):
            rides = ride_links(season, page, section)
            assert list(rides)[:2] == [url(1), url(1000)]
            assert rides[url(1)] == "5pm Mon 4 Jan +1 minute"
            assert rides[url(1000)] == "7pm Mon 4 Jan"
        home = " ".join(BeautifulSoup(season.page("index.html"), "lxml").text.split())
        assert "Pick category B for Stage 1a. Pick category C for Stage 1b." in home
        assert url(6000) in ride_links(season, "stage_6.html", "rides")

    def test_only_rides_that_count(self, season: Season) -> None:
        closes = utc(2027, 1, 11, 16)
        season.zwift.add(1, 1, closes - timedelta(hours=1))
        season.zwift.add(2, 1, closes)
        season.zwift.add(3, 1, utc(2027, 1, 5, 9), "Stage {} | Race (Short)")
        season.run(2027, 1, 1, 9)
        ids = stored_ids(season, "1a")
        assert "1" in ids
        assert not {"2", "3", "1100"} & set(ids)

    def test_a_ride_goes_when_it_starts(self, season: Season) -> None:
        season.run(2027, 1, 4, 18, 57)
        assert url(1000) in ride_links(season, "stage_1a.html", "rides")
        season.run(2027, 1, 4, 19, 0)
        assert url(1000) not in ride_links(season, "stage_1a.html", "rides")

    def test_home_page_moves_on_to_the_next_stage(self, season: Season) -> None:
        # Stage 1 is open for another 30 minutes, but has no more rides
        season.run(2027, 1, 11, 15, 30)
        assert next(iter(ride_links(season, "index.html", "next-rides"))) == url(2000)
        assert "Pick category B for Stage 2." in season.page("index.html")
        assert "Pick category B for Stage 1a." not in season.page("index.html")

    def test_last_hour_of_the_tour_is_not_a_fault(self, season: Season) -> None:
        season.run(2027, 2, 15, 15, 30)
        assert stored_ids(season, "6") == []
        assert "Next rides" not in season.page("index.html")

    def test_ride_together_is_left_out(self, season: Season) -> None:
        season.zwift.add(1, 1, utc(2027, 1, 9, 5, 30), TOGETHER)
        season.run(2027, 1, 9, 5)
        assert "1" not in stored_ids(season, "1a")
        assert url(1) not in ride_links(season, "stage_1a.html", "rides")
        assert url(1) not in ride_links(season, "index.html", "next-rides")

    def test_every_ride_is_read(self, season: Season) -> None:
        for number in range(250):
            season.zwift.add(
                number, 1, utc(2027, 1, 5) + timedelta(minutes=30 * number)
            )
        season.run(2027, 1, 1, 9)
        assert len(stored_ids(season, "1a")) == 257

    def test_scheduled_runs_read_it_once_an_hour(self, season: Season) -> None:
        def requests(*when: int, **event: str) -> int:
            season.zwift.requests = 0
            season.run(*when, **event)
            return season.zwift.requests

        timer = {"source": "aws.events"}
        # 1a and 1b share one request
        assert requests(2027, 1, 1, 9, 0, **timer) == 6
        assert requests(2027, 1, 1, 9, 57, **timer) == 0
        assert requests(2027, 1, 1, 9, 58) == 6
        assert requests(2027, 1, 1, 10, 58, **timer) == 6
        # Stage 1 has closed
        assert requests(2027, 1, 12, 9, 0, **timer) == 5
        assert requests(2027, 2, 16, 9, 0, **timer) == 0


class TestScheduleFaults:
    def test_results_are_still_updated(self, season: Season) -> None:
        season.set_riders(riders(Pat="B4"))
        season.zp.add("10", RIDE, utc(2027, 1, 5, 19), ("Pat", "B", 3000))
        season.zwift.available = False
        with pytest.raises(RuntimeError, match="rides to come"):
            season.run(2027, 1, 5, 20, 5)
        assert season.results("1a") == {"Pat": (3000, 0)}
        assert "50:00" in season.page("index.html")
        # Results are not late, so the page must not say that they are
        live = json.loads(season.page("live.json"))
        assert live["checked_at"].startswith("2027-01-05T20:05")

    def test_last_list_is_kept_for_a_day(self, season: Season) -> None:
        season.run(2027, 1, 1, 9)
        season.zwift.available = False
        season.run(2027, 1, 2, 8)
        assert url(1000) in ride_links(season, "index.html", "next-rides")
        with pytest.raises(RuntimeError, match="rides to come"):
            season.run(2027, 1, 2, 10)
        assert url(1000) in ride_links(season, "index.html", "next-rides")

    def test_category_on_another_route_raises_the_alarm(self, season: Season) -> None:
        season.zwift.add(1, 2, utc(2027, 1, 12, 9), B=999)
        with pytest.raises(
            RuntimeError, match="Stage 2: category B is not Libby Hill After Party in 1"
        ):
            season.run(2027, 1, 1, 9)
        assert "1" not in stored_ids(season, "2")
        assert "2000" in stored_ids(season, "2")

    @pytest.mark.parametrize("answer", [[], {"error": 1}, "text"])
    def test_unexpected_answer(
        self, monkeypatch: pytest.MonkeyPatch, answer: object
    ) -> None:
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=answer))
        monkeypatch.setattr(
            "src.fetcher.schedule.open_client",
            lambda: httpx.Client(transport=transport),
        )
        with pytest.raises(ScheduleError):
            fetch_schedule(TourConfig().stages, utc(2027, 1, 1))


class TestHeldRides:
    def _times(self, event_id: str, start: datetime | None, *times: int) -> RideTimes:
        return RideTimes(event_id=event_id, started_at=start, times=[*times])

    def test_numbers(self) -> None:
        found = summarise_rides(
            [
                self._times("1", utc(2027, 1, 5, 9), 100, 400, 200),
                self._times("2", utc(2027, 1, 5, 10), 300, 500),
                self._times("3", utc(2027, 1, 5, 11)),
                self._times("4", None, 250),
            ]
        )
        assert found
        assert [(r.event_id, r.finishes) for r in found.rides] == [
            ("2", 2),
            ("1", 3),
            ("4", 1),
        ]
        # The lower of the middle two, so that it is a time that someone rode
        assert [r.typical_seconds for r in found.rides] == [300, 200, 250]
        total = found.total
        assert (total.finishes, total.fastest_seconds) == (6, 100)
        assert total.typical_seconds == 250
        assert summarise_rides([]) is None

    def test_everyone_on_the_route_is_counted(self, season: Season) -> None:
        season.set_riders(riders(Pat="B4", Lee="A3"))
        season.zp.add(
            "10",
            RIDE,
            utc(2027, 1, 5, 19),
            *[("Pat", "B", 3000), ("X", "B", 2400), ("Y", "B", 3600)],
            *[("Lee", "C", 1700), ("Z", "A", 5000)],
        )
        season.zp.add("11", RIDE, utc(2027, 1, 5, 20), ("Q", "B", 2700))
        season.zp.add(
            "12", "Stage 1 | Race (Short)", utc(2027, 1, 5, 20), ("R", "B", 1)
        )
        season.zp.add("13", TOGETHER.format(1), utc(2027, 1, 5, 20, 30), ("S", "B", 2))
        season.run(2027, 1, 5, 21, 5)

        def held(page: str, section: str) -> list[list[str]]:
            rows = BeautifulSoup(season.page(page), "lxml").select(
                f"#{section} tbody tr"
            )
            return [list(row.stripped_strings) for row in rows]

        assert held("stage_1a.html", "held-rides") == [
            ["Tue 5 Jan, 8pm", "1", "-", "45:00", "45:00"],
            ["Tue 5 Jan, 7pm", "3", "1", "40:00", "50:00"],
        ]
        assert held("stats.html", "course-stats") == [
            ["1a. Figure 8", "2", "4", "1", "40:00", "45:00"],
            ["1b. Tempus Fugit", "1", "1", "1", "28:20", "28:20"],
        ]
        # Other people's names are never shown
        assert not any(name in season.page("stage_1a.html") for name in (">X<", ">Y<"))


def test_ride_together_never_counts(season: Season) -> None:
    season.set_riders(riders(Pat="B4", Lee="A3"))
    start = utc(2027, 1, 9, 9)
    # Pat's fastest ride is a Ride Together, and it is the only one Lee did
    season.zp.add(
        "10", TOGETHER.format(1), start, ("Pat", "B", 2400), ("Lee", "B", 2400)
    )
    season.zp.add("11", RIDE, start + timedelta(hours=1), ("Pat", "B", 3000))
    season.run(2027, 1, 9, 12)
    assert season.results("1a") == {"Pat": (3000, 0)}


@pytest.mark.parametrize(
    ("name", "counts"),
    [
        ("Stage 1 - Ride Together - Tour de Zwift 2027", False),
        ("stage 1 | RIDE  TOGETHER", False),
        ("Stage 1 - Tour De Zwift 2027", True),
        ("Stage 1 - Tour De Zwift 2027 - Better Together", True),
    ],
)
def test_ride_together_is_found_by_name(name: str, counts: bool) -> None:
    stage = TourConfig().stages[0]
    course = stage.primary_course
    assert course
    assert course.accepts_event("1", name) is counts
    # Also checked when scoring, in case the result was stored
    assert stage.should_exclude_result("1", name) is not counts


def test_category_is_shown_for_every_stage(season: Season) -> None:
    season.run(2027, 1, 1, 9)
    letters = {"1a": "B", "1b": "C", "2": "B", "3": "C", "4": "B", "5": "C", "6": "A"}
    home = BeautifulSoup(season.page("index.html"), "lxml")
    shown = [str(b.string) for b in home.select(".stage-category b")]
    assert shown == list(letters.values())
    for stage, letter in letters.items():
        page = BeautifulSoup(season.page(f"stage_{stage}.html"), "lxml")
        category = page.select_one(".hero .category")
        assert category
        assert category.get_text() == f"Choose category {letter}"
