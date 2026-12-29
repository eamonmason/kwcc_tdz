"""Tour de Zwift stage configuration."""

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta

from pydantic import BaseModel, Field, computed_field

from src.models.penalty import PenaltyEvent

# Keep fetching a stage for this long after it closes, so that results from its
# last events are not lost
CAPTURE_GRACE = timedelta(hours=24)


class Course(BaseModel):
    """A course within a Tour de Zwift stage."""

    route: str = Field(..., description="Route name")
    distance_km: float = Field(..., gt=0)
    elevation_m: int = Field(..., ge=0)
    option_letter: str = Field(
        default="C",
        pattern="^[A-E]$",
        description="Event option letter (A, B, C, D, or E)",
    )
    zwift_route_id: int | None = Field(
        default=None,
        description="Zwift's number for the route, to check that the letter is right",
    )
    zwiftinsider_url: str | None = Field(
        default=None, description="Link to Zwiftinsider route description"
    )
    zwiftpower_search_url: str | None = Field(
        default=None, description="Link to ZwiftPower upcoming events for this route"
    )
    event_ids: list[str] = Field(
        default_factory=list, description="ZwiftPower event IDs for this course"
    )
    penalty_events: list[PenaltyEvent] = Field(
        default_factory=list, description="Penalty events specific to this course"
    )
    allow_race_events: bool = Field(
        default=False,
        description="Whether Race events are allowed (vs Group Rides only). "
        "If False, race results will be excluded entirely.",
    )
    race_event_penalty_seconds: int = Field(
        default=60,
        ge=0,
        description="Penalty in seconds to apply for riding a Race event "
        "(when allow_race_events=True). Default is 60s (1 minute).",
    )
    event_names: dict[str, str] = Field(
        default_factory=dict,
        description="Optional mapping of event_id -> event_name for race detection",
    )

    race_name_filter: str | None = Field(
        default=None,
        description="Text a Race event's name must contain to be on this course, "
        "for example 'race (short)'. Case insensitive.",
    )

    @property
    def has_penalties(self) -> bool:
        """Check if this course has any penalty events."""
        return len(self.penalty_events) > 0

    def is_race_event(self, event_id: str, event_name: str | None = None) -> bool:
        """
        Determine if an event is a Race (vs Ride).

        Races have "race", "races" or "racing" in their name (case insensitive).
        Group Rides are on the hour and are the intended events.

        Args:
            event_id: ZwiftPower event ID
            event_name: Optional event name for detection

        Returns:
            True if event is a Race, False if it's a Ride
        """
        # Use provided event_name or look up from stored names
        name = event_name or self.event_names.get(event_id, "")

        if not name:
            return False

        # Use word boundary regex to match whole words only
        # This automatically excludes "trace", "brace", etc.
        # \b = word boundary, re.IGNORECASE = case insensitive
        return bool(re.search(r"\brac(e|es|ing)\b", name, re.IGNORECASE))

    def is_ride_together(self, event_id: str, event_name: str | None = None) -> bool:
        """
        Check whether an event is a "Ride Together".

        Zwift keeps everyone in one bunch in these, whatever pace they ride, so
        the times say nothing about the rider.
        """
        name = event_name or self.event_names.get(event_id, "")
        return bool(re.search(r"\bride\s+together\b", name, re.IGNORECASE))

    def accepts_event(self, event_id: str, event_name: str | None = None) -> bool:
        """
        Check whether results from an event can count for this course.

        Group rides can, but not a "Ride Together". Races use category letters for
        ability, not route, so a race counts only if its name shows it is on this
        course.
        """
        if self.is_ride_together(event_id, event_name):
            return False
        if not self.is_race_event(event_id, event_name):
            return True
        if not self.allow_race_events:
            return False
        name = event_name or self.event_names.get(event_id, "")
        return (self.race_name_filter or "").lower() in name.lower()

    def get_race_penalty(self, event_id: str, event_name: str | None = None) -> int:
        """
        Get penalty for a race event.

        Args:
            event_id: ZwiftPower event ID
            event_name: Optional event name

        Returns:
            Penalty in seconds (0 if not a race or races not allowed)
        """
        if not self.is_race_event(event_id, event_name):
            return 0

        if self.allow_race_events:
            return self.race_event_penalty_seconds

        # Races not allowed - return 0 here, but result should be excluded
        return 0

    def should_exclude_result(
        self, event_id: str, event_name: str | None = None
    ) -> bool:
        """
        Determine if a result should be excluded entirely.

        Args:
            event_id: ZwiftPower event ID
            event_name: Optional event name

        Returns:
            True if result should be excluded
        """
        if self.is_ride_together(event_id, event_name):
            return True
        # Exclude race events when they're not allowed
        return self.is_race_event(event_id, event_name) and not self.allow_race_events


