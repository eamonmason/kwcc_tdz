"""A made-up race week, to try the website before there are any real results."""

import random
from datetime import UTC, datetime, timedelta

from src.config import get_tour_config
from src.models import DEFAULT_PENALTY_CONFIG, RaceResult, Rider, RiderRegistry
from src.models.handicaps import Handicaps
from src.models.rides import (
    RideSchedule,
    RideTimes,
    SignUps,
    StageRides,
    UpcomingRide,
    summarise_rides,
)
from src.models.tour import TourConfig
from src.processor import process_stage_results
from src.processor.regroup import GroupedResults

# Name, handicap group, gender, and G for a guest. None of them are real
RIDERS = (
    "Abigail Sprocket,A2,F",
    "Barney Chainring,A1,M",
    "Clara Freewheel,A3,F",
    "Dominic Paceline,A2,M",
    "Edith Drafting,A1,F",
    "Felix Bunnyhop,A3,M",
    "Gloria Headset,A3,F",
    "Hector Slipstream,A1,M",
    "Iris Cadence,A2,F",
    "Jasper Tailwind,A3,M,G",
    "Kitty Crankset,B2,F",
    "Lionel Puncture,B1,M",
    "Mabel Handlebar,B3,F",
    "Norris Mudguard,B4,M",
    "Olive Bidon,B2,F",
    "Percy Saddlebag,B1,M",
    "Queenie Derailleur,B3,F",
    "Rupert Headwind,B4,M",
    "Sybil Breakaway,B2,F",
    "Toby Lanterne,B4,M",
    "Una Musette,B3,F",
    "Victor Peloton,B1,M,G",
    "Winnie Summit,B4,F",
    "Yorick Granny-Gear,B2,M",
)
# The stage that is open, and how long it has been open for
OPEN_STAGE = "2"
OPEN_FOR = timedelta(days=2)


def demo_riders() -> RiderRegistry:
    """Make the rider list."""
    riders = []
    for number, details in enumerate(RIDERS, 1):
        name, group, gender, *guest = details.split(",")
        riders.append(
            Rider(
                name=name,
                zwiftpower_id=str(number),
                handicap_group=group,
                gender=gender,
                guest=bool(guest),
            )
        )
    return RiderRegistry(riders=riders)


def demo_tour(now: datetime) -> TourConfig:
    """Move the tour's dates, by whole days, so that a stage is open now."""
    tour = get_tour_config()
    stage = tour.get_stage(OPEN_STAGE)
    if stage is None:
        raise ValueError(f"No Stage {OPEN_STAGE}")
    move = timedelta(days=(now - OPEN_FOR - stage.start_datetime).days)
    stages = [
        s.model_copy(
            update={
                "start_datetime": s.start_datetime + move,
                "end_datetime": s.end_datetime + move,
            }
        )
        for s in tour.stages
    ]
    return tour.model_copy(update={"stages": stages})


