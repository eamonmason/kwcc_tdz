"""Lambda handler for fetching ZwiftPower results."""

import json
import logging
import os
from datetime import UTC, datetime, timedelta

import boto3

from src.config import get_tour_config
from src.credentials import get_zwiftpower_credentials
from src.fetcher import ZwiftPowerClient, fetch_stage_results
from src.fetcher.events import (
    find_tdz_race_events_with_timestamps,
    get_event_details,
    search_events_api,
)
from src.fetcher.exceptions import ZwiftPowerEventNotFoundError
from src.fetcher.schedule import fetch_schedule
from src.fetcher.sign_ups import choose_rides, fetch_sign_ups
from src.json_types import JsonObject
from src.models import DEFAULT_PENALTY_CONFIG, RiderRegistry, StageResult
from src.models.penalty import as_utc
from src.models.rides import RideTimes, summarise_rides
from src.models.tour import Stage, TourConfig
from src.persistence import (
    EventResultsCache,
    RawEventStore,
    load_ride_schedule,
    load_rider_registry,
    load_sign_ups,
    put_if_changed,
    ride_schedule_key,
    run_lock,
    sign_ups_key,
    stage_rides_key,
)
from src.processor import process_stage_results

# Most event names to look up in one run, as each needs a page request
MAX_NAME_LOOKUPS = 50
# ZwiftPower makes its 7-day event list about once an hour, so scheduled runs read
# it only in the first few minutes of each hour. The rest use the live list
FULL_LIST_MINUTES = 3
# Zwift rarely changes the rides to come, so scheduled runs read them once an hour
SCHEDULE_INTERVAL = timedelta(hours=1)
# A copy this old may be missing rides, so someone must look at it
SCHEDULE_TOO_OLD = timedelta(days=1)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# AWS clients
s3_client = boto3.client("s3")
lambda_client = boto3.client("lambda")


def load_event_ids_from_s3(bucket: str, key: str) -> dict[str, list[str | int]]:
    """Load manually configured event IDs for a tour from S3."""
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
        data = json.loads(response["Body"].read().decode("utf-8"))
        # Keep keys as strings (stage numbers like '1', '3.1', '3.2')
        return {str(k): v for k, v in data.items()}
    except s3_client.exceptions.NoSuchKey:
        logger.info(f"No configured event IDs, using discovery: s3://{bucket}/{key}")
        return {}


def load_event_timestamps_from_s3(bucket: str, key: str) -> dict[str, datetime]:
    """Load event timestamps from S3 for penalty calculation."""
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
        data = json.loads(response["Body"].read().decode("utf-8"))
        # Convert string timestamps to datetime objects
        return {k: as_utc(datetime.fromisoformat(v)) for k, v in data.items()}
    except s3_client.exceptions.NoSuchKey:
        logger.warning(f"Event timestamps file not found: s3://{bucket}/{key}")
        return {}


def save_results_to_s3(
    bucket: str,
    stage: str,
    group: str,
    results: list[StageResult],
    tour_id: str,
) -> None:
    """Save stage results to S3."""
    key = f"results/{tour_id}/stage_{stage}_group_{group}.json"
    data = [r.model_dump(mode="json") for r in results]

    content = json.dumps(data, indent=2, default=str)
    if put_if_changed(s3_client, bucket, key, content):
        logger.info(f"Saved {len(results)} results to s3://{bucket}/{key}")


def invoke_processor_lambda(checked_at: datetime | None) -> None:
    """
    Invoke the results processor Lambda to generate the website.

    Args:
        checked_at: When ZwiftPower was checked, or None if that failed. The
            website shows this, so that nobody trusts results that are out of date
    """
    processor_arn = os.environ.get("PROCESSOR_LAMBDA_ARN", "")
    if not processor_arn:
        logger.warning(
            "PROCESSOR_LAMBDA_ARN not configured, skipping processor invocation"
        )
        return

    try:
        response = lambda_client.invoke(
            FunctionName=processor_arn,
            InvocationType="Event",  # Async invocation
            Payload=json.dumps(
                {
                    "source": "data_fetcher",
                    "checked_at": checked_at.isoformat() if checked_at else None,
                }
            ),
        )
        logger.info(f"Invoked processor Lambda, status: {response['StatusCode']}")
    except Exception as e:
        logger.error(f"Failed to invoke processor Lambda: {e}")
        raise