class Stage(BaseModel):
    """Tour de Zwift stage configuration."""

    number: str = Field(
        ...,
        pattern=r"^[1-6](\.[12]|[ab])?$",
        description="Stage number (e.g., '1', '3.1', '3.2')",
    )
    name: str = Field(..., description="World/location name")
    courses: list[Course] = Field(
        default_factory=list, description="List of courses for this stage"
    )
    # Use datetime for precise stage boundaries (events start/end at specific times)
    start_datetime: datetime = Field(..., description="First event start time (UTC)")
    end_datetime: datetime = Field(
        ..., description="When the stage closes (UTC). A ride starting then is too late"
    )
    # Event name patterns for discovery (e.g., ["stage 3"] for both 3.1 and 3.2)
    event_search_patterns: list[str] = Field(
        default_factory=list,
        description="Patterns to match in event names for discovery",
    )
    zwift_event_tag: str | None = Field(
        default=None, description="Zwift's tag for the group rides of this stage"
    )

    # Legacy fields for backwards compatibility (single-course stages)
    route: str | None = Field(default=None, description="Route name (deprecated)")
    distance_km: float | None = Field(default=None, description="(deprecated)")
    elevation_m: int | None = Field(default=None, description="(deprecated)")
    event_ids: list[str] = Field(
        default_factory=list, description="ZwiftPower event IDs (deprecated)"
    )

    @property
    def is_active(self) -> bool:
        """Check if stage is currently active."""
        now = datetime.now(UTC)
        return self.start_datetime <= now < self.end_datetime

    @property
    def is_complete(self) -> bool:
        """Check if stage has ended."""
        now = datetime.now(UTC)
        return now >= self.end_datetime

    @property
    def is_final(self) -> bool:
        """Check if the stage has closed and its last results are captured."""
        return datetime.now(UTC) > self.end_datetime + CAPTURE_GRACE

    @property
    def is_upcoming(self) -> bool:
        """Check if stage hasn't started yet."""
        now = datetime.now(UTC)
        return now < self.start_datetime

    @property
    def start_date(self) -> date:
        """Get start date (for display/backwards compatibility)."""
        return self.start_datetime.date()

    @property
    def end_date(self) -> date:
        """Get end date (for display/backwards compatibility)."""
        return self.end_datetime.date()

    @property
    def primary_course(self) -> Course | None:
        """Get the primary (first) course for this stage."""
        if self.courses:
            return self.courses[0]
        # Legacy fallback
        if self.route:
            return Course(
                route=self.route,
                distance_km=self.distance_km or 0,
                elevation_m=self.elevation_m or 0,
                event_ids=self.event_ids,
            )
        return None

    @property
    def all_event_ids(self) -> list[str]:
        """Get all event IDs across all courses."""
        ids = []
        for course in self.courses:
            ids.extend(course.event_ids)
        # Include legacy event_ids
        ids.extend(self.event_ids)
        return ids

    @property
    def is_multi_course(self) -> bool:
        """Check if this stage has multiple courses."""
        return len(self.courses) > 1

    @property
    def display_route(self) -> str:
        """Get display route name (primary course or legacy)."""
        if self.courses:
            return self.courses[0].route
        return self.route or ""

    @property
    def display_distance_km(self) -> float:
        """Get display distance (primary course or legacy)."""
        if self.courses:
            return self.courses[0].distance_km
        return self.distance_km or 0

    @property
    def display_elevation_m(self) -> int:
        """Get display elevation (primary course or legacy)."""
        if self.courses:
            return self.courses[0].elevation_m
        return self.elevation_m or 0

    def is_selected_by(self, number: str) -> bool:
        """Check a stage number, where "1" means every part of stage 1."""
        return number in (self.number, self.number[0])

    def get_configured_events(
        self, event_ids: Mapping[str, Sequence[str | int]]
    ) -> list[str]:
        """
        Get this stage's event IDs from event_ids.json.

        Stages such as 1a and 1b can share one list, under "1". IDs can be written
        with or without quotes.
        """
        found = event_ids.get(self.number) or event_ids.get(self.number[0]) or []
        return [str(event_id) for event_id in found]

    def get_course_for_event(self, event_id: str) -> Course | None:
        """Find which course an event_id belongs to."""
        for course in self.courses:
            if event_id in course.event_ids:
                return course
        return None

    def get_penalty_events_for_event(self, event_id: str) -> list[PenaltyEvent]:
        """Get penalty events for a specific event_id's course."""
        course = self.get_course_for_event(event_id)
        if course:
            return course.penalty_events
        # Fallback to primary course penalties if event not found
        if self.courses:
            return self.courses[0].penalty_events
        return []

    def get_race_penalty(self, event_id: str, event_name: str | None = None) -> int:
        """
        Get race event penalty for a specific event.

        Args:
            event_id: ZwiftPower event ID
            event_name: Optional event name

        Returns:
            Penalty in seconds (0 if not a race or races not allowed)
        """
        course = self.get_course_for_event(event_id)
        if course:
            return course.get_race_penalty(event_id, event_name)
        # Fallback to primary course
        if self.courses:
            return self.courses[0].get_race_penalty(event_id, event_name)
        return 0

    def should_exclude_result(
        self, event_id: str, event_name: str | None = None
    ) -> bool:
        """
        Determine if a result should be excluded entirely.

        Args:
            event_id: ZwiftPower event ID
            event_name: Optional event name

        Returns:
            True if result should be excluded
        """
        course = self.get_course_for_event(event_id)
        if course:
            return course.should_exclude_result(event_id, event_name)
        # Fallback to primary course
        if self.courses:
            return self.courses[0].should_exclude_result(event_id, event_name)
        return False