class DemoSeason:
    """A tour in which another rider finishes each time you ask."""

    def __init__(self, handicaps: Handicaps, seed: int = 2027) -> None:
        self.random = random.Random(seed)
        self.now = datetime.now(UTC)
        self.registry = demo_riders()
        self.registry.handicaps = handicaps
        self.tour = demo_tour(self.now)
        # Each rider's speed, so that they do about as well on every stage
        self.speed = {
            r.zwiftpower_id: self._usual_speed(r) for r in self.registry.riders
        }
        self.rides: list[RaceResult] = []
        for stage in self.tour.stages:
            if stage.is_upcoming:
                continue
            for rider in self.registry.riders:
                chance = 0.4 if stage.is_active else 0.9
                if self.random.random() < chance:
                    self._ride(rider, stage.number, self.random.uniform(1, 46))

    def _usual_speed(self, rider: Rider) -> float:
        handicap = self.registry.handicaps.seconds(rider.handicap_group) / 60
        base = 36 if (rider.handicap_group or "B")[0] == "A" else 30
        return base + handicap / 3 + self.random.uniform(-1, 1)

    def _ride(self, rider: Rider, stage_number: str, hours_in: float) -> None:
        stage = self.tour.get_stage(stage_number)
        if stage is None:
            raise ValueError(f"No Stage {stage_number}")
        speed = self.speed[rider.zwiftpower_id] * self.random.uniform(0.96, 1.04)
        hours = stage.display_distance_km / speed + stage.display_elevation_m / 2500
        started = stage.start_datetime + timedelta(hours=round(hours_in))
        self.rides.append(
            RaceResult(
                rider_id=rider.zwiftpower_id,
                rider_name=rider.name,
                stage_number=stage_number,
                event_id=f"demo-{stage_number}-{started:%d%H}",
                raw_time_seconds=round(hours * 3600),
                finish_position=1,
                timestamp=min(started, self.now - timedelta(hours=1)),
            )
        )

    def another_finish(self) -> None:
        """Let one more rider finish the open stage, or ride it again."""
        ridden = {r.rider_id for r in self.rides if r.stage_number == OPEN_STAGE}
        waiting = [r for r in self.registry.riders if r.zwiftpower_id not in ridden]
        rider = self.random.choice(waiting or self.registry.riders)
        self._ride(rider, OPEN_STAGE, 999)

    def schedule(self) -> RideSchedule:
        """Make up a ride every hour for each stage that is not over."""
        return RideSchedule(
            fetched_at=self.now,
            rides={
                stage.number: [
                    UpcomingRide(
                        event_id=f"demo-{stage.number}-{hour}",
                        starts_at=stage.start_datetime + timedelta(hours=hour),
                    )
                    for hour in range(168)
                ]
                for stage in self.tour.stages
                if not stage.is_complete
            },
        )

    def sign_ups(self) -> SignUps:
        """Make up who has signed up for the rides of the next two days."""
        chooser = random.Random(7)
        rides: dict[str, dict[str, str]] = {}
        for stage in self.tour.stages:
            letters = stage.primary_course.option_letter if stage.primary_course else ""
            for ride in self.schedule().rides.get(stage.number, []):
                if ride.starts_at < stage.start_datetime + timedelta(days=2) or (
                    self.now < ride.starts_at < self.now + timedelta(days=2)
                ):
                    going = (
                        chooser.sample(
                            self.registry.riders, chooser.choice((0, 0, 1, 2, 4))
                        )
                        if self.registry.riders
                        else []
                    )
                    rides.setdefault(ride.event_id, {}).update(
                        {
                            r.zwiftpower_id: chooser.choice(letters * 8 + "A")
                            for r in going
                        }
                    )
        return SignUps(read_at=self.now, all_read_at=self.now, rides=rides)

    def held_rides(self) -> dict[str, StageRides]:
        """Make up the other riders in each event that ours rode in."""
        found = {}
        for stage in self.tour.stages:
            events: dict[str, list[RaceResult]] = {}
            for ride in self.rides:
                if ride.stage_number == stage.number:
                    events.setdefault(ride.event_id, []).append(ride)
            others = random.Random(stage.number)
            rides = summarise_rides(
                [
                    RideTimes(
                        event_id=event_id,
                        started_at=ours[0].timestamp,
                        our_riders=len(ours),
                        times=[r.raw_time_seconds for r in ours]
                        + [
                            round(ours[0].raw_time_seconds * others.uniform(0.75, 1.5))
                            for _ in range(others.randint(80, 600))
                        ],
                    )
                    for event_id, ours in events.items()
                ]
            )
            if rides:
                found[stage.number] = rides
        return found

    def results(self) -> dict[str, GroupedResults]:
        """Score the rides in the same way as real ones."""
        found: dict[str, GroupedResults] = {}
        for stage in self.tour.stages:
            rides = [r for r in self.rides if r.stage_number == stage.number]
            if rides:
                found[stage.number] = process_stage_results(
                    rides,
                    self.registry,
                    stage.number,
                    is_provisional=not stage.is_final,
                    penalty_config=DEFAULT_PENALTY_CONFIG,
                    stage=stage,
                )
        return found
