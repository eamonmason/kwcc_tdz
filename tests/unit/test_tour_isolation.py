"""Tests that one year's data cannot leak into another."""

import importlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from types import ModuleType
from typing import TYPE_CHECKING

import boto3
import httpx
import pytest
from moto import mock_aws

from src.fetcher.client import ZwiftPowerClient
from src.fetcher.events import find_tdz_race_events_with_timestamps
from src.fetcher.exceptions import (
    ZwiftPowerConnectionError,
    ZwiftPowerEventNotFoundError,
)
from src.json_types import JsonObject
from src.models import RiderRegistry

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

BUCKET = "test-data"
REGION = "eu-west-1"


def _ts(*args: int) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp())


def _find(events: list[JsonObject]) -> list[tuple[str, datetime | None]]:
    return find_tdz_race_events_with_timestamps(
        ZwiftPowerClient(),
        "1",
        "Test Route",
        datetime(2027, 1, 4, 16, tzinfo=UTC),
        datetime(2027, 1, 11, 16, tzinfo=UTC),
        preloaded_events=events,
        event_search_patterns=["stage 1"],
    )


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator["S3Client"]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("DATA_BUCKET", BUCKET)
    monkeypatch.setenv("WEBSITE_BUCKET", BUCKET)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        yield s3


def _handler_module(name: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load a handler with clients created inside the AWS mock."""
    module = importlib.import_module(f"src.lambda_handlers.{name}")
    monkeypatch.setattr(module, "s3_client", boto3.client("s3", region_name=REGION))
    return module


class TestEventWindow:
    def test_previous_year_event_is_never_selected(self) -> None:
        old = {"id": "1", "name": "Tour de Zwift Stage 1", "timestamp": _ts(2026, 1, 6)}
        with pytest.raises(ZwiftPowerEventNotFoundError):
            _find([old])

    def test_previous_year_event_with_matching_route_is_excluded(self) -> None:
        old = {
            "id": "1",
            "name": "Tour de Zwift Stage 1 Test Route",
            "timestamp": _ts(2026, 1, 6),
        }
        new = {
            "id": "2",
            "name": "Tour de Zwift Stage 1",
            "timestamp": _ts(2027, 1, 5, 18),
        }
        assert [eid for eid, _ in _find([old, new])] == ["2"]


class TestManualResults:
    def test_only_loaded_for_their_own_tour(
        self, aws: "S3Client", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        processor = _handler_module("processor", monkeypatch)
        result = {
            "rider_name": "Test Rider",
            "rider_id": "1",
            "stage_number": "1",
            "raw_time_seconds": 2400,
            "handicap_seconds": 0,
            "raw_position": 1,
        }
        aws.put_object(
            Bucket=BUCKET,
            Key="results/manual/tdz-2026/stage_1_group_B.json",
            Body=json.dumps([result]),
        )
        load = processor.load_manual_results_from_s3
        assert len(load(BUCKET, "1", "B", "tdz-2026", RiderRegistry())[0]) == 1
        assert load(BUCKET, "1", "B", "tdz-2027", RiderRegistry()) == ([], [])


class TestClientRetries:
    def _requests_made(self, status: int, monkeypatch: pytest.MonkeyPatch) -> int:
        calls: list[httpx.Request] = []
        monkeypatch.setattr("src.fetcher.client.time.sleep", lambda _: None)

        def respond(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(status)

        client = ZwiftPowerClient()
        client._client = httpx.Client(
            base_url="https://example.test", transport=httpx.MockTransport(respond)
        )
        with pytest.raises(ZwiftPowerConnectionError):
            client.get("/x")
        return len(calls)

    def test_missing_page_is_not_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._requests_made(404, monkeypatch) == 1

    def test_server_error_is_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._requests_made(503, monkeypatch) == 3
