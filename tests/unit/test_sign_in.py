"""Tests for signing in to ZwiftPower through zwift.com."""

from urllib.parse import parse_qs, quote, urlparse

import httpx
import pytest

from src.fetcher.client import ZWIFTPOWER_BASE_URL, ZwiftPowerClient

RETURN_PATH = "/app.php/user/oauth/authenticate/oauthzpsso"
PASSWORD = "correct"
SIGN_IN_PAGE = """
<form action="https://secure.zwift.com/authenticate" method="post">
<input name="username" value=""><input name="password" type="password">
<p class="error-message">{error}</p></form>"""


class FakeSites:
    """
    ZwiftPower and Zwift, as they behave when signing in.

    ZwiftPower adds the session ID to its links until the browser sends cookies.
    Zwift needs the same return address when the login starts and is confirmed.
    """

    def __init__(self, account_error: str = "") -> None:
        self.account_error = account_error
        self.return_address = ""
        self.signed_in = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "secure.zwift.com":
            return self._zwift(request)
        sid = "" if "sid=" in request.headers.get("cookie", "") else "?sid=abc"
        return_address = f"{ZWIFTPOWER_BASE_URL}{RETURN_PATH}{sid}"
        headers = {"set-cookie": "sid=abc; path=/; domain=.zwiftpower.com; secure"}
        path = request.url.path

        if path == "/ucp.php":
            url = f"https://secure.zwift.com/auth?redirect_uri={quote(return_address, safe='')}"
            return httpx.Response(302, headers={**headers, "location": url})
        if path == RETURN_PATH:
            error = self.account_error
            if return_address != self.return_address:
                error = "Incorrect redirect_uri"
            self.signed_in = not error
            return httpx.Response(200, html=f'<div class="panel">{error}</div>')
        text = "Events" if self.signed_in else "Login Required"
        return httpx.Response(200, headers=headers, html=text)

    def _zwift(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            query = parse_qs(urlparse(str(request.url)).query)
            self.return_address = query["redirect_uri"][0]
            return httpx.Response(200, html=SIGN_IN_PAGE.format(error=""))
        if parse_qs(request.content.decode())["password"] != [PASSWORD]:
            error = "Invalid username or password."
            return httpx.Response(200, html=SIGN_IN_PAGE.format(error=error))
        return httpx.Response(302, headers={"location": self.return_address})


def _sign_in(sites: FakeSites, password: str = PASSWORD) -> bool:
    client = ZwiftPowerClient("rider@example.com", password)
    with httpx.Client(
        base_url=ZWIFTPOWER_BASE_URL,
        follow_redirects=True,
        transport=httpx.MockTransport(sites),
    ) as http:
        client._client = http
        return client.authenticate()


def test_sign_in_works() -> None:
    assert _sign_in(FakeSites())


def test_wrong_password_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    assert not _sign_in(FakeSites(), "wrong")
    assert "Zwift did not accept the login: Invalid username" in caplog.text


def test_zwiftpower_refusal_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    assert not _sign_in(FakeSites(account_error="Your account is not linked"))
    assert "but ZwiftPower did not: Your account is not linked" in caplog.text
    assert PASSWORD not in caplog.text
