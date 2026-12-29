"""End-to-end tests of the 2027 season, with ZwiftPower and AWS simulated."""

import importlib
import json
from datetime import UTC, datetime, timedelta

import boto3
import httpx
import pytest
from moto import mock_aws

from src.fetcher.client import ZwiftPowerClient
from src.models.tour import TourConfig

DATA, SITE, REGION = "test-data", "test-site", "eu-west-1"

# Event names are as listed on zwift.com in December 2026
RIDE = "Stage 1 - Tour De Zwift 2027"
SHORT_RACE = "Stage 1 | Race (Short) | Tour de Zwift 2027"
WOMENS_SHORT_RACE = "Stage 1 | Race (Short) | Tour de Zwift 2027 | Women"
LONG_RACE = "Stage 1 | Race (Long) | Tour de Zwift 2027"

RIDERS = {
    "riders": [
        {"name": "Ann", "zwiftpower_id": "1", "handicap_group": "A3", "gender": "F"},
        {"name": "Bob", "zwiftpower_id": "2", "handicap_group": "B4", "gender": "M"},
    ]
}


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


class FakeZwiftPower:
    """Serves the two ZwiftPower feeds the fetcher uses."""

    def __init__(self):
        self.events: dict[str, dict] = {}
        self.results: dict[str, list[dict]] = {}
        self.requests: list[str] = []
        self.list_available = True
        self.results_available = True

    def add(self, event_id, name, start, *results):
        """Add an event. Results are (rider_id, category, seconds)."""
        self.events[event_id] = {"zid": event_id, "t": name, "tm": start.timestamp()}
        self.results[event_id] = [
            {"zwid": r, "name": r, "pos": i, "category": c, "time": [secs, 0]}
            for i, (r, c, secs) in enumerate(results, 1)
        ]

    def respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(path)
        if "event_list" in path and self.list_available:
            return httpx.Response(200, json={"data": list(self.events.values())})
        if path.startswith("/cache3/results/") and self.results_available:
            event_id = path.split("/")[-1].removesuffix("_view.json")
            return httpx.Response(200, json={"data": self.results[event_id]})
        return httpx.Response(403)


