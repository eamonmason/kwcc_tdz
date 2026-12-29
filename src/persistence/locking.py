"""Stop scheduled runs overlapping."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)

# The fetcher's time limit. A lock older than this is from a run that was stopped
LOCK_PERIOD = timedelta(minutes=15)
# S3 gives these when the file is not as the caller expected
TAKEN = ("PreconditionFailed", "ConditionalRequestConflict", "412", "409")


def _take(s3_client: "S3Client", bucket: str, key: str) -> bool:
    now = datetime.now(UTC)
    body = now.isoformat()
    try:
        s3_client.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*")
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] not in TAKEN:
            raise

    try:
        held = s3_client.get_object(Bucket=bucket, Key=key)
        since = datetime.fromisoformat(held["Body"].read().decode())
        if now - since < LOCK_PERIOD:
            return False
        logger.warning(f"The run that started at {since} did not finish")
        s3_client.put_object(Bucket=bucket, Key=key, Body=body, IfMatch=held["ETag"])
        return True
    except ClientError as e:
        # The other run has just finished, or another has just taken over
        if e.response["Error"]["Code"] in (*TAKEN, "NoSuchKey"):
            return False
        raise


@contextmanager
def run_lock(
    s3_client: "S3Client", bucket: str, tour_id: str, wait: bool = True
) -> Generator[bool]:
    """
    Hold a lock while a run is in progress.

    Args:
        s3_client: S3 client
        bucket: Data bucket
        tour_id: Tour being fetched
        wait: Whether to respect another run's lock. A manual run does not, so
            that it always does what was asked

    Yields:
        Whether to go ahead
    """
    key = f"state/{tour_id}/run_lock.txt"
    taken = _take(s3_client, bucket, key)
    if not taken and wait:
        yield False
        return
    try:
        yield True
    finally:
        if taken:
            s3_client.delete_object(Bucket=bucket, Key=key)
