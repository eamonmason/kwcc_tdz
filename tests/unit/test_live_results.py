"""Tests for results that update every few minutes, and what the website says."""

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from botocore.exceptions import ClientError
from bs4 import BeautifulSoup, Tag

from src.generator import WebsiteGenerator
from src.json_types import JsonObject
from src.lambda_handlers import processor
from src.models.site_state import Change
from src.persistence.locking import run_lock
from src.processor.changes import describe_change, ordinal
from tests.unit.conftest import DATA, SITE, Clock, Season, utc
from tests.unit.test_season_scoring import riders
from tests.unit.test_sign_in import FakeSites, sign_in

RIDE = "Tour de Zwift: Stage 1 - Group Ride"
RIDE_2 = "Tour de Zwift: Stage 2 - Group Ride"
START = utc(2027, 1, 5, 19)
LOCK = "state/tdz-2027/run_lock.txt"


def scheduled(season: Season, *when: int) -> list[str]:
    """Do a scheduled run, and get what it asked ZwiftPower for."""
    season.run(*when, source="aws.events")
    return list(season.zp.requests)


def feed(season: Season) -> list[str]:
    """Get the text of "What's changed", newest first."""
    page = BeautifulSoup(season.page("index.html"), "lxml")
    return [item.get_text() for item in page.select(".change-list li > span")]


def card(season: Season, rider_id: str) -> str:
    """Get the text of a rider's "Find me" card."""
    page = BeautifulSoup(season.page("index.html"), "lxml")
    (found,) = page.select(f'[data-card-for="{rider_id}"]')
    return " ".join(found.get_text(" ").split())


def live(season: Season) -> JsonObject:
    found: JsonObject = json.loads(season.page("live.json"))
    return found


class TestFetching:
    @pytest.fixture(autouse=True)
    def _riders(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3000))
        self.asked = "/cache3/results/10_view.json"

    def test_recent_event_is_fetched_on_every_run(self, season: Season) -> None:
        for minute in range(3, 60, 3):
            assert self.asked in scheduled(season, 2027, 1, 5, 20, minute), minute

    def test_later_event_is_fetched_every_half_hour(self, season: Season) -> None:
        scheduled(season, 2027, 1, 5, 21, 57)
        times = [utc(2027, 1, 5, 22) + timedelta(minutes=3 * n) for n in range(20)]
        fetched = [
            f"{t:%H:%M}"
            for t in times
            if self.asked in scheduled(season, *t.timetuple()[:5])
        ]
        assert fetched == ["22:27", "22:57"]

    def test_manual_run_always_fetches_an_unsettled_event(self, season: Season) -> None:
        for minute in (0, 1):
            season.run(2027, 1, 6, 1, minute)
            assert self.asked in season.zp.requests

    def test_settled_event_is_not_fetched_again(self, season: Season) -> None:
        assert self.asked in scheduled(season, 2027, 1, 6, 7, 3)
        assert self.asked not in scheduled(season, 2027, 1, 6, 7, 33)

    def test_correction_shows_at_the_next_run(self, season: Season) -> None:
        scheduled(season, 2027, 1, 5, 20, 33)
        season.zp.add("10", RIDE, START, ("Ann", "B", 2900))
        scheduled(season, 2027, 1, 5, 20, 36)
        assert season.results("1a") == {"Ann": (2900, 0)}

    def test_event_shared_by_two_stages_is_fetched_once(self, season: Season) -> None:
        assert scheduled(season, 2027, 1, 5, 20, 33).count(self.asked) == 1

    def test_long_event_list_is_read_once_an_hour(self, season: Season) -> None:
        long_list = "/cache3/lists/0_zwift_event_list_results_7.json"
        read = [
            minute
            for minute in range(0, 60, 3)
            if long_list in scheduled(season, 2027, 1, 5, 20, minute)
        ]
        assert read == [0]

    def test_long_event_list_is_read_if_the_live_one_fails(
        self, season: Season
    ) -> None:
        season.zp.live_list_available = False
        scheduled(season, 2027, 1, 5, 20, 33)
        assert season.results("1a") == {"Ann": (3000, 0)}


