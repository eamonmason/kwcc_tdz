"""Tests from ZwiftPower results to the published tables, worked out by hand."""

import json
import re
from typing import ClassVar

import pytest
from bs4 import BeautifulSoup

from src.json_types import JsonObject
from src.models.tour import TourConfig
from tests.unit.conftest import Season, table_rows, utc

RIDE = "Stage 1 - Tour De Zwift 2027"
RIDE_2 = "Stage 2 - Tour De Zwift 2027"
TUESDAY = utc(2027, 1, 5, 19)
# A closed stage is still fetched for 24 hours
STAGE_1_CLOSED = (2027, 1, 11, 20, 5)
STAGE_2_CLOSED = (2027, 1, 18, 20, 5)


def riders(**groups: str) -> JsonObject:
    """Build a rider list from name="B1", "B1 F" or "B1 F guest"."""
    listed = []
    for name, text in groups.items():
        group, *rest = text.split()
        listed.append(
            {
                "name": name,
                "zwiftpower_id": name,
                "handicap_group": None if group == "-" else group,
                "gender": "F" if "F" in rest else "M",
                "guest": "guest" in rest,
            }
        )
    return {"riders": listed}


def _groups(season: Season, stage: str) -> dict[str, str]:
    """Get {rider: handicap group} from the stored results for a stage."""
    return {
        r["rider_name"]: r["handicap_group"]
        for r in season.get(f"results/tdz-2027/stage_{stage}_group_B.json")
    }


def test_full_stage_1(season: Season) -> None:
    season.set_riders(
        riders(Ann="A1 F", Bo="A2", Cy="A3", Gus="A3 M guest", Di="B1 F", Ed="B4")
    )
    season.zp.add(
        "10",
        RIDE,
        utc(2027, 1, 4, 17),
        ("Ann", "B", 3000),
        ("Bo", "B", 3100),
        ("Di", "B", 3500),
    )
    season.zp.add(
        "11",
        RIDE,
        TUESDAY,
        ("Ann", "B", 3010),
        ("Cy", "B", 3661),
        ("Ed", "B", 3590),
        ("Gus", "B", 4000),
    )
    season.zp.add(
        "12",
        RIDE,
        utc(2027, 1, 6, 19),
        ("Ann", "C", 1700),
        ("Bo", "C", 1650),
        ("Di", "C", 1900),
        ("Ed", "C", 1960),
    )
    season.run(2027, 1, 7, 9, 5)  # ZwiftPower lists events for only 7 days
    season.run(*STAGE_1_CLOSED)

    # Ann's fastest raw time was on Monday, so she takes that penalty
    assert season.stage_table("1a", "group-a") == {
        "Ann *": ("1", "51:00", "-"),
        "Bo *": ("2", "52:40", "+1:40"),
        "Cy": ("3", "1:01:01", "+10:01"),
        "Gus Guest": ("4", "1:06:40", "+15:40"),
    }
    assert season.stage_table("1a", "women-results") == {
        "Ann *": ("1", "51:00", "-"),
        "Di *": ("2", "59:20", "+8:20"),
    }
    # Di is second in Group B, and that is not changed by the women's table
    assert season.stage_table("1a", "group-b") == {
        "Di *": ("1", "59:20", "-"),
        "Ed": ("2", "59:50", "+0:30"),
    }
    # Cy and Gus missed 1b, so take Ann's 28:20
    assert season.gc_table("1b", "group-a") == {
        "Bo": ("1", "1:25:10", "-"),
        "Ann": ("2", "1:29:20", "+4:10"),
        "Cy": ("3", "1:29:21", "+4:11"),
        "Gus Guest": ("4", "1:35:00", "+9:50"),
    }
    assert season.gc_table("1b", "group-b") == {
        "Ed": ("1", "1:32:30", "-"),
        "Di": ("2", "1:46:00", "+13:30"),
    }
    assert season.gc_table("1b", "women-gc") == {
        "Ann": ("1", "1:29:20", "-"),
        "Di": ("2", "1:46:00", "+16:40"),
    }
    cy = table_rows(season.page("gc.html"), "group-a-stage-1b")[2]
    assert "DNS 28:20" in cy
    # The browser ranks by these times
    times = re.findall(
        r'data-rider-id="(\w+)"\s+data-time="(\d*)"',
        season.page("gc.html").split('id="group-a-stage-1b"')[1].split("</section>")[0],
    )
    assert dict(times) == {"Bo": "5110", "Ann": "5360", "Cy": "5361", "Gus": "5700"}
    stage_page = season.page("stage_1a.html")
    assert 'data-time="3060"' in stage_page
    assert 'data-time="3000"' not in stage_page
    # The page shows what the time is made of, and why
    table = BeautifulSoup(stage_page, "lxml").find(id="group-a")
    assert table
    ann = " ".join(table.select("tbody tr")[0].get_text(" ").split())
    assert ann == "1 Ann A1 Penalty: Monday 17:00 UTC event 51:00 50:00 + 1:00 -"

    # Home page: after 1a Ann led Bo by group total 1:01:00 to 57:40
    home = table_rows(season.page("index.html"), "group-a")
    assert [row[:3] for row in home] == [
        ["1", "Bo", "1:25:10"],
        ["2", "Ann", "1:29:20"],
        ["3", "Cy", "1:29:21"],
        ["4", "Gus Guest", "1:35:00"],
    ]


