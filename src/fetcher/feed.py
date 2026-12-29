"""Read the fields of a result in ZwiftPower's results feed."""

import logging
from collections.abc import Iterable

from src.json_types import JsonObject
from src.models.result import parse_time

logger = logging.getLogger(__name__)

# A longer time than this is a fault in the feed, such as milliseconds
MAX_RIDE_SECONDS = 24 * 60 * 60

CATEGORIES = ("A", "B", "C", "D", "E")


def _first(value: object) -> object:
    """Get the value from a feed field, which can be a list of [value, flag]."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def parse_feed_number(value: object) -> float | None:
    """Read a number, or return None if it is anything else."""
    value = _first(value)
    if not isinstance(value, (str, int, float)):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def parse_feed_time(value: object) -> int | None:
    """
    Read a finish time from the feed, in whole seconds.

    Part seconds are dropped, not rounded.

    Returns:
        The time, or None if there is no valid finish time (such as a DNF)
    """
    value = _first(value)
    if isinstance(value, str) and ":" in value:
        try:
            seconds: float | None = parse_time(value.split(".")[0])
        except ValueError:
            return None
    else:
        seconds = parse_feed_number(value)

    # The first check is also false for "not a number"
    if seconds is None or not seconds >= 1:
        return None
    if seconds > MAX_RIDE_SECONDS:
        logger.warning(f"Ignored a finish time that is too long: {value!r}")
        return None
    return int(seconds)


def get_rider_id(entry: JsonObject) -> str:
    """Get the rider's ZwiftPower ID, or an empty string if it is missing."""
    return str(entry.get("zwid") or "")


def get_finish_time(entry: JsonObject) -> int | None:
    """Get the finish time in seconds, or None if there is no valid one."""
    return parse_feed_time(entry.get("time", entry.get("t")))


def get_category(entry: JsonObject) -> str:
    """
    Get the category letter, which is the route in a group ride.

    It is empty if missing, because the letter decides which route counts.
    """
    return str(entry.get("category") or entry.get("cat") or entry.get("c") or "")


def has_usable_result(entries: Iterable[JsonObject]) -> bool:
    """
    Check that at least one result can be scored.

    If none can, the feed has probably changed format, so its results must not
    replace the ones already stored.
    """
    return any(
        get_rider_id(entry)
        and get_category(entry) in CATEGORIES
        and get_finish_time(entry) is not None
        for entry in entries
    )
