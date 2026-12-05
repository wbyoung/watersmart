"""WaterSmart client to connect & scrape data."""

from __future__ import annotations

from collections.abc import Callable
import datetime as dt
import functools
import re
from typing import Any, TypedDict, cast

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


def _authenticated[F: Callable[..., Any], ReturnT](func: F) -> F:
    @functools.wraps(func)
    async def _pre_authenticate(
        self: WaterSmartClient,
        *args,  # noqa: ANN002
        **kwargs,  # noqa: ANN003
    ) -> ReturnT:
        await self._authenticate_if_needed()
        return cast("ReturnT", await func(self, *args, **kwargs))

    return cast("F", _pre_authenticate)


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
        session: aiohttp.ClientSession = None,
    ) -> None:
        """Initialize."""
        self._hostname = hostname
        self._username = username
        self._password = password
        self._session = session or aiohttp.ClientSession()
        self._account_number: str | None = None
        self._authenticated_at: dt.datetime | None = None

    @_authenticated
    async def async_get_account_number(self) -> str | None:
        """Authenticate the client.

        Returns:
            The account number.
        """

        return self._account_number

    @_authenticated
    async def async_get_hourly_data(self) -> list[UsageRecord]:
        """Get hourly water usage data.

        Returns:
            The objects in the response data.
        """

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
        if self._hostname.lower() == "ebmud":
            soup = await self._login_ebmud()
        else:
            soup = await self._login_with_password()

        errors = [error.text.strip() for error in soup.select(".error-message")]
        errors = [error for error in errors if error]

        if len(errors):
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
            self._account_number = None
            raise InvalidAccountNumberError("invalid account number: " + account_number)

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

    async def _login_ebmud(self) -> BeautifulSoup:
        session = self._session
        start = (_EBMUD_WATERSMART / "index.php/welcome/login").with_query(forceEmail=1)
        response = await session.get(
            start, headers=_DEFAULT_HEADERS, allow_redirects=False
        )
        response = await self._follow_ebmud_redirects(response)
        response.raise_for_status()
        page = BeautifulSoup(await response.text(), "html.parser")
        if response.url.origin() == _EBMUD_WATERSMART and page.select_one(
            "#account-navigation"
        ):
            return page
        if response.url.origin() != _EBMUD_CAS:
            msg = "Unexpected EBMUD sign-in form"
            raise ScrapeError(msg)

        # An existing CAS session can return an assertion without a password form.
        form = page.select_one('form:has(input[type="hidden"][name="SAMLResponse"])')
        if form is None:
            page, response_url = await self._submit_ebmud_credentials(
                page, response.url
            )
            form = page.select_one(
                'form:has(input[type="hidden"][name="SAMLResponse"])'
            )
            if form is None and page.select_one(
                'input[type="password"][name="upassword"]'
            ):
                raise AuthenticationError
        else:
            response_url = response.url
        if (
            form is None
            or response_url.join(URL(str(form.get("action", "")))) != _EBMUD_CALLBACK
        ):
            msg = "Unexpected EBMUD SAML response"
            raise ScrapeError(msg)

        response = await session.post(
            _EBMUD_CALLBACK,
            data=_hidden_fields(form),
            headers={**_DEFAULT_HEADERS, "Origin": str(_EBMUD_CAS)},
            allow_redirects=False,
        )
        response = await self._follow_ebmud_redirects(response)
        response.raise_for_status()
        page = BeautifulSoup(await response.text(), "html.parser")

        # The landing page completes the WaterSmart session through window.location.
        if response.url.with_query(None) == _EBMUD_LANDING:
            response = await session.get(
                _EBMUD_COMPLETE_LOGIN,
                headers={**_DEFAULT_HEADERS, "Referer": str(_EBMUD_LANDING)},
                allow_redirects=False,
            )
            response = await self._follow_ebmud_redirects(response)
            response.raise_for_status()
            page = BeautifulSoup(await response.text(), "html.parser")
        return page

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
        response.raise_for_status()
        return BeautifulSoup(await response.text(), "html.parser"), response.url

    async def _follow_ebmud_redirects(
        self, response: aiohttp.ClientResponse
    ) -> aiohttp.ClientResponse:
        for _ in range(10):
            if response.status not in {301, 302, 303, 307, 308}:
                return response
            location = response.headers.get("Location")
            response.release()
            if not location or (
                response.method == "POST" and response.status in {307, 308}
            ):
                msg = "Unexpected EBMUD sign-in redirect"
                raise ScrapeError(msg)
            target = response.url.join(URL(location))
            if target.scheme != "https" or target.origin() not in {
                _EBMUD_WATERSMART,
                _EBMUD_CAS,
            }:
                msg = "Unexpected EBMUD sign-in redirect"
                raise ScrapeError(msg)
            response = await self._session.get(
                target, headers=_DEFAULT_HEADERS, allow_redirects=False
            )
        response.release()
        msg = "Too many EBMUD sign-in redirects"
        raise ScrapeError(msg)


def _hidden_fields(form: Tag) -> dict[str, str]:
    return {
        str(field["name"]): str(field.get("value", ""))
        for field in form.select('input[type="hidden"][name]:not([disabled])')
    }


def _assert_node(node: PageElement, message: str) -> PageElement:
    if not node:
        raise ScrapeError(message)
    return node
