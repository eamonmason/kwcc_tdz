"""Group rides for a stage: those to come, and those that have been held."""

from datetime import datetime
from statistics import median_low

from pydantic import BaseModel, Field, computed_field

from src.models.result import format_time

RIDE_TOGETHER = "ride together"


def is_ride_together(event_name: str) -> bool:
    """Check whether Zwift keeps the riders in one bunch in this event."""
    return RIDE_TOGETHER in event_name.lower()


class UpcomingRide(BaseModel):
    """A group ride that can be joined."""

    event_id: str
    starts_at: datetime
    ride_together: bool = False

    @property
    def url(self) -> str:
        """
        Get the ride's page on Zwift, where people sign up.

        Phones open this address in the Zwift Companion app. They do not open one
        with a country in it, such as zwift.com/uk/events.
        """
        return f"https://www.zwift.com/events/view/{self.event_id}"


class RideSchedule(BaseModel):
    """The rides to come for each stage, as last read from Zwift."""

    fetched_at: datetime
    rides: dict[str, list[UpcomingRide]] = Field(default_factory=dict)

    def get_upcoming(self, stage_number: str, now: datetime) -> list[UpcomingRide]:
        """Get the rides for a stage that have not started, soonest first."""
        rides = self.rides.get(stage_number, [])
        return sorted(
            (r for r in rides if r.starts_at > now), key=lambda r: r.starts_at
        )


class RideTimes(BaseModel):
    """Every finish time on the stage's route in one event."""

    event_id: str
    started_at: datetime | None = None
    ride_together: bool = False
    times: list[int]
    our_riders: int = 0


class RideStats(BaseModel):
    """Numbers for one ride, or for all the rides of a stage."""

    finishes: int = Field(..., ge=1, description="Everyone on Zwift, not only us")
    our_finishes: int = Field(..., ge=0)
    fastest_seconds: int
    typical_seconds: int = Field(..., description="The middle time")

    @computed_field
    @property
    def fastest_display(self) -> str:
        return format_time(self.fastest_seconds)

    @computed_field
    @property
    def typical_display(self) -> str:
        return format_time(self.typical_seconds)


class HeldRide(RideStats):
    """Numbers for one ride."""

    event_id: str
    started_at: datetime | None = None
    ride_together: bool = False


class StageRides(BaseModel):
    """The rides held for a stage, newest first."""

    total: RideStats
    rides: list[HeldRide]


def summarise_rides(rides: list[RideTimes]) -> StageRides | None:
    """Work out the numbers for each ride, and for the stage as a whole."""
    held = [ride for ride in rides if ride.times]
    if not held:
        return None

    all_times = [time for ride in held for time in ride.times]
    return StageRides(
        total=RideStats(
            finishes=len(all_times),
            our_finishes=sum(ride.our_riders for ride in held),
            fastest_seconds=min(all_times),
            typical_seconds=median_low(all_times),
        ),
        rides=[
            HeldRide(
                event_id=ride.event_id,
                started_at=ride.started_at,
                ride_together=ride.ride_together,
                finishes=len(ride.times),
                our_finishes=ride.our_riders,
                fastest_seconds=min(ride.times),
                typical_seconds=median_low(ride.times),
            )
            for ride in sorted(
                held,
                key=lambda r: r.started_at.timestamp() if r.started_at else 0,
                reverse=True,
            )
        ],
    )
