"""Read who has signed up for the rides to come, from ZwiftPower."""

import logging
import time
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from src.fetcher.client import ZwiftPowerClient
from src.fetcher.exceptions import ZwiftPowerError
from src.fetcher.feed import get_rider_id, parse_feed_number
from src.json_types import JsonObject
from src.models.rides import SignUps, UpcomingRide

logger = logging.getLogger(__name__)

# People sign up most just before a ride, so those are read more often than the rest
SOON = timedelta(hours=12)
SOON_INTERVAL = timedelta(minutes=10)
ALL_INTERVAL = timedelta(hours=1)
# ZwiftPower has no list for a ride until some days before it. After this many rides
# in a row with no list, the later ones will not have one either
MISSING_IN_A_ROW = 3
# Sign-ups are read in the same run as results, so must not hold up the next one
MAX_SECONDS = 60.0


def _get_category(entry: JsonObject) -> str:
    """Get the category letter. ZwiftPower gives its number: 1 is A, and 5 is E."""
    number = parse_feed_number(entry.get("label"))
    return " ABCDE"[int(number)] if number in (1, 2, 3, 4, 5) else ""


def choose_rides(
    rides: Iterable[UpcomingRide],
    stored: SignUps | None,
    now: datetime,
    scheduled: bool = False,
) -> tuple[list[UpcomingRide], bool]:
    """
    Choose which rides to read now, soonest first.

    Returns:
        The rides, and whether they are all the rides to come
    """
    # 1a and 1b are in the same rides
    to_come = sorted(
        {r.event_id: r for r in rides if r.starts_at > now}.values(),
        key=lambda r: r.starts_at,
    )
    if not scheduled or not stored or now - stored.all_read_at >= ALL_INTERVAL:
        return to_come, True
    if now - stored.read_at >= SOON_INTERVAL:
        return [r for r in to_come if r.starts_at <= now + SOON], False
    return [], False


def fetch_sign_ups(
    client: ZwiftPowerClient,
    rides: Sequence[UpcomingRide],
    is_all: bool,
    rider_ids: set[str],
    stored: SignUps | None,
    now: datetime,
) -> SignUps:
    """
    Read which of our riders have signed up for some rides.

    A ride that could not be read keeps what was found last time.

    Args:
        client: ZwiftPower client that has signed in
        rides: Rides to read, soonest first
        is_all: Whether they are all the rides to come
        rider_ids: ZwiftPower IDs of our riders. Nobody else is kept
        stored: What was found last time, if anything
        now: Current time
    """
    found = dict(stored.rides) if stored else {}
    if is_all:
        # Forget the rides that have started
        to_come = {ride.event_id for ride in rides}
        found = {i: riders for i, riders in found.items() if i in to_come}
    stop_at = time.monotonic() + MAX_SECONDS
    missing = read = 0
    for ride in rides:
        if missing == MISSING_IN_A_ROW:
            break
        if time.monotonic() > stop_at:
            logger.warning(f"Ran out of time after reading sign-ups for {read} rides")
            break
        try:
            entries = client.get_sign_ups(ride.event_id)
        except ZwiftPowerError as e:
            logger.warning(f"Could not read sign-ups for {ride.event_id}: {e}")
            break
        if entries is None:
            missing += 1
            continue
        missing = 0
        read += 1
        found[ride.event_id] = {
            rider_id: _get_category(entry)
            for entry in entries
            if (rider_id := get_rider_id(entry)) in rider_ids
        }
    logger.info(f"Read sign-ups for {read} rides")
    return SignUps(
        read_at=now,
        all_read_at=now if is_all or not stored else stored.all_read_at,
        rides={event_id: riders for event_id, riders in found.items() if riders},
    )