@pytest.fixture
def season(monkeypatch):
    """A season whose clock and ZwiftPower data the test controls."""

    class Clock(datetime):
        current = _utc(2027, 1, 1)

        @classmethod
        def now(cls, tz=None):  # noqa: ARG003
            return cls.current

    for name, value in {
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_DEFAULT_REGION": REGION,
        "DATA_BUCKET": DATA,
        "WEBSITE_BUCKET": SITE,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("src.models.tour.datetime", Clock)
    monkeypatch.setattr("src.persistence.results_cache.datetime", Clock)

    zwiftpower = FakeZwiftPower()

    def enter(client):
        client._client = httpx.Client(
            base_url="https://zwiftpower.test",
            transport=httpx.MockTransport(zwiftpower.respond),
        )
        return client

    monkeypatch.setattr(ZwiftPowerClient, "__enter__", enter)
    monkeypatch.setattr(ZwiftPowerClient, "authenticate", lambda _: True)

    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        for bucket in (DATA, SITE):
            s3.create_bucket(
                Bucket=bucket,
                CreateBucketConfiguration={"LocationConstraint": REGION},
            )
        fetcher = importlib.import_module("src.lambda_handlers.data_fetcher")
        processor = importlib.import_module("src.lambda_handlers.processor")
        monkeypatch.setattr(fetcher, "s3_client", s3)
        monkeypatch.setattr(processor, "s3_client", s3)
        monkeypatch.setattr(fetcher, "get_zwiftpower_credentials", lambda: ("", ""))
        monkeypatch.setattr(
            fetcher,
            "invoke_processor_lambda",
            lambda: processor.handler({"source": "data_fetcher"}, None),
        )

        class Season:
            zp = zwiftpower

            def set_riders(self, riders=RIDERS):
                s3.put_object(
                    Bucket=DATA,
                    Key="config/tdz-2027/riders.json",
                    Body=json.dumps(riders),
                )

            def run(self, *when, **event):
                Clock.current = _utc(*when)
                zwiftpower.requests.clear()
                return fetcher.handler(event, None)

            def results(self, stage):
                """Get {rider name: (raw seconds, penalty)} for a stage."""
                found = {}
                for group in "AB":
                    key = f"results/tdz-2027/stage_{stage}_group_{group}.json"
                    try:
                        body = s3.get_object(Bucket=DATA, Key=key)["Body"].read()
                    except s3.exceptions.NoSuchKey:
                        continue
                    for r in json.loads(body):
                        found[r["rider_name"]] = (
                            r["raw_time_seconds"],
                            r["penalty_seconds"],
                        )
                return found

            def page(self, name):
                return s3.get_object(Bucket=SITE, Key=name)["Body"].read().decode()

        yield Season()


def test_stages_match_the_published_schedule():
    stages = TourConfig().stages
    assert [
        (s.number, s.display_route, s.courses[0].option_letter, s.start_datetime)
        for s in stages
    ] == [
        ("1a", "Figure 8", "B", _utc(2027, 1, 4, 16)),
        ("1b", "Tempus Fugit", "C", _utc(2027, 1, 4, 16)),
        ("2", "Libby Hill After Party", "B", _utc(2027, 1, 11, 16)),
        ("3", "Turf N Surf", "C", _utc(2027, 1, 18, 16)),
        ("4", "Climber's Gambit", "B", _utc(2027, 1, 25, 16)),
        ("5", "R.G.V.", "C", _utc(2027, 2, 1, 16)),
        ("6", "Three Little Sisters", "A", _utc(2027, 2, 8, 16)),
    ]


def test_group_ride_letter_decides_the_stage(season):
    season.set_riders()
    season.zp.add("10", RIDE, _utc(2027, 1, 5, 18), ("1", "B", 2700), ("2", "C", 1700))
    season.run(2027, 1, 5, 19, 5)
    assert season.results("1a") == {"Ann": (2700, 0)}
    assert season.results("1b") == {"Bob": (1700, 0)}


def test_stage_1_races_do_not_count(season):
    season.set_riders()
    start = _utc(2027, 1, 5, 18, 30)
    season.zp.add("20", LONG_RACE, start, ("1", "B", 3500), ("2", "C", 3600))
    season.zp.add("21", SHORT_RACE, start, ("1", "B", 1600), ("2", "C", 1600))
    season.zp.add("22", WOMENS_SHORT_RACE, start, ("1", "C", 1650))
    season.zp.add("23", RIDE, _utc(2027, 1, 5, 19), ("2", "C", 1700))
    season.run(2027, 1, 5, 20, 5)
    assert season.results("1a") == {}
    assert season.results("1b") == {"Bob": (1700, 0)}


@pytest.mark.parametrize("stage", TourConfig().stages, ids=lambda s: s.number)
def test_only_monday_5pm_and_6pm_rides_are_penalised(season, stage):
    name = f"Stage {stage.number[0]} - Tour De Zwift 2027"
    letter = stage.courses[0].option_letter
    monday = stage.start_datetime
    starts = {
        monday: 0,
        monday.replace(hour=17): 60,
        monday.replace(hour=18): 60,
        monday.replace(hour=19): 0,
        monday.replace(hour=17) + timedelta(days=1): 0,
        monday.replace(hour=18) + timedelta(days=1): 0,
    }
    riders = [
        {"name": f"R{i}", "zwiftpower_id": str(i), "handicap_group": "A3"}
        for i in range(len(starts))
    ]
    season.set_riders({"riders": riders})
    for i, start in enumerate(starts):
        season.zp.add(str(100 + i), name, start, (str(i), letter, 2700))
    now = monday + timedelta(days=2)
    season.run(now.year, now.month, now.day, 20, 5)
    assert season.results(stage.number) == {
        f"R{i}": (2700, penalty) for i, penalty in enumerate(starts.values())
    }


def test_races_do_not_count_after_stage_1(season):
    season.set_riders()
    season.zp.add(
        "30",
        "Stage 3 | Race (Short) | Tour de Zwift 2027",
        _utc(2027, 1, 19, 18, 30),
        ("1", "C", 2100),
    )
    season.zp.add(
        "31",
        "Stage 3 - Tour De Zwift 2027",
        _utc(2027, 1, 20, 18),
        ("1", "C", 2200),
    )
    season.run(2027, 1, 20, 19, 5)
    assert season.results("3") == {"Ann": (2200, 0)}


def test_riders_added_late_are_scored_from_captured_events(season):
    season.zp.add("10", RIDE, _utc(2027, 1, 4, 19), ("1", "B", 2700))
    season.run(2027, 1, 5, 8, 5)
    assert season.results("1a") == {}
    assert "1a" in season.page("index.html")

    season.set_riders()
    season.zp.results_available = False
    season.run(2027, 1, 25, 8, 5, stage_override="all")
    assert season.results("1a") == {"Ann": (2700, 0)}


def test_last_event_is_captured_after_the_stage_closes(season):
    season.set_riders()
    season.zp.add("10", RIDE, _utc(2027, 1, 11, 15), ("1", "B", 2700))
    season.run(2027, 1, 11, 16, 20)
    assert season.results("1a") == {"Ann": (2700, 0)}
    assert "PROVISIONAL" not in season.page("stage_1a.html").upper()


def test_settled_events_are_not_fetched_again(season):
    season.set_riders()
    season.zp.add("10", RIDE, _utc(2027, 1, 5, 6), ("1", "B", 2700))
    season.run(2027, 1, 5, 19, 5)
    assert any("results/10" in p for p in season.zp.requests)
    season.run(2027, 1, 5, 19, 20)
    assert not any("results/10" in p for p in season.zp.requests)
    assert season.results("1a") == {"Ann": (2700, 0)}


def test_corrections_to_recent_events_are_picked_up(season):
    season.set_riders()
    start = _utc(2027, 1, 5, 18)
    season.zp.add("10", RIDE, start, ("1", "B", 2700))
    season.run(2027, 1, 5, 19, 5)
    season.zp.add("10", RIDE, start, ("1", "B", 2690))
    season.run(2027, 1, 5, 19, 20)
    assert season.results("1a") == {"Ann": (2690, 0)}


def test_zwiftpower_outage_is_reported_and_keeps_results(season):
    season.set_riders()
    season.zp.add("10", RIDE, _utc(2027, 1, 5, 18), ("1", "B", 2700))
    season.run(2027, 1, 5, 19, 5)
    season.zp.list_available = season.zp.results_available = False
    with pytest.raises(RuntimeError, match="discovery failed"):
        season.run(2027, 1, 5, 19, 20)
    assert season.results("1a") == {"Ann": (2700, 0)}


def test_results_feed_failure_alone_is_reported(season):
    """The event list can work while every results feed is refused."""
    season.set_riders()
    season.zp.add("10", RIDE, _utc(2027, 1, 5, 18), ("1", "B", 2700))
    season.zp.results_available = False
    with pytest.raises(RuntimeError, match="No event results"):
        season.run(2027, 1, 5, 19, 5)


def test_website_before_the_tour_starts(season):
    season.run(2026, 12, 30, 9, 5)
    index = season.page("index.html")
    assert "Starts 4 January 2027" in index
    assert "4 January to 15 February 2027" in index
    assert "Complete" not in index
    assert "Tour de Zwift 2026" not in index


def test_check_only_reports_sign_in_without_changing_results(season):
    season.zp.add("9", "Some other event", _utc(2026, 12, 29, 18))
    body = json.loads(season.run(2026, 12, 30, 9, 5, check_only=True)["body"])
    assert body == {"signed_in": True, "events_with_results": 1}
