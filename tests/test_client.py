"""Test client."""

import asyncio
import traceback
from unittest.mock import ANY, AsyncMock, Mock, call

import aiohttp
from homeassistant.core import HomeAssistant
import pytest
from yarl import URL

from custom_components.watersmart.client import (
    AuthenticationError,
    InvalidAccountNumberError,
    ScrapeError,
    UsageRecord,
    WaterSmartClient,
)

_EBMUD_WATERSMART = "https://ebmud.watersmart.com"
_EBMUD_CAS = "https://cas.ebmud.com"
_EBMUD_START = f"{_EBMUD_WATERSMART}/index.php/welcome/login?forceEmail=1"
_EBMUD_CAS_LOGIN = f"{_EBMUD_CAS}/cas"
_EBMUD_CALLBACK = (
    f"{_EBMUD_WATERSMART}/saml/module.php/saml/sp/saml2-acs.php/ebmud_live"
)
_EBMUD_LANDING = f"{_EBMUD_WATERSMART}/index.php/ebmudSaml/landing"
_EBMUD_COMPLETE = f"{_EBMUD_WATERSMART}/index.php/ebmudSaml/login"
_EBMUD_HOME = f"{_EBMUD_WATERSMART}/index.php/home/index"
_CAS_FORM = """
<form action="/cas" method="post">
    <input type="hidden" name="authenticity_token" value="test-csrf">
    <input type="hidden" name="SAMLRequest" value="test-request">
    <input type="hidden" name="RelayState" value="test-state">
    <input name="username">
    <input type="password" name="upassword">
</form>
"""
_SAML_FORM = f"""
<form action="{_EBMUD_CALLBACK}" method="post">
    <input type="hidden" name="SAMLResponse" value="test-assertion">
    <input type="hidden" name="extra" value="ignored">
    <input type="hidden" name="RelayState" value="test-state">
</form>
"""


_USAGE: list[UsageRecord] = [
    {"read_datetime": 1718823600, "gallons": 7.48, "leak_gallons": None, "flags": None}
]


def _chart():
    return Mock(
        status=200,
        content_type="application/json",
        json=AsyncMock(return_value={"data": {"series": _USAGE}}),
    )


def _response(url, *, method="GET", status=200, location=None, html=""):
    return Mock(
        url=URL(url),
        method=method,
        status=status,
        headers={"Location": location} if location else {},
        text=AsyncMock(return_value=html),
    )


async def test_ebmud_saml_login_and_hourly_data(mock_aiohttp_session):
    saml_start = f"{_EBMUD_WATERSMART}/index.php/ebmudSaml/auth"
    cas_form = f"{_EBMUD_CAS}/saml/auth?RelayState=test-state"
    usage_response = _chart()
    mock_aiohttp_session.get.side_effect = [
        _response(_EBMUD_START, status=302, location=saml_start),
        _response(saml_start, status=302, location=cas_form),
        _response(cas_form, html=_CAS_FORM),
        _response(
            _EBMUD_LANDING,
            html='<script>window.location = "/index.php/ebmudSaml/login";</script>',
        ),
        _response(_EBMUD_COMPLETE, status=302, location=_EBMUD_HOME),
        _response(
            _EBMUD_HOME,
            html="""
            <div id="account-navigation">
              <span><div class="title">Service Address</div><div>Test</div></span>
              <span><div class="title">Account Number</div><div><var>1234</var></div></span>
            </div>
            """,
        ),
        usage_response,
    ]
    mock_aiohttp_session.post.side_effect = [
        _response(_EBMUD_CAS_LOGIN, method="POST", html=_SAML_FORM),
        _response(_EBMUD_CALLBACK, method="POST", status=302, location=_EBMUD_LANDING),
    ]
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    assert await client.async_get_account_number() == "1234"
    assert await client.async_get_hourly_data() == _USAGE
    assert mock_aiohttp_session.post.await_args_list == [
        call(
            URL(_EBMUD_CAS_LOGIN),
            data={
                "authenticity_token": "test-csrf",
                "SAMLRequest": "test-request",
                "RelayState": "test-state",
                "username": "test-user",
                "upassword": "test",
            },
            headers=ANY,
            allow_redirects=False,
        ),
        call(
            URL(_EBMUD_CALLBACK),
            data={"SAMLResponse": "test-assertion", "RelayState": "test-state"},
            headers=ANY,
            allow_redirects=False,
        ),
    ]
    mock_aiohttp_session.get.assert_any_await(
        URL(_EBMUD_COMPLETE), headers=ANY, allow_redirects=False
    )


