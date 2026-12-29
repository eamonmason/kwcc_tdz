"""Step Functions stack for distributed event discovery."""

# CDK names some parameters differently in its classes and its interfaces, so ty
# rejects valid arguments. The "ty: ignore" comments below are only for that.
from aws_cdk import (
    CfnOutput,
    Duration,
    Environment,
    RemovalPolicy,
    Stack,
)
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_ssm as ssm
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct


class DiscoveryStack(Stack):
    """Step Functions pipeline for rider-centric event discovery."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        data_bucket: s3.IBucket,
        zwiftpower_login_parameter: str,
        processor_lambda: lambda_.Function,
        dependencies_layer: lambda_.ILayerVersion,
        env_name: str = "prod",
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

        # 1. DynamoDB staging table for discovered events
        self.staging_table = dynamodb.Table(
            self,
            "DiscoveredEventsStaging",
            table_name=f"kwcc-tdz-discovered-events-{env_name}",
            partition_key=dynamodb.Attribute(
                name="event_id", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="discovered_by", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            time_to_live_attribute="ttl",
        )

        # 2. Load Config Lambda
        self.load_config_lambda = self._create_function(
            "LoadConfigFunction",
            name="load-config",
            module="load_config",
            dependencies_layer=dependencies_layer,
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "DATA_BUCKET": data_bucket.bucket_name,
                "ZWIFTPOWER_LOGIN_PARAMETER": zwiftpower_login_parameter,
            },
        )
        data_bucket.grant_read(self.load_config_lambda)
        zwiftpower_login.grant_read(self.load_config_lambda)

        # 3. Discover Rider Events Lambda
        self.discover_rider_lambda = self._create_function(
            "DiscoverRiderFunction",
            name="rider-events",
            module="discover_rider_events",
            dependencies_layer=dependencies_layer,
            timeout=Duration.seconds(60),  # Per-rider timeout
            memory_size=256,
            environment={
                "STAGING_TABLE": self.staging_table.table_name,
                "ZWIFTPOWER_LOGIN_PARAMETER": zwiftpower_login_parameter,
            },
        )
        self.staging_table.grant_write_data(self.discover_rider_lambda)
        zwiftpower_login.grant_read(self.discover_rider_lambda)

        # 4. Aggregate Events Lambda
        self.aggregate_lambda = self._create_function(
            "AggregateEventsFunction",
            name="aggregate",
            module="aggregate_events",
            dependencies_layer=dependencies_layer,
            timeout=Duration.seconds(60),
            memory_size=256,
            environment={
                "STAGING_TABLE": self.staging_table.table_name,
            },
        )
        self.staging_table.grant_read_data(self.aggregate_lambda)

        # 5. Fetch Event Results Lambda
        self.fetch_event_lambda = self._create_function(
            "FetchEventFunction",
            name="fetch-event",
            module="fetch_event_results",
            dependencies_layer=dependencies_layer,
            timeout=Duration.seconds(120),  # Per-event timeout
            memory_size=512,
            environment={
                "DATA_BUCKET": data_bucket.bucket_name,
                "ZWIFTPOWER_LOGIN_PARAMETER": zwiftpower_login_parameter,
            },
        )
        data_bucket.grant_read_write(self.fetch_event_lambda)
        zwiftpower_login.grant_read(self.fetch_event_lambda)

        # 6. Merge and Process Lambda
        self.merge_process_lambda = self._create_function(
            "MergeProcessFunction",
            name="merge-process",
            module="merge_and_process",
            dependencies_layer=dependencies_layer,
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "DATA_BUCKET": data_bucket.bucket_name,
                "ZWIFTPOWER_LOGIN_PARAMETER": zwiftpower_login_parameter,
                "PROCESSOR_LAMBDA_ARN": processor_lambda.function_arn,
            },
        )
        data_bucket.grant_read_write(self.merge_process_lambda)
        zwiftpower_login.grant_read(self.merge_process_lambda)
        processor_lambda.grant_invoke(self.merge_process_lambda)

        # 7. Create Step Function State Machine
        self.state_machine = self._create_state_machine()

        # Outputs
        CfnOutput(
            self,
            "StagingTableName",
            value=self.staging_table.table_name,
            description="DynamoDB staging table for discovered events",
        )

        CfnOutput(
            self,
            "StateMachineArn",
            value=self.state_machine.state_machine_arn,
            description="ARN of the discovery pipeline state machine",
        )

    def _create_function(
        self,
        construct_id: str,
        *,
        name: str,
        module: str,
        dependencies_layer: lambda_.ILayerVersion,
        timeout: Duration,
        memory_size: int,
        environment: dict[str, str],
    ) -> lambda_.Function:
        """Create one of the pipeline's Lambda functions."""
        return lambda_.Function(
            self,
            construct_id,
            function_name=f"kwcc-tdz-discovery-{name}-{self._env_name}",
            handler=f"src.lambda_handlers.discovery.{module}.handler",
            code=lambda_.Code.from_asset("../src"),
            timeout=timeout,
            memory_size=memory_size,
            environment=environment,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.X86_64,
            layers=[dependencies_layer],
            log_retention=logs.RetentionDays.TWO_WEEKS,
        )

    def _create_state_machine(self) -> sfn.StateMachine:
        """Create the Step Function state machine."""

        # Step 1: Load Config
        load_config_task = tasks.LambdaInvoke(
            self,
            "LoadConfig",
            lambda_function=self.load_config_lambda,  # ty: ignore[invalid-argument-type]
            output_path="$.Payload",
            result_path="$",
        )

        # Step 2: Discover Rider Events (Map with rate limiting)
        discover_rider_task = tasks.LambdaInvoke(
            self,
            "DiscoverRiderEventsTask",
            lambda_function=self.discover_rider_lambda,  # ty: ignore[invalid-argument-type]
            output_path="$.Payload",
        )

        # Add retry for rate limiting
        discover_rider_task.add_retry(
            errors=["TooManyRequestsException", "Lambda.ServiceException"],
            interval=Duration.seconds(5),
            max_attempts=3,
            backoff_rate=2,
        )

        discover_map = sfn.Map(
            self,
            "DiscoverRiderEventsMap",
            max_concurrency=5,  # Rate limiting: 5 concurrent riders
            items_path="$.riders",
            item_selector={
                "rider.$": "$$.Map.Item.Value",
                "stages.$": "$.stages",
            },
            result_path="$.discovered",
        )
        discover_map.item_processor(discover_rider_task)

        # Step 3: Aggregate Events
        aggregate_task = tasks.LambdaInvoke(
            self,
            "AggregateEvents",
            lambda_function=self.aggregate_lambda,  # ty: ignore[invalid-argument-type]
            output_path="$.Payload",
        )

        # Step 4: Fetch Event Results (Map with rate limiting)
        fetch_event_task = tasks.LambdaInvoke(
            self,
            "FetchEventResultsTask",
            lambda_function=self.fetch_event_lambda,  # ty: ignore[invalid-argument-type]
            output_path="$.Payload",
        )

        # Add retry for rate limiting
        fetch_event_task.add_retry(
            errors=["TooManyRequestsException", "Lambda.ServiceException"],
            interval=Duration.seconds(5),
            max_attempts=3,
            backoff_rate=2,
        )

        fetch_map = sfn.Map(
            self,
            "FetchEventResultsMap",
            max_concurrency=3,  # Rate limiting: 3 concurrent events
            items_path="$.unique_events",
            result_path="$.fetched_events",
        )
        fetch_map.item_processor(fetch_event_task)

        # Step 5: Merge and Process
        merge_process_task = tasks.LambdaInvoke(
            self,
            "MergeAndProcess",
            lambda_function=self.merge_process_lambda,  # ty: ignore[invalid-argument-type]
            output_path="$.Payload",
        )

        # Add a check for empty riders (no active stages)
        check_riders = sfn.Choice(self, "CheckRiders")
        check_riders.when(
            sfn.Condition.number_equals("$.riders.length()", 0),
            sfn.Pass(self, "NoActiveStages", comment="No active stages to process"),
        )

        # Chain the steps
        definition = load_config_task.next(check_riders)

        # When there are riders, continue with the pipeline
        check_riders.otherwise(
            discover_map.next(aggregate_task).next(fetch_map).next(merge_process_task)
        )

        return sfn.StateMachine(
            self,
            "DiscoveryPipeline",
            state_machine_name=f"kwcc-tdz-discovery-pipeline-{self._env_name}",
            definition_body=sfn.DefinitionBody.from_chainable(definition),
            timeout=Duration.minutes(30),
            tracing_enabled=True,
        )
