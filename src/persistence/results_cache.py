"""Keep a copy of each event's results in S3."""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import boto3
from botocore.exceptions import ClientError

from src.json_types import JsonObject

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)

# ZwiftPower keeps correcting an event for a few hours after it starts
SETTLE_PERIOD = timedelta(hours=12)
# Concurrent stages share events, so reuse what this run has just fetched
FRESH_PERIOD = timedelta(minutes=5)

# The only fields the results parser reads
KEPT_FIELDS = (
    "zwid",
    "name",
    "n",
    "pos",
    "position",
    "time",
    "t",
    "category",
    "cat",
    "c",
    "avg_power",
    "avg",
    "avg_hr",
    "hr",
)


class EventResultsCache:
    """
    Store event results in S3, so each run only fetches recent events.

    Every rider is stored, not only registered ones. A rider added to the
    registry later is therefore picked up from events already captured.
    """

    def __init__(
        self, bucket: str, tour_id: str, s3_client: "S3Client | None" = None
    ) -> None:
        """
        Initialize the cache.

        Args:
            bucket: S3 bucket name
            tour_id: Tour the events belong to
            s3_client: Optional boto3 S3 client (for testing)
        """
        self.bucket = bucket
        self.prefix = f"raw/results/{tour_id}"
        self.event_times: dict[str, datetime] = {}
        self._s3_client = s3_client

    @property
    def s3_client(self) -> "S3Client":
        """Lazy-load S3 client."""
        if self._s3_client is None:
            self._s3_client = boto3.client("s3")
        return self._s3_client

    def _load(self, event_id: str) -> JsonObject | None:
        try:
            response = self.s3_client.get_object(
                Bucket=self.bucket, Key=f"{self.prefix}/{event_id}.json"
            )
            return json.loads(response["Body"].read())
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchKey":
                return None
            raise

    def get_current(self, event_id: str) -> list[JsonObject] | None:
        """Get stored results if there is no need to fetch them again."""
        stored = self._load(event_id)
        if stored is None:
            return None

        fetched_at = datetime.fromisoformat(stored["fetched_at"])
        started_at = self.event_times.get(event_id)
        settled = started_at and fetched_at >= started_at + SETTLE_PERIOD
        fresh = datetime.now(UTC) - fetched_at <= FRESH_PERIOD
        return stored["results"] if settled or fresh else None

    def get_last_known(self, event_id: str) -> list[JsonObject] | None:
        """Get stored results however old, for when ZwiftPower is unavailable."""
        stored = self._load(event_id)
        return stored["results"] if stored else None

    def save(self, event_id: str, results: list[JsonObject]) -> None:
        """Store an event's results."""
        self.s3_client.put_object(
            Bucket=self.bucket,
            Key=f"{self.prefix}/{event_id}.json",
            Body=json.dumps(
                {
                    "fetched_at": datetime.now(UTC).isoformat(),
                    "results": [
                        {k: r[k] for k in KEPT_FIELDS if k in r} for r in results
                    ],
                },
                separators=(",", ":"),
            ),
            ContentType="application/json",
        )
