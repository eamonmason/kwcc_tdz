"""Compute stack with Lambda functions and EventBridge."""

# CDK names some parameters differently in its classes and its interfaces, so ty
# rejects valid arguments. The "ty: ignore" comments below are only for that.
from aws_cdk import (
    CfnOutput,
    Duration,
    Environment,
    Stack,
)
from aws_cdk import (
    aws_cloudwatch as cloudwatch,
)
from aws_cdk import (
    aws_cloudwatch_actions as cloudwatch_actions,
)
from aws_cdk import (
    aws_events as events,
)
from aws_cdk import (
    aws_events_targets as targets,
)
from aws_cdk import (
    aws_iam as iam,
)
from aws_cdk import (
    aws_lambda as lambda_,
)
from aws_cdk import (
    aws_logs as logs,
)
from aws_cdk import (
    aws_s3 as s3,
)
from aws_cdk import (
    aws_sns as sns,
)
from aws_cdk import (
    aws_ssm as ssm,
)
from constructs import Construct


class ComputeStack(Stack):
    """Stack for compute resources (Lambda, EventBridge)."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        environment: str,
        data_bucket: s3.IBucket,
        website_bucket: s3.IBucket,
        zwiftpower_login_parameter: str,
        site_password_parameter: str,
        site_password_store_arn: str,
        cloudfront_distribution_id: str = "",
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

        # Lambda layer for dependencies only (not src code)
        # Use x86_64 architecture to match the bundling platform
        # Exposed as property for sharing with other stacks
        # NOTE: src/ is NOT included - each Lambda bundles its own src/ code
        # This allows independent deployment of Lambda code without redeploying the layer
        self.dependencies_layer = lambda_.LayerVersion(
            self,
            "DependenciesLayer",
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
            description="KWCC TdZ dependencies",
        )

        # Results Processor Lambda (defined first so we can reference it)
        # Include both src/ and static/ directories for website generation
        self.results_processor = lambda_.Function(
            self,
            "ResultsProcessorLambda",
            function_name=f"kwcc-tdz-results-processor-{environment}",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.X86_64,
            handler="src.lambda_handlers.processor.handler",
            code=lambda_.Code.from_asset(
                "../",
                bundling={
                    "image": lambda_.Runtime.PYTHON_3_12.bundling_image,
                    "command": [
                        "bash",
                        "-c",
                        "cp -r src static /asset-output/",
                    ],
                },
            ),
            layers=[self.dependencies_layer],
            timeout=Duration.minutes(2),
            memory_size=256,
            environment={
                "DATA_BUCKET": data_bucket.bucket_name,
                "WEBSITE_BUCKET": website_bucket.bucket_name,
                "CLOUDFRONT_DISTRIBUTION_ID": cloudfront_distribution_id,
                "SITE_PASSWORD_PARAMETER": site_password_parameter,
                "SITE_PASSWORD_STORE_ARN": site_password_store_arn,
                "ENVIRONMENT": environment,
            },
            log_retention=logs.RetentionDays.TWO_WEEKS,
        )

        # Grant permissions to processor
        data_bucket.grant_read_write(self.results_processor)
        website_bucket.grant_read_write(self.results_processor)

        # Grant what it needs to pass a new site password to CloudFront. Like the
        # login, scripts/aws_setup.py creates the parameter
        ssm.StringParameter.from_secure_string_parameter_attributes(
            self, "SitePassword", parameter_name=site_password_parameter
        ).grant_read(self.results_processor)
        self.results_processor.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "cloudfront-keyvaluestore:DescribeKeyValueStore",
                    "cloudfront-keyvaluestore:PutKey",
                ],
                resources=[site_password_store_arn],
            )
        )

        # Grant CloudFront invalidation permissions
        if cloudfront_distribution_id:
            self.results_processor.add_to_role_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=["cloudfront:CreateInvalidation"],
                    resources=[
                        f"arn:aws:cloudfront::{self.account}:distribution/{cloudfront_distribution_id}"
                    ],
                )
            )

        # Data Fetcher Lambda
        # Bundle src/ directory so handler can import src.lambda_handlers...
        self.data_fetcher = lambda_.Function(
            self,
            "DataFetcherLambda",
            function_name=f"kwcc-tdz-data-fetcher-{environment}",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.X86_64,
            handler="src.lambda_handlers.data_fetcher.handler",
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
            layers=[self.dependencies_layer],
            timeout=Duration.minutes(
                15
            ),  # Increased for Stage 3 processing with rate limiting
            memory_size=512,
            # The next run is only 3 minutes away, so do not also repeat a failed one
            retry_attempts=0,
            environment={
                "DATA_BUCKET": data_bucket.bucket_name,
                "WEBSITE_BUCKET": website_bucket.bucket_name,
                "ZWIFTPOWER_LOGIN_PARAMETER": zwiftpower_login_parameter,
                "PROCESSOR_LAMBDA_ARN": self.results_processor.function_arn,
                "ENVIRONMENT": environment,
            },
            log_retention=logs.RetentionDays.TWO_WEEKS,
        )

        # Grant permissions
        data_bucket.grant_read_write(self.data_fetcher)
        website_bucket.grant_read_write(self.data_fetcher)
        zwiftpower_login.grant_read(self.data_fetcher)

        # Grant data fetcher permission to invoke processor Lambda
        self.results_processor.grant_invoke(self.data_fetcher)

        # EventBridge rule to run every 3 minutes, so results are almost live. A run
        # that is still going when the next one is due makes that one stop.
        # The construct ID and rule name still say "hourly" because changing
        # them would replace the rule.
        # Only enabled for production (CI uses manual invocation)
        if enable_schedule:
            hourly_rule = events.Rule(
                self,
                "HourlyFetchRule",
                rule_name=f"kwcc-tdz-hourly-fetch-{environment}",
                schedule=events.Schedule.cron(minute="*/3", hour="*"),
                description="Fetch ZwiftPower results every 3 minutes",
            )

            hourly_rule.add_target(
                targets.LambdaFunction(
                    self.data_fetcher,  # ty: ignore[invalid-argument-type]
                    retry_attempts=2,
                )  # ty: ignore[invalid-argument-type]
            )

        # Outputs
        CfnOutput(
            self,
            "DataFetcherArn",
            value=self.data_fetcher.function_arn,
            description="ARN of data fetcher Lambda",
        )

        CfnOutput(
            self,
            "ResultsProcessorArn",
            value=self.results_processor.function_arn,
            description="ARN of results processor Lambda",
        )

        # SNS topic for alerts
        self.alerts_topic = sns.Topic(
            self,
            "AlertsTopic",
            topic_name=f"kwcc-tdz-alerts-{environment}",
            display_name="KWCC TdZ Alerts",
        )

        # CloudWatch Alarms
        # Data fetcher errors. ZwiftPower can fail for a moment, so alert only if
        # most runs in 15 minutes fail
        cloudwatch.Alarm(
            self,
            "DataFetcherErrorsAlarm",
            alarm_name=f"kwcc-tdz-data-fetcher-errors-{environment}",
            alarm_description="Data fetcher Lambda errors",
            metric=self.data_fetcher.metric_errors(
                period=Duration.minutes(15),
                statistic="Sum",
            ),
            threshold=3,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cloudwatch_actions.SnsAction(self.alerts_topic))  # ty: ignore[invalid-argument-type]

        # Data fetcher throttles
        cloudwatch.Alarm(
            self,
            "DataFetcherThrottlesAlarm",
            alarm_name=f"kwcc-tdz-data-fetcher-throttles-{environment}",
            alarm_description="Data fetcher Lambda throttles",
            metric=self.data_fetcher.metric_throttles(
                period=Duration.minutes(5),
                statistic="Sum",
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cloudwatch_actions.SnsAction(self.alerts_topic))  # ty: ignore[invalid-argument-type]

        # Processor errors
        cloudwatch.Alarm(
            self,
            "ProcessorErrorsAlarm",
            alarm_name=f"kwcc-tdz-processor-errors-{environment}",
            alarm_description="Results processor Lambda errors",
            metric=self.results_processor.metric_errors(
                period=Duration.minutes(5),
                statistic="Sum",
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cloudwatch_actions.SnsAction(self.alerts_topic))  # ty: ignore[invalid-argument-type]

        CfnOutput(
            self,
            "AlertsTopicArn",
            value=self.alerts_topic.topic_arn,
            description="ARN of alerts SNS topic",
        )
