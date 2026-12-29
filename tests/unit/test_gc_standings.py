"""Tests for GC standings calculation."""

import pytest

from src.models.result import StageResult
from src.processor.gc_standings import (
    build_tour_standings,
    calculate_gc_standings,
)

STAGES = ["1", "2", "3.1", "3.2", "4", "5", "6"]


@pytest.fixture(autouse=True)
def fixed_stage_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use one stage order here, whatever this year's tour looks like."""
    monkeypatch.setattr("src.processor.gc_standings.STAGE_ORDER", STAGES)


def create_stage_result(
    rider_name: str,
    rider_id: str,
    stage_number: str,
    race_group: str,
    handicap_group: str,
    adjusted_time: int,
    guest: bool = False,
) -> StageResult:
    """Helper to create stage results for testing."""
    # Derive raw_time and handicap from adjusted_time for simplicity
    return StageResult(
        rider_name=rider_name,
        rider_id=rider_id,
        stage_number=stage_number,
        race_group=race_group,
        handicap_group=handicap_group,
        raw_time_seconds=adjusted_time,
        handicap_seconds=0,
        position=1,
        raw_position=1,
        guest=guest,
    )


class TestCalculateGCStandings:
    """Tests for calculate_gc_standings function."""

    def test_single_rider_single_stage(self) -> None:
        """Test GC with one rider completing one stage."""
        stage_results = {
            "1": [
                create_stage_result("Tom Kennett", "1", "1", "A", "A1", 3000),
            ]
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:1]
        )

        assert len(gc.standings) == 1
        assert gc.standings[0].rider_name == "Tom Kennett"
        assert gc.standings[0].total_adjusted_time_seconds == 3000
        assert gc.standings[0].position == 1

    def test_multiple_riders_sorted_by_time(self) -> None:
        """Test riders are sorted by total adjusted time."""
        stage_results = {
            "1": [
                create_stage_result("Fast Rider", "1", "1", "A", "A1", 2800),
                create_stage_result("Slow Rider", "2", "1", "A", "A2", 3200),
                create_stage_result("Mid Rider", "3", "1", "A", "A3", 3000),
            ]
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:1]
        )

        assert len(gc.standings) == 3
        assert gc.standings[0].rider_name == "Fast Rider"
        assert gc.standings[0].position == 1
        assert gc.standings[1].rider_name == "Mid Rider"
        assert gc.standings[1].position == 2
        assert gc.standings[2].rider_name == "Slow Rider"
        assert gc.standings[2].position == 3

    def test_gaps_calculated_correctly(self) -> None:
        """Test gap to leader is calculated correctly."""
        stage_results = {
            "1": [
                create_stage_result("Leader", "1", "1", "A", "A1", 3000),
                create_stage_result("Follower", "2", "1", "A", "A2", 3120),
            ]
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:1]
        )

        assert gc.standings[0].gap_to_leader == 0
        assert gc.standings[1].gap_to_leader == 120  # 2 minutes behind

    def test_multiple_stages_summed(self) -> None:
        """Test total time is sum of all stage times."""
        stage_results = {
            "1": [
                create_stage_result("Rider A", "1", "1", "A", "A1", 3000),
                create_stage_result("Rider B", "2", "1", "A", "A2", 3100),
            ],
            "2": [
                create_stage_result("Rider A", "1", "2", "A", "A1", 2900),
                create_stage_result("Rider B", "2", "2", "A", "A2", 2800),
            ],
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:2]
        )

        # Rider A: 3000 + 2900 = 5900
        # Rider B: 3100 + 2800 = 5900
        rider_a = next(s for s in gc.standings if s.rider_id == "1")
        rider_b = next(s for s in gc.standings if s.rider_id == "2")

        assert rider_a.total_adjusted_time_seconds == 5900
        assert rider_b.total_adjusted_time_seconds == 5900

    def test_missed_stage_takes_slowest_time_in_group(self) -> None:
        """A rider who misses a closed stage takes the group's slowest time."""
        stage_results = {
            "1": [
                create_stage_result("Fast", "1", "1", "A", "A1", 3000),
                create_stage_result("Absent", "2", "1", "A", "A2", 2900),
            ],
            "2": [
                create_stage_result("Fast", "1", "2", "A", "A1", 2800),
                create_stage_result("Slowest", "3", "2", "A", "A3", 3300),
            ],
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:2]
        )

        assert [
            (s.rider_name, s.total_adjusted_time_seconds, s.missed_stages)
            for s in gc.standings
        ] == [
            ("Fast", 3000 + 2800, []),
            ("Absent", 2900 + 3300, ["2"]),
            ("Slowest", 3000 + 3300, ["1"]),
        ]

    def test_filters_by_race_group(self) -> None:
        """Test only riders in specified race group are included."""
        stage_results = {
            "1": [
                create_stage_result("Group A Rider", "1", "1", "A", "A1", 3000),
                create_stage_result("Group B Rider", "2", "1", "B", "B1", 3100),
            ]
        }

        gc_a = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:1]
        )
        gc_b = calculate_gc_standings(
            stage_results, race_group="B", closed_stages=STAGES[:1]
        )

        assert len(gc_a.standings) == 1
        assert gc_a.standings[0].rider_name == "Group A Rider"

        assert len(gc_b.standings) == 1
        assert gc_b.standings[0].rider_name == "Group B Rider"

    def test_stage_times_dict_populated(self) -> None:
        """Test stage_times dict contains all stage times."""
        stage_results = {
            "1": [create_stage_result("Rider", "1", "1", "A", "A1", 3000)],
            "2": [create_stage_result("Rider", "1", "2", "A", "A1", 2900)],
            "3.1": [create_stage_result("Rider", "1", "3.1", "A", "A1", 3100)],
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:3]
        )

        assert len(gc.standings) == 1
        stage_times = gc.standings[0].stage_times

        assert stage_times["1"] == 3000
        assert stage_times["2"] == 2900
        assert stage_times["3.1"] == 3100

    def test_provisional_flag_set(self) -> None:
        """Test provisional flag is set correctly."""
        stage_results = {"1": [create_stage_result("Rider", "1", "1", "A", "A1", 3000)]}

        gc_provisional = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:1], is_provisional=True
        )
        gc_final = calculate_gc_standings(
            stage_results,
            race_group="A",
            closed_stages=STAGES[:1],
            is_provisional=False,
        )

        assert gc_provisional.is_provisional is True
        assert gc_provisional.standings[0].is_provisional is True

        assert gc_final.is_provisional is False
        assert gc_final.standings[0].is_provisional is False

    def test_empty_results(self) -> None:
        """Test empty results return empty standings."""
        gc = calculate_gc_standings({}, race_group="A", closed_stages=STAGES[:1])

        assert len(gc.standings) == 0

    def test_stages_completed_tracked(self) -> None:
        """Test stages_completed field is set."""
        stage_results = {
            "1": [create_stage_result("Rider", "1", "1", "A", "A1", 3000)],
            "2": [create_stage_result("Rider", "1", "2", "A", "A1", 2900)],
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:2]
        )

        assert gc.completed_stages == 2
        assert gc.standings[0].stages_completed == 2


