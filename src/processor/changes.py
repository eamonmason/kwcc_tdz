"""Work out what has changed since the last run."""

from collections.abc import Collection, Mapping
from datetime import datetime

from pydantic import BaseModel

from src.models.result import StageResult, format_time
from src.models.rider import RiderRegistry
from src.models.site_state import Change, RiderState, SiteState
from src.models.standings import GCStanding, GCStandings, TourStandings
from src.models.tour import STAGE_ORDER
from src.processor.gc_standings import calculate_gc_standings
from src.processor.regroup import GroupedResults, results_for_gc

MAX_CHANGES = 100
ENDINGS = {1: "st", 2: "nd", 3: "rd"}


def comparable_places(
    previous: GCStandings, current: GCStandings | None
) -> dict[str, int]:
    """
    Get each rider's position after the previous stage.

    Riders who are not ranked now are left out. Otherwise everyone would seem to
    move up while others have yet to ride the open stage.
    """
    ranked_now = {s.rider_id for s in current.standings} if current else set()
    before = {
        s.rider_id: s.position for s in previous.standings if s.rider_id in ranked_now
    }
    return {
        rider_id: 1 + sum(other < position for other in before.values())
        for rider_id, position in before.items()
    }


class PlacesSince(BaseModel):
    """Riders' places after an earlier stage, to compare with now."""

    stage: str
    places: dict[str, int]
    gained: dict[str, int]


def get_places_since(
    stage_results: dict[str, GroupedResults],
    registry: RiderRegistry,
    standings: TourStandings,
) -> PlacesSince | None:
    """
    Compare riders' places now with those after the last stage to close before.

    A stage that is still open is not used, because its places keep changing.
    """
    latest = standings.latest_stage
    before = STAGE_ORDER[: STAGE_ORDER.index(latest)] if latest else []
    closed = [s for s in before if s in standings.closed_stages]
    if not closed:
        return None

    since = PlacesSince(stage=closed[-1], places={}, gained={})
    groups = results_for_gc(stage_results, registry, since.stage)
    for results, race_group, current in (
        (groups[0], "A", standings.group_a),
        (groups[1], "B", standings.group_b),
    ):
        previous = calculate_gc_standings(
            results,
            race_group,
            standings.closed_stages,
            since.stage,
            include_guests=True,
        )
        since.places.update({s.rider_id: s.position for s in previous.standings})
        was = comparable_places(previous, current)
        since.gained.update(
            {
                s.rider_id: was[s.rider_id] - s.position
                for s in current.standings
                if s.rider_id in was
            }
        )
    return since


