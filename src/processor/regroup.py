"""Apply the current rider list to stored results."""

from collections.abc import Iterable
from typing import Any

from src.models.result import StageResult
from src.models.rider import Rider, RiderRegistry
from src.processor.ranking import rank_by_time

GroupedResults = tuple[list[StageResult], list[StageResult], list[StageResult]]


def split_and_rank(
    results: list[StageResult],
) -> GroupedResults:
    """Split into Group A, Group B and uncategorised, each ranked by stage time."""
    group_a, group_b, uncategorized = (
        rank_by_time(
            [r for r in results if r.race_group == group],
            lambda r: r.stage_time_seconds,
        )
        for group in ("A", "B", None)
    )
    return group_a, group_b, uncategorized


def apply_registry(
    results: Iterable[StageResult], registry: RiderRegistry
) -> list[StageResult]:
    """
    Update each result with the rider's current details.

    Stored results hold the group and handicap from when they were fetched. If
    these then change, every stage must use the new ones. Otherwise the rider
    would be in both groups. Raw times and penalties do not change. Riders who
    are not in the list keep their group, but take the season's handicap for it.
    """
    updated = []
    for result in results:
        rider = registry.get_by_zwiftpower_id(result.rider_id)
        changes = _rider_fields(rider) if rider else {}
        group = changes.get("handicap_group", result.handicap_group)
        changes["handicap_seconds"] = registry.handicaps.seconds(group)
        updated.append(result.model_copy(update=changes))
    return updated


def results_for_gc(
    stage_results: dict[str, GroupedResults],
    registry: RiderRegistry,
    stage: str | None,
) -> tuple[dict[str, list[StageResult]], dict[str, list[StageResult]]]:
    """
    Get the Group A and Group B results to use for the GC after a stage.

    GC adds one handicap to a rider's total: the one they have for that stage.
    All their results count in that group, so nobody is in both groups. A stage
    page can show an earlier group, if the rider's handicap has since changed.
    """
    riders = registry.as_of(stage) if stage else registry
    group_a: dict[str, list[StageResult]] = {}
    group_b: dict[str, list[StageResult]] = {}
    for number, groups in stage_results.items():
        results = apply_registry([r for group in groups for r in group], riders)
        group_a[number], group_b[number], _ = split_and_rank(results)
    return group_a, group_b


def parse_manual_result(
    entry: object, stage: str, registry: RiderRegistry
) -> StageResult:
    """
    Read a manual result entered by hand.

    Only the rider ID and raw time are needed for a rider in the list. The group
    and handicap come from the list, or else from the entry's handicap group.

    Raises:
        ValueError: If the entry is not usable
    """
    if not isinstance(entry, dict):
        raise ValueError(f"Not a result: {entry!r}")
    rider_id = str(entry.get("rider_id") or "").strip()
    raw_time = int(entry.get("raw_time_seconds") or 0)
    if not rider_id or raw_time <= 0:
        raise ValueError("rider_id and raw_time_seconds are required")

    rider = registry.get_by_zwiftpower_id(rider_id)
    if rider is None:
        rider = Rider(
            name=entry.get("rider_name") or rider_id,
            zwiftpower_id=rider_id,
            handicap_group=entry.get("handicap_group"),
            guest=bool(entry.get("guest")),
            gender=entry.get("gender") or None,
        )

    return StageResult(
        rider_id=rider_id,
        stage_number=stage,
        raw_time_seconds=raw_time,
        raw_position=entry.get("raw_position") or 1,
        penalty_seconds=entry.get("penalty_seconds") or 0,
        penalty_reason=entry.get("penalty_reason") or "",
        event_id=str(entry.get("event_id") or ""),
        timestamp=entry.get("timestamp") or None,
        handicap_seconds=registry.handicaps.seconds(rider.handicap_group),
        **_rider_fields(rider),
    )


def _rider_fields(rider: Rider) -> dict[str, Any]:
    return {
        "rider_name": rider.name,
        "race_group": rider.race_group,
        "handicap_group": rider.handicap_group,
        "guest": rider.guest,
        "gender": rider.gender,
    }