class TestBuildTourStandings:
    """Tests for build_tour_standings function."""

    def test_builds_both_groups(self) -> None:
        """Test tour standings includes both Group A and B."""
        group_a_results = {
            "1": [create_stage_result("A Rider", "1", "1", "A", "A1", 3000)]
        }
        group_b_results = {
            "1": [create_stage_result("B Rider", "2", "1", "B", "B1", 3200)]
        }

        tour = build_tour_standings(
            group_a_results,
            group_b_results,
            closed_stages=STAGES[:1],
        )

        assert len(tour.group_a.standings) == 1
        assert len(tour.group_b.standings) == 1
        assert tour.group_a.standings[0].rider_name == "A Rider"
        assert tour.group_b.standings[0].rider_name == "B Rider"

    def test_provisional_based_on_stages(self) -> None:
        """Test provisional flag based on completed stages."""
        group_a_results = {
            "1": [create_stage_result("A Rider", "1", "1", "A", "A1", 3000)]
        }

        # Less than 7 stages = provisional
        tour_provisional = build_tour_standings(
            group_a_results, {}, closed_stages=STAGES[:3]
        )
        assert tour_provisional.group_a.is_provisional is True

        # All 7 stages = final
        tour_final = build_tour_standings(group_a_results, {}, closed_stages=STAGES[:7])
        assert tour_final.group_a.is_provisional is False

    def test_last_updated_set(self) -> None:
        """Test last_updated is set on standings."""
        tour = build_tour_standings(
            {},
            {},
            closed_stages=STAGES[:1],
            last_updated="2026-01-06 18:00 UTC",
        )

        assert tour.last_updated == "2026-01-06 18:00 UTC"
        assert tour.group_a.last_updated == "2026-01-06 18:00 UTC"
        assert tour.group_b.last_updated == "2026-01-06 18:00 UTC"

    def test_current_stage_set(self) -> None:
        """Test current_stage is set."""
        tour = build_tour_standings(
            {},
            {},
            closed_stages=STAGES[:2],
            current_stage="3.1",
        )

        assert tour.current_stage == "3.1"


class TestGCEdgeCases:
    """Edge case tests for GC calculation."""

    def test_stages_after_the_target_do_not_count(self) -> None:
        """Test only stages up to the target count."""
        stage_results = {
            s: [create_stage_result("Rider", "1", s, "A", "A1", time)]
            for s, time in (("1", 3000), ("2", 2900), ("3.1", 3100))
        }

        gc = calculate_gc_standings(
            stage_results,
            race_group="A",
            closed_stages=STAGES[:3],
            target_stage="2",
        )

        assert gc.standings[0].total_adjusted_time_seconds == 5900  # 3000 + 2900

    def test_tied_riders_share_a_position(self) -> None:
        """Test equal times share a position, and the next one is skipped."""
        stage_results = {
            "1": [
                create_stage_result(f"Rider {i}", str(i), "1", "A", "A1", time)
                for i, time in enumerate((3000, 3100, 3100, 3200))
            ]
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:1]
        )

        assert [(s.position, s.gap_to_leader) for s in gc.standings] == [
            (1, 0),
            (2, 100),
            (2, 100),
            (4, 200),
        ]

    def test_stage_nobody_rode_does_not_count(self) -> None:
        """Test a closed stage with no results in the group adds nothing."""
        stage_results = {
            "1": [create_stage_result("Rider", "1", "1", "A", "A1", 3000)],
            "3.1": [create_stage_result("Rider", "1", "3.1", "A", "A1", 3100)],
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:3]
        )

        assert gc.standings[0].total_adjusted_time_seconds == 6100
        assert gc.standings[0].missed_stages == []


