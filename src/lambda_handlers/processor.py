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
from src.generator.render import ASSETS_DIR
from src.generator.site import LIVE_FILE, build_site
from src.json_types import JsonObject
from src.models import RiderRegistry, StageResult
from src.models.site_state import SiteState
from src.models.tour import STAGE_ORDER
from src.persistence import (
    load_ride_schedule,
    load_rider_registry,
    load_sign_ups,
    load_stage_rides,
    md5_tag,
    put_if_changed,
)
from src.processor.regroup import (
    GroupedResults,
    apply_registry,
    parse_manual_result,
    split_and_rank,
)
from src.site_password import update_site_password

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# AWS clients
s3_client = boto3.client("s3")
cloudfront_client = boto3.client("cloudfront")

CONTENT_TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain",
}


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
    registry: RiderRegistry,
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
        registry: Current rider list and handicap minutes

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
    bucket: str, tour_id: str, registry: RiderRegistry
) -> AllResults:
    """Load all stage results from S3, including manual overrides.

    Riders are put in groups only after merging, using the current rider list.
    A manual result therefore replaces the automatic one whichever file it is in,
    and a change of group or handicap applies to every stage, unless the list
    gives the stage it starts from.

    Args:
        bucket: S3 bucket name
        tour_id: Tour to load
        registry: Current rider list and handicap minutes. If it has no riders, the
            stored groups are used
    """
    loaded = AllResults({}, {}, {}, [])

    for stage in STAGE_ORDER:
        riders = registry.as_of(stage)
        automatic: list[StageResult] = []
        manual: list[StageResult] = []
        for group in ("A", "B", "uncategorized"):
            automatic += load_stage_results_from_s3(bucket, stage, group, tour_id)
            entries, problems = load_manual_results_from_s3(
                bucket, stage, group, tour_id, riders
            )
            manual += entries
            loaded.problems.extend(problems)

        if riders.riders:
            # Leave out riders who have been taken off the list
            automatic = [
                r for r in automatic if riders.get_by_zwiftpower_id(r.rider_id)
            ]
        results = apply_registry(merge_results(automatic, manual), riders)

        for by_stage, ranked in zip(loaded[:3], split_and_rank(results), strict=True):
            if ranked:
                by_stage[stage] = ranked

    return loaded


def get_stored_tags(bucket: str) -> dict[str, str]:
    """Get the ETag of every file in a bucket."""
    pages = s3_client.get_paginator("list_objects_v2").paginate(Bucket=bucket)
    return {
        item["Key"]: item["ETag"].strip('"')
        for page in pages
        for item in page.get("Contents", [])
    }


def _is_asset(key: str) -> bool:
    return key.startswith(f"{ASSETS_DIR}/")


def upload_directory_to_s3(local_dir: str, bucket: str) -> int:
    """
    Upload the files in a directory that S3 does not already have.

    Styles and scripts go first, so that they are there before a page uses them.
    live.json goes last, so that it never tells open pages about a new page before
    that page is there.
    """
    local_path = Path(local_dir)
    stored = get_stored_tags(bucket)
    uploaded = 0

    files = [path for path in local_path.rglob("*") if path.is_file()]
    keys = {path.relative_to(local_path).as_posix(): path for path in files}
    for key, path in sorted(
        keys.items(),
        key=lambda item: (item[0] == LIVE_FILE, not _is_asset(item[0]), item[0]),
    ):
        content = path.read_bytes()
        if stored.get(key) == md5_tag(content):
            continue

        s3_client.put_object(
            Bucket=bucket,
            Key=key,
            Body=content,
            ContentType=CONTENT_TYPES.get(path.suffix, "application/octet-stream"),
            # Pages: lets new results show within seconds with no invalidation.
            # Assets: never change, as a new design has a new folder
            CacheControl=(
                "public, max-age=31536000, immutable"
                if _is_asset(key)
                else "public, max-age=15"
            ),
        )
        uploaded += 1
        logger.debug(f"Uploaded: {key}")

    return uploaded


def load_site_state(bucket: str, key: str) -> SiteState | None:
    """Load what the website showed after the last run, if that is known."""
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
    except s3_client.exceptions.NoSuchKey:
        return None
    try:
        return SiteState.model_validate_json(response["Body"].read())
    except ValueError as e:
        # The website matters more than its list of changes, which starts again
        logger.error(f"Could not read s3://{bucket}/{key}: {e}")
        return None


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
        password_error = None
        try:
            update_site_password(s3_client, data_bucket)
        except Exception as e:
            # Update the results first, then report the failure
            logger.error(f"Could not update the website password: {e}")
            password_error = e

        # Get tour config
        tour_config = get_tour_config()
        tour_id = tour_config.tour_id

        # Load all results from S3
        registry = load_rider_registry(
            s3_client, data_bucket, tour_config.config_prefix
        )
        group_a_results, group_b_results, uncategorized_results, problems = (
            load_all_results_from_s3(data_bucket, tour_id, registry)
        )

        logger.info(
            f"Loaded results for {tour_id}: {len(group_a_results)} stages with Group A, "
            f"{len(group_b_results)} stages with Group B, "
            f"{len(uncategorized_results)} stages with Uncategorized"
        )

        stage_results: dict[str, GroupedResults] = {}
        for stage in STAGE_ORDER:
            group_a = group_a_results.get(stage, [])
            group_b = group_b_results.get(stage, [])
            uncat = uncategorized_results.get(stage, [])
            if group_a or group_b or uncat:
                stage_results[stage] = (group_a, group_b, uncat)

        held_rides = {
            stage: rides
            for stage in STAGE_ORDER
            if (rides := load_stage_rides(s3_client, data_bucket, tour_id, stage))
        }

        state_key = f"state/{tour_id}/site.json"
        checked_at = (event or {}).get("checked_at")

        # Generate website
        with TemporaryDirectory() as temp_dir:
            generator = WebsiteGenerator(
                output_dir=temp_dir,
                tour_name=tour_config.name,
            )
            state, generated_files = build_site(
                generator,
                stage_results,
                registry,
                tour_config,
                load_site_state(data_bucket, state_key),
                now=datetime.now(UTC),
                checked_at=datetime.fromisoformat(checked_at) if checked_at else None,
                schedule=load_ride_schedule(s3_client, data_bucket, tour_id),
                held_rides=held_rides,
                sign_ups=load_sign_ups(s3_client, data_bucket, tour_id),
            )
            logger.info(f"Generated {len(generated_files)} files")

            # Upload to S3
            uploaded = upload_directory_to_s3(temp_dir, website_bucket)
            logger.info(f"Uploaded {uploaded} files to s3://{website_bucket}")

        # Save this only once the website shows it, so that no change is missed
        put_if_changed(s3_client, data_bucket, state_key, state.model_dump_json())

        # Scheduled runs rely on the short cache lifetime. Invalidating on each
        # one would exceed the 1,000 free paths a month.
        scheduled = (event or {}).get("source") in ("data_fetcher", "batch_discovery")
        if distribution_id and not scheduled:
            invalidate_cloudfront(distribution_id)

        if problems:
            # The website is up to date without them, but someone must fix them
            raise ValueError(f"Manual results not used: {problems}")

        if password_error:
            raise RuntimeError("Could not update the website password") from (
                password_error
            )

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