class TestOverlappingRuns:
    @pytest.fixture(autouse=True)
    def _riders(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3000))

    def test_scheduled_run_stops_if_another_is_going(self, season: Season) -> None:
        Clock.set(2027, 1, 5, 20, 3)
        with run_lock(season.s3, DATA, "tdz-2027") as first:
            assert first
            assert scheduled(season, 2027, 1, 5, 20, 6) == []
        assert scheduled(season, 2027, 1, 5, 20, 9)

    def test_manual_run_goes_ahead(self, season: Season) -> None:
        Clock.set(2027, 1, 5, 20, 3)
        with run_lock(season.s3, DATA, "tdz-2027"):
            season.run(2027, 1, 5, 20, 6)
            assert season.results("1a")
            # The first run still holds the lock
            assert scheduled(season, 2027, 1, 5, 20, 9) == []

    def test_lock_of_a_run_that_was_stopped_is_taken_over(self, season: Season) -> None:
        season.s3.put_object(Bucket=DATA, Key=LOCK, Body="2027-01-05T20:00:00+00:00")
        assert scheduled(season, 2027, 1, 5, 20, 12) == []
        assert scheduled(season, 2027, 1, 5, 20, 15)

    def test_failed_run_gives_up_the_lock(self, season: Season) -> None:
        season.zp.list_available = season.zp.live_list_available = False
        with pytest.raises(RuntimeError):
            scheduled(season, 2027, 1, 5, 20, 3)
        with pytest.raises(ClientError):
            season.s3.head_object(Bucket=DATA, Key=LOCK)


class TestSignInIsKept:
    zwift_requests = 0

    def _sites(self) -> FakeSites:
        test = self

        class Counting(FakeSites):
            def __call__(self, request: httpx.Request) -> httpx.Response:
                test.zwift_requests += request.url.host == "secure.zwift.com"
                return super().__call__(request)

        return Counting()

    def test_next_run_does_not_sign_in_again(self) -> None:
        sites = self._sites()
        assert sign_in(sites)
        used = self.zwift_requests
        assert used
        assert sign_in(sites)
        assert self.zwift_requests == used

    def test_signs_in_again_once_zwiftpower_forgets(self) -> None:
        sites = self._sites()
        assert sign_in(sites)
        used = self.zwift_requests
        sites.signed_in = False
        assert sign_in(sites)
        assert self.zwift_requests == 2 * used


