"""WaterSmart client to connect & scrape data."""

from __future__ import annotations

from asyncio import Lock
from collections.abc import Iterator
from contextlib import contextmanager
import datetime as dt
import logging
import re
from typing import TypedDict, cast

import aiohttp
from bs4 import BeautifulSoup, PageElement, Tag
from yarl import URL

# Account number format will vary between municipality, so
# match on a string of non-whitespace characters.
ACCOUNT_NUMBER_RE = re.compile(r"^\S+$")

# Some WaterSmart portals (and the WAFs/CDNs in front of them) reject or serve
# different content to non-browser HTTP clients. Home Assistant's shared aiohttp
# session sends a non-browser User-Agent, which causes the login POST to fail
# authentication even with valid credentials. Send browser-like headers on the
# requests this client makes so the authenticated flow looks like a browser.
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_EBMUD_WATERSMART = URL("https://ebmud.watersmart.com")
_EBMUD_CAS = URL("https://cas.ebmud.com")
_EBMUD_LOGIN = _EBMUD_CAS / "cas"
_EBMUD_CALLBACK = _EBMUD_WATERSMART / "saml/module.php/saml/sp/saml2-acs.php/ebmud_live"
_EBMUD_LANDING = _EBMUD_WATERSMART / "index.php/ebmudSaml/landing"
_EBMUD_COMPLETE_LOGIN = _EBMUD_WATERSMART / "index.php/ebmudSaml/login"

_EBMUD_START = (_EBMUD_WATERSMART / "index.php/welcome/login").with_query(forceEmail=1)
_EBMUD_CHART = _EBMUD_WATERSMART / "index.php/rest/v1/Chart/RealTimeChart"
_REDIRECTS = {301, 302, 303, 307, 308}
_LOGGER = logging.getLogger(__name__)


def uses_ebmud_login(hostname: str) -> bool:
    """Return whether this provider requires a private EBMUD login session."""
    return hostname.lower() == "ebmud"


@contextmanager
def _ebmud_errors(stage: str) -> Iterator[None]:
    """Keep identity-provider URLs out of diagnostics.

    Raises:
        aiohttp.ClientError: If the portal response or transport fails.
    """
    try:
        yield
    except aiohttp.ClientResponseError as err:
        message = f"EBMUD {stage} failed (HTTP {err.status})"
    except (aiohttp.ClientError, ValueError):
        message = f"Invalid EBMUD {stage} response"
    else:
        return
    raise aiohttp.ClientError(message) from None


class AuthenticationError(Exception):
    """Authentication Error."""

    def __init__(self, errors: list[str] | None = None) -> None:
        """Initialize."""
        self._errors = errors


class InvalidAccountNumberError(Exception):
    """Invalid account number Error."""


class ScrapeError(Exception):
    """Scrape Error."""


class UsageHistoryPayload(TypedDict):
    """UsageHistoryPayload class."""

    data: UsageHistory


class UsageHistory(TypedDict):
    """UsageHistory class."""

    series: list[UsageRecord]


class UsageRecord(TypedDict):
    """UsageRecord class."""

    read_datetime: int
    gallons: float | None
    leak_gallons: int | None
    flags: None


