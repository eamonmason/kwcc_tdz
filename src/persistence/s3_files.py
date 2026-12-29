"""Save files to S3 only when they have changed."""

import hashlib
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


def md5_tag(content: bytes) -> str:
    """Get the ETag that S3 gives a file uploaded in one part."""
    return hashlib.md5(content, usedforsecurity=False).hexdigest()


def put_if_changed(
    s3_client: "S3Client",
    bucket: str,
    key: str,
    content: str,
    content_type: str = "application/json",
) -> bool:
    """
    Save a file, unless S3 already has the same content.

    Runs are every few minutes and most change nothing. Reading a file's details
    costs far less than saving it, and saves keeping another old version.

    Returns:
        Whether the file was saved
    """
    body = content.encode()
    try:
        stored = s3_client.head_object(Bucket=bucket, Key=key)
        if stored["ETag"].strip('"') == md5_tag(body):
            return False
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchKey"):
            raise
    s3_client.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
    return True
