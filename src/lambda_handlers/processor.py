"""Lambda handler for processing results and generating website."""

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

import boto3

from src.config import get_tour_config
from src.generator import WebsiteGenerator
from src.json_types import JsonObject
from src.models import RiderRegistry, StageResult
from src.models.tour import STAGE_ORDER
from src.persistence import load_rider_registry
from src.processor import build_tour_standings
from src.processor.gc_standings import get_latest_stage
from src.processor.regroup import (
    GroupedResults,
    apply_registry,
    parse_manual_result,
    results_for_gc,
    split_and_rank,
)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# AWS clients
s3_client = boto3.client("s3")
cloudfront_client = boto3.client("cloudfront")


def load_stage_results_from_s3(
    bucket: str,
    stage: str,
    group: str,
    tour_id: str,
) -> list[StageResult]:
    """Load stage results from S3."""
    key = f"results/{tour_id}/stage_{stage}_group_{group}.json"

    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
        data = json.loads(response["Body"].read().decode("utf-8"))

        # Migrate legacy data with int stage_number to str
        for r in data:
            if isinstance(r.get("stage_number"), int):
                r["stage_number"] = str(r["stage_number"])

        return [StageResult.model_validate(r) for r in data]
    except s3_client.exceptions.NoSuchKey:
        return []


def load_manual_results_from_s3(
    bucket: str,
    stage: str,
    group: str,
    tour_id: str,
    registry: RiderRegistry | None = None,
) -> tuple[list[StageResult], list[str]]:
    """Load manual result overrides from S3.

    Manual results are stored separately from automatic results and
    take precedence when merged. This allows adding results for riders
    who haven't opted into ZwiftPower data sharing.

    Args:
        bucket: S3 bucket name
        stage: Stage number (e.g., '1a', '2')
        group: Which file to read (A, B, or uncategorized). The rider's actual
            group comes from the rider list or their handicap group
        tour_id: Tour the results belong to
        registry: Current rider list, if there is one

    Returns:
        The results, and a description of each entry that could not be used
    """
    key = f"results/manual/{tour_id}/stage_{stage}_group_{group}.json"

    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
    except s3_client.exceptions.NoSuchKey:
        return [], []

    try:
        entries = json.loads(response["Body"].read())
        if not isinstance(entries, list):
            raise ValueError("The file must hold a list")
    except ValueError as e:
        return [], [f"{key}: {e}"]

    results: list[StageResult] = []
    problems: list[str] = []
    for number, entry in enumerate(entries, 1):
        try:
            results.append(parse_manual_result(entry, stage, registry))
        except (TypeError, ValueError) as e:
            problems.append(f"{key} entry {number}: {e}")
    logger.info(f"Loaded {len(results)} manual results from {key}")
    return results, problems


def merge_results(
    automatic: list[StageResult],
    manual: list[StageResult],
) -> list[StageResult]:
    """Merge manual results with automatic results.

    Manual results take precedence over automatic results for the same rider_id.
    This allows overriding or adding results for riders missing from ZwiftPower.

    Args:
        automatic: Results fetched automatically from ZwiftPower
        manual: Manually entered results

    Returns:
        Merged list with manual results overriding automatic by rider_id
    """
    # Create lookup of automatic results by rider_id
    result_map = {r.rider_id: r for r in automatic}

    # Override with manual results
    for manual_result in manual:
        result_map[manual_result.rider_id] = manual_result
        logger.info(
            f"Manual override for rider {manual_result.rider_name} "
            f"({manual_result.rider_id})"
        )

    return list(result_map.values())


class AllResults(NamedTuple):
    """Every stage's results by group, ranked."""

    group_a: dict[str, list[StageResult]]
    group_b: dict[str, list[StageResult]]
    uncategorized: dict[str, list[StageResult]]
    problems: list[str]


def load_all_results_from_s3(
    bucket: str, tour_id: str, registry: RiderRegistry | None = None
) -> AllResults:
    """Load all stage results from S3, including manual overrides.

    Riders are put in groups only after merging, using the current rider list.
    A manual result therefore replaces the automatic one whichever file it is in,
    and a change of group or handicap applies to every stage, unless the list
    gives the stage it starts from.

    Args:
        bucket: S3 bucket name
        tour_id: Tour to load
        registry: Current rider list. If None, the stored groups are used
    """
    loaded = AllResults({}, {}, {}, [])

    for stage in STAGE_ORDER:
        riders = registry.as_of(stage) if registry else None
        automatic: list[StageResult] = []
        manual: list[StageResult] = []
        for group in ("A", "B", "uncategorized"):
            automatic += load_stage_results_from_s3(bucket, stage, group, tour_id)
            entries, problems = load_manual_results_from_s3(
                bucket, stage, group, tour_id, riders
            )
            manual += entries
            loaded.problems.extend(problems)

        if riders:
            # Leave out riders who have been taken off the list
            automatic = [
                r for r in automatic if riders.get_by_zwiftpower_id(r.rider_id)
            ]
        results = merge_results(automatic, manual)
        if riders:
            results = apply_registry(results, riders)

        for by_stage, ranked in zip(loaded[:3], split_and_rank(results), strict=True):
            if ranked:
                by_stage[stage] = ranked

    return loaded


