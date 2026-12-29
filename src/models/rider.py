"""Rider data model with handicap calculations."""

import logging

from pydantic import BaseModel, Field, computed_field, field_validator

from src.models.tour import STAGE_ORDER

logger = logging.getLogger(__name__)

# Handicap times in seconds
HANDICAPS = {
    "A": {"A1": 600, "A2": 300, "A3": 0},  # 10 min, 5 min, 0 min
    "B": {"B1": 900, "B2": 600, "B3": 240, "B4": 0},  # 15 min, 10 min, 4 min, 0 min
}


class Rider(BaseModel):
    """A KWCC rider participating in Tour de Zwift."""

    name: str = Field(..., description="Rider's display name")
    zwiftpower_id: str = Field(..., description="ZwiftPower user ID")
    handicap_group: str | None = Field(
        default=None,
        description="Handicap group (A1-A3 or B1-B4, or None for uncategorized riders)",
    )
    handicap_from: dict[str, str] = Field(
        default_factory=dict,
        description="Later handicap groups, by the stage each one starts from",
    )
    zp_racing_score: int | None = Field(
        default=None, description="ZwiftPower Racing Score"
    )
    guest: bool = Field(
        default=False,
        description="Guest rider (non-club member, excluded from GC by default)",
    )
    gender: str | None = Field(
        default=None,
        pattern=r"^[MF]$",
        description="Rider gender: M (male) or F (female), None if not specified",
    )

    @field_validator("zwiftpower_id", mode="before")
    @classmethod
    def _id_as_text(cls, value: object) -> object:
        return str(value).strip() if isinstance(value, (int, str)) else value

    @field_validator("handicap_group", mode="before")
    @classmethod
    def _known_group(cls, value: object) -> str | None:
        """Treat an unknown group as none, so one mistake cannot stop a stage."""
        group = str(value or "").strip().upper()
        if not group:
            return None
        if group not in HANDICAPS.get(group[0], {}):
            logger.error(f"Unknown handicap group, rider not categorised: {value!r}")
            return None
        return group

    @field_validator("handicap_from", mode="before")
    @classmethod
    def _known_changes(cls, value: object) -> dict[str, str]:
        """Ignore a change that is not valid, so one mistake cannot stop a stage."""
        changes: dict[str, str] = {}
        for key, new in value.items() if isinstance(value, dict) else ():
            stage, group = str(key).strip().lower(), cls._known_group(new)
            if stage in STAGE_ORDER and group:
                changes[stage] = group
            else:
                logger.error(f"Handicap change ignored: {new!r} from stage {key!r}")
        return changes

    def as_of(self, stage: str) -> "Rider":
        """Get the rider with the handicap group they have for a stage."""
        if not self.handicap_from or stage not in STAGE_ORDER:
            return self
        reached = STAGE_ORDER[: STAGE_ORDER.index(stage) + 1]
        started = [s for s in reached if s in self.handicap_from]
        if not started:
            return self
        group = self.handicap_from[started[-1]]
        return self.model_copy(update={"handicap_group": group})

    @computed_field
    @property
    def race_group(self) -> str | None:
        """Extract race group (A or B) from handicap group."""
        if self.handicap_group is None:
            return None
        return self.handicap_group[0]

    @computed_field
    @property
    def handicap_seconds(self) -> int:
        """Get handicap time in seconds based on group."""
        if self.handicap_group is None:
            return 0
        return HANDICAPS[self.handicap_group[0]][self.handicap_group]

    @computed_field
    @property
    def handicap_display(self) -> str:
        """Human-readable handicap time."""
        if self.handicap_group is None:
            return "uncategorized"
        minutes = self.handicap_seconds // 60
        if minutes == 0:
            return "scratch"
        return f"+{minutes} min"


class RiderRegistry(BaseModel):
    """Collection of all registered riders."""

    riders: list[Rider] = Field(default_factory=list)

    def as_of(self, stage: str) -> "RiderRegistry":
        """Get the riders with the handicap groups they have for a stage."""
        return RiderRegistry(riders=[r.as_of(stage) for r in self.riders])

    def get_by_zwiftpower_id(self, zp_id: str) -> Rider | None:
        """Find a rider by their ZwiftPower ID."""
        for rider in self.riders:
            if rider.zwiftpower_id == zp_id:
                return rider
        return None

    def get_by_name(self, name: str) -> Rider | None:
        """Find a rider by name (case-insensitive partial match)."""
        name_lower = name.lower()
        for rider in self.riders:
            if name_lower in rider.name.lower():
                return rider
        return None

    def get_group_riders(self, race_group: str) -> list[Rider]:
        """Get all riders in a race group (A or B)."""
        return [r for r in self.riders if r.race_group == race_group.upper()]

    @property
    def group_a_riders(self) -> list[Rider]:
        """All Group A riders."""
        return self.get_group_riders("A")

    @property
    def group_b_riders(self) -> list[Rider]:
        """All Group B riders."""
        return self.get_group_riders("B")

    def get_non_guest_riders(self) -> list[Rider]:
        """Get all non-guest (club member) riders."""
        return [r for r in self.riders if not r.guest]

    def get_guest_riders(self) -> list[Rider]:
        """Get all guest riders."""
        return [r for r in self.riders if r.guest]

    def get_women_riders(self) -> list[Rider]:
        """Get all women riders."""
        return [r for r in self.riders if r.gender == "F"]

    def get_men_riders(self) -> list[Rider]:
        """Get all men riders."""
        return [r for r in self.riders if r.gender == "M"]
