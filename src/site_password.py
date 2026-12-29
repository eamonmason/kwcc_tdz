"""Give the website's password check the key made from the password."""

import hashlib
import hmac
import json
import logging
import os
from typing import TYPE_CHECKING

import boto3

from src.aws_clients import get_ssm_client
from src.persistence.s3_files import put_if_changed

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)

STATE_KEY = "state/site_password.json"


def make_key(password: str) -> str:
    """
    Make the key that signs cookies, as infrastructure/edge/site_password.js does.

    A new password makes a new key, so cookies given for the old one stop working.
    """
    return hmac.new(b"kwcc-tdz-site", password.encode(), hashlib.sha256).hexdigest()


def save_key(store_arn: str, key: str) -> None:
    """Put the key in the CloudFront key-value store."""
    client = boto3.client("cloudfront-keyvaluestore")
    etag = client.describe_key_value_store(KvsARN=store_arn)["ETag"]
    client.put_key(KvsARN=store_arn, Key="key", Value=key, IfMatch=etag)


def update_site_password(s3_client: "S3Client", bucket: str) -> bool:
    """
    Use the password in Parameter Store, if it has changed since the last run.

    The version last used is kept in S3, because AWS charges $1 for every 1,000
    calls to a key-value store.

    Returns:
        Whether the website's password was changed

    Raises:
        ValueError: If no password has been saved. The website stays closed
    """
    parameter = os.environ.get("SITE_PASSWORD_PARAMETER", "")
    store_arn = os.environ.get("SITE_PASSWORD_STORE_ARN", "")
    if not parameter or not store_arn:
        logger.warning("The website password is not configured")
        return False

    ssm = get_ssm_client()
    try:
        saved = ssm.get_parameter(Name=parameter, WithDecryption=True)["Parameter"]
    except ssm.exceptions.ParameterNotFound:
        raise ValueError(f"No website password in {parameter}") from None
    password = saved.get("Value", "").strip()
    if not password:
        raise ValueError(f"No website password in {parameter}")

    used = json.dumps(
        {
            "store": store_arn,
            "version": saved.get("Version"),
            "saved_at": str(saved.get("LastModifiedDate")),
        }
    )
    try:
        stored = s3_client.get_object(Bucket=bucket, Key=STATE_KEY)["Body"].read()
        if stored.decode() == used:
            return False
    except s3_client.exceptions.NoSuchKey:
        pass

    save_key(store_arn, make_key(password))
    put_if_changed(s3_client, bucket, STATE_KEY, used)
    logger.info("The website now uses the new password")
    return True