class TestGuestRiderGCFiltering:
    """Tests for guest rider filtering in GC standings."""

    def test_guest_rider_excluded_from_gc_by_default(self) -> None:
        """Test guest riders are excluded from GC standings by default."""
        stage_results = {
            "1": [
                create_stage_result(
                    "Club Rider", "1", "1", "A", "A1", 3000, guest=False
                ),
                create_stage_result(
                    "Guest Rider", "2", "1", "A", "A2", 2900, guest=True
                ),
            ]
        }

        gc = calculate_gc_standings(
            stage_results,
            race_group="A",
            closed_stages=STAGES[:1],
            include_guests=False,
        )

        # Only club rider should be in GC
        assert len(gc.standings) == 1
        assert gc.standings[0].rider_name == "Club Rider"

    def test_guest_rider_included_when_flag_set(self) -> None:
        """Test guest riders are included when include_guests=True."""
        stage_results = {
            "1": [
                create_stage_result(
                    "Club Rider", "1", "1", "A", "A1", 3000, guest=False
                ),
                create_stage_result(
                    "Guest Rider", "2", "1", "A", "A2", 2900, guest=True
                ),
            ]
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:1], include_guests=True
        )

        # Both riders should be in GC
        assert len(gc.standings) == 2
        assert gc.standings[0].rider_name == "Guest Rider"  # Faster time
        assert gc.standings[1].rider_name == "Club Rider"

    def test_guest_flag_propagated_to_gc_standing(self) -> None:
        """Test guest flag is carried through to GC standing."""
        stage_results = {
            "1": [
                create_stage_result(
                    "Guest Rider", "1", "1", "A", "A1", 3000, guest=True
                ),
            ]
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:1], include_guests=True
        )

        assert len(gc.standings) == 1
        assert gc.standings[0].guest is True

    def test_multiple_guest_riders_excluded(self) -> None:
        """Test multiple guest riders are all excluded by default."""
        stage_results = {
            "1": [
                create_stage_result(
                    "Club Rider", "1", "1", "A", "A1", 3000, guest=False
                ),
                create_stage_result("Guest 1", "2", "1", "A", "A2", 2900, guest=True),
                create_stage_result("Guest 2", "3", "1", "A", "A3", 2950, guest=True),
            ]
        }

        gc = calculate_gc_standings(
            stage_results,
            race_group="A",
            closed_stages=STAGES[:1],
            include_guests=False,
        )

        # Only club rider should be in GC
        assert len(gc.standings) == 1
        assert gc.standings[0].rider_name == "Club Rider"

    def test_guest_does_not_set_the_missed_stage_time(self) -> None:
        """Test the slowest club member sets the time, not a slower guest."""
        stage_results = {
            "1": [
                create_stage_result("Absent", "1", "1", "A", "A1", 3000),
            ],
            "2": [
                create_stage_result("Club", "2", "2", "A", "A1", 3100),
                create_stage_result("Guest", "3", "2", "A", "A1", 4000, guest=True),
            ],
        }

        gc = calculate_gc_standings(
            stage_results, race_group="A", closed_stages=STAGES[:2]
        )

        rider = gc.get_by_rider_id("1")
        assert rider is not None
        assert rider.stage_times == {"1": 3000, "2": 3100}

    def test_build_tour_standings_respects_guest_flag(self) -> None:
        """Test build_tour_standings passes include_guests parameter."""
        group_a_results = {
            "1": [
                create_stage_result("Club A", "1", "1", "A", "A1", 3000, guest=False),
                create_stage_result("Guest A", "2", "1", "A", "A2", 2900, guest=True),
            ]
        }
        group_b_results = {
            "1": [
                create_stage_result("Club B", "3", "1", "B", "B1", 3200, guest=False),
                create_stage_result("Guest B", "4", "1", "B", "B2", 3100, guest=True),
            ]
        }

        # Test with guests excluded (default)
        tour_excluded = build_tour_standings(
            group_a_results,
            group_b_results,
            closed_stages=STAGES[:1],
            include_guests=False,
        )

        assert len(tour_excluded.group_a.standings) == 1
        assert tour_excluded.group_a.standings[0].rider_name == "Club A"
        assert len(tour_excluded.group_b.standings) == 1
        assert tour_excluded.group_b.standings[0].rider_name == "Club B"

        # Test with guests included
        tour_included = build_tour_standings(
            group_a_results,
            group_b_results,
            closed_stages=STAGES[:1],
            include_guests=True,
        )

        assert len(tour_included.group_a.standings) == 2
        assert len(tour_included.group_b.standings) == 2
