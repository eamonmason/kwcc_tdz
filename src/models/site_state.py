"""What the website showed after the last run, to work out what has changed."""

from datetime import datetime

from pydantic import BaseModel, Field


class RiderState(BaseModel):
    """A rider's times and place in the GC."""

    race_group: str
    place: int | None = Field(default=None, description="None if not ranked")
    times: dict[str, int] = Field(
        default_factory=dict, description="Stage number -> stage time in seconds"
    )


class Change(BaseModel):
    """
    A new, corrected or removed time, or a stage that has closed.

    Names are not kept here, so a rider who is taken off the list is also taken
    out of the changes.
    """

    at: datetime
    stage: str
    rider_id: str | None = Field(default=None, description="None if a stage closed")
    race_group: str | None = None
    seconds: int | None = Field(default=None, description="None if it was removed")
    previous_seconds: int | None = None
    penalty_seconds: int = 0
    place: int | None = Field(default=None, description="None if not ranked")
    previous_place: int | None = None
    gained: int = Field(
        default=0, description="Places gained since an earlier stage, or lost"
    )
    gained_since: str | None = Field(default=None, description="The earlier stage")
    to_ride: list[str] = Field(
        default_factory=list, description="Stages to ride before being ranked"
    )
    shows_place: bool = Field(
        default=True,
        description="Off if a later change in the same run gives the rider's place",
    )


class SiteState(BaseModel):
    """What the website showed after the last run."""

    riders: dict[str, RiderState] = Field(default_factory=dict)
    closed_stages: list[str] = Field(default_factory=list)
    changes: list[Change] = Field(default_factory=list, description="Newest first")
    checked_at: datetime | None = Field(
        default=None, description="When ZwiftPower was last checked with no failure"
    )