def find_stage_event_ids(
    client: ZwiftPowerClient,
    stage: Stage,
    event_ids: dict[str, list[str | int]],
    all_events: dict[str, JsonObject],
) -> list[str]:
    """Get the events for a stage: the configured ones, or else discovered ones."""
    configured = stage.get_configured_events(event_ids)
    if configured:
        return configured

    events_list = [
        {
            "id": event_id,
            "name": event_data.get("name", ""),
            "timestamp": event_data.get("timestamp", 0),
        }
        for event_id, event_data in all_events.items()
    ]
    try:
        found = find_tdz_race_events_with_timestamps(
            client,
            stage.number,
            stage.display_route,
            stage.start_datetime,
            stage.end_datetime,
            preloaded_events=events_list,
            event_search_patterns=stage.event_search_patterns,
        )
    except ZwiftPowerEventNotFoundError:
        # Expected until the first event of a stage has finished
        logger.info(f"No events with results yet for Stage {stage.number}")
        return []
    return [event_id for event_id, _ in found]


def fetch_missing_event_names(
    client: ZwiftPowerClient, stage_event_ids: list[str], event_names: dict[str, str]
) -> None:
    """Look up names that discovery did not provide, for race detection."""
    missing = [eid for eid in stage_event_ids if not event_names.get(eid)]
    for event_id in missing[:MAX_NAME_LOOKUPS]:
        try:
            event_names[event_id] = get_event_details(client, event_id)["title"]
        except Exception as e:
            logger.warning(f"Failed to fetch name of event {event_id}: {e}")


def process_single_stage(
    client: ZwiftPowerClient,
    stage: Stage,
    data_bucket: str,
    tour_id: str,
    event_ids: dict[str, list[str | int]],
    event_timestamps: dict[str, datetime],
    event_names: dict[str, str],
    all_events: dict[str, JsonObject],
    rider_registry: RiderRegistry,
) -> int:
    """
    Find a stage's events, fetch their results and save the outcome to S3.

    Args:
        client: ZwiftPower client
        stage: Stage to process
        data_bucket: S3 bucket for data storage
        tour_id: Tour the stage belongs to
        event_ids: Configured event IDs by stage number
        event_timestamps: Event start times by event ID
        event_names: Event names by event ID (missing names are added)
        all_events: All events discovered for this tour
        rider_registry: Registered riders

    Returns:
        Number of results found for registered riders
    """
    logger.info(f"Processing Stage {stage.number}: {stage.name}")

    stage_event_ids = find_stage_event_ids(client, stage, event_ids, all_events)
    if not stage_event_ids:
        return 0

    fetch_missing_event_names(client, stage_event_ids, event_names)

    for event_id in stage_event_ids:
        if event_id not in event_timestamps:
            logger.warning(f"No start time for event {event_id}: no penalty applied")

    failures_before = client.results_failed
    ride_times: list[RideTimes] = []
    course = stage.primary_course
    race_results = fetch_stage_results(
        client,
        stage_event_ids,
        stage.number,
        rider_registry,
        event_timestamps,
        event_names,
        course.option_letter if course else None,
        course=course,
        ride_times=ride_times,
    )
    logger.info(f"Fetched {len(race_results)} results for Stage {stage.number}")
    rides = summarise_rides(ride_times)
    if rides:
        put_if_changed(
            s3_client,
            data_bucket,
            stage_rides_key(tour_id, stage.number),
            rides.model_dump_json(),
        )

    # With no results, only clear the stored ones if that is really the answer
    if not race_results and (
        not rider_registry.riders or client.results_failed > failures_before
    ):
        return 0

    group_a, group_b, uncategorized = process_stage_results(
        race_results,
        rider_registry,
        stage.number,
        is_provisional=not stage.is_final,
        penalty_config=DEFAULT_PENALTY_CONFIG,
        stage=stage,
    )

    # Save every group, even if empty, so that a rider who changes group does
    # not also stay in their old one
    for group, results in (
        ("A", group_a),
        ("B", group_b),
        ("uncategorized", uncategorized),
    ):
        save_results_to_s3(data_bucket, stage.number, group, results, tour_id)

    return len(race_results)


def select_stages(tour_config: TourConfig, override: str | int | None) -> list[Stage]:
    """
    Choose the stages to process.

    Args:
        tour_config: Tour configuration
        override: A stage number, "all" for every stage that has started, or
            None for the stages open now or closed in the last day

    Raises:
        ValueError: If the override is not a stage in this tour
    """
    if not override:
        return tour_config.capture_stages
    if override == "all":
        return [s for s in tour_config.stages if not s.is_upcoming]
    stage = tour_config.get_stage(str(override))
    if not stage:
        raise ValueError(f"Invalid stage: {override}")
    return [stage]