async def test_ebmud_rejected_credentials(mock_aiohttp_session):
    mock_aiohttp_session.get.return_value = _response(
        f"{_EBMUD_CAS}/saml/auth", html=_CAS_FORM
    )
    mock_aiohttp_session.post.return_value = _response(
        _EBMUD_CAS_LOGIN, method="POST", html=_CAS_FORM
    )
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="bad")  # noqa: S106

    with pytest.raises(AuthenticationError):
        await client.async_get_account_number()

    assert mock_aiohttp_session.post.await_count == 1


async def test_ebmud_rejects_unexpected_saml_callback(mock_aiohttp_session):
    mock_aiohttp_session.get.return_value = _response(
        f"{_EBMUD_CAS}/saml/auth", html=_CAS_FORM
    )
    mock_aiohttp_session.post.return_value = _response(
        _EBMUD_CAS_LOGIN,
        method="POST",
        html=_SAML_FORM.replace(_EBMUD_CALLBACK, "https://example.invalid/callback"),
    )
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    with pytest.raises(ScrapeError, match="Unexpected EBMUD SAML response"):
        await client.async_get_account_number()

    assert mock_aiohttp_session.post.await_count == 1


@pytest.mark.parametrize(
    "location",
    [None, "http://cas.ebmud.com/saml/auth", "https://example.invalid/login"],
)
async def test_ebmud_rejects_invalid_redirect(mock_aiohttp_session, location):
    mock_aiohttp_session.get.return_value = _response(
        _EBMUD_START, status=302, location=location
    )
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    with pytest.raises(ScrapeError, match="Unexpected EBMUD sign-in redirect"):
        await client.async_get_account_number()

    assert mock_aiohttp_session.get.await_count == 1
    mock_aiohttp_session.post.assert_not_awaited()


@pytest.mark.parametrize(
    ("url", "form"),
    [
        (_EBMUD_WATERSMART, _CAS_FORM),
        (f"{_EBMUD_CAS}/saml/auth", ""),
        (f"{_EBMUD_CAS}/saml/auth", _CAS_FORM.replace("/cas", "/wrong")),
    ],
)
async def test_ebmud_rejects_unexpected_sign_in_form(mock_aiohttp_session, url, form):
    mock_aiohttp_session.get.return_value = _response(url, html=form)
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    with pytest.raises(ScrapeError, match="Unexpected EBMUD sign-in form"):
        await client.async_get_account_number()

    mock_aiohttp_session.post.assert_not_awaited()


@pytest.mark.parametrize("expired", ["401", "403", "cas", "portal", "form"])
async def test_ebmud_renews_expired_session(
    mock_aiohttp_session, fixture_loader, expired
):
    cas_form = f"{_EBMUD_CAS}/saml/auth"
    stale = {
        "401": _response(_EBMUD_HOME, status=401),
        "403": _response(_EBMUD_HOME, status=403),
        "cas": _response(_EBMUD_HOME, status=302, location=cas_form),
        "portal": _response(_EBMUD_HOME, status=302, location=_EBMUD_START),
        "form": _response(_EBMUD_HOME, html=_CAS_FORM),
    }[expired]
    stale.content_type = "text/html"
    mock_aiohttp_session.get.side_effect = [
        _response(_EBMUD_HOME, html=fixture_loader.login_success_html),
        _chart(),
        stale,
        _response(cas_form, html=_CAS_FORM),
        _response(cas_form, html=_SAML_FORM),
        _chart(),
    ]
    mock_aiohttp_session.post.side_effect = [
        _response(_EBMUD_CAS_LOGIN, method="POST", status=303, location=cas_form),
        _response(_EBMUD_HOME, method="POST", html=fixture_loader.login_success_html),
    ]
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    assert await client.async_get_hourly_data() == _USAGE
    assert await client.async_get_hourly_data() == _USAGE
    assert mock_aiohttp_session.cookie_jar.clear.call_count == 2
    assert mock_aiohttp_session.post.await_count == 2


