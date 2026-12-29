"""Load the season's rider list and handicaps from S3."""

import logging
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

from src.models.handicaps import DEFAULT_HANDICAPS, Handicaps
from src.models.rider import RiderRegistry

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)


def load_rider_registry(
    s3_client: "S3Client", bucket: str, config_prefix: str
) -> RiderRegistry:
    """
    Load a season's rider list, with the handicap minutes for the season.

    The list is empty if there is no riders.json. The default minutes are used
    if there is no handicaps.json.

    Raises:
        ValueError: If a file is not valid. Wrong standings are then not published
    """
    riders = _read(s3_client, bucket, f"{config_prefix}/riders.json")
    minutes = _read(s3_client, bucket, f"{config_prefix}/handicaps.json")

    registry = RiderRegistry.model_validate_json(riders or b"{}")
    handicaps = Handicaps.model_validate_json(minutes) if minutes is not None else None
    return registry.model_copy(update={"handicaps": handicaps or DEFAULT_HANDICAPS})


def _read(s3_client: "S3Client", bucket: str, key: str) -> bytes | None:
    try:
        return s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchKey":
            raise
        logger.info(f"No file at s3://{bucket}/{key}")
        return None