def refresh_schedule(
    tour_config: TourConfig, data_bucket: str, scheduled: bool
) -> str | None:
    """
    Update the list of rides to come, if it is time to.

    This never stops results being fetched. If Zwift cannot be read, the website
    keeps the last list.

    Returns:
        What someone must look at, if anything
    """
    stages = [s for s in tour_config.stages if not s.is_complete]
    if not stages:
        return None

    now = datetime.now(UTC)
    stored = None
    try:
        stored = load_ride_schedule(s3_client, data_bucket, tour_config.tour_id)
        if scheduled and stored and now - stored.fetched_at < SCHEDULE_INTERVAL:
            return None
        schedule, problems = fetch_schedule(stages, now)
        put_if_changed(
            s3_client,
            data_bucket,
            ride_schedule_key(tour_config.tour_id),
            schedule.model_dump_json(),
        )
    except Exception as e:
        logger.exception(f"Could not update the rides to come: {e}")
        if stored and now - stored.fetched_at < SCHEDULE_TOO_OLD:
            return None
        return f"Could not update the rides to come: {e}"
    return "; ".join(problems) or None


def refresh_sign_ups(
    tour_config: TourConfig,
    data_bucket: str,
    scheduled: bool,
    client: ZwiftPowerClient | None = None,
) -> None:
    """
    Update who has signed up for the rides to come, if it is time to.

    Results matter more, so a failure here is only logged.

    Args:
        tour_config: Tour configuration
        data_bucket: S3 bucket for data storage
        scheduled: Whether this is one of the runs every few minutes
        client: ZwiftPower client that has signed in. Without one, this signs in
            only if there is something to read
    """
    tour_id = tour_config.tour_id
    try:
        schedule = load_ride_schedule(s3_client, data_bucket, tour_id)
        registry = load_rider_registry(
            s3_client, data_bucket, tour_config.config_prefix
        )
        if not schedule or not registry.riders:
            return
        now = datetime.now(UTC)
        stored = load_sign_ups(s3_client, data_bucket, tour_id)
        rides, is_all = choose_rides(
            (ride for rides in schedule.rides.values() for ride in rides),
            stored,
            now,
            scheduled,
        )
        if not rides:
            return

        rider_ids = {rider.zwiftpower_id for rider in registry.riders}
        if client:
            found = fetch_sign_ups(client, rides, is_all, rider_ids, stored, now)
        else:
            with ZwiftPowerClient(*get_zwiftpower_credentials()) as new_client:
                if not new_client.authenticate():
                    logger.error("ZwiftPower sign-in failed: no sign-ups read")
                    return
                found = fetch_sign_ups(
                    new_client, rides, is_all, rider_ids, stored, now
                )
        put_if_changed(
            s3_client, data_bucket, sign_ups_key(tour_id), found.model_dump_json()
        )
    except Exception as e:
        logger.exception(f"Could not update the sign-ups: {e}")


