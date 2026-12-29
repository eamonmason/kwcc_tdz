"""Load the rides to come, and the numbers for rides that have been held."""

from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

from src.models.rides import RideSchedule, SignUps, StageRides

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


def ride_schedule_key(tour_id: str) -> str:
    """Get where the rides to come are kept."""
    return f"schedule/{tour_id}/rides.json"


def sign_ups_key(tour_id: str) -> str:
    """Get where the sign-ups for the rides to come are kept."""
    return f"schedule/{tour_id}/sign_ups.json"


def stage_rides_key(tour_id: str, stage_number: str) -> str:
    """Get where the numbers for a stage's rides are kept."""
    return f"results/{tour_id}/stage_{stage_number}_rides.json"


def _read(s3_client: "S3Client", bucket: str, key: str) -> bytes | None:
    try:
        return s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchKey":
            return None
        raise


def load_ride_schedule(
    s3_client: "S3Client", bucket: str, tour_id: str
) -> RideSchedule | None:
    """Load the rides to come, or None if they have not been read yet."""
    body = _read(s3_client, bucket, ride_schedule_key(tour_id))
    return RideSchedule.model_validate_json(body) if body else None


def load_sign_ups(s3_client: "S3Client", bucket: str, tour_id: str) -> SignUps | None:
    """Load who has signed up, or None if that has not been read yet."""
    body = _read(s3_client, bucket, sign_ups_key(tour_id))
    return SignUps.model_validate_json(body) if body else None


def load_stage_rides(
    s3_client: "S3Client", bucket: str, tour_id: str, stage_number: str
) -> StageRides | None:
    """Load the numbers for a stage's rides, or None if none has been held."""
    body = _read(s3_client, bucket, stage_rides_key(tour_id, stage_number))
    return StageRides.model_validate_json(body) if body else None