class WaterSmartClient:
    """WaterSmart Client."""

    def __init__(
        self,
        hostname: str,
        username: str,
        password: str,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Initialize."""
        self._hostname = hostname
        self._username = username
        self._password = password
        self._session = session or aiohttp.ClientSession()
        self._ebmud_lock = Lock()
        self._account_number: str | None = None
        self._authenticated_at: dt.datetime | None = None

    async def async_get_account_number(self) -> str | None:
        """Authenticate the client.

        Returns:
            The account number.
        """

        if uses_ebmud_login(self._hostname):
            async with self._ebmud_lock:
                if self._authenticated_at is None:
                    await self._authenticate_if_needed()
        else:
            await self._authenticate_if_needed()
        return self._account_number

    async def async_get_hourly_data(self) -> list[UsageRecord]:
        """Get hourly water usage data.

        Returns:
            The objects in the response data.
        """

        if uses_ebmud_login(self._hostname):
            async with self._ebmud_lock:
                return await self._ebmud_hourly_data()

        await self._authenticate_if_needed()
        session = self._session
        hostname = self._hostname
        response = await session.get(
            f"https://{hostname}.watersmart.com/index.php/rest/v1/Chart/RealTimeChart",
            headers=_DEFAULT_HEADERS,
        )
        response_json: UsageHistoryPayload = await response.json()

        return response_json["data"]["series"]

    async def _authenticate_if_needed(self) -> None:
        if not self._authenticated_at or self._authenticated_at < dt.datetime.now(
            tz=dt.UTC
        ) - dt.timedelta(minutes=10):
            await self._authenticate()
        self._authenticated_at = dt.datetime.now(tz=dt.UTC)

    async def _authenticate(self) -> None:
        ebmud = uses_ebmud_login(self._hostname)
        if ebmud:
            # Only enter the interactive login flow with a fresh private jar.
            self._session.cookie_jar.clear()
            with _ebmud_errors("sign-in"):
                soup = await self._login_ebmud()
        else:
            soup = await self._login_with_password()

        errors = [error.text.strip() for error in soup.select(".error-message")]
        errors = [error for error in errors if error]

        if len(errors):
            if ebmud:
                raise AuthenticationError
            raise AuthenticationError(errors)

        account = _assert_node(
            soup.find(id="account-navigation"), "Missing #account-navigation"
        )
        account_number_title = _assert_node(
            account.find(lambda node: node.get_text(strip=True) == "Account Number"),
            "Missing tag with string content `Account Number` under #account-navigation",
        )
        account_section = account_number_title.parent
        account_number_title.extract()

        account_number = account_section.text.strip()

        if not ACCOUNT_NUMBER_RE.match(account_number):
            if ebmud:
                msg = "Invalid EBMUD account number"
                raise InvalidAccountNumberError(msg)
            self._account_number = None
            raise InvalidAccountNumberError("invalid account number: " + account_number)

        if (
            ebmud
            and self._account_number is not None
            and self._account_number != account_number
        ):
            msg = "EBMUD returned a different water account after sign-in"
            raise ScrapeError(msg)
        self._account_number = account_number

    async def _login_with_password(self) -> BeautifulSoup:
        session = self._session
        hostname = self._hostname
        login_response = await session.post(
            f"https://{hostname}.watersmart.com/index.php/welcome/login?forceEmail=1",
            data={
                "token": "",
                "email": self._username,
                "password": self._password,
            },
            headers=_DEFAULT_HEADERS,
        )
        login_response_text = await login_response.text()
        soup = BeautifulSoup(login_response_text, "html.parser")

        login_refresh_token_node = soup.find("input", {"name": "loginRefreshToken"})
        login_refresh_token = (
            login_refresh_token_node.get("value", "")
            if login_refresh_token_node
            else None
        )

        if login_refresh_token:
            login_response = await session.post(
                f"https://{hostname}.watersmart.com/index.php/welcome/login?forceEmail=1",
                data={
                    "token": "",
                    "loginRefreshToken": login_refresh_token,
                    "email": self._username,
                    "password": self._password,
                },
                headers=_DEFAULT_HEADERS,
            )
            login_response_text = await login_response.text()
            soup = BeautifulSoup(login_response_text, "html.parser")

        return soup

    async def _ebmud_hourly_data(self) -> list[UsageRecord]:
        if self._authenticated_at is not None:
            try:
                series = await self._ebmud_chart(cached_session=True)
            except ScrapeError:
                # Try a clean sign-in on the next poll after unexpected portal HTML.
                self._authenticated_at = None
                raise
            if series is not None:
                return series
            _LOGGER.debug("EBMUD usage session rejected, signing in again")

        self._authenticated_at = None
        await self._authenticate()
        series = await self._ebmud_chart()
        if series is None:
            msg = "EBMUD requested sign-in immediately after authentication"
            raise ScrapeError(msg)
        self._authenticated_at = dt.datetime.now(tz=dt.UTC)
        _LOGGER.debug("EBMUD sign-in completed and usage retrieved")
        return series

    async def _ebmud_chart(
        self, *, cached_session: bool = False
    ) -> list[UsageRecord] | None:
        """Return None when the portal requests a new sign-in.

        Raises:
            ScrapeError: If the portal returns an unexpected page or payload.
        """
        with _ebmud_errors("usage"):
            response = await self._session.get(
                _EBMUD_CHART, headers=_DEFAULT_HEADERS, allow_redirects=False
            )
            try:
                if response.status == 401:
                    return None
                # EBMUD also returns 403 for a signed-out chart. A denial after
                # fresh authentication, or an explicit backoff, must still surface.
                if (
                    response.status == 403
                    and cached_session
                    and "Retry-After" not in response.headers
                ):
                    _LOGGER.debug("EBMUD chart returned HTTP 403 for a cached session")
                    return None
                if response.status in _REDIRECTS:
                    target = _EBMUD_CHART.join(
                        URL(response.headers.get("Location", ""))
                    )
                    if target.origin() == _EBMUD_CAS or target.with_query(None) in {
                        _EBMUD_START.with_query(None),
                        _EBMUD_WATERSMART / "index.php/ebmudSaml/auth",
                        _EBMUD_LANDING,
                    }:
                        return None
                    msg = "Unexpected EBMUD usage redirect"
                    raise ScrapeError(msg)
                response.raise_for_status()
                if response.content_type == "text/html":
                    page = BeautifulSoup(await response.text(), "html.parser")
                    if page.select_one(
                        'form:has(input[name="username"]):has(input[name="upassword"])'
                    ):
                        return None
                    msg = "Unexpected EBMUD usage page"
                    raise ScrapeError(msg)
                try:
                    payload = await response.json()
                except (aiohttp.ContentTypeError, ValueError):
                    msg = "Unreadable EBMUD usage data"
                    raise ScrapeError(msg) from None
                match payload:
                    case {"data": {"series": list() as records}}:
                        return cast("list[UsageRecord]", records)
                    case _:
                        msg = "Unexpected EBMUD usage data"
                        raise ScrapeError(msg)
            finally:
                response.release()

    async def _login_ebmud(self) -> BeautifulSoup:
        session = self._session
        response = await session.get(
            _EBMUD_START, headers=_DEFAULT_HEADERS, allow_redirects=False
        )
        response = await self._follow_ebmud_redirects(response)
        response.raise_for_status()
        response_url = response.url
        page = BeautifulSoup(await response.text(), "html.parser")
        # An existing CAS session can return an assertion without a password form.
        form = page.select_one('form:has(input[type="hidden"][name="SAMLResponse"])')
        if response_url.origin() == _EBMUD_CAS and form is None:
            page, response_url = await self._submit_ebmud_credentials(
                page, response_url
            )
            form = page.select_one(
                'form:has(input[type="hidden"][name="SAMLResponse"])'
            )
            if form is None and page.select_one(
                'input[type="password"][name="upassword"]'
            ):
                raise AuthenticationError
        if response_url.origin() == _EBMUD_WATERSMART:
            if page.select_one("#account-navigation"):
                return page
            if response_url.with_query(None) == _EBMUD_LANDING:
                return await self._complete_ebmud_login()
            msg = "Unexpected EBMUD sign-in form"
            raise ScrapeError(msg)

        if (
            form is None
            or response_url.join(URL(str(form.get("action", "")))) != _EBMUD_CALLBACK
        ):
            msg = "Unexpected EBMUD SAML response"
            raise ScrapeError(msg)

        response = await session.post(
            _EBMUD_CALLBACK,
            data={
                name: value
                for name, value in _hidden_fields(form).items()
                if name in {"SAMLResponse", "RelayState"}
            },
            headers={**_DEFAULT_HEADERS, "Origin": str(_EBMUD_CAS)},
            allow_redirects=False,
        )
        response = await self._follow_ebmud_redirects(response)
        response.raise_for_status()
        page = BeautifulSoup(await response.text(), "html.parser")

        # The landing page completes the WaterSmart session through window.location.
        if response.url.with_query(None) == _EBMUD_LANDING:
            return await self._complete_ebmud_login()
        if response.url.origin() != _EBMUD_WATERSMART:
            msg = "Unexpected EBMUD dashboard origin"
            raise ScrapeError(msg)
        return page

    async def _complete_ebmud_login(self) -> BeautifulSoup:
        response = await self._session.get(
            _EBMUD_COMPLETE_LOGIN,
            headers={**_DEFAULT_HEADERS, "Referer": str(_EBMUD_LANDING)},
            allow_redirects=False,
        )
        response = await self._follow_ebmud_redirects(response)
        response.raise_for_status()
        if response.url.origin() != _EBMUD_WATERSMART:
            msg = "Unexpected EBMUD dashboard origin"
            raise ScrapeError(msg)
        return BeautifulSoup(await response.text(), "html.parser")

    async def _submit_ebmud_credentials(
        self, page: BeautifulSoup, url: URL
    ) -> tuple[BeautifulSoup, URL]:
        form = page.select_one(
            'form:has(input[name="username"]):has(input[type="password"][name="upassword"])'
        )
        if form is None or url.join(URL(str(form.get("action", "")))) != _EBMUD_LOGIN:
            msg = "Unexpected EBMUD sign-in form"
            raise ScrapeError(msg)

        credentials = _hidden_fields(form)
        credentials.update(username=self._username, upassword=self._password)
        response = await self._session.post(
            _EBMUD_LOGIN,
            data=credentials,
            headers={
                **_DEFAULT_HEADERS,
                "Origin": str(_EBMUD_CAS),
                "Referer": str(url.with_query(None)),
            },
            allow_redirects=False,
        )
        response = await self._follow_ebmud_redirects(response)
        response.raise_for_status()
        return BeautifulSoup(await response.text(), "html.parser"), response.url

    async def _follow_ebmud_redirects(
        self, response: aiohttp.ClientResponse
    ) -> aiohttp.ClientResponse:
        redirects = 0
        while response.status in _REDIRECTS:
            location = response.headers.get("Location")
            response.release()
            if redirects == 10:
                msg = "Too many EBMUD sign-in redirects"
                raise ScrapeError(msg)
            redirects += 1
            if not location or (
                response.method == "POST" and response.status in {307, 308}
            ):
                msg = "Unexpected EBMUD sign-in redirect"
                raise ScrapeError(msg)
            target = response.url.join(URL(location))
            if (
                target.scheme != "https"
                or target.user is not None
                or target.origin() not in {_EBMUD_WATERSMART, _EBMUD_CAS}
            ):
                msg = "Unexpected EBMUD sign-in redirect"
                raise ScrapeError(msg)
            response = await self._session.get(
                target, headers=_DEFAULT_HEADERS, allow_redirects=False
            )
        return response


def _hidden_fields(form: Tag) -> dict[str, str]:
    return {
        str(field["name"]): str(field.get("value", ""))
        for field in form.select('input[type="hidden"][name]:not([disabled])')
    }


def _assert_node(node: PageElement, message: str) -> PageElement:
    if not node:
        raise ScrapeError(message)
    return node
