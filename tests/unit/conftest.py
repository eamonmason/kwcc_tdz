"""A simulated 2027 season, with ZwiftPower and AWS replaced."""

import importlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from types import ModuleType
from typing import TYPE_CHECKING, Self

import boto3
import httpx
import pytest
from bs4 import BeautifulSoup
from moto import mock_aws

from src.fetcher import client as client_module
from src.fetcher.client import ZwiftPowerClient
from src.json_types import JsonObject

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

DATA, SITE, REGION = "test-data", "test-site", "eu-west-1"

RIDERS: JsonObject = {
    "riders": [
        {"name": "Ann", "zwiftpower_id": "1", "handicap_group": "A3", "gender": "F"},
        {"name": "Bob", "zwiftpower_id": "2", "handicap_group": "B4", "gender": "M"},
    ]
}


def utc(*args: int) -> datetime:
    year, month, day, *time = args
    return datetime(year, month, day, *time, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _signed_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep one test's ZwiftPower sign-in from being used in another."""
    monkeypatch.setattr(client_module, "_saved_sessions", {})


def table_rows(html: str, section_id: str) -> list[list[str]]:
    """
    Get each row of a section's table: place, rider, time or total, gap, stages.

    The rider's name is followed by "Guest" for a guest, and "*" for a penalty.
    """
    section = BeautifulSoup(html, "lxml").find(id=section_id)
    rows = []
    for row in section.select("tbody tr") if section else []:
        cells = [list(cell.stripped_strings) for cell in row(["td", "th"])]
        place, (name, details, *_), time, gap, *stages = cells
        if "guest" in details:
            name += " Guest"
        if row.select(".penalty"):
            name += " *"
        times = [" ".join(" ".join(cell).split()) for cell in stages]
        rows.append([place[0], name, time[0], gap[0], *times])
    return rows


class FakeZwiftPower:
    """
    Serves the ZwiftPower feeds the fetcher uses.

    There are two lists of events: the last 7 days, made on the hour, and the
    last 3 days, which is live.
    """

    def __init__(self) -> None:
        self.events: dict[str, JsonObject] = {}
        self.results: dict[str, list[JsonObject]] = {}
        self.requests: list[str] = []
        self.list_available = self.live_list_available = True
        self.results_available = True
        # Event ID -> {rider ID: number of the category}. Others give 403
        self.sign_ups: dict[str, dict[str, int]] = {}
        self.sign_ups_status = 403

    def add(
        self,
        event_id: str,
        name: str,
        start: datetime,
        *results: tuple[str, str, int],
    ) -> None:
        """Add an event. Results are (rider_id, category, seconds)."""
        self.events[event_id] = {"zid": event_id, "t": name, "tm": start.timestamp()}
        self.results[event_id] = [
            {"zwid": r, "name": r, "pos": i, "category": c, "time": [secs, 0]}
            for i, (r, c, secs) in enumerate(results, 1)
        ]

    def respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(path)
        now = Clock.current
        if path.endswith("event_list_results_7.json") and self.list_available:
            return self._events(7, now.replace(minute=0, second=0))
        is_live_list = request.url.params.get("do") == "zwift_event_list_results"
        if is_live_list and self.live_list_available:
            return self._events(3, now)
        if path.endswith("_signups.json"):
            riders = self.sign_ups.get(path.split("/")[-1].split("_")[0])
            if riders is None:
                return httpx.Response(self.sign_ups_status)
            rows = [
                {"zwid": int(r) if r.isdigit() else r, "label": str(label)}
                for r, label in riders.items()
            ]
            return httpx.Response(200, json={"data": rows})
        if path.startswith("/cache3/results/") and self.results_available:
            event_id = path.split("/")[-1].removesuffix("_view.json")
            return httpx.Response(200, json={"data": self.results[event_id]})
        return httpx.Response(403)

    def _events(self, days: int, until: datetime) -> httpx.Response:
        oldest = (until - timedelta(days=days)).timestamp()
        events = [
            event
            for event in self.events.values()
            if oldest <= event["tm"] <= until.timestamp()
        ]
        return httpx.Response(200, json={"data": events})


class FakeZwift:
    """Serves Zwift's public feed of events to come. By default, a stage has one ride a day."""

    def __init__(self) -> None:
        self.available = True
        self.requests = 0
        self.events: list[JsonObject] = []
        # Category letter -> route, for each Zwift stage. The numbers are real
        routes = {
            1: (3636436865, 3382019812, 2128890027),
            2: (163688809, 54700404, 3314406972),
            3: (3974965857, 576953930, 4258943387),
            4: (2663908549, 3023359358, 3141079998),
            5: (1805916570, 1880443431, 1776635757),
            6: (2627606248, 3662705581, 46799750),
        }
        self.routes = {
            stage: dict(zip("ABC", numbers, strict=True))
            for stage, numbers in routes.items()
        }
        for stage in routes:
            opens = utc(2027, 1, 4, 19) + timedelta(days=7 * (stage - 1))
            for day in range(7):
                self.add(1000 * stage + day, stage, opens + timedelta(days=day))
            # The make-up week uses the same tags
            self.add(1000 * stage + 100, stage, utc(2027, 2, 16, 12 + stage))

    def add(
        self,
        event_id: int,
        stage: int,
        start: datetime,
        name: str = "Stage {} - Tour De Zwift 2027",
        **routes: int,
    ) -> None:
        """Add a ride. To change a category's route, give its letter and number."""
        self.events.append(
            {
                "id": event_id,
                "name": name.format(stage),
                "eventStart": f"{start:%Y-%m-%dT%H:%M:%S}.000+0000",
                "tags": ["tourdezwift2027", f"tourdezwift2027ridestage{stage}"],
                "eventSubgroups": [
                    {"subgroupLabel": letter, "routeId": route}
                    for letter, route in {**self.routes[stage], **routes}.items()
                ],
            }
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if not self.available:
            return httpx.Response(503)
        params = request.url.params
        found = [
            event
            for event in sorted(self.events, key=lambda e: e["eventStart"])
            if params["tags"] in event["tags"]
            and datetime.fromisoformat(event["eventStart"]) > Clock.current
        ]
        start = int(params["start"])
        return httpx.Response(200, json=found[start : start + int(params["limit"])])


class Clock(datetime):
    """The current time, as set by the test."""

    current: Self

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:  # noqa: ARG003
        return cls.current

    @classmethod
    def set(cls, *when: int) -> None:
        year, month, day, *time = when
        cls.current = cls(year, month, day, *time, tzinfo=UTC)


class Season:
    """Runs the real handlers, and reads what they store and publish."""

    def __init__(
        self,
        s3: "S3Client",
        zwiftpower: FakeZwiftPower,
        fetcher: ModuleType,
        processor: ModuleType,
        zwift: FakeZwift,
    ) -> None:
        self.s3 = s3
        self.zp = zwiftpower
        self.zwift = zwift
        self._fetcher = fetcher
        self._processor = processor

    def set_riders(self, riders: JsonObject = RIDERS) -> None:
        self.s3.put_object(
            Bucket=DATA,
            Key="config/tdz-2027/riders.json",
            Body=json.dumps(riders),
        )

    def run(self, *when: int, **event: object) -> JsonObject:
        Clock.set(*when)
        self.zp.requests.clear()
        return self._fetcher.handler(event, None)

    def results(self, stage: str) -> dict[str, tuple[int, int]]:
        """Get {rider name: (raw seconds, penalty)} for a stage."""
        found: dict[str, tuple[int, int]] = {}
        for group in "AB":
            key = f"results/tdz-2027/stage_{stage}_group_{group}.json"
            try:
                body = self.s3.get_object(Bucket=DATA, Key=key)["Body"].read()
            except self.s3.exceptions.NoSuchKey:
                continue
            for r in json.loads(body):
                found[r["rider_name"]] = (
                    r["raw_time_seconds"],
                    r["penalty_seconds"],
                )
        return found

    def put(self, key: str, data: object) -> None:
        """Store a file in the data bucket."""
        self.s3.put_object(Bucket=DATA, Key=key, Body=json.dumps(data))

    def delete(self, key: str) -> None:
        self.s3.delete_object(Bucket=DATA, Key=key)

    def get(self, key: str) -> list[JsonObject]:
        return json.loads(self.s3.get_object(Bucket=DATA, Key=key)["Body"].read())

    def publish(self) -> JsonObject:
        """Regenerate the website without fetching anything."""
        return self._processor.handler({"source": "data_fetcher"}, None)

    def stage_table(self, stage: str, table: str) -> dict[str, tuple[str, str, str]]:
        """Get {rider: (position, stage time, gap)} from a stage page."""
        rows = table_rows(self.page(f"stage_{stage}.html"), table)
        return {r[1]: (r[0], r[2], r[3]) for r in rows}

    def gc_table(self, stage: str, table: str) -> dict[str, tuple[str, str, str]]:
        """Get {rider: (position, total, gap)} from the GC after a stage."""
        rows = table_rows(self.page("gc.html"), f"{table}-stage-{stage}")
        return {r[1]: (r[0], r[2], r[3]) for r in rows}

    def page(self, name: str) -> str:
        return self.s3.get_object(Bucket=SITE, Key=name)["Body"].read().decode()


@pytest.fixture
def season(monkeypatch: pytest.MonkeyPatch) -> Iterator[Season]:
    """A season whose clock and ZwiftPower data the test controls."""

    Clock.set(2027, 1, 1)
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
    monkeypatch.setattr("src.persistence.locking.datetime", Clock)

    zwiftpower = FakeZwiftPower()
    zwift = FakeZwift()
    monkeypatch.setattr(
        "src.fetcher.schedule.open_client",
        lambda: httpx.Client(transport=httpx.MockTransport(zwift.respond)),
    )

    def enter(client: ZwiftPowerClient) -> ZwiftPowerClient:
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
        for module in (fetcher, processor):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(fetcher, "s3_client", s3)
        monkeypatch.setattr(processor, "s3_client", s3)
        monkeypatch.setattr(fetcher, "get_zwiftpower_credentials", lambda: ("", ""))
        monkeypatch.setattr(
            fetcher,
            "invoke_processor_lambda",
            lambda checked_at: processor.handler(
                {
                    "source": "data_fetcher",
                    "checked_at": checked_at.isoformat() if checked_at else None,
                },
                None,
            ),
        )

        yield Season(s3, zwiftpower, fetcher, processor, zwift)
