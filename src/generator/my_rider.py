"""The "Find me" card for each rider on the home page."""

from collections.abc import Collection
from datetime import datetime

from pydantic import BaseModel, Field

from src.models.result import StageResult, format_time
from src.models.rider import RiderRegistry
from src.models.standings import GCStanding
from src.models.tour import TourConfig
from src.processor.changes import PlacesSince


class Neighbour(BaseModel):
    """The next rider ahead or behind."""

    name: str
    gap: str


class StageLine(BaseModel):
    """How a rider did on one stage, or when they can ride it."""

    number: str
    status: str = Field(..., pattern=r"^(ridden|open|missed|not_counted|upcoming)$")
    time: str = ""
    place: int | None = None
    opens: datetime
    closes: datetime


class RiderCard(BaseModel):
    """What one rider sees after choosing their name."""

    rider_id: str
    name: str
    guest: bool
    handicap_group: str | None
    race_group: str | None
    place: int | None = Field(default=None, description="None if not ranked")
    ranked_riders: int = 0
    total: str = ""
    level_with: list[str] = Field(default_factory=list)
    ahead: Neighbour | None = None
    behind: Neighbour | None = None
    gained: int = Field(default=0, description="Places gained since an earlier stage")
    earlier_stage: str | None = None
    earlier_place: int | None = None
    women_place: int | None = None
    to_ride: list[str] = Field(
        default_factory=list, description="Stages to ride before being ranked"
    )
    stages: list[StageLine] = Field(default_factory=list)


def _neighbours(
    mine: GCStanding, ranked: list[GCStanding]
) -> tuple[list[str], Neighbour | None, Neighbour | None]:
    """Get the riders level with this one, and the next ones ahead and behind."""
    ahead = [s for s in ranked if s.position < mine.position]
    behind = [s for s in ranked if s.position > mine.position]
    level = [
        s.rider_name
        for s in ranked
        if s.position == mine.position and s.rider_id != mine.rider_id
    ]

    def neighbour(other: GCStanding) -> Neighbour:
        gap = abs(other.total_adjusted_time_seconds - mine.total_adjusted_time_seconds)
        return Neighbour(name=other.rider_name, gap=format_time(gap))

    return (
        level,
        neighbour(ahead[-1]) if ahead else None,
        neighbour(behind[0]) if behind else None,
    )


def build_rider_cards(
    registry: RiderRegistry,
    tour_config: TourConfig,
    standings: Collection[GCStanding],
    women: Collection[GCStanding],
    results: Collection[StageResult],
    since: PlacesSince | None,
) -> list[RiderCard]:
    """
    Get a card for every rider on the list, by name.

    Args:
        registry: The riders, with the handicap groups they have now
        tour_config: Tour configuration
        standings: The latest GC of Groups A and B, including unranked riders
        women: The latest women's GC
        results: The results those standings are made from
        since: Places after the last closed stage, to compare with
    """
    by_rider = {s.rider_id: s for s in standings}
    women_places = {s.rider_id: s.position for s in women if not s.is_pending}
    ridden = {(r.rider_id, r.stage_number): r for r in results}

    cards = []
    for rider in registry.riders:
        rider_id = rider.zwiftpower_id
        mine = by_rider.get(rider_id)
        card = RiderCard(
            rider_id=rider_id,
            name=rider.name,
            guest=rider.guest,
            handicap_group=rider.handicap_group,
            race_group=rider.handicap_group[0] if rider.handicap_group else None,
            women_place=women_places.get(rider_id),
            to_ride=mine.to_ride if mine else [],
        )
        if since:
            card.earlier_stage = since.stage
            card.earlier_place = since.places.get(rider_id)
            card.gained = since.gained.get(rider_id, 0)
        if mine and not mine.is_pending:
            ranked = [
                s
                for s in standings
                if s.race_group == mine.race_group and not s.is_pending
            ]
            card.place = mine.position
            card.ranked_riders = len(ranked)
            card.total = mine.total_time_display
            card.level_with, card.ahead, card.behind = _neighbours(mine, ranked)

        for stage in tour_config.stages:
            line = StageLine(
                number=stage.number,
                status="upcoming",
                opens=stage.start_datetime,
                closes=stage.end_datetime,
            )
            result = ridden.get((rider_id, stage.number))
            if result:
                line.status = "ridden"
                line.time = result.stage_time_display
                line.place = result.position if card.race_group else None
            elif stage.is_active:
                line.status = "open"
            elif stage.is_complete and mine and stage.number in mine.missed_stages:
                line.status = "missed"
                line.time = format_time(mine.stage_times[stage.number])
            elif stage.is_complete:
                line.status = "missed" if not mine else "not_counted"
            card.stages.append(line)
        cards.append(card)
    return sorted(cards, key=lambda c: c.name.lower())
