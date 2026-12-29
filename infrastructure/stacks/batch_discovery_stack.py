"""CDK stack for batch discovery Lambda with S3 checkpointing.

This stack replaces the Step Functions pipeline in discovery_stack.py with a
simpler, more cost-effective single Lambda that uses S3-based checkpointing
for incremental progress.
"""

# CDK names some parameters differently in its classes and its interfaces, so ty
# rejects valid arguments. The "ty: ignore" comments below are only for that.
from aws_cdk import (
    CfnOutput,
    Duration,
    Environment,
    Stack,
)
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_ssm as ssm
from constructs import Construct


class BatchDiscoveryStack(Stack):
    """
    Single Lambda stack for batch event discovery.

    Replaces the Step Functions pipeline with a simpler architecture:
    - Single Lambda with 15-minute timeout
    - S3-based checkpointing for incremental progress
    - EventBridge rule for scheduled execution
    - No DynamoDB table required

    Benefits:
    - ~70% cost reduction compared to Step Functions
    - Simpler architecture (1 Lambda vs 6)
    - Better failure recovery (checkpoint preserves progress)
    - Easier debugging (single CloudWatch log group)
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        data_bucket: s3.IBucket,
        zwiftpower_login_parameter: str,
        processor_lambda: lambda_.Function,
        env_name: str = "prod",
        enable_schedule: bool = True,
        env: Environment | None = None,
        cross_region_references: bool | None = None,
    ) -> None:
        super().__init__(
            scope,
            construct_id,
            env=env,
            cross_region_references=cross_region_references,
        )

        # The ZwiftPower login. CloudFormation cannot create encrypted parameters,
        # so it is created by scripts/aws_setup.py. It uses the AWS managed key,
        # which needs no permission of its own
        zwiftpower_login = ssm.StringParameter.from_secure_string_parameter_attributes(
            self, "ZwiftPowerLogin", parameter_name=zwiftpower_login_parameter
        )

        self._env_name = env_name

        # Create own dependencies layer (no cross-stack reference)
        # This eliminates CloudFormation export conflicts when the layer changes
        self._dependencies_layer = lambda_.LayerVersion(
            self,
            "BatchDiscoveryDependenciesLayer",
            code=lambda_.Code.from_asset(
                "../",
                bundling={
                    "image": lambda_.Runtime.PYTHON_3_12.bundling_image,
                    "platform": "linux/amd64",
                    "command": [
                        "bash",
                        "-c",
                        # Runtime deps come from uv.lock; boto3 is pruned because
                        # the Lambda runtime provides it. CDK runs this as the
                        # host's non-root user with HOME=/, so keep uv's cache
                        # (and uv itself, if the image lacks it) under /tmp.
                        "export UV_CACHE_DIR=/tmp/uv-cache PATH=/tmp/uv/bin:$PATH && "
                        "{ command -v uv >/dev/null || pip install -q --target /tmp/uv uv; } && "
                        "uv export --frozen --no-dev --no-emit-project --no-hashes "
                        "--prune boto3 -o /tmp/requirements.txt && "
                        "pip install -r /tmp/requirements.txt -t /asset-output/python "
                        "--platform manylinux2014_x86_64 --only-binary=:all:",
                    ],
                },
            ),
            compatible_runtimes=[lambda_.Runtime.PYTHON_3_12],
            compatible_architectures=[lambda_.Architecture.X86_64],
            description="KWCC TdZ Batch Discovery dependencies",
        )

        # Batch Discovery Lambda
        # 15-minute timeout allows for significant processing per invocation
        # Progress is saved to S3 checkpoint, so timeout is safe
        # Bundle src/ directory so handler can import src.lambda_handlers...
        self.batch_discovery_lambda = lambda_.Function(
            self,
            "BatchDiscoveryFunction",
            function_name=f"kwcc-tdz-batch-discovery-{env_name}",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.X86_64,
            handler="src.lambda_handlers.batch_discovery.handler",
            code=lambda_.Code.from_asset(
                "../",
                bundling={
                    "image": lambda_.Runtime.PYTHON_3_12.bundling_image,
                    "command": [
                        "bash",
                        "-c",
                        "cp -r src /asset-output/",
                    ],
                },
            ),
            layers=[self._dependencies_layer],
            timeout=Duration.minutes(15),
            memory_size=1024,
            environment={
                "DATA_BUCKET": data_bucket.bucket_name,
                "ZWIFTPOWER_LOGIN_PARAMETER": zwiftpower_login_parameter,
                "PROCESSOR_LAMBDA_ARN": processor_lambda.function_arn,
            },
            log_retention=logs.RetentionDays.TWO_WEEKS,
        )

        # Grant permissions
        data_bucket.grant_read_write(self.batch_discovery_lambda)
        zwiftpower_login.grant_read(self.batch_discovery_lambda)
        processor_lambda.grant_invoke(self.batch_discovery_lambda)

        # EventBridge rule for hourly execution
        # Only enabled for production (CI uses manual invocation)
        if enable_schedule:
            self.hourly_rule = events.Rule(
                self,
                "BatchDiscoveryHourlyRule",
                rule_name=f"kwcc-tdz-batch-discovery-hourly-{env_name}",
                schedule=events.Schedule.cron(minute="30", hour="*"),
                description=(
                    "Run batch discovery hourly at :30 past the hour "
                    "(offset from data fetcher at :05)"
                ),
            )

            self.hourly_rule.add_target(
                targets.LambdaFunction(
                    self.batch_discovery_lambda,  # ty: ignore[invalid-argument-type]
                    retry_attempts=2,
                )  # ty: ignore[invalid-argument-type]
            )
        else:
            self.hourly_rule = None

        # Outputs
        CfnOutput(
            self,
            "BatchDiscoveryLambdaArn",
            value=self.batch_discovery_lambda.function_arn,
            description="ARN of the batch discovery Lambda",
        )

        CfnOutput(
            self,
            "BatchDiscoveryLambdaName",
            value=self.batch_discovery_lambda.function_name,
            description="Name of the batch discovery Lambda",
        )