def test_open_stage_lists_riders_who_have_yet_to_ride(season: Season) -> None:
    season.set_riders(riders(X="A1", Y="A3"))
    season.zp.add("10", RIDE, TUESDAY, ("X", "B", 3000), ("Y", "B", 2900))
    season.run(*STAGE_1_CLOSED)
    season.zp.add("11", RIDE_2, utc(2027, 1, 12, 19), ("X", "B", 2300))
    season.run(2027, 1, 12, 20, 5)
    assert season.gc_table("2", "group-a") == {
        "X": ("1", "1:38:20", "-"),
        "Y": ("To ride", "-", "-"),
    }
    season.run(*STAGE_2_CLOSED)
    assert season.gc_table("2", "group-a") == {
        "Y": ("1", "1:26:40", "-"),
        "X": ("2", "1:38:20", "+11:40"),
    }


def test_first_evening_of_the_womens_gc(season: Season) -> None:
    """1a and 1b open together, so the groups may not have ridden the same ones."""
    season.set_riders(riders(Ann="A3 F", Bea="B4 F"))
    season.zp.add("10", RIDE, utc(2027, 1, 4, 19), ("Ann", "B", 3000))
    season.zp.add(
        "11", RIDE, utc(2027, 1, 4, 20), ("Ann", "C", 1700), ("Bea", "C", 2400)
    )
    season.run(2027, 1, 4, 21, 3)
    expected = {"Ann": ("1", "28:20", "-"), "Bea": ("2", "40:00", "+11:40")}
    assert season.gc_table("1b", "women-gc") == expected
    note = "Stage 1a is left out, because only one group has ridden it."
    for page, section_id in (
        ("index.html", "women-gc"),
        ("gc.html", "women-gc-stage-1b"),
    ):
        section = BeautifulSoup(season.page(page), "lxml").find(id=section_id)
        assert section
        text = " ".join(section.get_text(" ").split())
        assert note in text
        assert text.index("Ann") < text.index("Bea")
    assert season.gc_table("1b", "group-a") == {"Ann": ("1", "1:18:20", "-")}


def test_home_page_shows_position_changes(season: Season) -> None:
    season.set_riders(riders(X="A3", Y="A3"))
    season.zp.add("10", RIDE, TUESDAY, ("X", "B", 3000), ("Y", "B", 3100))
    season.zp.add("11", RIDE, utc(2027, 1, 6, 19), ("X", "C", 1900), ("Y", "C", 1700))
    season.run(*STAGE_1_CLOSED)
    table = BeautifulSoup(season.page("index.html"), "lxml").find(id="group-a")
    assert table
    rows = [" ".join(row.get_text(" ").split()) for row in table.select("tbody tr")]
    assert rows == ["1 up 1 Y A3 1:20:00 -", "2 down 1 X A3 1:21:40 +1:40"]