class TestPagesUpdate:
    def test_open_pages_are_told_only_when_something_changes(
        self, season: Season
    ) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3000))
        season.run(2027, 1, 5, 20, 3)
        first = live(season)
        season.run(2027, 1, 5, 20, 6)
        second = live(season)
        assert second["pages"] == first["pages"]
        assert second["checked_at"] == "2027-01-05T20:06:00+00:00"

        season.zp.add("11", RIDE, START, ("Bea", "B", 2900))
        season.run(2027, 1, 5, 20, 9)
        pages, old = live(season)["pages"], first["pages"]
        changed = {name for name in pages if pages[name] != old[name]}
        assert changed == {"index.html", "gc.html", "stage_1a.html", "stats.html"}

    def test_page_holds_the_version_in_live_json(self, season: Season) -> None:
        season.run(2027, 1, 5, 20, 3)
        pages = live(season)["pages"]
        for name, version in pages.items():
            page = BeautifulSoup(season.page(name), "lxml")
            mark = page.find("meta", attrs={"name": "page-version"})
            assert isinstance(mark, Tag)
            assert mark["content"] == version

    def test_pages_use_the_assets_of_their_own_design(
        self, season: Season, tmp_path: Path
    ) -> None:
        season.run(2027, 1, 5, 20, 3)
        page = BeautifulSoup(season.page("index.html"), "lxml")
        links = [tag["href"] for tag in page.select('link[rel="stylesheet"]')]
        links += [tag["src"] for tag in page.select("script[src]")]
        assert len(links) == 2
        for link in links:
            stored = season.s3.head_object(Bucket=SITE, Key=str(link))
            assert "immutable" in stored["CacheControl"]
        assert page.body
        design = WebsiteGenerator(tmp_path / "out").design
        assert page.body["data-design"] == design
        assert all(str(link).startswith(f"assets/{design}/") for link in links)

    def test_design_version_changes_with_any_style_or_template(
        self, tmp_path: Path
    ) -> None:
        static, templates = tmp_path / "static", tmp_path / "templates"
        for folder in (static / "css", templates):
            folder.mkdir(parents=True)
        versions = set()
        for path in (static / "css" / "a.css", templates / "a.html"):
            for text in ("one", "two"):
                path.write_text(text)
                generator = WebsiteGenerator(tmp_path / "out", templates, static)
                versions.add(generator.design)
        assert len(versions) == 4

    def test_assets_are_uploaded_first_and_live_json_last(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, season: Season
    ) -> None:
        for name in ("a.html", "assets/1/js/live.js", "live.json", "z.html"):
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        keys: list[str] = []
        monkeypatch.setattr(
            season.s3, "put_object", lambda **put: keys.append(put["Key"])
        )
        processor.upload_directory_to_s3(str(tmp_path), SITE)
        assert keys == ["assets/1/js/live.js", "a.html", "z.html", "live.json"]

    def test_only_changed_files_are_uploaded(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.run(2027, 1, 5, 20, 3)
        body = json.loads(season.publish()["body"])
        assert body["files_uploaded"] == 0
        season.s3.delete_object(Bucket=SITE, Key="gc.html")
        body = json.loads(season.publish()["body"])
        assert body["files_uploaded"] == 1
        assert season.page("gc.html")

    def test_failure_does_not_count_as_checked(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.run(2027, 1, 5, 20, 3)
        season.zp.list_available = season.zp.live_list_available = False
        with pytest.raises(RuntimeError):
            season.run(2027, 1, 5, 20, 6)
        assert live(season)["checked_at"] == "2027-01-05T20:03:00+00:00"

    @pytest.mark.parametrize("page", ["index.html", "gc.html", "stage_2.html"])
    def test_search_engines_are_told_to_keep_out(
        self, season: Season, page: str
    ) -> None:
        season.run(2027, 1, 1)
        assert '<meta name="robots" content="noindex, nofollow">' in season.page(page)

    def test_time_is_provisional_until_the_event_settles(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3000))
        season.run(2027, 1, 6, 6, 57)
        assert 'class="provisional-time"' in season.page("stage_1a.html")
        season.run(2027, 1, 6, 7, 3)
        assert 'class="provisional-time"' not in season.page("stage_1a.html")


class TestWhatsChanged:
    def test_better_ride_gives_the_move(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F", Cat="A3 F"))
        season.zp.add(
            "10",
            RIDE,
            START,
            ("Ann", "B", 3300),
            ("Bea", "B", 3100),
            ("Cat", "B", 3200),
        )
        season.run(2027, 1, 5, 20, 3)
        season.zp.add("11", RIDE, START, ("Ann", "B", 3000))
        season.run(2027, 1, 5, 20, 6)
        assert feed(season)[0] == (
            "Ann now has 50:00 on Stage 1a (was 55:00) and moved from 3rd to 1st in "
            "Group A"
        )

    def test_first_ride_of_a_stage(self, season: Season) -> None:
        season.run(2027, 1, 4, 16, 3)
        season.set_riders(riders(Ann="A3 F", Bea="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3300), ("Bea", "B", 3100))
        season.run(2027, 1, 5, 20, 3)
        assert feed(season) == [
            "Bea rode 51:40 on Stage 1a and is now 1st in Group A",
            "Ann rode 55:00 on Stage 1a and is now 2nd in Group A",
        ]
        season.run(2027, 1, 5, 20, 6)
        assert len(feed(season)) == 2

    def test_new_stage_gives_places_since_the_last_one(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3300), ("Bea", "B", 3100))
        season.run(2027, 1, 11, 16, 3)
        season.zp.add("20", RIDE_2, utc(2027, 1, 12, 19), ("Bea", "B", 3600))
        season.run(2027, 1, 12, 20, 33)
        season.zp.add("21", RIDE_2, utc(2027, 1, 12, 20), ("Ann", "B", 3000))
        season.run(2027, 1, 12, 21, 33)
        assert feed(season)[0] == (
            "Ann rode 50:00 on Stage 2 and is now 1st in Group A, up 1 place since "
            "Stage 1b"
        )

    def test_rider_with_another_stage_to_ride(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F"))
        season.run(2027, 1, 5, 18)
        season.zp.add("10", RIDE, START, ("Ann", "B", 3300), ("Bea", "C", 1700))
        season.run(2027, 1, 5, 20, 3)
        assert set(feed(season)) == {
            "Ann rode 55:00 on Stage 1a. Not ranked until they ride Stage 1b",
            "Bea rode 28:20 on Stage 1b. Not ranked until they ride Stage 1a",
        }

    def test_two_stages_at_once_give_the_place_once(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.run(2027, 1, 5, 18)
        season.zp.add("10", RIDE, START, ("Ann", "B", 3300))
        season.zp.add("11", RIDE, START, ("Ann", "C", 1700))
        season.run(2027, 1, 5, 20, 3)
        assert feed(season) == [
            "Ann rode 28:20 on Stage 1b and is now 1st in Group A",
            "Ann rode 55:00 on Stage 1a",
        ]

    def test_penalty_is_explained(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.run(2027, 1, 4, 16, 3)
        season.zp.add("10", RIDE, utc(2027, 1, 4, 17), ("Ann", "B", 3000))
        season.run(2027, 1, 4, 18, 3)
        assert feed(season) == [
            "Ann rode 51:00 on Stage 1a (includes a 1:00 penalty) and is now 1st in "
            "Group A"
        ]

    def test_stage_closing(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.run(2027, 1, 11, 15, 57)
        season.run(2027, 1, 11, 16, 3)
        assert [text.split(".")[0] for text in feed(season)] == [
            "Stage 1b has closed",
            "Stage 1a has closed",
        ]

    def test_rider_taken_off_the_list_is_taken_out(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F"))
        season.run(2027, 1, 5, 18)
        season.zp.add("10", RIDE, START, ("Ann", "B", 3300), ("Bea", "B", 3100))
        season.run(2027, 1, 5, 20, 3)
        season.set_riders(riders(Bea="A3 F"))
        season.run(2027, 1, 5, 20, 6)
        assert len(feed(season)) == 1
        assert "Ann" not in season.page("index.html")

    def test_losing_a_handicap_group_does_not_remove_times(
        self, season: Season
    ) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.run(2027, 1, 5, 18)
        season.zp.add("10", RIDE, START, ("Ann", "B", 3300))
        season.run(2027, 1, 5, 20, 3)
        ungrouped = {"riders": [{"name": "Ann", "zwiftpower_id": "Ann"}]}
        season.set_riders(ungrouped)
        season.run(2027, 1, 5, 20, 6)
        assert not any("removed" in text for text in feed(season))

    def test_starting_part_way_through_lists_nothing_old(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3300))
        season.run(2027, 1, 5, 20, 3)
        assert feed(season) == []

    def test_unreadable_state_does_not_stop_the_website(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F"))
        season.s3.put_object(Bucket=DATA, Key="state/tdz-2027/site.json", Body="{oops")
        season.zp.add("10", RIDE, START, ("Ann", "B", 3300))
        season.run(2027, 1, 5, 20, 3)
        assert "55:00" in season.page("stage_1a.html")

    def test_removed_time(self) -> None:
        change = Change(at=START, stage="2", rider_id="1", previous_seconds=60)
        text = describe_change(change, {"1": "Ann"})
        assert text == "Ann's time on Stage 2 was removed"


class TestFindMe:
    def test_place_and_gaps(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F", Cat="A2 F", Pat="B4"))
        season.zp.add(
            "10",
            RIDE,
            START,
            ("Ann", "B", 3000),
            ("Bea", "B", 3100),
            ("Cat", "B", 3000),
            ("Pat", "B", 2000),
        )
        season.run(2027, 1, 5, 20, 3)
        middle = card(season, "Bea")
        assert middle.startswith("2nd of 3 in Group A")
        assert "1:40 behind Ann" in middle
        # Cat has the same raw time as Ann, and 5 minutes of handicap
        assert "3:20 ahead of Cat" in middle
        assert "2nd in the women's GC" in middle
        assert "Leading Group A" in card(season, "Ann")
        assert "Leading Group B" in card(season, "Pat")

    def test_equal_riders(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3000), ("Bea", "B", 3000))
        season.run(2027, 1, 5, 20, 3)
        assert "1st of 2 in Group A Level with Bea" in card(season, "Ann")

    def test_stages_to_ride(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3000))
        season.run(2027, 1, 5, 20, 3)
        text = card(season, "Ann")
        assert "Stage 1a 50:00, 1st" in text
        assert "Stage 1b Still to ride, by Mon 11 Jan, 16:00" in text
        assert "Stage 2 Opens Mon 11 Jan" in text
        assert card(season, "Bea").startswith("No results yet")

    def test_not_yet_ridden_the_open_stage(self, season: Season) -> None:
        season.set_riders(riders(Ann="A3 F", Bea="A3 F", Cat="A3 F"))
        season.zp.add("10", RIDE, START, ("Ann", "B", 3000), ("Bea", "B", 3100))
        season.zp.add("11", RIDE, START, ("Cat", "C", 1700), ("Bea", "C", 1500))
        season.run(2027, 1, 11, 17)
        season.zp.add("20", RIDE_2, utc(2027, 1, 12, 19), ("Bea", "B", 3000))
        season.run(2027, 1, 12, 20, 33)
        text = card(season, "Ann")
        assert text.startswith("2nd in Group A after Stage 1b")
        assert "Others in your group have ridden Stage 2" in text
        assert "Stage 1b Missed: takes 28:20" in text

    def test_no_group_yet(self, season: Season) -> None:
        season.set_riders({"riders": [{"name": "Ann", "zwiftpower_id": "Ann"}]})
        season.zp.add("10", RIDE, START, ("Ann", "B", 3000))
        season.run(2027, 1, 5, 20, 3)
        text = card(season, "Ann")
        assert text.startswith("Not in a group yet")
        assert "Stage 1a 50:00" in text

    def test_cards_match_the_gc_page(self, season: Season) -> None:
        """Every rider's place and total must be the same on both pages."""
        names = {
            f"R{n}": f"{'AB'[n % 2]}{1 + n % 3} {'FM'[n % 3 == 0]}" for n in range(12)
        }
        season.set_riders(riders(**names))
        times = [(name, "B", 3000 + 37 * n % 400) for n, name in enumerate(names)]
        season.zp.add("10", RIDE, START, *times)
        season.zp.add("11", RIDE, START, *((r, "C", t - 1000) for r, _, t in times[3:]))
        season.run(2027, 1, 11, 17)
        season.zp.add("20", RIDE_2, utc(2027, 1, 12, 19), *times[:7])
        season.run(2027, 1, 12, 20, 33)
        ranked = 0
        for group in ("group-a", "group-b"):
            for name, (place, total, _) in season.gc_table("2", group).items():
                text = card(season, name)
                if place == "To ride":
                    assert "Total" not in text
                else:
                    assert text.startswith(f"{ordinal(int(place))} of ")
                    assert f"Total {total}," in text
                    ranked += 1
        assert ranked == 7

    def test_names_cannot_add_html(self, season: Season) -> None:
        season.set_riders(
            {
                "riders": [
                    {
                        "name": "<script>alert(1)</script>",
                        "zwiftpower_id": "9",
                        "handicap_group": "A3",
                    }
                ]
            }
        )
        season.run(2027, 1, 5, 18)
        season.zp.add("10", RIDE, START, ("9", "B", 3000))
        season.run(2027, 1, 5, 20, 3)
        assert "<script>alert" not in season.page("index.html")


@pytest.mark.parametrize(
    ("number", "text"),
    [(1, "1st"), (2, "2nd"), (3, "3rd"), (4, "4th"), (11, "11th"), (12, "12th"),
     (13, "13th"), (21, "21st"), (22, "22nd"), (103, "103rd"), (111, "111th")],
)  # fmt: skip
def test_ordinal(number: int, text: str) -> None:
    assert ordinal(number) == text
