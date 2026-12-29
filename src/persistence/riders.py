"""Load the rider list from S3."""

import json
import logging
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

from src.models.rider import RiderRegistry

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)


def load_rider_registry(
    s3_client: "S3Client", bucket: str, key: str
) -> RiderRegistry | None:
    """Load the rider list, or return None if there is no file or no riders."""
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchKey":
            raise
        logger.warning(f"Riders file not found: s3://{bucket}/{key}")
        return None

    registry = RiderRegistry.model_validate(json.loads(response["Body"].read()))
    return registry if registry.riders else None