class TestRiderListChanges:
    """Results are stored with the group at the time. The list can then change."""

    def _season(
        self,
        season: Season,
        before: JsonObject,
        after: JsonObject,
        *second: tuple[str, str, int],
    ) -> None:
        season.set_riders(before)
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000), ("Slow", "B", 4000))
        season.run(*STAGE_1_CLOSED)
        season.set_riders(after)
        season.zp.add("11", RIDE_2, utc(2027, 1, 13, 19), *second)
        season.run(*STAGE_2_CLOSED)

    def test_change_of_group(self, season: Season) -> None:
        self._season(
            season,
            riders(Pat="A3 F", Slow="A3"),
            riders(Pat="B1 F", Slow="A3"),
            ("Pat", "B", 2900),
        )
        # 3000 + 2900 + 900
        assert season.gc_table("2", "group-b") == {"Pat": ("1", "1:53:20", "-")}
        assert season.gc_table("2", "women-gc") == {"Pat": ("1", "1:53:20", "-")}
        assert "Pat" not in season.gc_table("2", "group-a")
        assert "Pat" not in season.stage_table("1a", "group-a")
        assert season.stage_table("1a", "group-b") == {"Pat": ("1", "50:00", "-")}

    def test_change_of_handicap_when_the_next_stage_is_missed(
        self, season: Season
    ) -> None:
        self._season(
            season,
            riders(Pat="B2", Slow="B4"),
            riders(Pat="B3", Slow="B4"),
            ("Slow", "B", 3000),
        )
        # 3000 + 3000 + 240
        assert season.gc_table("2", "group-b")["Pat"] == ("1", "1:44:00", "-")

    def test_group_given_after_the_first_stage(self, season: Season) -> None:
        self._season(
            season,
            riders(Pat="-", Slow="B4"),
            riders(Pat="B4", Slow="B4"),
            ("Pat", "B", 3000),
        )
        assert season.gc_table("2", "group-b")["Pat"] == ("1", "1:40:00", "-")

    def test_rider_taken_off_the_list(self, season: Season) -> None:
        self._season(
            season,
            riders(Pat="B4", Slow="B4"),
            riders(Slow="B4"),
            ("Slow", "B", 3000),
        )
        assert list(season.gc_table("2", "group-b")) == ["Slow"]

    def test_change_from_a_later_stage(self, season: Season) -> None:
        after = riders(Pat="B2", Slow="B4")
        after["riders"][0]["handicap_from"] = {"2": "B3"}
        self._season(season, riders(Pat="B2", Slow="B4"), after, ("Pat", "B", 3000))
        # After stage 1: 3000 + 600. After stage 2: 3000 + 3000 + 240
        assert season.gc_table("1a", "group-b")["Pat"] == ("1", "1:00:00", "-")
        assert season.gc_table("2", "group-b")["Pat"] == ("1", "1:44:00", "-")
        assert "1:44:00" in season.page("index.html")
        assert _groups(season, "1a") == {"Pat": "B2", "Slow": "B4"}
        assert _groups(season, "2") == {"Pat": "B3"}

    def test_change_of_race_group_from_a_later_stage(self, season: Season) -> None:
        after = riders(Pat="A3 F", Slow="B4")
        after["riders"][0]["handicap_from"] = {"2": "B3"}
        self._season(season, riders(Pat="A3 F", Slow="B4"), after, ("Pat", "B", 3000))
        assert season.stage_table("1a", "group-a") == {"Pat": ("1", "50:00", "-")}
        assert list(season.stage_table("1a", "group-b")) == ["Slow"]
        assert season.gc_table("1a", "group-a") == {"Pat": ("1", "50:00", "-")}
        # From stage 2, all their results count in Group B: 3000 + 3000 + 240
        assert season.gc_table("2", "group-a") == {}
        assert season.gc_table("2", "group-b")["Pat"] == ("1", "1:44:00", "-")
        assert season.gc_table("2", "women-gc") == {"Pat": ("1", "1:44:00", "-")}

    def test_final_total_is_the_same_whichever_stage_the_change_starts(
        self, season: Season
    ) -> None:
        from_stage_2 = riders(Pat="B1", Slow="B4")
        from_stage_2["riders"][0]["handicap_from"] = {"2": "B3"}
        self._season(
            season,
            riders(Pat="B1", Slow="B4"),
            from_stage_2,
            ("Pat", "B", 3000),
            ("Slow", "B", 3500),
        )
        expected = season.gc_table("2", "group-b")
        season.set_riders(riders(Pat="B3", Slow="B4"))
        season.publish()
        assert season.gc_table("2", "group-b") == expected
        # Only the standings after stage 1 differ
        assert season.gc_table("1a", "group-b")["Pat"][1] == "54:00"

    def test_change_for_a_stage_not_yet_reached(self, season: Season) -> None:
        after = riders(Pat="B2", Slow="B4")
        after["riders"][0]["handicap_from"] = {"3": "B3"}
        self._season(season, riders(Pat="B2", Slow="B4"), after, ("Pat", "B", 3000))
        # 3000 + 3000 + 600
        assert season.gc_table("2", "group-b")["Pat"] == ("1", "1:50:00", "-")

    def test_change_while_the_stage_is_open(self, season: Season) -> None:
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000))
        season.set_riders(riders(Pat="A3"))
        season.run(2027, 1, 5, 20, 5)
        season.set_riders(riders(Pat="B4"))
        season.run(2027, 1, 5, 20, 20)
        assert season.get("results/tdz-2027/stage_1a_group_A.json") == []
        assert len(season.get("results/tdz-2027/stage_1a_group_B.json")) == 1


