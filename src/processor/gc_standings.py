"""GC standings calculation."""

from collections.abc import Collection

from src.models.result import StageResult
from src.models.standings import GCStanding, GCStandings, TourStandings
from src.models.tour import STAGE_ORDER, TOTAL_STAGES
from src.processor.ranking import rank_by_time

StageResults = dict[str, list[StageResult]]


def get_latest_stage(
    closed_stages: Collection[str], *results: StageResults
) -> str | None:
    """Get the last stage that has closed or has any results."""
    reached = [
        s for s in STAGE_ORDER if s in closed_stages or any(r.get(s) for r in results)
    ]
    return reached[-1] if reached else None


def get_missed_stage_time(results: list[StageResult]) -> int:
    """
    Get the time given to a rider who misses a stage: the group's slowest.

    This is a stage time (raw + penalty), because GC adds each rider's own
    handicap once, to their total. Guests set it only if no club member rode.
    """
    club = [r for r in results if not r.guest]
    return max(r.stage_time_seconds for r in club or results)


def _stages_to(target_stage: str | None) -> list[str]:
    """Get the stages up to and including this one."""
    return STAGE_ORDER[: STAGE_ORDER.index(target_stage) + 1] if target_stage else []


def _stages_ridden(
    results: StageResults, race_group: str, target_stage: str | None
) -> set[str]:
    """Get the stages that anyone ranked in this group has ridden."""
    return {
        stage
        for stage in _stages_to(target_stage)
        if any(
            r.race_group == race_group and r.handicap_group is not None
            for r in results.get(stage, [])
        )
    }


def calculate_gc_standings(
    all_stage_results: StageResults,
    race_group: str,
    closed_stages: Collection[str],
    target_stage: str | None = None,
    is_provisional: bool = True,
    include_guests: bool = False,
    include_pending: bool = False,
) -> GCStandings:
    """
    Calculate GC standings for Group A or B, up to and including a stage.

    A rider's total is their stage times (raw + penalty) plus their handicap,
    which is added once. For each closed stage they missed, they take the
    group's slowest time. Nobody is eliminated.

    A rider who has not yet ridden a stage that is still open is "pending": they
    may still ride it, so they are not ranked. A stage nobody in the group has
    ridden does not count for anyone.

    Args:
        all_stage_results: Stage number -> stage results
        race_group: Race group ("A" or "B")
        closed_stages: Numbers of the stages that have closed
        target_stage: Last stage to count (default: the latest closed or ridden)
        is_provisional: Whether the standings can still change
        include_guests: Whether to include guest riders
        include_pending: Whether to list pending riders, unranked, at the end

    Returns:
        GCStandings for the race group
    """
    target_stage = target_stage or get_latest_stage(closed_stages, all_stage_results)
    in_scope = _stages_to(target_stage)

    # Riders without a handicap group are not in GC
    group_results = {
        stage: [
            r
            for r in all_stage_results.get(stage, [])
            if r.race_group == race_group and r.handicap_group is not None
        ]
        for stage in in_scope
    }
    counted = [stage for stage in in_scope if group_results[stage]]
    missed_times = {
        stage: get_missed_stage_time(group_results[stage])
        for stage in counted
        if stage in closed_stages
    }

    riders: dict[str, dict[str, StageResult]] = {}
    for stage in counted:
        for result in group_results[stage]:
            if include_guests or not result.guest:
                riders.setdefault(result.rider_id, {})[stage] = result

    ranked: list[GCStanding] = []
    pending: list[GCStanding] = []
    for rider_id, ridden in riders.items():
        latest = list(ridden.values())[-1]
        assert latest.handicap_group is not None  # Left out above
        missed = [s for s in counted if s not in ridden and s in missed_times]
        to_ride = [s for s in counted if s not in ridden and s not in missed_times]
        stage_times = {
            s: ridden[s].stage_time_seconds if s in ridden else missed_times[s]
            for s in counted
            if s in ridden or s in missed_times
        }
        standing = GCStanding(
            rider_name=latest.rider_name,
            rider_id=rider_id,
            race_group=race_group,
            handicap_group=latest.handicap_group,
            total_adjusted_time_seconds=(
                sum(stage_times.values()) + latest.handicap_seconds
            ),
            stages_completed=len(ridden),
            stage_times=stage_times,
            missed_stages=missed,
            stage_event_ids={s: r.event_id for s, r in ridden.items() if r.event_id},
            is_provisional=is_provisional,
            guest=latest.guest,
            gender=latest.gender,
            is_pending=bool(to_ride),
            to_ride=to_ride,
        )
        (pending if to_ride else ranked).append(standing)

    standings = _rank(ranked)
    if include_pending:
        standings += sorted(pending, key=lambda s: s.rider_name.lower())

    return GCStandings(
        race_group=race_group,
        standings=standings,
        completed_stages=sum(s in closed_stages for s in in_scope),
        is_provisional=is_provisional,
    )


