"""Tests of the scoring rules, with every expected figure worked out by hand."""

import json
import shutil
import subprocess
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from src.fetcher.client import ZwiftPowerClient
from src.fetcher.feed import parse_feed_time
from src.fetcher.results import _fetch_results_json
from src.json_types import JsonObject
from src.models.handicaps import DEFAULT_HANDICAPS, HANDICAP_GROUPS, Handicaps
from src.models.penalty import PenaltyEvent, calculate_penalty_from_events
from src.models.result import StageResult
from src.models.rider import Rider, RiderRegistry
from src.models.standings import GCStandings
from src.models.tour import Course, TourConfig
from src.processor.gc_standings import (
    calculate_gc_standings,
    calculate_women_gc_standings,
    get_latest_stage,
)
from src.processor.handicap import get_best_result_per_rider
from src.processor.ranking import rank_by_time
from src.processor.regroup import apply_registry, parse_manual_result, split_and_rank
from tests.unit.conftest import utc

# Name: handicap group, gender, guest
type Field = dict[str, tuple[str | None, str, bool]]

FIELD: Field = {
    "Ann": ("A3", "F", False),
    "Bob": ("A3", "M", False),
    "Cat": ("A2", "F", False),
    "Di": ("B1", "F", False),
    "X": ("A1", "M", False),
    "Y": ("A2", "M", False),
    "Z": ("A3", "M", False),
    "Gus": ("A3", "M", True),
    "Una": (None, "F", False),
}


def result(
    name: str,
    stage: str,
    raw: int,
    penalty: int = 0,
    field: Field = FIELD,
) -> StageResult:
    group, gender, guest = field[name]
    rider = Rider(name=name, zwiftpower_id=name, handicap_group=group)
    return StageResult(
        rider_name=name,
        rider_id=name,
        stage_number=stage,
        race_group=rider.race_group,
        handicap_group=group,
        raw_time_seconds=raw,
        handicap_seconds=DEFAULT_HANDICAPS.seconds(group),
        penalty_seconds=penalty,
        raw_position=1,
        guest=guest,
        gender=gender,
    )


def stages(**times: dict[str, int | tuple[int, int]]) -> dict[str, list[StageResult]]:
    """Build results from s1a={"Ann": 3000, "X": (3000, 60)}."""
    return {
        key[1:]: [
            result(name, key[1:], *(t if isinstance(t, tuple) else (t,)))
            for name, t in riders.items()
        ]
        for key, riders in times.items()
    }


def table(standings: GCStandings) -> list[tuple[str, int, int, int]]:
    return [
        (s.rider_name, s.position, s.total_adjusted_time_seconds, s.gap_to_leader)
        for s in standings.standings
    ]


class TestHandicaps:
    def test_published_values(self) -> None:
        seconds = {g: DEFAULT_HANDICAPS.seconds(g) for g in HANDICAP_GROUPS}
        assert seconds == {
            "A1": 600,
            "A2": 300,
            "A3": 0,
            "B1": 900,
            "B2": 600,
            "B3": 240,
            "B4": 0,
        }

    def test_part_minutes(self) -> None:
        handicaps = Handicaps.model_validate(DEFAULT_HANDICAPS.root | {"B3": 4.5})
        assert handicaps.seconds("B3") == 270

    @pytest.mark.parametrize(
        "minutes",
        [
            {},
            {"A1": 10},
            DEFAULT_HANDICAPS.root | {"C1": 5},
            DEFAULT_HANDICAPS.root | {"A1": -1},
            DEFAULT_HANDICAPS.root | {"A1": 600},
            DEFAULT_HANDICAPS.root | {"A1": "ten"},
            DEFAULT_HANDICAPS.root | {"A1": None},
            DEFAULT_HANDICAPS.root | {"A1": float("nan")},
        ],
    )
    def test_mistake_is_rejected(self, minutes: JsonObject) -> None:
        with pytest.raises(ValueError):
            Handicaps.model_validate(minutes)

    @pytest.mark.parametrize("typed", ["b1", " B1 ", "B1"])
    def test_case_and_spaces_do_not_matter(self, typed: str | None) -> None:
        rider = Rider(name="R", zwiftpower_id=1, handicap_group=typed)
        assert (rider.handicap_group, rider.race_group) == ("B1", "B")
        assert rider.zwiftpower_id == "1"

    @pytest.mark.parametrize("typed", ["", None, "A4", "B5", "C1", "B"])
    def test_unknown_group_is_not_categorised(self, typed: str | None) -> None:
        rider = Rider(name="R", zwiftpower_id="1", handicap_group=typed)
        assert (rider.handicap_group, rider.race_group) == (None, None)