# Default penalty events for Monday 5pm and 6pm UTC
DEFAULT_COURSE_PENALTY_EVENTS: list[PenaltyEvent] = [
    PenaltyEvent(
        event_time_utc=time(17, 0),  # 5pm UTC
        day_of_week=0,  # Monday
        penalty_seconds=60,  # 1 minute
        description="Monday 5pm UTC - 1 min penalty",
    ),
    PenaltyEvent(
        event_time_utc=time(18, 0),  # 6pm UTC
        day_of_week=0,  # Monday
        penalty_seconds=60,  # 1 minute
        description="Monday 6pm UTC - 1 min penalty",
    ),
]


# Stage order and total stages constants
STAGE_ORDER: list[str] = ["1a", "1b", "2", "3", "4", "5", "6"]
TOTAL_STAGES: int = 7


def _stage_2027(
    number: str,
    world: str,
    route: str,
    zwiftinsider_slug: str,
    distance_km: float,
    elevation_m: int,
    option_letter: str,
    zwift_route_id: int,
    opens: date,
) -> Stage:
    """Build a 2027 stage, open from 16:00 UTC on a Monday for one week."""
    zwift_stage = number[0]
    start = datetime.combine(opens, time(16, 0), tzinfo=UTC)
    return Stage(
        number=number,
        name=world,
        courses=[
            Course(
                route=route,
                distance_km=distance_km,
                elevation_m=elevation_m,
                option_letter=option_letter,
                zwift_route_id=zwift_route_id,
                zwiftinsider_url=f"https://zwiftinsider.com/route/{zwiftinsider_slug}/",
                zwiftpower_search_url=(
                    "https://zwiftpower.com/events.php"
                    f"?search=tour+de+zwift+stage+{zwift_stage}"
                ),
                penalty_events=DEFAULT_COURSE_PENALTY_EVENTS,
            )
        ],
        start_datetime=start,
        end_datetime=start + timedelta(days=7),
        event_search_patterns=[f"stage {zwift_stage}"],
        zwift_event_tag=f"tourdezwift2027ridestage{zwift_stage}",
    )


# Tour de Zwift 2027 stage configuration
# In group rides the category letter is the route: A long, B standard, C short.
# Stages 1a and 1b are different routes in the same Zwift stage.
# Races and Ride Together events do not count for any stage.
TOUR_STAGES: list[Stage] = [
    _stage_2027(
        "1a",
        "Watopia",
        "Figure 8",
        "figure-8",
        30.2,
        254,
        "B",
        3382019812,
        date(2027, 1, 4),
    ),
    _stage_2027(
        "1b",
        "Watopia",
        "Tempus Fugit",
        "tempus-fugit",
        19.7,
        34,
        "C",
        2128890027,
        date(2027, 1, 4),
    ),
    _stage_2027(
        "2",
        "Richmond",
        "Libby Hill After Party",
        "libby-hill-after-party",
        33.1,
        161,
        "B",
        54700404,
        date(2027, 1, 11),
    ),
    _stage_2027(
        "3",
        "Makuri Islands",
        "Turf N Surf",
        "turf-n-surf",
        24.7,
        196,
        "C",
        4258943387,
        date(2027, 1, 18),
    ),
    _stage_2027(
        "4",
        "Watopia",
        "Climber's Gambit",
        "climbers-gambit",
        27.8,
        670,
        "B",
        3023359358,
        date(2027, 1, 25),
    ),
    _stage_2027(
        "5", "France", "R.G.V.", "rgv", 24.9, 133, "C", 1776635757, date(2027, 2, 1)
    ),
    _stage_2027(
        "6",
        "Watopia",
        "Three Little Sisters",
        "three-little-sisters",
        38.4,
        437,
        "A",
        2627606248,
        date(2027, 2, 8),
    ),
]