async def test_ebmud_credential_redirect_to_dashboard(
    mock_aiohttp_session, fixture_loader
):
    mock_aiohttp_session.get.side_effect = [
        _response(_EBMUD_CAS, html=_CAS_FORM),
        _response(_EBMUD_HOME, html=fixture_loader.login_success_html),
    ]
    mock_aiohttp_session.post.return_value = _response(
        _EBMUD_CAS_LOGIN, method="POST", status=302, location=_EBMUD_HOME
    )
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    assert await client.async_get_account_number() == "1234567-8900"
    assert mock_aiohttp_session.post.await_count == 1


@pytest.mark.parametrize("status", [307, 308])
async def test_ebmud_never_replays_password_post(mock_aiohttp_session, status):
    cas_form = f"{_EBMUD_CAS}/saml/auth"
    mock_aiohttp_session.get.return_value = _response(cas_form, html=_CAS_FORM)
    mock_aiohttp_session.post.return_value = _response(
        _EBMUD_CAS_LOGIN, method="POST", status=status, location=cas_form
    )
    with pytest.raises(ScrapeError, match="Unexpected EBMUD sign-in redirect"):
        await WaterSmartClient("ebmud", "fixture", "fixture").async_get_hourly_data()
    assert mock_aiohttp_session.post.await_count == 1


async def test_ebmud_bounds_session_renewal(mock_aiohttp_session, fixture_loader):
    dashboard = _response(_EBMUD_HOME, html=fixture_loader.login_success_html)
    expired = _response(_EBMUD_HOME, status=401)
    mock_aiohttp_session.get.side_effect = [
        dashboard,
        _chart(),
        expired,
        dashboard,
        expired,
    ]
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    assert await client.async_get_hourly_data() == _USAGE
    with pytest.raises(ScrapeError, match="immediately after authentication"):
        await client.async_get_hourly_data()
    assert mock_aiohttp_session.get.await_count == 5


async def test_ebmud_forbidden_after_fresh_sign_in(
    mock_aiohttp_session, fixture_loader
):
    dashboard = _response(_EBMUD_HOME, html=fixture_loader.login_success_html)
    forbidden = _response(_EBMUD_HOME, status=403)
    forbidden.raise_for_status.side_effect = aiohttp.ClientResponseError(
        Mock(real_url=URL(_EBMUD_HOME)), (), status=403
    )
    mock_aiohttp_session.get.side_effect = [
        dashboard,
        _chart(),
        forbidden,
        dashboard,
        forbidden,
    ]
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    assert await client.async_get_hourly_data() == _USAGE
    with pytest.raises(aiohttp.ClientError, match="HTTP 403"):
        await client.async_get_hourly_data()
    assert mock_aiohttp_session.get.await_count == 5
    assert mock_aiohttp_session.cookie_jar.clear.call_count == 2


@pytest.mark.parametrize("status", [403, 429, 503])
async def test_ebmud_chart_does_not_retry_backoff(
    mock_aiohttp_session, fixture_loader, status
):
    dashboard = _response(_EBMUD_HOME, html=fixture_loader.login_success_html)
    response = _response(_EBMUD_HOME, status=status)
    response.headers["Retry-After"] = "3600"
    response.raise_for_status.side_effect = aiohttp.ClientResponseError(
        Mock(real_url=URL(_EBMUD_HOME)), (), status=status
    )
    mock_aiohttp_session.get.side_effect = [dashboard, _chart(), response]
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    assert await client.async_get_hourly_data() == _USAGE
    with pytest.raises(aiohttp.ClientError, match=f"HTTP {status}"):
        await client.async_get_hourly_data()
    mock_aiohttp_session.cookie_jar.clear.assert_called_once_with()