class TestRanking:
    def test_ties_share_a_position_and_the_next_is_skipped(self) -> None:
        items = [result(n, "2", t) for n, t in zip("XYZ", (200, 300, 200), strict=True)]
        items.append(result("Ann", "2", 100))
        ranked = rank_by_time(items, lambda r: r.stage_time_seconds)
        assert [(r.rider_name, r.position, r.gap_to_leader) for r in ranked] == [
            ("Ann", 1, 0),
            ("X", 2, 100),
            ("Z", 2, 100),
            ("Y", 4, 200),
        ]

    def test_input_is_not_changed(self) -> None:
        items = [result("X", "2", 200), result("Y", "2", 100)]
        before = [i.model_copy() for i in items]
        rank_by_time(items, lambda r: r.stage_time_seconds)
        assert items == before


class TestStageTables:
    def test_handicap_is_not_in_the_stage_time(self) -> None:
        a, b, none = split_and_rank(
            [
                result("Bob", "1a", 3100),
                result("X", "1a", 3000),
                result("Di", "1a", 3500),
                result("Una", "1a", 2000),
            ]
        )
        assert [(r.rider_name, r.gap_to_leader) for r in a] == [("X", 0), ("Bob", 100)]
        assert [(r.rider_name, r.position) for r in b] == [("Di", 1)]
        assert [(r.rider_name, r.position) for r in none] == [("Una", 1)]

    def test_penalty_is_in_the_stage_time(self) -> None:
        a, _, _ = split_and_rank(
            [result("X", "1a", 3000, 60), result("Bob", "1a", 3010)]
        )
        assert [r.rider_name for r in a] == ["Bob", "X"]

    @pytest.mark.parametrize("order", [1, -1])
    def test_equal_raw_times_use_the_smaller_penalty(self, order: int) -> None:
        rides = [result("X", "1a", 3000, 60), result("X", "1a", 3000)][::order]
        assert [r.penalty_seconds for r in get_best_result_per_rider(rides)] == [0]

    @pytest.mark.parametrize("order", [1, -1])
    def test_fastest_raw_time_counts_even_with_a_penalty(self, order: int) -> None:
        rides = [result("X", "1a", 3000, 60), result("X", "1a", 3010)][::order]
        assert [r.stage_time_seconds for r in get_best_result_per_rider(rides)] == [
            3060
        ]