class TestSeasonHandicaps:
    """The handicap minutes come from the season's own file, if there is one."""

    KEY = "config/tdz-2027/handicaps.json"
    MINUTES: ClassVar[dict[str, float]] = {
        "A1": 8,
        "A2": 1,
        "A3": 0,
        "B1": 12,
        "B2": 7.5,
        "B3": 2,
        "B4": 0,
    }

    def _ride(self, season: Season) -> None:
        season.set_riders(riders(Pat="B2 F", Lee="A1", Slow="B4"))
        season.zp.add(
            "10",
            RIDE,
            TUESDAY,
            ("Pat", "B", 3000),
            ("Lee", "B", 3000),
            ("Slow", "B", 4000),
        )
        season.run(*STAGE_1_CLOSED)

    def test_minutes_apply_to_stored_results(self, season: Season) -> None:
        self._ride(season)
        assert season.gc_table("1a", "group-b")["Pat"] == ("1", "1:00:00", "-")
        season.put(self.KEY, self.MINUTES)
        season.publish()
        # 3000 + 450, and 3000 + 480
        assert season.gc_table("1a", "group-b")["Pat"] == ("1", "57:30", "-")
        assert season.gc_table("1a", "women-gc")["Pat"] == ("1", "57:30", "-")
        assert season.gc_table("1a", "group-a")["Lee"] == ("1", "58:00", "-")

    def _home_table(self, season: Season) -> dict[str, str]:
        page = BeautifulSoup(season.page("index.html"), "lxml")
        rows = [list(r.stripped_strings) for r in page.select(".handicaps tbody tr")]
        return {row[0]: row[1] for row in rows}

    def test_home_page(self, season: Season) -> None:
        self._ride(season)
        assert self._home_table(season) == {
            "A1": "+10 minutes",
            "A2": "+5 minutes",
            "A3": "None",
            "B1": "+15 minutes",
            "B2": "+10 minutes",
            "B3": "+4 minutes",
            "B4": "None",
        }
        season.put(self.KEY, self.MINUTES)
        season.publish()
        assert self._home_table(season)["B2"] == "+7.5 minutes"
        assert self._home_table(season)["A2"] == "+1 minute"
        home = season.page("index.html")
        assert "57:30" in home
        assert "1:00:00" not in home

    def test_used_when_results_are_fetched(self, season: Season) -> None:
        season.put(self.KEY, self.MINUTES)
        self._ride(season)
        stored = season.get("results/tdz-2027/stage_1a_group_B.json")
        assert {r["rider_name"]: r["handicap_seconds"] for r in stored} == {
            "Pat": 450,
            "Slow": 0,
        }

    def test_manual_result_for_a_rider_not_in_the_list(self, season: Season) -> None:
        season.put(self.KEY, self.MINUTES)
        entry = {"rider_id": "Sam", "raw_time_seconds": 3000, "handicap_group": "B2"}
        season.put("results/manual/tdz-2027/stage_1a_group_B.json", [entry])
        self._ride(season)
        assert season.gc_table("1a", "group-b")["Sam"] == ("1", "57:30", "-")

    def test_another_season_is_not_used(self, season: Season) -> None:
        season.put("config/tdz-2026/handicaps.json", self.MINUTES)
        self._ride(season)
        assert season.gc_table("1a", "group-b")["Pat"] == ("1", "1:00:00", "-")

    def test_mistake_leaves_the_last_standings_in_place(self, season: Season) -> None:
        self._ride(season)
        before = season.page("gc.html")
        season.put(self.KEY, {"A1": 8})
        with pytest.raises(ValueError):
            season.publish()
        assert season.page("gc.html") == before