def upload_directory_to_s3(local_dir: str, bucket: str) -> int:
    """Upload directory contents to S3."""
    local_path = Path(local_dir)
    uploaded = 0

    content_types = {
        ".html": "text/html",
        ".css": "text/css",
        ".js": "application/javascript",
        ".json": "application/json",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".svg": "image/svg+xml",
        ".ico": "image/x-icon",
    }

    for file_path in local_path.rglob("*"):
        if file_path.is_file():
            key = str(file_path.relative_to(local_path))
            content_type = content_types.get(
                file_path.suffix, "application/octet-stream"
            )

            s3_client.upload_file(
                str(file_path),
                bucket,
                key,
                ExtraArgs={
                    "ContentType": content_type,
                    # Lets new results show within a minute with no invalidation
                    "CacheControl": "public, max-age=60",
                },
            )
            uploaded += 1
            logger.debug(f"Uploaded: {key}")

    return uploaded


def invalidate_cloudfront(distribution_id: str) -> str | None:
    """Create CloudFront invalidation."""
    if not distribution_id:
        logger.warning("No CloudFront distribution ID configured")
        return None

    try:
        response = cloudfront_client.create_invalidation(
            DistributionId=distribution_id,
            InvalidationBatch={
                "Paths": {"Quantity": 1, "Items": ["/*"]},
                "CallerReference": f"kwcc-tdz-{datetime.now().timestamp()}",
            },
        )
        invalidation_id = response["Invalidation"]["Id"]
        logger.info(f"Created CloudFront invalidation: {invalidation_id}")
        return invalidation_id
    except Exception as e:
        logger.error(f"Failed to invalidate CloudFront: {e}")
        return None


def handler(event: JsonObject, context: object) -> JsonObject:  # noqa: ARG001
    """
    Lambda handler for processing results and generating website.

    Can be triggered by S3 events or directly.
    """
    logger.info("Starting results processing")
    logger.info(f"Event: {json.dumps(event)}")

    data_bucket = os.environ.get("DATA_BUCKET", "")
    website_bucket = os.environ.get("WEBSITE_BUCKET", "")
    distribution_id = os.environ.get("CLOUDFRONT_DISTRIBUTION_ID", "")

    if not data_bucket or not website_bucket:
        raise ValueError("DATA_BUCKET and WEBSITE_BUCKET must be configured")

    try:
        # Get tour config
        tour_config = get_tour_config()
        tour_id = tour_config.tour_id

        # Load all results from S3
        registry = load_rider_registry(
            s3_client, data_bucket, f"{tour_config.config_prefix}/riders.json"
        )
        group_a_results, group_b_results, uncategorized_results, problems = (
            load_all_results_from_s3(data_bucket, tour_id, registry)
        )

        logger.info(
            f"Loaded results for {tour_id}: {len(group_a_results)} stages with Group A, "
            f"{len(group_b_results)} stages with Group B, "
            f"{len(uncategorized_results)} stages with Uncategorized"
        )

        # Stage status comes from the dates, not from which stages have results
        closed_stages = [s.number for s in tour_config.completed_stages]
        active_stages = [s.number for s in tour_config.current_stages]
        if active_stages:
            current_stage = active_stages[-1]
        else:
            current_stage = closed_stages[-1] if closed_stages else STAGE_ORDER[0]

        stage_results: dict[str, GroupedResults] = {}
        for stage in STAGE_ORDER:
            group_a = group_a_results.get(stage, [])
            group_b = group_b_results.get(stage, [])
            uncat = uncategorized_results.get(stage, [])
            if group_a or group_b or uncat:
                stage_results[stage] = (group_a, group_b, uncat)

        # Build tour standings (include guests for client-side filtering)
        last_updated = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        latest_stage = get_latest_stage(closed_stages, group_a_results, group_b_results)
        tour_standings = build_tour_standings(
            *results_for_gc(stage_results, registry, latest_stage),
            closed_stages,
            current_stage,
            last_updated,
            is_stage_in_progress=bool(active_stages),
            include_guests=True,  # Include guests so they can be toggled on/off
            active_stages=active_stages,
            is_provisional=not tour_config.is_final,
        )

        # Generate website
        with TemporaryDirectory() as temp_dir:
            generator = WebsiteGenerator(
                output_dir=temp_dir,
                tour_name=tour_config.name,
            )

            # Generate all pages
            generated_files = generator.generate_all(
                stage_results,
                tour_standings,
                tour_config,
                registry,
            )

            logger.info(f"Generated {len(generated_files)} files")

            # Upload to S3
            uploaded = upload_directory_to_s3(temp_dir, website_bucket)
            logger.info(f"Uploaded {uploaded} files to s3://{website_bucket}")

        # Scheduled runs rely on the short cache lifetime. Invalidating on each
        # one would exceed the 1,000 free paths a month.
        scheduled = (event or {}).get("source") in ("data_fetcher", "batch_discovery")
        if distribution_id and not scheduled:
            invalidate_cloudfront(distribution_id)

        if problems:
            # The website is up to date without them, but someone must fix them
            raise ValueError(f"Manual results not used: {problems}")

        return {
            "statusCode": 200,
            "body": json.dumps(
                {
                    "message": "Success",
                    "files_generated": len(generated_files),
                    "files_uploaded": uploaded,
                }
            ),
        }

    except Exception as e:
        # Re-raise so the invocation counts as failed and the alarm fires
        logger.exception(f"Error processing results: {e}")
        raise
