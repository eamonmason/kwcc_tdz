"""A simulated 2027 season, with ZwiftPower and AWS replaced."""

import importlib
import json
from datetime import UTC, datetime

import boto3
import httpx
import pytest
from bs4 import BeautifulSoup
from moto import mock_aws

from src.fetcher.client import ZwiftPowerClient

DATA, SITE, REGION = "test-data", "test-site", "eu-west-1"
MEDALS = {"\U0001f947": "1", "\U0001f948": "2", "\U0001f949": "3"}

RIDERS = {
    "riders": [
        {"name": "Ann", "zwiftpower_id": "1", "handicap_group": "A3", "gender": "F"},
        {"name": "Bob", "zwiftpower_id": "2", "handicap_group": "B4", "gender": "M"},
    ]
}


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


def table_rows(html: str, section_id: str) -> list[list[str]]:
    """Get the text of each cell in a section's table, with medals as numbers."""
    section = BeautifulSoup(html, "lxml").find(id=section_id)
    rows = []
    for row in section.select("tbody tr") if section else []:
        cells = [" ".join(c.get_text(" ", strip=True).split()) for c in row("td")]
        rows.append([MEDALS.get(cells[0], cells[0]), *cells[1:]])
    return rows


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
        current = utc(2027, 1, 1)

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
                Clock.current = utc(*when)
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

            def put(self, key, data):
                """Store a file in the data bucket."""
                s3.put_object(Bucket=DATA, Key=key, Body=json.dumps(data))

            def delete(self, key):
                s3.delete_object(Bucket=DATA, Key=key)

            def get(self, key):
                return json.loads(s3.get_object(Bucket=DATA, Key=key)["Body"].read())

            def publish(self):
                """Regenerate the website without fetching anything."""
                return processor.handler({"source": "data_fetcher"}, None)

            def stage_table(self, stage, table):
                """Get {rider: (position, stage time, gap)} from a stage page."""
                rows = table_rows(self.page(f"stage_{stage}.html"), table)
                return {r[1]: (r[0], r[2], r[3]) for r in rows}

            def gc_table(self, stage, table):
                """Get {rider: (position, total, gap)} from the GC after a stage."""
                rows = table_rows(self.page("gc.html"), f"{table}-stage-{stage}")
                return {r[1]: (r[0], r[3], r[4]) for r in rows}

            def page(self, name):
                return s3.get_object(Bucket=SITE, Key=name)["Body"].read().decode()

        yield Season()
