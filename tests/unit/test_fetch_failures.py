"""Tests that a fault in one place does not lose results or stop updates."""

import json
from collections.abc import Callable

import pytest
from botocore.exceptions import ClientError

from src.fetcher.client import ZwiftPowerClient
from src.fetcher.exceptions import ZwiftPowerAuthError
from src.fetcher.feed import has_usable_result
from src.json_types import JsonObject
from tests.unit.conftest import DATA, Season, utc

RIDE = "Stage 1 - Tour De Zwift 2027"
START = utc(2027, 1, 5, 18)
BOTH = {"Ann": (2700, 0), "Bob": (2800, 0)}
COPY = "raw/results/tdz-2027/10.json"


@pytest.fixture
def captured(season: Season) -> Season:
    """A season in which both riders have finished event 10."""
    season.set_riders()
    season.zp.add("10", RIDE, START, ("1", "B", 2700), ("2", "B", 2800))
    season.run(2027, 1, 5, 19, 5)
    assert season.results("1a") == BOTH
    return season


class TestSignInError:
    @pytest.fixture(autouse=True)
    def _sign_in_is_down(self, season: Season, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ARG002
        def fail(_: ZwiftPowerClient) -> bool:
            raise ZwiftPowerAuthError("timed out")

        monkeypatch.setattr(ZwiftPowerClient, "authenticate", fail)

    def test_results_are_still_captured_and_published(self, season: Season) -> None:
        season.set_riders()
        season.zp.add("10", RIDE, START, ("1", "B", 2700))
        body = json.loads(season.run(2027, 1, 5, 19, 5)["body"])
        assert body["signed_in"] is False
        assert season.results("1a") == {"Ann": (2700, 0)}
        assert "45:00" in season.page("stage_1a.html")

    def test_check_only_reports_it(self, season: Season) -> None:
        season.zp.add("9", "Some other event", utc(2026, 12, 29, 18))
        body = json.loads(season.run(2026, 12, 30, 9, 5, check_only=True)["body"])
        assert body == {"signed_in": False, "events_with_results": 1}


class TestLoginCannotBeRead:
    @pytest.fixture(autouse=True)
    def _login_is_denied(self, season: Season, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail() -> tuple[str, str]:
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException"}}, "GetParameter"
            )

        monkeypatch.setattr(season._fetcher, "get_zwiftpower_credentials", fail)

    def test_results_are_captured_and_the_alarm_is_raised(self, season: Season) -> None:
        season.set_riders()
        season.zp.add("10", RIDE, START, ("1", "B", 2700))
        with pytest.raises(RuntimeError, match="Could not read the ZwiftPower login"):
            season.run(2027, 1, 5, 19, 5)
        assert season.results("1a") == {"Ann": (2700, 0)}
        assert "45:00" in season.page("stage_1a.html")

    def test_check_only_gives_the_reason(self, season: Season) -> None:
        with pytest.raises(ClientError, match="AccessDenied"):
            season.run(2026, 12, 30, 9, 5, check_only=True)


def _rename_time(row: JsonObject) -> None:
    row["finish"] = row.pop("time")


def _time_in_milliseconds(row: JsonObject) -> None:
    row["time"] = [row["time"][0] * 1000, 0]


def _time_is_zero(row: JsonObject) -> None:
    row["time"] = [0, 0]


def _no_category(row: JsonObject) -> None:
    row["category"] = ""


def _rename_rider_id(row: JsonObject) -> None:
    row["rider"] = row.pop("zwid")


class TestUnreadableResults:
    @pytest.mark.parametrize(
        "change",
        [
            _rename_time,
            _time_in_milliseconds,
            _time_is_zero,
            _no_category,
            _rename_rider_id,
        ],
    )
    def test_change_of_format_keeps_results_and_raises_the_alarm(
        self, captured: Season, change: Callable[[JsonObject], None]
    ) -> None:
        stored = captured.get(COPY)
        for row in captured.zp.results["10"]:
            change(row)
        with pytest.raises(RuntimeError, match="No event results"):
            captured.run(2027, 1, 5, 19, 20)
        assert captured.results("1a") == BOTH
        assert captured.get(COPY) == stored

    def test_one_unreadable_event_does_not_hold_back_the_others(
        self, captured: Season
    ) -> None:
        for row in captured.zp.results["10"]:
            _rename_time(row)
        captured.zp.add("11", RIDE, utc(2027, 1, 5, 19), ("1", "B", 2600))
        captured.run(2027, 1, 5, 20, 5)
        assert captured.results("1a") == {"Ann": (2600, 0), "Bob": (2800, 0)}

    def test_blank_row_does_not_lose_the_event(self, captured: Season) -> None:
        captured.zp.add("10", RIDE, START, ("1", "B", 2690), ("2", "B", 2800))
        rows: list[object] = [None, *captured.zp.results["10"]]
        vars(captured.zp)["results"] = {"10": rows}
        captured.run(2027, 1, 5, 19, 20)
        assert captured.results("1a") == {"Ann": (2690, 0), "Bob": (2800, 0)}

    @pytest.mark.parametrize("data", [5, "error", [None], {"error": "x"}])
    def test_data_is_not_a_list_of_results(
        self, captured: Season, data: object
    ) -> None:
        vars(captured.zp)["results"] = {"10": data}
        with pytest.raises(RuntimeError, match="No event results"):
            captured.run(2027, 1, 5, 19, 20)
        assert captured.results("1a") == BOTH

    def test_unreadable_without_a_stored_copy(self, captured: Season) -> None:
        captured.delete(COPY)
        for row in captured.zp.results["10"]:
            _rename_time(row)
        with pytest.raises(RuntimeError, match="No event results"):
            captured.run(2027, 1, 5, 19, 20)
        assert captured.results("1a") == BOTH

    @pytest.mark.parametrize("key", ["1", "1a"])
    def test_configured_event_ids_can_be_numbers(
        self, captured: Season, key: str
    ) -> None:
        captured.put("config/tdz-2027/event_ids.json", {key: [10]})
        captured.run(2027, 1, 5, 19, 20)
        assert captured.results("1a") == BOTH

    def test_one_finisher_is_enough(self) -> None:
        finisher = {"zwid": 1, "category": "B", "time": [2700, 0]}
        dnf = {"zwid": 2, "category": "B", "time": [0, 0]}
        assert has_usable_result([dnf, finisher])
        assert not has_usable_result([dnf])
        assert not has_usable_result([{**finisher, "category": "Long"}])


class TestStoredCopyFaults:
    @pytest.mark.parametrize(
        "body",
        [
            "",
            "{",
            "[]",
            "null",
            "{}",
            '{"fetched_at": "?", "results": []}',
            '{"fetched_at": "2027-01-05T19:05:00+00:00", "results": null}',
        ],
    )
    def test_damaged_copy_is_fetched_again(self, captured: Season, body: str) -> None:
        captured.s3.put_object(Bucket=DATA, Key=COPY, Body=body)
        # Long enough after the event that a good copy would not be fetched again
        captured.run(2027, 1, 6, 19, 5)
        assert captured.results("1a") == BOTH

        captured.run(2027, 1, 6, 19, 20)
        assert not any("results/10_view.json" in p for p in captured.zp.requests)
        assert captured.results("1a") == BOTH

    @pytest.mark.parametrize("operation", ["get_object", "put_object"])
    def test_s3_error_does_not_lose_the_results(
        self, captured: Season, monkeypatch: pytest.MonkeyPatch, operation: str
    ) -> None:
        captured.zp.add("10", RIDE, START, ("1", "B", 2690), ("2", "B", 2800))

        def fail(*_: object, **__: object) -> None:
            raise ClientError({"Error": {"Code": "SlowDown"}}, operation)

        class FaultyS3:
            """Only the store of event results uses this client."""

            exceptions = captured.s3.exceptions
            get_object = captured.s3.get_object
            put_object = captured.s3.put_object

        monkeypatch.setattr(FaultyS3, operation, fail)
        monkeypatch.setattr(
            "src.persistence.results_cache.EventResultsCache.s3_client", FaultyS3
        )
        captured.run(2027, 1, 5, 19, 20)
        assert captured.results("1a") == {"Ann": (2690, 0), "Bob": (2800, 0)}
