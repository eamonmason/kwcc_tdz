"""Read the rides to come from Zwift's public events feed. It needs no login."""

import logging
from collections.abc import Iterable
from datetime import datetime

import httpx

from src.json_types import JsonObject
from src.models.rides import RideSchedule, UpcomingRide, is_ride_together
from src.models.tour import Course, Stage

logger = logging.getLogger(__name__)

EVENTS_URL = "https://us-or-rly101.zwift.com/api/public/events/upcoming"
# The most events that the feed gives in one answer
PAGE_SIZE = 200
MAX_PAGES = 5
TIMEOUT_SECONDS = 15.0


class ScheduleError(Exception):
    """The feed could not be read, or did not have what we expected."""


def open_client() -> httpx.Client:
    """Get a client for the feed."""
    return httpx.Client(timeout=TIMEOUT_SECONDS)


def _get_events(client: httpx.Client, tag: str) -> list[JsonObject]:
    """Get every event with a tag."""
    events: dict[str, JsonObject] = {}
    for page in range(MAX_PAGES):
        try:
            response = client.get(
                EVENTS_URL,
                params={"tags": tag, "limit": PAGE_SIZE, "start": page * PAGE_SIZE},
            )
            response.raise_for_status()
            found = response.json()
        except (httpx.HTTPError, ValueError) as e:
            raise ScheduleError(f"Could not read Zwift's events: {e!r}") from e
        if not isinstance(found, list):
            raise ScheduleError("Zwift's events are not a list")
        events.update({str(e["id"]): e for e in found if isinstance(e, dict)})
        if len(found) < PAGE_SIZE:
            break
    return list(events.values())


def _is_on_route(event: JsonObject, course: Course) -> bool:
    """Check that the category to choose is on the stage's route in this event."""
    return any(
        group["subgroupLabel"] == course.option_letter
        and course.zwift_route_id in (None, group["routeId"])
        for group in event["eventSubgroups"]
    )


def fetch_schedule(
    stages: Iterable[Stage], now: datetime
) -> tuple[RideSchedule, list[str]]:
    """
    Get the rides to come that count for each stage.

    Args:
        stages: Stages to look for
        now: Current time

    Returns:
        The schedule, and a problem for each stage with rides on the wrong route.
        Those rides are left out. Zwift has probably changed what the categories
        mean, so the results would be wrong too

    Raises:
        ScheduleError: If the feed could not be read, or has no events for the tour
    """
    events: dict[str, list[JsonObject]] = {}
    schedule = RideSchedule(fetched_at=now)
    problems = []

    with open_client() as client:
        for stage in stages:
            tag, course = stage.zwift_event_tag, stage.primary_course
            if not tag or not course:
                continue
            # 1a and 1b are in the same events
            if tag not in events:
                events[tag] = _get_events(client, tag)
            rides, wrong = [], 0
            for event in events[tag]:
                try:
                    event_id, name = str(event["id"]), str(event["name"])
                    starts_at = datetime.fromisoformat(event["eventStart"])
                    if not stage.start_datetime <= starts_at < stage.end_datetime:
                        continue
                    if not course.accepts_event(event_id, name):
                        continue
                    if not _is_on_route(event, course):
                        wrong += 1
                        continue
                except (KeyError, TypeError, ValueError) as e:
                    logger.warning(f"Could not read a Zwift event: {e!r}")
                    continue
                rides.append(
                    UpcomingRide(
                        event_id=event_id,
                        starts_at=starts_at,
                        ride_together=is_ride_together(name),
                    )
                )
            schedule.rides[stage.number] = sorted(rides, key=lambda r: r.starts_at)
            logger.info(f"Found {len(rides)} rides to come for Stage {stage.number}")
            if wrong:
                problems.append(
                    f"Stage {stage.number}: category {course.option_letter} is not "
                    f"{course.route} in {wrong} rides"
                )

    # A stage can have no rides left just before it closes, but its tag is also used
    # in the make-up week. With no events at all, the tags have probably changed
    if not any(events.values()):
        raise ScheduleError("Zwift has no events with this tour's tags")
    return schedule, problems
