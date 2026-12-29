"""AWS clients, created on first use so that modules import without AWS."""

from functools import cache
from typing import TYPE_CHECKING

import boto3

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import DynamoDBServiceResource
    from mypy_boto3_lambda import LambdaClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_secretsmanager import SecretsManagerClient


@cache
def get_s3_client() -> "S3Client":
    """Get the shared S3 client."""
    return boto3.client("s3")


@cache
def get_lambda_client() -> "LambdaClient":
    """Get the shared Lambda client."""
    return boto3.client("lambda")


@cache
def get_secretsmanager_client() -> "SecretsManagerClient":
    """Get the shared Secrets Manager client."""
    return boto3.client("secretsmanager")


@cache
def get_dynamodb_resource() -> "DynamoDBServiceResource":
    """Get the shared DynamoDB resource."""
    return boto3.resource("dynamodb")