class TestManualResults:
    def _add(
        self, season: Season, group: str, *entries: JsonObject, stage: str = "1a"
    ) -> None:
        season.put(f"results/manual/tdz-2027/stage_{stage}_group_{group}.json", entries)

    @pytest.mark.parametrize(
        ("table", "handicap"),
        [("group-a", "A3"), ("group-b", "B4")],
    )
    @pytest.mark.parametrize("file", ["A", "B", "uncategorized"])
    def test_ranked_with_the_others(
        self, season: Season, table: str, handicap: str, file: str
    ) -> None:
        """The rider list decides the group, whichever file the result is in."""
        season.set_riders(riders(Pat=handicap, Lee=handicap))
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000))
        season.run(2027, 1, 5, 20, 5)
        self._add(season, file, {"rider_id": "Lee", "raw_time_seconds": 2900})
        season.publish()
        assert season.stage_table("1a", table) == {
            "Lee": ("1", "48:20", "-"),
            "Pat": ("2", "50:00", "+1:40"),
        }

    def test_replaces_the_automatic_result(self, season: Season) -> None:
        season.set_riders(riders(Pat="B3"))
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000))
        season.run(2027, 1, 5, 20, 5)
        # A wrong handicap in the entry is not used
        entry = {"rider_id": "Pat", "raw_time_seconds": 3100, "handicap_seconds": 0}
        self._add(season, "A", entry | {"handicap_group": "A3"})
        season.publish()
        assert season.stage_table("1a", "group-a") == {}
        assert season.stage_table("1a", "group-b") == {"Pat": ("1", "51:40", "-")}
        # 3100 + 240
        assert season.gc_table("1a", "group-b") == {"Pat": ("1", "55:40", "-")}

    def test_unusable_entry_is_reported_but_the_site_is_updated(
        self, season: Season
    ) -> None:
        season.set_riders(riders(Pat="B4", Lee="B4"))
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000))
        season.run(2027, 1, 5, 20, 5)
        self._add(
            season,
            "B",
            {"rider_id": "Lee", "raw_time_seconds": 2900},
            {"rider_id": "Pat"},
        )
        with pytest.raises(ValueError, match=r"group_B\.json entry 2"):
            season.publish()
        assert list(season.stage_table("1a", "group-b")) == ["Lee", "Pat"]