def _rank(standings: list[GCStanding]) -> list[GCStanding]:
    return rank_by_time(standings, lambda s: s.total_adjusted_time_seconds)


def calculate_women_gc_standings(
    group_a_results: StageResults,
    group_b_results: StageResults,
    closed_stages: Collection[str],
    target_stage: str | None = None,
    is_provisional: bool = True,
    include_guests: bool = False,
    include_pending: bool = False,
) -> GCStandings:
    """
    Calculate women's GC standings across both groups.

    These are the women from the Group A and B standings, ranked again. A missed
    stage therefore takes the slowest time of the rider's whole group, not of the
    women in it.

    Only stages that both groups have ridden count, so that every total is for the
    same stages. A total can therefore be lower here than in the group's own
    standings until the other group rides. If all the women are in one group, every
    stage that group has ridden counts.

    See calculate_gc_standings for the arguments.
    """
    target_stage = target_stage or get_latest_stage(
        closed_stages, group_a_results, group_b_results
    )
    ridden = [
        _stages_ridden(results, race_group, target_stage)
        for race_group, results in (("A", group_a_results), ("B", group_b_results))
        if any(
            r.gender == "F"
            and r.race_group == race_group
            and r.handicap_group is not None
            and (include_guests or not r.guest)
            for stage in _stages_to(target_stage)
            for r in results.get(stage, [])
        )
    ]
    counted = set.intersection(*ridden) if ridden else set()
    left_out = [s for s in STAGE_ORDER if s in set().union(*ridden) - counted]
    groups = [
        calculate_gc_standings(
            {stage: r for stage, r in results.items() if stage in counted},
            race_group,
            closed_stages,
            target_stage,
            is_provisional,
            include_guests,
            include_pending,
        )
        for race_group, results in (("A", group_a_results), ("B", group_b_results))
    ]
    women = [s for group in groups for s in group.standings if s.gender == "F"]

    return GCStandings(
        race_group="Women",
        standings=[
            *_rank([s for s in women if not s.is_pending]),
            *(s for s in women if s.is_pending),
        ],
        completed_stages=groups[0].completed_stages,
        is_provisional=is_provisional,
        left_out=left_out,
    )


def build_tour_standings(
    group_a_results: StageResults,
    group_b_results: StageResults,
    closed_stages: Collection[str],
    current_stage: str = "1",
    last_updated: str | None = None,
    is_stage_in_progress: bool = False,
    include_guests: bool = False,
    active_stages: list[str] | None = None,
    is_provisional: bool | None = None,
) -> TourStandings:
    """
    Build complete tour standings for both groups.

    Args:
        group_a_results: Stage results for Group A
        group_b_results: Stage results for Group B
        closed_stages: Numbers of the stages that have closed
        current_stage: Current stage number (string, e.g., '1a', '2')
        last_updated: Timestamp of last update
        is_stage_in_progress: Whether a stage is currently active
        include_guests: Whether to include guest riders in standings (default: False)
        active_stages: All currently active stage numbers (for concurrent stages)
        is_provisional: Whether results can still change (default: until every
            stage has closed)

    Returns:
        TourStandings with both groups
    """
    if is_provisional is None:
        is_provisional = len(closed_stages) < TOTAL_STAGES
    latest_stage = get_latest_stage(closed_stages, group_a_results, group_b_results)

    group_a, group_b = (
        calculate_gc_standings(
            results,
            race_group,
            closed_stages,
            latest_stage,
            is_provisional,
            include_guests,
        ).model_copy(update={"last_updated": last_updated})
        for race_group, results in (("A", group_a_results), ("B", group_b_results))
    )

    return TourStandings(
        group_a=group_a,
        group_b=group_b,
        last_updated=last_updated,
        current_stage=current_stage,
        active_stages=active_stages or [current_stage],
        closed_stages=[s for s in STAGE_ORDER if s in closed_stages],
        latest_stage=latest_stage,
        is_stage_in_progress=is_stage_in_progress,
    )