@pytest.mark.parametrize("shape", ["redirect", "html"])
async def test_ebmud_unrecognized_chart(mock_aiohttp_session, fixture_loader, shape):
    unexpected = (
        _response(_EBMUD_HOME, status=302, location="/maintenance")
        if shape == "redirect"
        else _response(_EBMUD_HOME)
    )
    unexpected.content_type = "text/html"
    mock_aiohttp_session.get.side_effect = [
        _response(_EBMUD_HOME, html=fixture_loader.login_success_html),
        unexpected,
    ]
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    with pytest.raises(ScrapeError, match="Unexpected EBMUD usage"):
        await client.async_get_hourly_data()
    mock_aiohttp_session.post.assert_not_awaited()


@pytest.mark.parametrize("status", [403, 429, 503])
async def test_ebmud_http_status_is_safe(mock_aiohttp_session, status):
    response = _response(_EBMUD_START, status=status)
    response.raise_for_status.side_effect = aiohttp.ClientResponseError(
        Mock(real_url=URL(_EBMUD_START + "&RelayState=sensitive")), (), status=status
    )
    mock_aiohttp_session.get.return_value = response
    with pytest.raises(aiohttp.ClientError, match=f"HTTP {status}") as error:
        await WaterSmartClient("ebmud", "fixture", "fixture").async_get_hourly_data()
    assert "sensitive" not in str(error.value)
    assert "sensitive" not in "".join(traceback.format_exception(error.value))
    mock_aiohttp_session.post.assert_not_awaited()


async def test_ebmud_transport_error_is_safe(mock_aiohttp_session):
    mock_aiohttp_session.get.side_effect = aiohttp.ClientError("sensitive")
    with pytest.raises(
        aiohttp.ClientError, match="Invalid EBMUD sign-in response"
    ) as error:
        await WaterSmartClient("ebmud", "fixture", "fixture").async_get_hourly_data()
    assert "sensitive" not in "".join(traceback.format_exception(error.value))


async def test_ebmud_concurrent_polls(mock_aiohttp_session, fixture_loader):
    started = asyncio.Event()
    resume = asyncio.Event()
    replies = iter(
        [
            _response(_EBMUD_LANDING),
            _response(_EBMUD_HOME, html=fixture_loader.login_success_html),
            _chart(),
            _chart(),
        ]
    )

    async def get(url, **_kwargs: object):
        reply = next(replies)
        if str(url) == _EBMUD_START:
            started.set()
            await resume.wait()
        return reply

    mock_aiohttp_session.get.side_effect = get
    client = WaterSmartClient("EbMuD", "fixture", "fixture")
    first = asyncio.create_task(client.async_get_hourly_data())
    await started.wait()
    second = asyncio.create_task(client.async_get_hourly_data())
    account = asyncio.create_task(client.async_get_account_number())
    await asyncio.sleep(0)
    calls_while_login_pending = mock_aiohttp_session.get.await_count
    resume.set()
    assert await first == await second == _USAGE
    assert await account == "1234567-8900"
    assert calls_while_login_pending == 1
    mock_aiohttp_session.cookie_jar.clear.assert_called_once_with()


@pytest.mark.parametrize("malformed_json", [True, False])
async def test_ebmud_unexpected_warm_chart_recovers_next_poll(
    mock_aiohttp_session, fixture_loader, malformed_json
):
    dashboard = _response(_EBMUD_HOME, html=fixture_loader.login_success_html)
    malformed = _chart()
    if malformed_json:
        malformed.json.side_effect = ValueError("private response")
    else:
        malformed.json.return_value = {"data": {"series": None}}
    mock_aiohttp_session.get.side_effect = [
        dashboard,
        _chart(),
        malformed,
        dashboard,
        _chart(),
    ]
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    assert await client.async_get_hourly_data() == _USAGE
    with pytest.raises(ScrapeError, match="EBMUD usage data"):
        await client.async_get_hourly_data()
    assert await client.async_get_hourly_data() == _USAGE


