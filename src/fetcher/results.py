"""Fetch race results from ZwiftPower."""

import logging
import re
from datetime import datetime

from src.fetcher.client import ZwiftPowerClient
from src.models.result import RaceResult, parse_time
from src.models.rider import RiderRegistry
from src.models.tour import Course

logger = logging.getLogger(__name__)

# A longer time than this is a fault in the feed, such as milliseconds
MAX_RIDE_SECONDS = 24 * 60 * 60


def _first(value: object) -> object:
    """Get the value from a feed field, which can be a list of [value, flag]."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _number(value: object) -> float | None:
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
        seconds = _number(value)

    # The first check is also false for "not a number"
    if seconds is None or not seconds >= 1:
        return None
    if seconds > MAX_RIDE_SECONDS:
        logger.warning(f"Ignored a finish time that is too long: {value!r}")
        return None
    return int(seconds)


def fetch_event_results(
    client: ZwiftPowerClient,
    event_id: str,
    stage_number: str,
    rider_registry: RiderRegistry | None = None,
    event_timestamp: datetime | None = None,
    event_name: str | None = None,
    category_filter: str | None = None,
) -> list[RaceResult]:
    """
    Fetch race results for a ZwiftPower event.

    Args:
        client: ZwiftPower client
        event_id: ZwiftPower event ID
        stage_number: Stage number for the result
        rider_registry: Optional rider registry to filter results
        event_timestamp: Optional event start timestamp (for penalty calculation)
        event_name: Optional event name (for race detection)
        category_filter: Optional category filter (A, B, C, D, or E) to only include riders
                        who rode that route option

    Returns:
        List of race results
    """
    logger.info(f"Fetching results for event {event_id}")

    # Try JSON API first (more reliable if available)
    try:
        results = _fetch_results_json(
            client, event_id, stage_number, event_timestamp, event_name
        )
        if results:
            if category_filter:
                results = _filter_by_category(results, category_filter)
            if rider_registry:
                results = _filter_to_kwcc(results, rider_registry)
            return results
    except Exception as e:
        logger.debug(f"JSON API failed: {e}, falling back to HTML")

    # Fall back to HTML scraping
    results = _fetch_results_html(
        client, event_id, stage_number, event_timestamp, event_name
    )

    if category_filter:
        results = _filter_by_category(results, category_filter)
    if rider_registry:
        results = _filter_to_kwcc(results, rider_registry)

    return results


def _fetch_results_json(
    client: ZwiftPowerClient,
    event_id: str,
    stage_number: str,
    event_timestamp: datetime | None = None,
    event_name: str | None = None,
) -> list[RaceResult]:
    """Fetch results via ZwiftPower JSON API.

    Uses the client's get_event_results() method which fetches from
    the cached JSON endpoints (/cache3/results/{event_id}_view.json).

    Args:
        client: ZwiftPower client
        event_id: Event ID
        stage_number: Stage number
        event_timestamp: Event start timestamp (used for penalty calculation)
    """
    try:
        # Use client method which tries cache endpoint first
        entries = client.get_event_results(event_id)

        if not entries:
            logger.debug(f"No results returned for event {event_id}")
            return []

        results = []
        for index, entry in enumerate(entries, 1):
            try:
                rider_id = str(entry.get("zwid") or "")
                raw_time = parse_feed_time(entry.get("time", entry.get("t")))
                if not rider_id or raw_time is None:
                    continue

                # Scoring does not use these, so a bad value must not lose the time
                rider_name = entry.get("name") or entry.get("n") or ""
                position = int(
                    _number(entry.get("pos", entry.get("position"))) or index
                )
                heart_rate = _number(entry.get("avg_hr", entry.get("hr")))
                power = _number(entry.get("avg_power", entry.get("avg")))

                # Get category from multiple possible field names
                # ZwiftPower API uses different field names in different contexts.
                # Leave it empty if missing: the letter decides which route counts
                category = (
                    entry.get("category") or entry.get("cat") or entry.get("c") or ""
                )

                result = RaceResult(
                    rider_id=rider_id,
                    rider_name=rider_name,
                    stage_number=stage_number,
                    event_id=event_id,
                    event_name=event_name or "",
                    raw_time_seconds=raw_time,
                    finish_position=max(position, 1),
                    timestamp=event_timestamp,
                    category=category,
                    power_avg=power,
                    heart_rate_avg=int(heart_rate) if heart_rate else None,
                )
                results.append(result)

            except Exception as e:
                logger.warning(f"Could not read a result in event {event_id}: {e}")
                continue

        logger.info(f"Parsed {len(results)} results from JSON API for event {event_id}")
        return results

    except Exception as e:
        logger.debug(f"JSON fetch failed for event {event_id}: {e}")
        raise


def _fetch_results_html(
    client: ZwiftPowerClient,
    event_id: str,
    stage_number: str,
    event_timestamp: datetime | None = None,
    event_name: str | None = None,
) -> list[RaceResult]:
    """Fetch results via HTML scraping."""
    soup = client.get_html("/events.php", params={"zid": event_id})

    results = []

    # Find the results table
    results_table = soup.find("table", {"id": "table_event_results"})
    if not results_table:
        # Try alternative table ID
        results_table = soup.find("table", class_="table-striped")

    if not results_table:
        logger.warning(f"Could not find results table for event {event_id}")
        return results

    rows = results_table.find_all("tr")
    header_row = rows[0] if rows else None
    headers = []

    if header_row:
        headers = [th.get_text(strip=True).lower() for th in header_row.find_all("th")]

    for row in rows[1:]:
        try:
            cols = row.find_all("td")
            if len(cols) < 3:
                continue

            # Extract rider info from link
            rider_link = row.find("a", href=re.compile(r"profile\.php\?z="))
            if not rider_link:
                continue

            rider_id_match = re.search(r"z=(\d+)", str(rider_link["href"]))
            if not rider_id_match:
                continue

            rider_id = rider_id_match.group(1)
            rider_name = rider_link.get_text(strip=True)

            # Find position and time columns
            position = 0
            raw_time = 0

            for i, col in enumerate(cols):
                text = col.get_text(strip=True)
                header = headers[i] if i < len(headers) else ""

                if header in ("pos", "position", "#") or (i == 0 and text.isdigit()):
                    try:  # noqa: SIM105
                        position = int(text)
                    except ValueError:
                        pass

                if header == "time" or ":" in text:
                    try:  # noqa: SIM105
                        raw_time = parse_time(text)
                    except ValueError:
                        pass

            if raw_time == 0:
                continue

            result = RaceResult(
                rider_id=rider_id,
                rider_name=rider_name,
                stage_number=stage_number,
                event_id=event_id,
                event_name=event_name or "",
                raw_time_seconds=raw_time,
                finish_position=position or len(results) + 1,
                timestamp=event_timestamp,
                category="",  # Not shown in the HTML table
            )
            results.append(result)

        except Exception as e:
            logger.debug(f"Error parsing result row: {e}")
            continue

    logger.info(f"Parsed {len(results)} results from HTML")
    return results


def _filter_by_category(
    results: list[RaceResult],
    category: str,
) -> list[RaceResult]:
    """Filter results to only include riders who rode a specific route category."""
    filtered_results = []
    excluded_by_category: dict[str, list[str]] = {}  # category -> list of rider names

    for result in results:
        if result.category == category:
            filtered_results.append(result)
        else:
            cat = result.category or "unknown"
            if cat not in excluded_by_category:
                excluded_by_category[cat] = []
            excluded_by_category[cat].append(f"{result.rider_name} ({result.rider_id})")

    logger.info(
        f"Filtered to {len(filtered_results)} riders in category {category} "
        f"from {len(results)} total"
    )

    # Debug logging: Show category distribution of excluded riders
    if excluded_by_category:
        for cat, riders in sorted(excluded_by_category.items()):
            logger.info(
                f"  Excluded {len(riders)} riders with category '{cat}': "
                f"{', '.join(riders[:5])}{' ...' if len(riders) > 5 else ''}"
            )

    return filtered_results


def _filter_to_kwcc(
    results: list[RaceResult],
    rider_registry: RiderRegistry,
) -> list[RaceResult]:
    """Filter results to only include KWCC riders."""
    kwcc_results = []

    for result in results:
        rider = rider_registry.get_by_zwiftpower_id(result.rider_id)
        if rider:
            kwcc_results.append(result)

    logger.info(
        f"Filtered to {len(kwcc_results)} KWCC riders from {len(results)} total"
    )
    return kwcc_results


def fetch_stage_results(
    client: ZwiftPowerClient,
    event_ids: list[str],
    stage_number: str,
    rider_registry: RiderRegistry,
    event_timestamps: dict[str, datetime] | None = None,
    event_names: dict[str, str] | None = None,
    category_filter: str | None = None,
    course: Course | None = None,
) -> list[RaceResult]:
    """
    Fetch results from multiple events for a stage.

    Args:
        client: ZwiftPower client
        event_ids: List of event IDs for the stage
        stage_number: Stage number
        rider_registry: Rider registry for filtering
        event_timestamps: Optional dict mapping event_id to event start datetime
        event_names: Optional dict mapping event_id to event name (for race detection)
        category_filter: Optional route option (A, B, C, D, or E). Applied to
                        group rides, where the letter is the route. Not applied
                        to races, where it is the rider's ability.
        course: Optional course, used to skip races that cannot count for it.

    Returns:
        Combined list of all race results (may include multiple per rider).
        Best result selection should happen after penalties are applied.
    """
    # Debug logging: Log event names dict for race detection
    if event_names:
        race_event_names = {k: v for k, v in event_names.items() if "race" in v.lower()}
        logger.info(
            f"Event names dict has {len(event_names)} entries, "
            f"{len(race_event_names)} are race events"
        )
        for eid, name in list(race_event_names.items())[:10]:  # Log first 10
            logger.info(f"  Event name for race detection: {eid} -> {name}")
    else:
        logger.warning("Event names dict is None - race detection may not work!")

    all_results: list[RaceResult] = []

    for event_id in event_ids:
        try:
            # Get event timestamp for penalty calculation
            event_timestamp = None
            event_name = None
            if event_timestamps:
                event_timestamp = event_timestamps.get(event_id)
            if event_names:
                event_name = event_names.get(event_id)

            effective_category_filter = category_filter
            if course and course.is_race_event(event_id, event_name):
                if not course.accepts_event(event_id, event_name):
                    logger.debug(f"Skipping race {event_id}: {event_name}")
                    continue
                effective_category_filter = None

            results = fetch_event_results(
                client,
                event_id,
                stage_number,
                rider_registry,
                event_timestamp,
                event_name,
                effective_category_filter,
            )

            # Keep all results - best selection happens after penalties are applied
            all_results.extend(results)

        except Exception as e:
            logger.warning(f"Error fetching event {event_id}: {e}")
            continue

    logger.info(
        f"Fetched {len(all_results)} total results across {len(event_ids)} events"
    )
    return all_results
