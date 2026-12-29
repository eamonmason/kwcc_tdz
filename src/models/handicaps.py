"""Handicap minutes for each group, which can change each season."""

from typing import Annotated

from pydantic import Field, RootModel, field_validator

HANDICAP_GROUPS = ("A1", "A2", "A3", "B1", "B2", "B3", "B4")

# The limit catches a file written in seconds
Minutes = Annotated[float, Field(ge=0, le=60, allow_inf_nan=False)]


class Handicaps(RootModel[dict[str, Minutes]]):
    """
    The minutes added to a rider's GC total, by handicap group.

    Every group must be given, so that a mistake cannot go unnoticed.
    """

    @field_validator("root")
    @classmethod
    def _every_group(cls, value: dict[str, float]) -> dict[str, float]:
        if set(value) != set(HANDICAP_GROUPS):
            raise ValueError(
                f"Give minutes for {', '.join(HANDICAP_GROUPS)} and nothing else"
            )
        return {group: value[group] for group in HANDICAP_GROUPS}

    def seconds(self, group: str | None) -> int:
        """Get a group's handicap in seconds, or 0 for a rider with no group."""
        return round(self.root[group] * 60) if group else 0


# Used for a season that has no handicaps.json
DEFAULT_HANDICAPS = Handicaps(
    {"A1": 10, "A2": 5, "A3": 0, "B1": 15, "B2": 10, "B3": 4, "B4": 0}
)