async def test_ebmud_binds_account_after_renewal(mock_aiohttp_session, fixture_loader):
    html = fixture_loader.login_success_html
    first = _response(_EBMUD_HOME, html=html)
    second = _response(_EBMUD_HOME, html=html.replace("1234567-8900", "other-account"))
    mock_aiohttp_session.get.side_effect = [
        first,
        _chart(),
        _response(_EBMUD_HOME, status=401),
        second,
        second,
    ]
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    assert await client.async_get_hourly_data() == _USAGE
    for _ in range(2):
        with pytest.raises(ScrapeError, match="different water account"):
            await client.async_get_hourly_data()


@pytest.mark.parametrize("stage", ["callback", "landing"])
async def test_ebmud_requires_watersmart_dashboard_origin(
    mock_aiohttp_session, fixture_loader, stage
):
    foreign = _response(_EBMUD_CAS, html=fixture_loader.login_success_html)
    if stage == "callback":
        mock_aiohttp_session.get.return_value = _response(_EBMUD_CAS, html=_SAML_FORM)
        mock_aiohttp_session.post.return_value = foreign
    else:
        mock_aiohttp_session.get.side_effect = [_response(_EBMUD_LANDING), foreign]
    with pytest.raises(ScrapeError, match="dashboard origin"):
        await WaterSmartClient("ebmud", "fixture", "fixture").async_get_account_number()


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("login_error_html", AuthenticationError),
        ("account_number_unmatchable_html", InvalidAccountNumberError),
    ],
)
async def test_ebmud_dashboard_errors_are_safe(
    mock_aiohttp_session, fixture_loader, fixture, expected
):
    mock_aiohttp_session.get.return_value = _response(_EBMUD_CAS, html=_SAML_FORM)
    mock_aiohttp_session.post.return_value = _response(
        _EBMUD_HOME, html=getattr(fixture_loader, fixture)
    )
    with pytest.raises(expected):
        await WaterSmartClient("ebmud", "fixture", "fixture").async_get_account_number()


async def test_ebmud_stops_without_saml_response(mock_aiohttp_session):
    mock_aiohttp_session.get.return_value = _response(
        f"{_EBMUD_CAS}/saml/auth", html=_CAS_FORM
    )
    mock_aiohttp_session.post.return_value = _response(_EBMUD_CAS_LOGIN, method="POST")
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    with pytest.raises(ScrapeError, match="Unexpected EBMUD SAML response"):
        await client.async_get_account_number()

    assert mock_aiohttp_session.post.await_count == 1


async def test_ebmud_accepts_ten_redirects(mock_aiohttp_session, fixture_loader):
    redirect = _response(_EBMUD_START, status=302, location=_EBMUD_HOME)
    mock_aiohttp_session.get.side_effect = [
        *[redirect] * 10,
        _response(_EBMUD_HOME, html=fixture_loader.login_success_html),
    ]
    client = WaterSmartClient("ebmud", "fixture", "fixture")
    assert await client.async_get_account_number() == "1234567-8900"
    assert mock_aiohttp_session.get.await_count == 11


async def test_ebmud_stops_on_redirect_loop(mock_aiohttp_session):
    mock_aiohttp_session.get.return_value = _response(
        _EBMUD_START, status=302, location=_EBMUD_START
    )
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    with pytest.raises(ScrapeError, match="Too many EBMUD sign-in redirects"):
        await client.async_get_account_number()

    mock_aiohttp_session.post.assert_not_awaited()


async def test_ebmud_does_not_resend_assertion_on_redirect(mock_aiohttp_session):
    mock_aiohttp_session.get.return_value = _response(
        f"{_EBMUD_CAS}/saml/auth", html=_CAS_FORM
    )
    mock_aiohttp_session.post.side_effect = [
        _response(_EBMUD_CAS_LOGIN, method="POST", html=_SAML_FORM),
        _response(_EBMUD_CALLBACK, method="POST", status=307, location=_EBMUD_LANDING),
    ]
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    with pytest.raises(ScrapeError, match="Unexpected EBMUD sign-in redirect"):
        await client.async_get_account_number()

    assert mock_aiohttp_session.post.await_count == 2
    assert mock_aiohttp_session.get.await_count == 1