def update_state(
    previous: SiteState | None,
    standings: Collection[GCStanding],
    results: Collection[StageResult],
    closed_stages: Collection[str],
    now: datetime,
    since: PlacesSince | None = None,
) -> SiteState:
    """
    Get the new state, with what changed since the previous one.

    Args:
        previous: The state after the last run. If there is none, there is nothing
            to compare with, so no changes are given
        standings: The latest GC of Groups A and B, including unranked riders
        results: The results those standings are made from, and those of riders
            with no handicap group
        closed_stages: Numbers of the stages that have closed
        now: Time of this run
        since: Places after an earlier stage, for riders who were not ranked before
    """
    riders = {
        s.rider_id: RiderState(
            race_group=s.race_group, place=None if s.is_pending else s.position
        )
        for s in standings
    }
    penalties: dict[tuple[str, str], int] = {}
    for r in results:
        penalties[r.rider_id, r.stage_number] = r.penalty_seconds
        if r.rider_id in riders:
            riders[r.rider_id].times[r.stage_number] = r.stage_time_seconds

    state = SiteState(
        riders=riders,
        closed_stages=[s for s in STAGE_ORDER if s in closed_stages],
        checked_at=previous.checked_at if previous else None,
    )
    if previous is None:
        return state

    to_ride = {s.rider_id: s.to_ride for s in standings}
    changes = [
        Change(at=now, stage=stage)
        for stage in state.closed_stages
        if stage not in previous.closed_stages
    ]
    for rider_id in riders.keys() | previous.riders.keys():
        before = previous.riders.get(rider_id)
        after = riders.get(rider_id)
        old_times = before.times if before else {}
        new_times = after.times if after else {}
        changed = [s for s in STAGE_ORDER if old_times.get(s) != new_times.get(s)]
        same_group = before and after and before.race_group == after.race_group
        changes += [
            Change(
                at=now,
                stage=stage,
                rider_id=rider_id,
                race_group=after.race_group if after else None,
                seconds=new_times.get(stage),
                previous_seconds=old_times.get(stage),
                penalty_seconds=penalties.get((rider_id, stage), 0),
                place=after.place if after else None,
                previous_place=before.place if before and same_group else None,
                to_ride=to_ride.get(rider_id, []),
                shows_place=stage == changed[-1],
                gained=since.gained.get(rider_id, 0) if since else 0,
                gained_since=since.stage if since else None,
            )
            for stage in changed
            # A rider who has lost their handicap group still has their times
            if stage in new_times or (rider_id, stage) not in penalties
        ]

    # Within a run, put the latest stage and then the best placed rider first
    changes.sort(
        key=lambda c: (
            -STAGE_ORDER.index(c.stage),
            c.place or 999,
            c.seconds or 0,
            c.rider_id or "",
        )
    )
    state.changes = (changes + previous.changes)[:MAX_CHANGES]
    return state


def ordinal(number: int) -> str:
    """Write a position, such as 1st, 2nd or 13th."""
    if number % 100 in (11, 12, 13):
        return f"{number}th"
    return f"{number}{ENDINGS.get(number % 10, 'th')}"


def count_places(gained: int) -> str:
    """Write places gained or lost, such as "up 1 place" or "down 3 places"."""
    direction = "up" if gained > 0 else "down"
    return f"{direction} {abs(gained)} place{'' if abs(gained) == 1 else 's'}"


def list_stages(stages: Collection[str]) -> str:
    """Write a list of stages, such as "Stage 2" or "Stages 1a and 1b"."""
    *first, last = stages
    if not first:
        return f"Stage {last}"
    return f"Stages {', '.join(first)} and {last}"


def describe_change(change: Change, names: Mapping[str, str]) -> str | None:
    """
    Say what changed, in a sentence.

    Returns:
        The sentence, or None if the rider is no longer on the list
    """
    if change.rider_id is None:
        return (
            f"Stage {change.stage} has closed. Riders who missed it take the "
            "slowest time in their group"
        )
    name = names.get(change.rider_id)
    if name is None:
        return None
    if change.seconds is None:
        return f"{name}'s time on Stage {change.stage} was removed"

    time = format_time(change.seconds)
    notes = []
    if change.previous_seconds is not None:
        notes.append(f"was {format_time(change.previous_seconds)}")
    if change.penalty_seconds:
        notes.append(f"includes a {format_time(change.penalty_seconds)} penalty")
    verb = "rode" if change.previous_seconds is None else "now has"
    text = f"{name} {verb} {time} on Stage {change.stage}"
    if notes:
        text += f" ({', '.join(notes)})"

    if not change.shows_place:
        return text
    if change.place is None:
        if not change.to_ride:
            return text
        return f"{text}. Not ranked until they ride {list_stages(change.to_ride)}"

    place, group = ordinal(change.place), f"in Group {change.race_group}"
    if change.previous_place is None:
        text = f"{text} and is now {place} {group}"
        if change.gained and change.gained_since:
            text += f", {count_places(change.gained)} since Stage {change.gained_since}"
        return text
    if change.previous_place == change.place:
        return f"{text} and stays {place} {group}"
    return f"{text} and moved from {ordinal(change.previous_place)} to {place} {group}"
