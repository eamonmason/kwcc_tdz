"""Group rides for a stage: those to come, and those that have been held."""

from datetime import datetime
from statistics import median_low

from pydantic import BaseModel, Field, computed_field

from src.models.result import format_time
from src.models.rider import RiderRegistry


class SignedUpRider(BaseModel):
    """One of our riders who has signed up for a ride."""

    rider_id: str
    name: str
    category: str = Field(..., description="Letter, or empty if not known")


class UpcomingRide(BaseModel):
    """A group ride that can be joined."""

    event_id: str
    starts_at: datetime
    signed_up: list[SignedUpRider] = Field(
        default_factory=list, exclude=True, description="Our riders, by name"
    )

    @property
    def url(self) -> str:
        """
        Get the ride's page on Zwift, where people sign up.

        Phones open this address in the Zwift Companion app. They do not open one
        with a country in it, such as zwift.com/uk/events.
        """
        return f"https://www.zwift.com/events/view/{self.event_id}"


class SignUps(BaseModel):
    """Which of our riders have signed up for the rides to come."""

    read_at: datetime
    all_read_at: datetime = Field(
        ..., description="When every ride was read, not only those starting soon"
    )
    rides: dict[str, dict[str, str]] = Field(
        default_factory=dict, description="Event ID -> rider ID -> category letter"
    )


class RideSchedule(BaseModel):
    """The rides to come for each stage, as last read from Zwift."""

    fetched_at: datetime
    rides: dict[str, list[UpcomingRide]] = Field(default_factory=dict)

    def add_sign_ups(self, sign_ups: SignUps, registry: RiderRegistry) -> None:
        """Add the names of our riders to each ride that they have signed up for."""
        names = {rider.zwiftpower_id: rider.name for rider in registry.riders}
        for ride in (ride for rides in self.rides.values() for ride in rides):
            riders = sign_ups.rides.get(ride.event_id, {})
            ride.signed_up = sorted(
                (
                    SignedUpRider(rider_id=i, name=names[i], category=category)
                    for i, category in riders.items()
                    if i in names
                ),
                key=lambda rider: rider.name.lower(),
            )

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