async def test_ebmud_already_at_dashboard_after_callback(
    mock_aiohttp_session, fixture_loader
):
    mock_aiohttp_session.get.return_value = _response(
        f"{_EBMUD_CAS}/saml/auth", html=_CAS_FORM
    )
    mock_aiohttp_session.post.side_effect = [
        _response(_EBMUD_CAS_LOGIN, method="POST", html=_SAML_FORM),
        _response(_EBMUD_HOME, method="POST", html=fixture_loader.login_success_html),
    ]
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    assert await client.async_get_account_number() == "1234567-8900"
    assert mock_aiohttp_session.get.await_count == 1


async def test_ebmud_reuses_authenticated_dashboard(
    mock_aiohttp_session, fixture_loader
):
    mock_aiohttp_session.get.return_value = _response(
        _EBMUD_HOME, html=fixture_loader.login_success_html
    )
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    assert await client.async_get_account_number() == "1234567-8900"
    mock_aiohttp_session.post.assert_not_awaited()


async def test_ebmud_reuses_cas_session(mock_aiohttp_session, fixture_loader):
    mock_aiohttp_session.get.return_value = _response(
        f"{_EBMUD_CAS}/saml/auth", html=_SAML_FORM
    )
    mock_aiohttp_session.post.return_value = _response(
        _EBMUD_HOME, method="POST", html=fixture_loader.login_success_html
    )
    client = WaterSmartClient(hostname="ebmud", username="test-user", password="test")  # noqa: S106

    assert await client.async_get_account_number() == "1234567-8900"
    mock_aiohttp_session.post.assert_awaited_once_with(
        URL(_EBMUD_CALLBACK),
        data={"SAMLResponse": "test-assertion", "RelayState": "test-state"},
        headers=ANY,
        allow_redirects=False,
    )


async def test_login_success(hass: HomeAssistant, mock_aiohttp_session, fixture_loader):
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.login_success_html
    )

    client = WaterSmartClient(
        hostname="test",
        username="test@home-assistant.io",
        password="Passw0rd",  # noqa: S106
    )

    await client.async_get_account_number()

    mock_aiohttp_session.post.assert_has_calls(
        [
            call(
                "https://test.watersmart.com/index.php/welcome/login?forceEmail=1",
                data={
                    "token": "",
                    "email": "test@home-assistant.io",
                    "password": "Passw0rd",
                },
                headers=ANY,
            ),
        ]
    )


async def test_login_sends_browser_headers(
    hass: HomeAssistant, mock_aiohttp_session, fixture_loader
):
    """Portals/WAFs may reject non-browser clients; login POST must look like a browser."""
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.login_success_html
    )

    client = WaterSmartClient(
        hostname="test",
        username="test@home-assistant.io",
        password="Passw0rd",  # noqa: S106
    )

    await client.async_get_account_number()

    _, kwargs = mock_aiohttp_session.post.call_args
    headers = kwargs["headers"]
    assert headers["User-Agent"].startswith("Mozilla/5.0")
    assert "Accept" in headers
    assert "Accept-Language" in headers


async def test_hourly_data_sends_browser_headers(
    hass: HomeAssistant, mock_aiohttp_session, fixture_loader
):
    """The data request must also look like a browser for a consistent auth flow."""
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.login_success_html
    )
    mock_aiohttp_session.get.return_value.text.return_value = (
        fixture_loader.realtime_api_response_json
    )

    client = WaterSmartClient(hostname="test", username="", password="")
    await client.async_get_hourly_data()

    _, kwargs = mock_aiohttp_session.get.call_args
    assert kwargs["headers"]["User-Agent"].startswith("Mozilla/5.0")