class TourConfig(BaseModel):
    """Tour de Zwift configuration."""

    tour_id: str = Field(default="tdz-2027", description="Unique tour identifier")
    year: int = Field(default=2027, ge=2020, description="Tour year")
    name: str = Field(default="Tour de Zwift 2027")
    stages: list[Stage] = Field(default_factory=lambda: TOUR_STAGES.copy())
    makeup_week_start: date = Field(default=date(2027, 2, 15))
    makeup_week_end: date = Field(default=date(2027, 2, 21))
    is_archived: bool = Field(default=False, description="Whether tour is archived")

    @computed_field
    @property
    def results_prefix(self) -> str:
        """S3 prefix for tour results storage."""
        return f"results/{self.tour_id}"

    @computed_field
    @property
    def config_prefix(self) -> str:
        """S3 prefix for tour config storage."""
        return f"config/{self.tour_id}"

    def get_stage(self, number: str) -> Stage | None:
        """Get stage by number (e.g., '1', '3.1', '3.2')."""
        for stage in self.stages:
            if stage.number == number:
                return stage
        return None

    def get_adjacent_stages(self, stage_number: str) -> tuple[str | None, str | None]:
        """Get previous and next stage numbers for navigation."""
        try:
            idx = STAGE_ORDER.index(stage_number)
            prev_stage = STAGE_ORDER[idx - 1] if idx > 0 else None
            next_stage = STAGE_ORDER[idx + 1] if idx < len(STAGE_ORDER) - 1 else None
            return prev_stage, next_stage
        except ValueError:
            return None, None

    @property
    def current_stage(self) -> Stage | None:
        """Get the currently active stage (last one if multiple are concurrent)."""
        active = self.current_stages
        return active[-1] if active else None

    @property
    def current_stages(self) -> list[Stage]:
        """Get all currently active stages (for concurrent stages like 3.1 and 3.2)."""
        return [s for s in self.stages if s.is_active]

    @property
    def capture_stages(self) -> list[Stage]:
        """Get stages to fetch: active ones, and those that have just closed."""
        now = datetime.now(UTC)
        return [
            s
            for s in self.stages
            if s.start_datetime <= now <= s.end_datetime + CAPTURE_GRACE
        ]

    @property
    def is_final(self) -> bool:
        """Check if every stage has closed and its last results are captured."""
        return all(s.is_final for s in self.stages)

    @property
    def completed_stages(self) -> list[Stage]:
        """Get all completed stages."""
        return [s for s in self.stages if s.is_complete]

    @property
    def upcoming_stages(self) -> list[Stage]:
        """Get all upcoming stages."""
        return [s for s in self.stages if s.is_upcoming]

    @property
    def is_makeup_week(self) -> bool:
        """Check if we're in makeup week."""
        today = date.today()
        return self.makeup_week_start <= today <= self.makeup_week_end

    @property
    def is_current(self) -> bool:
        """Check if this tour is the current one (not archived and has active/upcoming stages)."""
        if self.is_archived:
            return False
        return bool(self.current_stage or self.upcoming_stages)


class TourRegistry(BaseModel):
    """Registry of all tours (past and present)."""

    tours: list[TourConfig] = Field(default_factory=list)
    default_tour_id: str | None = Field(
        default=None, description="Default tour to display"
    )

    def get_tour(self, tour_id: str) -> TourConfig | None:
        """Get tour by ID."""
        for tour in self.tours:
            if tour.tour_id == tour_id:
                return tour
        return None

    def get_tour_by_year(self, year: int) -> TourConfig | None:
        """Get tour by year."""
        for tour in self.tours:
            if tour.year == year:
                return tour
        return None

    @property
    def current_tour(self) -> TourConfig | None:
        """Get the current active tour."""
        for tour in self.tours:
            if tour.is_current:
                return tour
        return None

    @property
    def archived_tours(self) -> list[TourConfig]:
        """Get all archived tours."""
        return [t for t in self.tours if t.is_archived]

    @property
    def available_years(self) -> list[int]:
        """Get list of available tour years."""
        return sorted([t.year for t in self.tours], reverse=True)

    def add_tour(self, tour: TourConfig) -> None:
        """Add a tour to the registry."""
        # Remove existing tour with same ID if present
        self.tours = [t for t in self.tours if t.tour_id != tour.tour_id]
        self.tours.append(tour)
        # Sort by year (newest first)
        self.tours.sort(key=lambda t: t.year, reverse=True)


# Default registry with TdZ 2027
DEFAULT_TOUR_REGISTRY = TourRegistry(
    tours=[TourConfig()],
    default_tour_id="tdz-2027",
)
