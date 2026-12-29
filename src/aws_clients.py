"""AWS clients, created on first use so that modules import without AWS."""

from functools import cache
from typing import TYPE_CHECKING

import boto3

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource
    from mypy_boto3_lambda import LambdaClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_ssm import SSMClient


@cache
def get_s3_client() -> "S3Client":
    """Get the shared S3 client."""
    return boto3.client("s3")


@cache
def get_lambda_client() -> "LambdaClient":
    """Get the shared Lambda client."""
    return boto3.client("lambda")


@cache
def get_ssm_client() -> "SSMClient":
    """Get the shared Systems Manager client, for Parameter Store."""
    return boto3.client("ssm")


@cache
def get_dynamodb_resource() -> "DynamoDBServiceResource":
    """Get the shared DynamoDB resource."""
    return boto3.resource("dynamodb")
