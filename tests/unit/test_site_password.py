"""Tests for the website password, from Parameter Store to the check at the edge."""

import json
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import boto3
import pytest
from botocore.awsrequest import AWSPreparedRequest

from scripts import aws_setup
from src import site_password
from src.json_types import JsonObject
from src.site_password import make_key
from tests.unit.conftest import DATA, REGION, Season

if TYPE_CHECKING:
    from collections.abc import Iterator

CHECK_FILE = Path(__file__).parents[2] / "infrastructure" / "edge" / "site_password.js"
PARAMETER = "/test/site-password"
STORE = "arn:aws:cloudfront::123456789012:key-value-store/abc"
PASSWORD = "sample Password1"
DAY = 86400


def ask_edge(
    key: str | None,
    headers: dict[str, str] | None = None,
    cookie: str | None = None,
    now: float | None = None,
) -> JsonObject:
    """
    Run the real CloudFront function with Node.js.

    Args:
        key: What is in the key-value store, or None if nothing is
        headers: Request headers
        cookie: Value of the access cookie
        now: Current time, in seconds since 1970
    """
    request = {
        "uri": "/gc.html",
        "headers": {k: {"value": v} for k, v in (headers or {}).items()},
        "cookies": {"tdz-access": {"value": cookie}} if cookie else {},
    }
    code = CHECK_FILE.read_text()
    assert "import cf from 'cloudfront';" in code
    script = f"""
        const cf = {{kvs: () => ({{get: async name => {{
            const value = {{key: {json.dumps(key)}}}[name];
            if (!value) throw new Error('KeyNotFound');
            return value;
        }}}})}};
        console.log = () => {{}};
        Date.now = () => {(now or time.time()) * 1000};
        {code.replace("import cf from 'cloudfront';", "")}
        handler({{request: {json.dumps(request)}}})
            .then(answer => process.stdout.write(JSON.stringify(answer)));
    """
    answer = subprocess.run(
        ["node", "--input-type=module"],
        input=script,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(answer.stdout)


def sign_in(password: str = PASSWORD, now: float | None = None) -> str:
    """Give the right password, and get the cookie."""
    key = make_key(password)
    answer = ask_edge(key, {"x-site-key": key}, now=now)
    assert answer["statusCode"] == 200
    return str(answer["cookies"]["tdz-access"]["value"])


class TestEdgeCheck:
    def test_visitor_is_asked_for_the_password(self) -> None:
        answer = ask_edge(make_key(PASSWORD))
        assert answer["statusCode"] == 401
        assert 'type="password"' in answer["body"]["data"]
        assert answer["headers"]["cache-control"]["value"] == "no-store"
        assert "noindex" in answer["headers"]["x-robots-tag"]["value"]

    def test_right_password_gives_a_cookie_that_works(self) -> None:
        key = make_key(PASSWORD)
        answer = ask_edge(key, {"x-site-key": key})
        attributes = answer["cookies"]["tdz-access"]["attributes"]
        assert {"Secure", "HttpOnly"} <= set(attributes.split("; "))
        passed = ask_edge(make_key(PASSWORD), cookie=sign_in())
        assert passed["uri"] == "/gc.html"
        assert "statusCode" not in passed

    @pytest.mark.parametrize("sent", [make_key("wrong"), PASSWORD, "", "x" * 64])
    def test_wrong_password_is_refused(self, sent: str) -> None:
        answer = ask_edge(make_key(PASSWORD), {"x-site-key": sent})
        assert answer["statusCode"] == 401
        assert "cookies" not in answer

    @pytest.mark.parametrize("password", [PASSWORD, "caf\u00e9 100% \u00a35"])
    def test_page_makes_the_same_key_as_the_processor(self, password: str) -> None:
        page = ask_edge(make_key(PASSWORD))["body"]["data"]
        function = re.search(r"async function makeKey.*?\n}\n", page, re.DOTALL)
        assert function
        # A space at the end is easy to add by mistake on a phone
        typed = json.dumps(password + " ")
        made = subprocess.run(
            ["node", "--input-type=module"],
            input=f"{function[0]} process.stdout.write(await makeKey({typed}));",
            capture_output=True,
            text=True,
            check=True,
        )
        assert made.stdout == make_key(password)

    def test_new_password_ends_old_cookies(self) -> None:
        old = sign_in("old password")
        assert ask_edge(make_key("old password"), cookie=old)["uri"]
        assert ask_edge(make_key(PASSWORD), cookie=old)["statusCode"] == 401

    def test_cookie_expires(self) -> None:
        start = time.time()
        cookie = sign_in(now=start)
        key = make_key(PASSWORD)
        assert ask_edge(key, cookie=cookie, now=start + 179 * DAY)["uri"]
        late = ask_edge(key, cookie=cookie, now=start + 181 * DAY)
        assert late["statusCode"] == 401

    def test_cookie_cannot_be_made_or_extended(self) -> None:
        expires, signature = sign_in().split(".")
        later = str(int(expires) + DAY)
        for cookie in (f"{later}.{signature}", f"{expires}.", expires, "x.y", "NaN."):
            answer = ask_edge(make_key(PASSWORD), cookie=cookie)
            assert answer["statusCode"] == 401, cookie

    def test_site_stays_closed_until_a_password_is_saved(self) -> None:
        for headers in ({}, {"x-site-key": ""}, {"x-site-key": make_key(PASSWORD)}):
            answer = ask_edge(None, headers)
            assert answer["statusCode"] == 503
            assert "not been set up" in answer["body"]["data"]

    def test_fits_the_cloudfront_size_limit(self) -> None:
        assert CHECK_FILE.stat().st_size < 10_000

    def test_page_has_no_mark_left_in_it(self) -> None:
        data = ask_edge(make_key(PASSWORD))["body"]["data"]
        assert "MESSAGE" not in data
        assert "headers: {'x-site-key': await makeKey(password)}" in data


class TestPasswordUpdate:
    """The processor passes a new password on to CloudFront."""

    @pytest.fixture(autouse=True)
    def _password(self, season: Season, monkeypatch: pytest.MonkeyPatch) -> None:
        self.season = season
        self.keys: list[str] = []
        self.ssm = boto3.client("ssm", region_name=REGION)
        monkeypatch.setenv("SITE_PASSWORD_PARAMETER", PARAMETER)
        monkeypatch.setenv("SITE_PASSWORD_STORE_ARN", STORE)
        monkeypatch.setattr(site_password, "get_ssm_client", lambda: self.ssm)
        monkeypatch.setattr(
            site_password, "save_key", lambda _arn, key: self.keys.append(key)
        )

    def _save(self, password: str) -> None:
        self.ssm.put_parameter(
            Name=PARAMETER, Value=password, Type="SecureString", Overwrite=True
        )

    def test_key_is_only_sent_when_the_password_changes(self) -> None:
        self._save(PASSWORD)
        for _ in range(3):
            self.season.publish()
        assert self.keys == [make_key(PASSWORD)]
        self._save("another")
        self.season.publish()
        self.season.publish()
        assert self.keys == [make_key(PASSWORD), make_key("another")]

    def test_key_is_sent_to_a_new_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._save(PASSWORD)
        self.season.publish()
        monkeypatch.setenv("SITE_PASSWORD_STORE_ARN", STORE + "2")
        self.season.publish()
        assert self.keys == [make_key(PASSWORD)] * 2

    def test_key_is_sent_again_after_a_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(_arn: str, _key: str) -> None:
            raise RuntimeError("CloudFront is not available")

        self._save(PASSWORD)
        with monkeypatch.context() as patch:
            patch.setattr(site_password, "save_key", fail)
            with pytest.raises(RuntimeError, match="website password"):
                self.season.publish()
        self.season.publish()
        assert self.keys == [make_key(PASSWORD)]

    def test_missing_password_is_reported_after_updating_the_site(self) -> None:
        with pytest.raises(RuntimeError, match="website password"):
            self.season.publish()
        assert "Tour de Zwift" in self.season.page("index.html")
        assert self.keys == []

    def test_password_is_not_stored_or_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._save(PASSWORD)
        self.season.publish()
        stored = self.season.s3.list_objects_v2(Bucket=DATA).get("Contents", [])
        for item in stored:
            body = self.season.s3.get_object(Bucket=DATA, Key=item.get("Key", ""))
            text = body["Body"].read().decode()
            assert PASSWORD not in text
            assert make_key(PASSWORD) not in text
        assert PASSWORD not in caplog.text


def test_key_is_sent_with_the_signature_cloudfront_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Key-value stores need SigV4A, which boto3 can only do with awscrt."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    requests: list[AWSPreparedRequest] = []

    def send(request: AWSPreparedRequest, **_: object) -> "SimpleNamespace":
        requests.append(request)
        headers = {"ETag": "tag-1", "Content-Type": "application/json"}
        return SimpleNamespace(
            status_code=200, headers=headers, content=b"{}", raw=_no_events()
        )

    client = boto3.client("cloudfront-keyvaluestore")
    client.meta.events.register("before-send", send)
    monkeypatch.setattr(site_password.boto3, "client", lambda _name: client)
    site_password.save_key(STORE, "secret-key")

    _, put = requests
    assert put.url.startswith("https://123456789012.cloudfront-kvs.global.api.aws/")
    assert put.method == "PUT"
    headers = {k.lower(): v for k, v in put.headers.items()}
    assert b"AWS4-ECDSA-P256-SHA256" in _as_bytes(headers["authorization"])
    assert _as_bytes(headers["if-match"]) == b"tag-1"
    assert json.loads(_as_bytes(put.body))["Value"] == "secret-key"


def _as_bytes(value: object) -> bytes:
    return value if isinstance(value, bytes) else str(value).encode()


def _no_events() -> "Iterator[bytes]":
    return iter(())


class TestSavePassword:
    @pytest.fixture(autouse=True)
    def _aws(self, season: Season) -> None:  # noqa: ARG002 - replaces AWS
        self.ssm = boto3.client("ssm", region_name=REGION)

    def _save(self, monkeypatch: pytest.MonkeyPatch, *typed: str) -> bool:
        answers = iter(typed)
        monkeypatch.setattr(aws_setup.getpass, "getpass", lambda _: next(answers))
        return aws_setup.save_site_password(PARAMETER)

    def test_password_is_encrypted(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert self._save(monkeypatch, PASSWORD, PASSWORD)
        saved = self.ssm.get_parameter(Name=PARAMETER, WithDecryption=True)["Parameter"]
        assert saved.get("Type") == "SecureString"
        assert saved.get("Value") == PASSWORD
        assert PASSWORD not in caplog.text

    @pytest.mark.parametrize("typed", [("",), (PASSWORD, "different")])
    def test_mistake_saves_nothing(
        self, monkeypatch: pytest.MonkeyPatch, typed: tuple[str, ...]
    ) -> None:
        assert not self._save(monkeypatch, *typed)
        assert not self.ssm.describe_parameters()["Parameters"]