class TestStageTimes:
    def test_stored_results_are_provisional_until_the_last_fetch(
        self, season: Season
    ) -> None:
        season.set_riders(riders(Pat="B4"))
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000))
        season.run(*STAGE_1_CLOSED)
        (stored,) = season.get("results/tdz-2027/stage_1a_group_B.json")
        assert stored["is_provisional"] is True

    def test_window_runs_from_monday_4pm_to_monday_4pm(self, season: Season) -> None:
        names = ["Early", "First", "Last", "Late"]
        season.set_riders(riders(**dict.fromkeys(names, "B4")))
        starts = [
            utc(2027, 1, 4, 15, 59),
            utc(2027, 1, 4, 16),
            utc(2027, 1, 11, 15, 59),
            utc(2027, 1, 11, 16),
        ]
        for i, (name, start) in enumerate(zip(names, starts, strict=True)):
            season.zp.add(str(10 + i), RIDE, start, (name, "B", 3000))
        season.run(2027, 1, 7, 9, 5)  # ZwiftPower lists events for only 7 days
        season.run(2027, 1, 11, 20, 5)
        assert sorted(season.results("1a")) == ["First", "Last"]

    def test_make_up_week_does_not_count(self, season: Season) -> None:
        season.set_riders(riders(Pat="B4"))
        name = "Stage 6 - Tour De Zwift 2027"
        season.zp.add("10", name, utc(2027, 2, 15, 17), ("Pat", "A", 3000))
        season.run(2027, 2, 15, 20, 5)
        assert season.results("6") == {}

    def test_status_changes_at_the_right_time(self, season: Season) -> None:
        def status(*when: int) -> tuple[bool, bool, bool]:
            season.run(*when)
            tour = TourConfig()
            stage = tour.stages[-1]
            return stage.is_active, stage.is_complete, tour.is_final

        assert status(2027, 2, 8, 15, 59) == (False, False, False)
        assert status(2027, 2, 8, 16) == (True, False, False)
        assert status(2027, 2, 15, 15, 59) == (True, False, False)
        assert "Stage 6: Watopia" in season.page("index.html")
        assert status(2027, 2, 15, 16) == (False, True, False)
        assert "All 7 stages are closed" in season.page("index.html")
        assert "Stage 6: Watopia" not in season.page("index.html")
        assert status(2027, 2, 16, 15, 59) == (False, True, False)
        assert ">Provisional<" in season.page("gc.html").split("<script>")[0]
        assert status(2027, 2, 16, 16, 1) == (False, True, True)
        assert "Final results (unofficial)" in season.page("index.html")
        assert ">Provisional<" not in season.page("gc.html").split("<script>")[0]


class TestRemovedResults:
    def test_disqualified_rider_is_removed(self, season: Season) -> None:
        season.set_riders(riders(Pat="B4"))
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000), ("Other", "B", 3100))
        season.run(2027, 1, 5, 20, 5)
        season.zp.add("10", RIDE, TUESDAY, ("Other", "B", 3100))
        season.run(2027, 1, 5, 20, 20)
        assert season.results("1a") == {}

    def test_failed_feed_does_not_remove_anyone(self, season: Season) -> None:
        season.set_riders(riders(Pat="B4"))
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000))
        season.run(2027, 1, 5, 20, 5)
        season.delete("raw/results/tdz-2027/10.json")
        season.zp.results_available = False
        with pytest.raises(RuntimeError, match="No event results"):
            season.run(2027, 1, 5, 20, 20)
        assert season.results("1a") == {"Pat": (3000, 0)}

    def test_empty_feed_does_not_remove_everyone(self, season: Season) -> None:
        season.set_riders(riders(Pat="B4"))
        season.zp.add("10", RIDE, TUESDAY, ("Pat", "B", 3000))
        season.run(2027, 1, 5, 20, 5)
        season.zp.add("10", RIDE, TUESDAY)
        season.run(2027, 1, 5, 20, 20)
        assert season.results("1a") == {"Pat": (3000, 0)}


def test_statistics_count_one_event_in_two_stages(season: Season) -> None:
    season.set_riders(riders(P="B4", Q="B4", R="A3"))
    season.zp.add("10", RIDE, TUESDAY, ("P", "B", 3000), ("Q", "C", 1700))
    season.zp.add("11", RIDE, utc(2027, 1, 6, 19), ("R", "C", 1650), ("P", "C", 1800))
    season.run(2027, 1, 6, 20, 5)
    page = season.page("stats.html")
    figures = dict(re.findall(r'id="([\w-]+)">(\d+)<', page))
    assert figures == {
        "total-participants": "4",
        "unique-riders": "3",
        "total-events": "2",
        "stages-completed": "2",
    }
    data = re.search(r'id="event-data">(.*)</script>', page)
    assert data
    events = json.loads(data[1])
    found = {(e["stage"], e["day"], e["time_slot"], e["count"]) for e in events}
    assert found == {
        ("1a", "Tue", "19:00", 1),
        ("1b", "Tue", "19:00", 1),
        ("1b", "Wed", "19:00", 2),
    }
    assert '<option value="1b">' in page
