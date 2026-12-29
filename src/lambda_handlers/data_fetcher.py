"""Lambda handler for fetching ZwiftPower results."""

import json
import logging
import os
from datetime import UTC, datetime

import boto3

from src.config import get_tour_config
from src.fetcher import ZwiftPowerClient, fetch_stage_results
from src.fetcher.events import (
    find_tdz_race_events_with_timestamps,
    get_event_details,
    search_events_api,
)
from src.fetcher.exceptions import ZwiftPowerEventNotFoundError
from src.json_types import JsonObject
from src.models import DEFAULT_PENALTY_CONFIG, RiderRegistry, StageResult
from src.models.penalty import as_utc
from src.models.tour import Stage, TourConfig
from src.persistence import EventResultsCache, RawEventStore, load_rider_registry
from src.processor import process_stage_results

# Maximum days to search for events in ZwiftPower API
# This should be set to the maximum supported by ZwiftPower (14 days)
RAW_EVENT_SEARCH_DAYS = 14

# Most event names to look up in one run, as each needs a page request
MAX_NAME_LOOKUPS = 50

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# AWS clients
s3_client = boto3.client("s3")
secretsmanager_client = boto3.client("secretsmanager")
lambda_client = boto3.client("lambda")


def get_zwiftpower_credentials() -> tuple[str, str]:
    """Get ZwiftPower credentials from Secrets Manager."""
    secret_arn = os.environ.get("ZWIFTPOWER_SECRET_ARN", "")
    if not secret_arn:
        raise ValueError("ZWIFTPOWER_SECRET_ARN not configured")

    response = secretsmanager_client.get_secret_value(SecretId=secret_arn)
    secret = json.loads(response["SecretString"])

    return str(secret.get("username", "")), str(secret.get("password", ""))


def load_event_ids_from_s3(bucket: str, key: str) -> dict[str, list[str]]:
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

    s3_client.put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(data, indent=2, default=str),
        ContentType="application/json",
    )

    logger.info(f"Saved {len(results)} results to s3://{bucket}/{key}")


def invoke_processor_lambda() -> None:
    """Invoke the results processor Lambda to generate the website."""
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
            Payload=json.dumps({"source": "data_fetcher"}),
        )
        logger.info(f"Invoked processor Lambda, status: {response['StatusCode']}")
    except Exception as e:
        logger.error(f"Failed to invoke processor Lambda: {e}")
        raise


def find_stage_event_ids(
    client: ZwiftPowerClient,
    stage: Stage,
    event_ids: dict[str, list[str]],
    all_events: dict[str, JsonObject],
) -> list[str]:
    """Get the events for a stage: the configured ones, or else discovered ones."""
    # Stages such as 1a and 1b can share one list, under "1"
    configured = event_ids.get(stage.number) or event_ids.get(stage.number[0])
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
    event_ids: dict[str, list[str]],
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
    )
    logger.info(f"Fetched {len(race_results)} results for Stage {stage.number}")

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
        tour_id = tour_config.tour_id
        config_prefix = tour_config.config_prefix
        check_only = bool(event.get("check_only"))
        stages = select_stages(tour_config, event.get("stage_override"))

        if not stages and not check_only:
            logger.info("No stages to fetch")
            # Keep the website up to date, and restore it if files are missing
            invoke_processor_lambda()
            return {"statusCode": 200, "body": "No active stages"}

        username, password = get_zwiftpower_credentials()
        cache = EventResultsCache(data_bucket, tour_id)

        with ZwiftPowerClient(username, password, results_cache=cache) as client:
            signed_in = client.authenticate()
            if not signed_in:
                logger.error("ZwiftPower sign-in failed, trying without it")

            if check_only:
                found = client.get_events_with_results(days=RAW_EVENT_SEARCH_DAYS)
                return {
                    "statusCode": 200,
                    "body": json.dumps(
                        {"signed_in": signed_in, "events_with_results": len(found)}
                    ),
                }

            # Config is per tour: another year's riders or events must not be used
            rider_registry = load_rider_registry(
                s3_client, data_bucket, f"{config_prefix}/riders.json"
            )
            if rider_registry is None:
                # Still capture events, so they are scored once riders are added
                logger.warning("No rider list for this tour: capturing events only")
                rider_registry = RiderRegistry()

            event_ids = load_event_ids_from_s3(
                data_bucket, f"{config_prefix}/event_ids.json"
            )

            raw_store = RawEventStore(data_bucket, tour_id=tour_id)
            all_events = raw_store.load_events()
            discovery_error = None
            try:
                discovered = search_events_api(
                    client, "Tour de Zwift", days=RAW_EVENT_SEARCH_DAYS
                )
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

        # Always regenerate the website, so that stage status and "last updated"
        # are right even before the first results
        invoke_processor_lambda()

        if discovery_error:
            raise RuntimeError("Event discovery failed") from discovery_error
        if stage_errors:
            raise RuntimeError(f"Stages failed: {stage_errors}")
        if client.results_failed and not client.results_fetched:
            raise RuntimeError(
                f"No event results could be fetched ({client.results_failed} tried)"
            )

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

    except Exception as e:
        logger.exception(f"Error fetching results: {e}")
        raise