async def test_login_success_with_refreshtoken(
    hass: HomeAssistant, mock_aiohttp_session, fixture_loader
):
    resp1 = AsyncMock()
    resp1.text.return_value = fixture_loader.login_refreshtoken_html
    resp2 = AsyncMock()
    resp2.text.return_value = fixture_loader.login_success_html
    mock_aiohttp_session.post.side_effect = [resp1, resp2]

    client = WaterSmartClient(
        hostname="test",
        username="test@home-assistant.io",
        password="Passw0rd",  # noqa: S106
    )

    await client.async_get_account_number()

    assert mock_aiohttp_session.post.call_count == 2

    mock_aiohttp_session.post.assert_has_calls(
        [
            call(
                "https://test.watersmart.com/index.php/welcome/login?forceEmail=1",
                data={
                    "token": "",
                    "email": "test@home-assistant.io",
                    "password": "Passw0rd",
                },
                headers=ANY,
            ),
        ]
    )
    mock_aiohttp_session.post.assert_has_calls(
        [
            call(
                "https://test.watersmart.com/index.php/welcome/login?forceEmail=1",
                data={
                    "token": "",
                    "loginRefreshToken": "12.34 56.78",
                    "email": "test@home-assistant.io",
                    "password": "Passw0rd",
                },
                headers=ANY,
            ),
        ]
    )


async def test_login_is_preserved(
    hass: HomeAssistant, mock_aiohttp_session, fixture_loader
):
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.login_success_html
    )

    client = WaterSmartClient(
        hostname="test",
        username="test@home-assistant.io",
        password="Passw0rd",  # noqa: S106
    )

    await client.async_get_account_number()
    await client.async_get_account_number()

    assert mock_aiohttp_session.post.call_count == 1


async def test_login_failure(hass: HomeAssistant, mock_aiohttp_session, fixture_loader):
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.login_error_html
    )

    client = WaterSmartClient(
        hostname="test",
        username="test@home-assistant.io",
        password="Passw0rd",  # noqa: S106
    )

    with pytest.raises(AuthenticationError):
        await client.async_get_account_number()


async def test_structure_change_failure(
    hass: HomeAssistant, mock_aiohttp_session, fixture_loader
):
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.login_structure_change_failure_html
    )

    client = WaterSmartClient(
        hostname="test",
        username="test@home-assistant.io",
        password="Passw0rd",  # noqa: S106
    )

    with pytest.raises(ScrapeError):
        await client.async_get_account_number()


async def test_async_get_account_number(
    hass: HomeAssistant, mock_aiohttp_session, fixture_loader
):
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.login_success_html
    )

    client = WaterSmartClient(
        hostname="test",
        username="test@home-assistant.io",
        password="Passw0rd",  # noqa: S106
    )
    account_number = await client.async_get_account_number()

    assert account_number == "1234567-8900"


async def test_account_number_unmatchable(
    hass: HomeAssistant, mock_aiohttp_session, fixture_loader
):
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.account_number_unmatchable_html
    )

    client = WaterSmartClient(
        hostname="test",
        username="test@home-assistant.io",
        password="Passw0rd",  # noqa: S106
    )

    with pytest.raises(InvalidAccountNumberError):
        await client.async_get_account_number()


async def test_async_get_async_get_hourly_data(
    hass: HomeAssistant,
    mock_aiohttp_session,
    fixture_loader,
):
    mock_aiohttp_session.post.return_value.text.return_value = (
        fixture_loader.login_success_html
    )
    mock_aiohttp_session.get.return_value.text.return_value = (
        fixture_loader.realtime_api_response_json
    )

    client = WaterSmartClient(hostname="", username="", password="")
    hourly = await client.async_get_hourly_data()

    mock_aiohttp_session.get.assert_has_calls(
        [
            call(
                "https://.watersmart.com/index.php/rest/v1/Chart/RealTimeChart",
                headers=ANY,
            ),
        ]
    )

    assert mock_aiohttp_session.post.call_count == 1  # for login
    assert hourly == [
        {
            "read_datetime": 1718823600,
            "gallons": 7.48,
            "flags": None,
            "leak_gallons": 0,
        },
        {"read_datetime": 1718827200, "gallons": 0, "flags": None, "leak_gallons": 0},
        {
            "read_datetime": 1718830800,
            "gallons": 7.48,
            "flags": None,
            "leak_gallons": 0,
        },
        {"read_datetime": 1718834400, "gallons": 0, "flags": None, "leak_gallons": 0},
    ]
