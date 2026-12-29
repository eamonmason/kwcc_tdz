"""ZwiftPower HTTP client with authentication."""

import logging
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from src.fetcher.exceptions import (
    ZwiftPowerAuthError,
    ZwiftPowerConnectionError,
    ZwiftPowerError,
    ZwiftPowerParseError,
    ZwiftPowerRateLimitError,
)
from src.fetcher.feed import has_usable_result

if TYPE_CHECKING:
    from src.persistence import EventResultsCache

logger = logging.getLogger(__name__)

ZWIFTPOWER_BASE_URL = "https://zwiftpower.com"
OAUTH_LOGIN_URL = (
    "https://zwiftpower.com/ucp.php?mode=login&login=external&oauth_service=oauthzpsso"
)
EVENT_LISTS = (
    "/cache3/lists/0_zwift_event_list_results_7.json",
    "/api3.php?do=zwift_event_list_results",
)
DEFAULT_TIMEOUT = 30.0
# Sign-ins kept between runs, by username. Lambda usually runs the next one in the
# same process, so this saves signing in to Zwift every few minutes
_saved_sessions: dict[str, httpx.Cookies] = {}
MAX_RETRIES = 3
RETRY_DELAY = 5.0


def _page_text(response: httpx.Response, selector: str) -> str:
    """Get the text of the matching parts of a page, to explain a failed login."""
    parts = BeautifulSoup(response.text, "lxml").select(selector)
    text = " ".join(" ".join(part.get_text(" ").split()) for part in parts).strip()
    return text[:300] or f"no reason given (HTTP {response.status_code})"


