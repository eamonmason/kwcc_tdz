"""Keep a copy of each event's results in S3."""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from src.json_types import JsonObject
from src.models.penalty import as_utc

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)

# ZwiftPower keeps correcting an event for a few hours after it starts
SETTLE_PERIOD = timedelta(hours=12)
# Most riders finish, and most corrections are made, this soon after the start
BUSY_PERIOD = timedelta(hours=3)
# How often scheduled runs look at an event after that, until it settles
QUIET_INTERVAL = timedelta(minutes=30)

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


def is_settled(started_at: datetime, now: datetime) -> bool:
    """Check whether ZwiftPower has finished correcting an event's times."""
    return now >= as_utc(started_at) + SETTLE_PERIOD


class StoredResults(NamedTuple):
    """An event's results, and when they were fetched."""

    fetched_at: datetime
    results: list[JsonObject]


class EventResultsCache:
    """
    Store event results in S3, so each run only fetches recent events.

    Every rider is stored, not only registered ones. A rider added to the
    registry later is therefore picked up from events already captured.

    A copy that cannot be read counts as missing, and one that cannot be saved is
    logged. Neither may stop results from ZwiftPower being used.
    """

    def __init__(
        self,
        bucket: str,
        tour_id: str,
        s3_client: "S3Client | None" = None,
        scheduled: bool = False,
    ) -> None:
        """
        Initialize the cache.

        Args:
            bucket: S3 bucket name
            tour_id: Tour the events belong to
            s3_client: Optional boto3 S3 client (for testing)
            scheduled: Whether this is one of the runs every few minutes, which
                look less often at events that have probably finished
        """
        self.bucket = bucket
        self.prefix = f"raw/results/{tour_id}"
        self.scheduled = scheduled
        self.run_started = datetime.now(UTC)
        self.event_times: dict[str, datetime] = {}
        self._s3_client = s3_client

    @property
    def s3_client(self) -> "S3Client":
        """Lazy-load S3 client."""
        if self._s3_client is None:
            self._s3_client = boto3.client("s3")
        return self._s3_client

    def _load(self, event_id: str) -> StoredResults | None:
        key = f"{self.prefix}/{event_id}.json"
        try:
            response = self.s3_client.get_object(Bucket=self.bucket, Key=key)
            stored = json.loads(response["Body"].read())
            return StoredResults(
                as_utc(datetime.fromisoformat(stored["fetched_at"])),
                list(stored["results"]),
            )
        except self.s3_client.exceptions.NoSuchKey:
            return None
        except (BotoCoreError, ClientError, KeyError, TypeError, ValueError) as e:
            logger.error(f"Could not read s3://{self.bucket}/{key}: {e!r}")
            return None

    def get_current(self, event_id: str) -> list[JsonObject] | None:
        """Get stored results if there is no need to fetch them again."""
        stored = self._load(event_id)
        if stored is None:
            return None

        # Concurrent stages share events, so reuse what this run has fetched
        current = stored.fetched_at >= self.run_started
        started_at = self.event_times.get(event_id)
        if started_at:
            current |= is_settled(started_at, stored.fetched_at)
            if self.scheduled and self.run_started >= started_at + BUSY_PERIOD:
                current |= self.run_started - stored.fetched_at < QUIET_INTERVAL
        return stored.results if current else None

    def get_last_known(self, event_id: str) -> list[JsonObject] | None:
        """Get stored results however old, for when ZwiftPower is unavailable."""
        stored = self._load(event_id)
        return stored.results if stored else None

    def save(self, event_id: str, results: list[JsonObject]) -> None:
        """Store an event's results."""
        key = f"{self.prefix}/{event_id}.json"
        data = {
            "fetched_at": datetime.now(UTC).isoformat(),
            "results": [{k: r[k] for k in KEPT_FIELDS if k in r} for r in results],
        }
        try:
            self.s3_client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=json.dumps(data, separators=(",", ":")),
                ContentType="application/json",
            )
        except (BotoCoreError, ClientError) as e:
            logger.error(f"Could not save s3://{self.bucket}/{key}: {e!r}")