class TestGC:
    def test_total_is_stage_times_plus_penalty_plus_one_handicap(self) -> None:
        gc = calculate_gc_standings(
            stages(s1a={"Di": (3000, 60)}, s1b={"Di": 1900}), "B", ["1a", "1b"]
        )
        assert table(gc) == [("Di", 1, 3060 + 1900 + 900, 0)]
        assert gc.standings[0].stage_times == {"1a": 3060, "1b": 1900}
        assert gc.completed_stages == 2

    def test_handicap_comes_from_the_latest_stage(self) -> None:
        second = result("Z", "1b", 1700).model_copy(
            update={"handicap_group": "A2", "handicap_seconds": 300}
        )
        data = {"1a": [result("Z", "1a", 3000)], "1b": [second]}
        gc = calculate_gc_standings(data, "A", ["1a", "1b"])
        assert table(gc) == [("Z", 1, 5000, 0)]
        assert gc.standings[0].handicap_group == "A2"

    def test_missed_stage_takes_the_slowest_time_with_its_penalty(self) -> None:
        gc = calculate_gc_standings(
            stages(
                s1a={"X": (3000, 60), "Y": 3050}, s1b={"X": 1700, "Y": 1700, "Z": 1700}
            ),
            "A",
            ["1a", "1b"],
        )
        # Z takes 3060 for stage 1a, and has no handicap
        assert table(gc) == [
            ("Z", 1, 4760, 0),
            ("Y", 2, 3050 + 1700 + 300, 290),
            ("X", 3, 3060 + 1700 + 600, 600),
        ]
        assert gc.standings[0].missed_stages == ["1a"]

    def test_guest_sets_the_missed_time_only_if_no_club_member_rode(self) -> None:
        data = stages(s1a={"Gus": 3200}, s1b={"Z": 1700})
        gc = calculate_gc_standings(data, "A", ["1a", "1b"], include_guests=True)
        assert sorted(table(gc)) == [("Gus", 1, 4900, 0), ("Z", 1, 4900, 0)]
        assert {s.rider_name: s.missed_stages for s in gc.standings} == {
            "Gus": ["1b"],
            "Z": ["1a"],
        }

        data["1a"].append(result("Y", "1a", 3100))
        gc = calculate_gc_standings(data, "A", ["1a", "1b"])
        times = {s.rider_name: s.stage_times["1a"] for s in gc.standings}
        assert times == {"Y": 3100, "Z": 3100}

    def test_open_stage_leaves_riders_pending(self) -> None:
        data = stages(s1a={"X": 3000, "Y": 2900}, s2={"X": 2300})
        gc = calculate_gc_standings(data, "A", ["1a"])
        assert table(gc) == [("X", 1, 5900, 0)]

        gc = calculate_gc_standings(data, "A", ["1a"], include_pending=True)
        assert table(gc)[0] == ("X", 1, 5900, 0)
        last = gc.standings[-1]
        assert (last.rider_name, last.is_pending, last.position) == ("Y", True, 0)
        assert last.missed_stages == []
        assert gc.completed_stages == 1

    def test_stage_nobody_rode_does_not_count(self) -> None:
        gc = calculate_gc_standings(stages(s1b={"Z": 1700}), "A", ["1a", "1b"])
        assert table(gc) == [("Z", 1, 1700, 0)]
        assert gc.standings[0].missed_stages == []

    def test_target_stage_is_included_and_later_ones_are_not(self) -> None:
        data = stages(s1a={"Z": 3000}, s1b={"Z": 1700}, s2={"Z": 2000})
        closed = ["1a", "1b", "2"]
        assert table(calculate_gc_standings(data, "A", closed, "1b"))[0][2] == 4700
        assert calculate_gc_standings(data, "A", closed, "1b").completed_stages == 2

    def test_uncategorised_riders_are_not_in_gc(self) -> None:
        una = result("Una", "1a", 2000).model_copy(update={"race_group": "A"})
        assert calculate_gc_standings({"1a": [una]}, "A", ["1a"]).standings == []

    def test_latest_stage_includes_an_open_one_with_results(self) -> None:
        data = stages(s2={"Z": 2000})
        assert get_latest_stage(["1a", "1b"], data) == "2"
        assert get_latest_stage(["1a", "1b"], {}) == "1b"
        assert get_latest_stage([], {}) is None

    def test_women_keep_their_group_totals_and_are_ranked_together(self) -> None:
        a = stages(
            s1a={"Bob": 3600, "Ann": 3000}, s1b={"Bob": 1700, "Ann": 1700, "Cat": 1700}
        )
        b = stages(s1a={"Di": 3560}, s1b={"Di": 1900})
        women = calculate_women_gc_standings(a, b, ["1a", "1b"])
        # Cat missed stage 1a, so takes Bob's 3600: the slowest in Group A
        assert table(women) == [
            ("Ann", 1, 4700, 0),
            ("Cat", 2, 5600, 900),
            ("Di", 3, 6360, 1660),
        ]
        group_a = calculate_gc_standings(a, "A", ["1a", "1b"])
        assert ("Cat", 5600) in [(n, t) for n, _, t, _ in table(group_a)]

    def test_women_are_compared_only_on_stages_both_groups_have_ridden(self) -> None:
        a = stages(s1a={"Ann": 3000}, s1b={"Ann": 1700, "Cat": 1800})
        b = stages(s1b={"Di": 2400})
        women = calculate_women_gc_standings(a, b, [])
        # 1b alone: Ann 1700 + 0, Cat 1800 + 300, Di 2400 + 900. Cat has yet to ride
        # 1a, but it is left out, so she is ranked
        assert table(women) == [
            ("Ann", 1, 1700, 0),
            ("Cat", 2, 2100, 400),
            ("Di", 3, 3300, 1600),
        ]
        assert women.left_out == ["1a"]
        # Her own group's standings still count both
        group_a = calculate_gc_standings(a, "A", [])
        assert table(group_a) == [("Ann", 1, 4700, 0)]

        b["1a"] = [result("Di", "1a", 3600)]
        women = calculate_women_gc_standings(a, b, [])
        assert table(women) == [("Ann", 1, 4700, 0), ("Di", 2, 6900, 2200)]
        assert women.left_out == []

    def test_women_with_no_stage_in_common_are_not_ranked(self) -> None:
        a, b = stages(s1a={"Ann": 3000}), stages(s1b={"Di": 1900})
        women = calculate_women_gc_standings(a, b, [])
        assert women.standings == []
        assert women.left_out == ["1a", "1b"]

    def test_women_in_one_group_count_every_stage_it_has_ridden(self) -> None:
        a = stages(s1a={"Ann": 3000}, s1b={"Ann": 1700, "Cat": 1800})
        b = stages(s1b={})
        # A man, or a rider with no handicap group, does not bring in the other group
        b["1b"] = [
            result("Ed", "1b", 1900, field={"Ed": ("B4", "M", False)}),
            result("Una", "1b", 1500),
        ]
        women = calculate_women_gc_standings(a, b, ["1a", "1b"])
        # Cat takes Ann's 3000 for 1a
        assert table(women) == [("Ann", 1, 4700, 0), ("Cat", 2, 5100, 400)]
        assert women.left_out == []

    def test_a_guest_who_is_not_shown_does_not_bring_in_the_other_group(self) -> None:
        a = stages(s1a={"Ann": 3000}, s1b={"Ann": 1700})
        guest: Field = {"Gia": ("B4", "F", True)}
        b = {"1b": [result("Gia", "1b", 1900, field=guest)]}
        assert table(calculate_women_gc_standings(a, b, [])) == [("Ann", 1, 4700, 0)]
        both = calculate_women_gc_standings(a, b, [], include_guests=True)
        assert table(both) == [("Ann", 1, 1700, 0), ("Gia", 2, 1900, 200)]