def fetch_stages(
    tour_config: TourConfig,
    stages: list[Stage],
    data_bucket: str,
    scheduled: bool = False,
    check_only: bool = False,
) -> JsonObject:
    """
    Fetch and save the results of some stages, then update the website.

    Args:
        tour_config: Tour configuration
        stages: Stages to process
        data_bucket: S3 bucket for data storage
        scheduled: Whether this is one of the runs every few minutes, which ask
            ZwiftPower only for what is likely to have changed
        check_only: Whether to stop after testing the sign-in and event list

    Raises:
        Exception: Any failure, after saving the results that could be captured
    """
    tour_id = tour_config.tour_id
    config_prefix = tour_config.config_prefix

    username = password = None
    login_error = None
    try:
        username, password = get_zwiftpower_credentials()
    except Exception as e:
        if check_only:
            raise
        # Try without signing in, then report the failure
        logger.error(f"Could not read the ZwiftPower login: {e}")
        login_error = e
    started = datetime.now(UTC)
    cache = EventResultsCache(data_bucket, tour_id, scheduled=scheduled)

    with ZwiftPowerClient(username, password, results_cache=cache) as client:
        client.read_all_event_lists = (
            not scheduled or started.minute < FULL_LIST_MINUTES
        )
        if check_only:
            client.forget_sign_in()
        try:
            signed_in = client.authenticate()
        except Exception as e:
            logger.error(f"ZwiftPower sign-in error: {e}")
            signed_in = False
        if not signed_in:
            logger.error("ZwiftPower sign-in failed, trying without it")

        if check_only:
            found = client.get_events_with_results()
            return {
                "statusCode": 200,
                "body": json.dumps(
                    {"signed_in": signed_in, "events_with_results": len(found)}
                ),
            }

        # Config is per tour: another year's riders or events must not be used
        rider_registry = load_rider_registry(s3_client, data_bucket, config_prefix)
        if not rider_registry.riders:
            # Still capture events, so they are scored once riders are added
            logger.warning("No rider list for this tour: capturing events only")

        event_ids = load_event_ids_from_s3(
            data_bucket, f"{config_prefix}/event_ids.json"
        )

        raw_store = RawEventStore(data_bucket, tour_id=tour_id)
        all_events = raw_store.load_events()
        discovery_error = None
        try:
            discovered = search_events_api(client, "Tour de Zwift")
            all_events = raw_store.merge_events(all_events, discovered)
            raw_store.save_events(all_events)
        except Exception as e:
            # Carry on with the events already known, then report the failure
            logger.error(f"Event discovery failed: {e}")
            discovery_error = e

        event_names = raw_store.get_event_names(all_events)
        event_timestamps = {
            event_id: datetime.fromtimestamp(data["timestamp"], tz=UTC)
            for event_id, data in all_events.items()
            if data.get("timestamp")
        }
        event_timestamps.update(
            load_event_timestamps_from_s3(
                data_bucket, f"{config_prefix}/event_timestamps.json"
            )
        )
        cache.event_times = event_timestamps

        results_by_stage = {}
        stage_errors = []
        for stage in stages:
            try:
                results_by_stage[stage.number] = process_single_stage(
                    client,
                    stage,
                    data_bucket,
                    tour_id,
                    event_ids,
                    event_timestamps,
                    event_names,
                    all_events,
                    rider_registry,
                )
            except Exception as e:
                # One stage must not stop the others being captured
                logger.exception(f"Stage {stage.number} failed: {e}")
                stage_errors.append(stage.number)

        if signed_in:
            refresh_sign_ups(tour_config, data_bucket, scheduled, client)

    failure = None
    if login_error:
        failure = "Could not read the ZwiftPower login"
    elif discovery_error:
        failure = "Event discovery failed"
    elif stage_errors:
        failure = f"Stages failed: {stage_errors}"
    elif client.results_failed and not client.results_fetched:
        failure = f"No event results could be fetched ({client.results_failed} tried)"

    # Always regenerate the website, so that stage status is right even before the
    # first results
    invoke_processor_lambda(None if failure else started)
    if failure:
        raise RuntimeError(failure) from login_error or discovery_error

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "message": "Success",
                "signed_in": signed_in,
                "riders": len(rider_registry.riders),
                "events_known": len(all_events),
                "results_by_stage": results_by_stage,
            }
        ),
    }


def handler(event: JsonObject, context: object) -> JsonObject:  # noqa: ARG001
    """
    Lambda handler for fetching ZwiftPower results.

    Triggered on a schedule by EventBridge, or manually.

    Event payload options:
        stage_override: Stage number to process (such as "1a"), or "all" for every
            stage that has started. Use "all" after changing riders or rules.
        check_only: true to test the ZwiftPower sign-in and event list, without
            changing any results. Works before the tour starts.

    Raises:
        Exception: Any failure, so that the invocation counts as failed and the
            alarm fires. Results that could be captured are saved first.
    """
    logger.info(f"Starting ZwiftPower data fetch: {json.dumps(event)}")
    event = event or {}

    data_bucket = os.environ.get("DATA_BUCKET", "")
    if not data_bucket:
        raise ValueError("DATA_BUCKET not configured")

    try:
        tour_config = get_tour_config()
        check_only = bool(event.get("check_only"))
        stages = select_stages(tour_config, event.get("stage_override"))

        if check_only:
            return fetch_stages(tour_config, stages, data_bucket, check_only=True)

        scheduled = event.get("source") == "aws.events"
        if not stages:
            logger.info("No stages to fetch")
            problem = refresh_schedule(tour_config, data_bucket, scheduled)
            if tour_config.upcoming_stages:
                refresh_sign_ups(tour_config, data_bucket, scheduled)
            # Keep the website up to date, and restore it if files are missing
            invoke_processor_lambda(datetime.now(UTC))
            if problem:
                raise RuntimeError(problem)
            return {"statusCode": 200, "body": "No active stages"}

        with run_lock(
            s3_client, data_bucket, tour_config.tour_id, wait=scheduled
        ) as go_ahead:
            if not go_ahead:
                logger.info("Skipped, because another run is in progress")
                return {"statusCode": 200, "body": "Another run is in progress"}
            problem = refresh_schedule(tour_config, data_bucket, scheduled)
            response = fetch_stages(tour_config, stages, data_bucket, scheduled)
            if problem:
                raise RuntimeError(problem)
            return response

    except Exception as e:
        logger.exception(f"Error fetching results: {e}")
        raise
