"""Build the whole website, and work out what has changed since the last time."""

import json
from datetime import datetime
from pathlib import Path

from src.generator.render import WebsiteGenerator
from src.models.rider import RiderRegistry
from src.models.rides import RideSchedule, SignUps, StageRides
from src.models.site_state import SiteState
from src.models.tour import STAGE_ORDER, TourConfig
from src.processor.changes import get_places_since, update_state
from src.processor.gc_standings import (
    build_tour_standings,
    calculate_gc_standings,
    get_latest_stage,
)
from src.processor.regroup import GroupedResults, results_for_gc

# Open pages read this file every few seconds, to see if they are out of date
LIVE_FILE = "live.json"


def build_site(
    generator: WebsiteGenerator,
    stage_results: dict[str, GroupedResults],
    registry: RiderRegistry,
    tour_config: TourConfig,
    previous: SiteState | None,
    now: datetime,
    checked_at: datetime | None = None,
    schedule: RideSchedule | None = None,
    held_rides: dict[str, StageRides] | None = None,
    sign_ups: SignUps | None = None,
) -> tuple[SiteState, list[Path]]:
    """
    Build every page, and the file that tells open pages to update.

    Args:
        generator: Writes the pages
        stage_results: Stage number -> results by group, for stages that have any
        registry: Current rider list and handicap minutes
        tour_config: Tour configuration
        previous: What the website showed last time, or None if not known
        now: Current time
        checked_at: When ZwiftPower was checked with no failure, if it was this time
        schedule: Rides to come, if known
        held_rides: Stage number -> numbers for the rides held so far
        sign_ups: Who has signed up for the rides to come, if known

    Returns:
        What the website shows now, and the files written
    """
    if schedule and sign_ups:
        schedule.add_sign_ups(sign_ups, registry)

    # Stage status comes from the dates, not from which stages have results
    closed_stages = [s.number for s in tour_config.completed_stages]
    active_stages = [s.number for s in tour_config.current_stages]
    current_stage = (active_stages or closed_stages or STAGE_ORDER[:1])[-1]

    latest_stage = get_latest_stage(
        closed_stages,
        {
            stage: group_a + group_b
            for stage, (group_a, group_b, _) in stage_results.items()
        },
    )
    group_a, group_b = results_for_gc(stage_results, registry, latest_stage)
    tour_standings = build_tour_standings(
        group_a,
        group_b,
        closed_stages,
        current_stage,
        is_stage_in_progress=bool(active_stages),
        include_guests=True,  # The browser can hide them
        active_stages=active_stages,
        is_provisional=not tour_config.is_final,
    )

    since = get_places_since(stage_results, registry, tour_standings)
    state = update_state(
        previous,
        [
            standing
            for race_group, results in (("A", group_a), ("B", group_b))
            for standing in calculate_gc_standings(
                results,
                race_group,
                closed_stages,
                tour_standings.latest_stage,
                include_guests=True,
                include_pending=True,
            ).standings
        ],
        [r for groups in (group_a, group_b) for rs in groups.values() for r in rs]
        + [r for groups in stage_results.values() for r in groups[2]],
        closed_stages,
        now,
        since,
    )
    state.checked_at = checked_at or state.checked_at

    files = generator.generate_all(
        stage_results,
        tour_standings,
        tour_config,
        registry,
        state,
        now,
        since,
        schedule,
        held_rides,
    )
    live = {
        "checked_at": state.checked_at.isoformat() if state.checked_at else None,
        "in_progress": bool(tour_config.capture_stages),
        "pages": generator.page_versions,
    }
    live_file = generator.output_dir / LIVE_FILE
    live_file.write_text(json.dumps(live), encoding="utf-8")
    return state, [*files, live_file]