class TestPenaltyTimes:
    EVENTS = TourConfig().stages[0].courses[0].penalty_events

    @pytest.mark.parametrize(
        ("hour", "minute", "expected"),
        [
            (16, 0, 0),
            (16, 44, 0),
            (16, 45, 60),
            (17, 0, 60),
            (17, 15, 60),
            (17, 16, 0),
            (17, 45, 60),
            (18, 0, 60),
            (18, 15, 60),
            (18, 16, 0),
            (19, 0, 0),
        ],
    )
    def test_window_is_15_minutes_each_side(
        self, hour: int, minute: int, expected: int
    ) -> None:
        monday = utc(2027, 1, 4, hour, minute)
        assert calculate_penalty_from_events(monday, self.EVENTS) == expected
        tuesday = monday + timedelta(days=1)
        assert calculate_penalty_from_events(tuesday, self.EVENTS) == 0

    def test_other_time_zones_are_converted(self) -> None:
        new_york = timezone(timedelta(hours=-5))
        start = utc(2027, 1, 4, 17).astimezone(new_york)
        assert calculate_penalty_from_events(start, self.EVENTS) == 60
        same_clock_time = start.replace(hour=17)  # 22:00 UTC
        assert calculate_penalty_from_events(same_clock_time, self.EVENTS) == 0

    def test_time_without_a_zone_is_utc(self) -> None:
        start = utc(2027, 1, 4, 17).replace(tzinfo=None)
        assert calculate_penalty_from_events(start, self.EVENTS) == 60

    def test_events_are_typed(self) -> None:
        assert all(isinstance(e, PenaltyEvent) for e in self.EVENTS)


class TestRaces:
    @pytest.mark.parametrize(
        ("name", "counts"),
        [
            ("Stage 1 - Tour De Zwift 2027", True),
            ("Stage 1 | Race (Long) | Tour de Zwift 2027", False),
            ("Tour de Zwift Races: Stage 1", False),
            ("Tour de Zwift Stage 1 RACING", False),
            ("Tour de Zwift Stage 1 Trace Ride", True),
        ],
    )
    def test_only_rides_count(self, name: str, counts: bool) -> None:
        course = Course(route="R", distance_km=1, elevation_m=1)
        assert course.accepts_event("1", name) is counts


class TestFeed:
    @pytest.mark.parametrize(
        ("value", "seconds"),
        [
            ([2700, 0], 2700),
            ([2700.9, 0], 2700),
            (["3000.5", 0], 3000),
            (["50:00", 0], 3000),
            ("50:00.123", 3000),
            ("1:01:01", 3661),
            (2700, 2700),
            ([0, 0], None),
            ([], None),
            (None, None),
            ("", None),
            ("DNF", None),
            (-5, None),
            (float("inf"), None),
            ([3_000_000, 0], None),
        ],
    )
    def test_finish_times(self, value: object, seconds: int | None) -> None:
        assert parse_feed_time(value) == seconds

    @pytest.mark.parametrize(
        "extra",
        [
            {"pos": 0},
            {"pos": None},
            {"avg_hr": 151.5},
            {"avg_hr": ""},
            {"avg_hr": ["-", 0]},
            {"avg_power": "-"},
            {"avg_power": ""},
            {"name": None},
        ],
    )
    def test_bad_values_in_other_fields_do_not_lose_the_time(
        self, extra: JsonObject
    ) -> None:
        class Client(ZwiftPowerClient):
            def get_event_results(self, event_id: str | int) -> list[JsonObject]:  # noqa: ARG002
                return [{"zwid": 1, "name": "R", "pos": 1, "time": [2700, 0], **extra}]

        (parsed,) = _fetch_results_json(Client(), "10", "1a")
        assert (parsed.rider_id, parsed.raw_time_seconds) == ("1", 2700)
        assert (parsed.category, parsed.timestamp) == ("", None)