class ZwiftPowerClient:
    """HTTP client for ZwiftPower with authentication support."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        results_cache: "EventResultsCache | None" = None,
    ) -> None:
        """
        Initialize ZwiftPower client.

        Args:
            username: ZwiftPower/Zwift username
            password: ZwiftPower/Zwift password
            timeout: Request timeout in seconds
            results_cache: Optional store of event results already fetched
        """
        self.username = username
        self.password = password
        self.timeout = timeout
        self.results_cache = results_cache
        # Event results fetched from ZwiftPower, to tell an outage from one bad event
        self.results_fetched = 0
        self.results_failed = 0
        # Whether to read both event lists, or only the live one if it works
        self.read_all_event_lists = True
        self._client: httpx.Client | None = None
        self._authenticated = False

    def __enter__(self) -> "ZwiftPowerClient":
        """Context manager entry."""
        self._client = httpx.Client(
            base_url=ZWIFTPOWER_BASE_URL,
            timeout=self.timeout,
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
            },
        )
        return self

    def __exit__(self, *_: object) -> None:
        """Context manager exit."""
        if self._client:
            self._client.close()
            self._client = None
        self._authenticated = False

    @property
    def client(self) -> httpx.Client:
        """Get the HTTP client, raising if not initialized."""
        if self._client is None:
            raise RuntimeError("ZwiftPowerClient must be used as context manager")
        return self._client

    def authenticate(self) -> bool:
        """
        Authenticate with ZwiftPower using Zwift OAuth SSO.

        A sign-in from an earlier run is used again while ZwiftPower accepts it.

        Returns:
            True if authentication successful

        Raises:
            ZwiftPowerAuthError: If authentication fails
        """
        if not self.username or not self.password:
            logger.warning("No credentials provided, continuing without auth")
            return False

        if self._resume_session(self.username):
            logger.info("Still signed in to ZwiftPower")
            return True

        logger.info("Authenticating with ZwiftPower via Zwift OAuth...")

        try:
            # Step 1: Start OAuth flow - redirects to Zwift login.
            # Get the cookies from the home page first. Without them, ZwiftPower
            # adds a session ID to the return address it gives to Zwift, but not
            # when it later confirms the login, so Zwift rejects it
            self.client.get("/")
            response = self.client.get(OAUTH_LOGIN_URL)

            if "zwift.com" not in str(response.url):
                logger.warning("OAuth did not redirect to Zwift login page")
                return False

            logger.debug(f"Redirected to Zwift login: {response.url}")

            # Step 2: Parse the Zwift login form
            soup = BeautifulSoup(response.text, "lxml")
            login_form = soup.find("form")

            if not login_form:
                logger.warning("No login form found on Zwift page")
                return False

            # Get form action and fields
            action = str(login_form.get("action") or "")
            form_data: dict[str, str] = {}
            for inp in login_form.find_all("input"):
                name = str(inp.get("name") or "")
                if name:
                    form_data[name] = str(inp.get("value") or "")

            # Fill in credentials
            if "username" in form_data:
                form_data["username"] = self.username
            elif "email" in form_data:
                form_data["email"] = self.username
            form_data["password"] = self.password

            # Determine submit URL
            if action.startswith("http"):
                submit_url = action
            elif action.startswith("/"):
                parsed = urlparse(str(response.url))
                submit_url = f"{parsed.scheme}://{parsed.netloc}{action}"
            else:
                submit_url = str(response.url)

            # Step 3: Submit login form
            logger.debug(f"Submitting login to: {submit_url}")
            login_response = self.client.post(
                submit_url,
                data=form_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

            # Step 4: Check if we're back on ZwiftPower
            if "zwiftpower.com" not in str(login_response.url):
                reason = _page_text(login_response, ".error-message")
                logger.warning(f"Zwift did not accept the login: {reason}")
                return False

            # Verify authentication by accessing a protected resource
            verify_response = self.client.get("/events.php")
            if "Login Required" in verify_response.text:
                reason = _page_text(login_response, ".panel")
                logger.warning(
                    f"Zwift accepted the login but ZwiftPower did not: {reason}"
                )
                return False

            self._authenticated = True
            _saved_sessions[self.username] = httpx.Cookies(self.client.cookies)
            logger.info("Successfully authenticated with ZwiftPower via OAuth")
            return True

        except httpx.HTTPError as e:
            raise ZwiftPowerAuthError(f"OAuth authentication failed: {e}") from e

    def forget_sign_in(self) -> None:
        """Sign in afresh next time, such as to test a new password."""
        _saved_sessions.pop(self.username or "", None)

    def _resume_session(self, username: str) -> bool:
        """Use the last run's sign-in, if there is one and it still works."""
        cookies = _saved_sessions.pop(username, None)
        if cookies is None:
            return False
        self.client.cookies = cookies
        try:
            response = self.client.get("/events.php")
            works = response.is_success and "Login Required" not in response.text
        except httpx.HTTPError:
            works = False
        if works:
            self._authenticated = True
            _saved_sessions[username] = httpx.Cookies(self.client.cookies)
        else:
            self.client.cookies = httpx.Cookies()
        return works

    def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        retry: bool = True,
    ) -> httpx.Response:
        """
        Make a GET request to ZwiftPower.

        Args:
            path: URL path (e.g., "/events.php")
            params: Query parameters
            retry: Whether to retry on failure

        Returns:
            HTTP response

        Raises:
            ZwiftPowerConnectionError: On network error
            ZwiftPowerRateLimitError: On rate limiting
        """
        retries = MAX_RETRIES if retry else 1

        for attempt in range(retries):
            try:
                response = self.client.get(path, params=params)

                if response.status_code == 429:
                    if attempt < retries - 1:
                        delay = RETRY_DELAY * (2**attempt)
                        logger.warning(f"Rate limited, retrying in {delay}s...")
                        time.sleep(delay)
                        continue
                    raise ZwiftPowerRateLimitError("Rate limited by ZwiftPower")

                response.raise_for_status()
                return response

            except httpx.HTTPStatusError as e:
                # 4xx responses are permanent (429 is handled above). Events
                # without results return 404, so retrying costs 15s each.
                if e.response.status_code >= 500 and attempt < retries - 1:
                    delay = RETRY_DELAY * (2**attempt)
                    logger.warning(
                        f"Request failed ({e.response.status_code}), "
                        f"retrying in {delay}s..."
                    )
                    time.sleep(delay)
                    continue
                raise ZwiftPowerConnectionError(f"HTTP error: {e}") from e

            except httpx.RequestError as e:
                if attempt < retries - 1:
                    delay = RETRY_DELAY * (2**attempt)
                    logger.warning(f"Connection error, retrying in {delay}s...")
                    time.sleep(delay)
                    continue
                raise ZwiftPowerConnectionError(f"Connection error: {e}") from e

        raise ZwiftPowerConnectionError("Max retries exceeded")

    def get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Make a GET request and parse JSON response.

        Args:
            path: URL path
            params: Query parameters

        Returns:
            Parsed JSON data
        """
        response = self.get(path, params)
        return response.json()

    def get_html(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> BeautifulSoup:
        """
        Make a GET request and parse HTML response.

        Args:
            path: URL path
            params: Query parameters

        Returns:
            BeautifulSoup parsed HTML
        """
        response = self.get(path, params)
        return BeautifulSoup(response.text, "lxml")

    @property
    def is_authenticated(self) -> bool:
        """Check if client is authenticated."""
        return self._authenticated

    def _get_data(self, paths: list[str]) -> list[dict[str, Any]]:
        """
        Get the "data" list from the first endpoint that has one.

        Raises:
            ZwiftPowerConnectionError: If no endpoint gave a usable answer. An
                expired login looks like this, so it must not pass as "no data".
        """
        answered = False
        for path in paths:
            try:
                data = self.get(path).json()
            except Exception as e:
                logger.debug(f"Endpoint {path} failed: {e}")
                continue
            if not isinstance(data, dict) or "data" not in data:
                continue
            found = data["data"]
            if not found:
                answered = True
            elif isinstance(found, list):
                # A list with nothing usable in it is a fault, not "no data"
                rows = [row for row in found if isinstance(row, dict)]
                if rows:
                    return rows

        if not answered:
            raise ZwiftPowerConnectionError(f"No usable response from {paths}")
        return []

    def get_events_with_results(self) -> list[dict[str, Any]]:
        """
        Get the events with results from the past 7 days.

        ZwiftPower has a live list of the last 3 days, and a list of the last 7
        days that is made about once an hour. The live one has new events
        sooner. The other finds events missed if the fetcher was not running. If
        read_all_event_lists is off, it is only read if the live one fails.

        Returns:
            List of event dictionaries

        Raises:
            ZwiftPowerConnectionError: If neither list could be read
        """
        events: dict[str, dict[str, Any]] = {}
        errors = []
        for path in EVENT_LISTS if self.read_all_event_lists else EVENT_LISTS[::-1]:
            if events and not self.read_all_event_lists:
                break
            try:
                rows = self._get_data([path])
            except ZwiftPowerConnectionError as e:
                logger.warning(f"Could not read an event list: {e}")
                errors.append(e)
                continue
            events.update({str(row["zid"]): row for row in rows if row.get("zid")})

        if len(errors) == len(EVENT_LISTS):
            raise errors[0]
        return list(events.values())

    def get_sign_ups(self, event_id: str) -> list[dict[str, Any]] | None:
        """
        Get who has signed up for an event.

        Returns:
            A row for each rider, or None if ZwiftPower has not made the list yet

        Raises:
            ZwiftPowerError: If ZwiftPower could not be read
        """
        path = f"/cache3/results/{event_id}_signups.json"
        try:
            data = self.get(path, retry=False).json()
        except ZwiftPowerConnectionError as e:
            cause = e.__cause__
            # ZwiftPower also answers 403 for a file that does not exist
            if isinstance(cause, httpx.HTTPStatusError) and (
                cause.response.status_code in (403, 404)
            ):
                return None
            raise
        except ValueError as e:
            raise ZwiftPowerParseError(f"Sign-ups are not JSON: {e}") from e
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ZwiftPowerParseError("Sign-ups are not a list")
        return [row for row in rows if isinstance(row, dict)]

    def get_event_results(self, event_id: str | int) -> list[dict[str, Any]]:
        """
        Get results for a specific event, from the results cache if current.

        If ZwiftPower fails, or none of its results can be read, the last results
        captured are used, so that riders do not disappear from the published
        results.

        Args:
            event_id: ZwiftPower event ID

        Returns:
            List of result dictionaries

        Raises:
            ZwiftPowerError: If there are no results from any source
        """
        event_id = str(event_id)
        cache = self.results_cache

        if cache:
            current = cache.get_current(event_id)
            if current is not None:
                return current

        try:
            results = self._get_data(
                [
                    f"/cache3/results/{event_id}_view.json",
                    f"/api3.php?do=event_results&zid={event_id}",
                ]
            )
            if results and not has_usable_result(results):
                raise ZwiftPowerParseError(
                    f"No usable result in event {event_id}: {len(results)} rows"
                )
        except ZwiftPowerError as e:
            logger.warning(f"Could not get results for event {event_id}: {e}")
            self.results_failed += 1
            last_known = cache.get_last_known(event_id) if cache else None
            if last_known is None:
                raise
            logger.warning(f"Using last known results for event {event_id}")
            return last_known

        self.results_fetched += 1
        if cache and results:
            cache.save(event_id, results)
        elif cache:
            # An event does not lose all its riders, so do not trust an empty list
            return cache.get_last_known(event_id) or []
        return results