class TestRiderList:
    REGISTRY = RiderRegistry(
        riders=[
            Rider(name="New", zwiftpower_id="Z", handicap_group="B1", gender="F"),
        ]
    )

    def test_current_details_replace_the_stored_ones(self) -> None:
        (updated, other) = apply_registry(
            [result("Z", "1a", 3000, 60), result("X", "1a", 3100)], self.REGISTRY
        )
        assert (updated.rider_name, updated.race_group, updated.gender) == (
            "New",
            "B",
            "F",
        )
        assert updated.handicap_seconds == 900
        assert (updated.raw_time_seconds, updated.penalty_seconds) == (3000, 60)
        assert other == result("X", "1a", 3100)

    def test_manual_result_takes_group_and_handicap_from_the_list(self) -> None:
        entry = {
            "rider_id": "Z",
            "raw_time_seconds": 3000,
            "handicap_group": "A3",
            "handicap_seconds": 0,
        }
        manual = parse_manual_result(entry, "2", self.REGISTRY)
        assert (manual.race_group, manual.handicap_seconds) == ("B", 900)
        assert (manual.stage_number, manual.stage_time_seconds) == ("2", 3000)

    def test_manual_result_for_a_rider_not_in_the_list(self) -> None:
        entry = {"rider_id": 77, "raw_time_seconds": 3000, "handicap_group": "B3"}
        manual = parse_manual_result(entry, "2", RiderRegistry())
        assert (manual.rider_id, manual.race_group) == ("77", "B")
        assert manual.handicap_seconds == 240

    @pytest.mark.parametrize(
        "entry",
        [{}, {"rider_id": "1"}, {"raw_time_seconds": 5}, "text", None]
        + [{"rider_id": "1", "raw_time_seconds": t} for t in (0, -1, "50:00")],
    )
    def test_unusable_manual_result_is_rejected(self, entry: object) -> None:
        with pytest.raises((TypeError, ValueError)):
            parse_manual_result(entry, "2", RiderRegistry())


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node.js")
class TestBrowserRanking:
    """The page ranks again when guests are hidden. It must match the server."""

    SCRIPT = """
    const row = (id, time, guest) => {
        const cells = {'.position': {}, '.gap': {}}, classes = new Set();
        return {
            id, cells, dataset: {riderId: id, time, guest: String(guest)},
            classList: {
                toggle: (c, on) => on ? classes.add(c) : classes.delete(c),
                contains: c => classes.has(c),
            },
            querySelector: s => cells[s],
        };
    };
    const rows = [
        row('g', '100', true), row('a', '200', false), row('b', '200', false),
        row('c', '3900', false), row('p', '', false),
    ];
    const table = {querySelectorAll: () => rows};
    const show = guests => {
        const positions = rankTable(table, guests);
        return rows.map(r => [
            r.id, positions[r.id] ?? null, r.cells['.gap'].textContent ?? null,
            r.classList.contains('guest-hidden'),
        ]);
    };
    console.log(JSON.stringify([show(true), show(false)]));
    """

    def test_positions_and_gaps(self) -> None:
        source = Path("src/generator/templates/_ranking.js").read_text()
        run = subprocess.run(
            ["node", "-e", source + self.SCRIPT],
            capture_output=True,
            text=True,
            check=True,
        )
        shown, hidden = json.loads(run.stdout)
        assert shown == [
            ["g", 1, "-", False],
            ["a", 2, "+1:40", False],
            ["b", 2, "+1:40", False],
            ["c", 4, "+1:03:20", False],
            ["p", None, None, False],
        ]
        assert [r for r in hidden if r[0] != "g"] == [
            ["a", 1, "-", False],
            ["b", 1, "-", False],
            ["c", 3, "+1:01:40", False],
            ["p", None, None, False],
        ]
        assert hidden[0][1] is None
        assert hidden[0][3] is True
