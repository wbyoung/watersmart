"""Test component setup."""

from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from yarl import URL

from custom_components.watersmart.config_flow import validate_input
from custom_components.watersmart.const import DOMAIN
from custom_components.watersmart.statistics import statistic_id_for


async def test_async_setup(hass: HomeAssistant):
    """Test the component gets setup."""
    assert await async_setup_component(hass, DOMAIN, {}) is True


async def test_ebmud_entry_sets_up(
    hass: HomeAssistant, mock_sensor_name, mock_watersmart_client
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "ebmud",
            "username": "test@home-assistant.io",
            "password": "Passw0rd",
        },
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    mock_watersmart_client.async_get_hourly_data.assert_awaited()


@pytest.mark.parametrize("expired_status", [401, 403])
async def test_ebmud_validation_and_entries_own_their_cookies(
    hass: HomeAssistant, mock_sensor_name, fixture_loader, monkeypatch, expired_status
):
    origin = URL("https://ebmud.watersmart.com")
    shared = async_get_clientsession(hass)
    shared.cookie_jar.update_cookies({"scope": "shared"}, response_url=origin)
    sessions = []
    reads = []
    expired_tokens: set[str] = set()

    async def request(session, method, url, **_kwargs: object):  # noqa: RUF029
        assert method == "GET"
        if URL(url).path.endswith("/welcome/login"):
            assert not session.cookie_jar.filter_cookies(origin)
            sessions.append(session)
            session.cookie_jar.update_cookies(
                {"scope": str(len(sessions))}, response_url=origin
            )
            return Mock(
                status=200,
                url=origin / "index.php/home/index",
                text=AsyncMock(
                    return_value=fixture_loader.login_success_html.replace(
                        "1234567-8900", str(sessions.index(session) + 1)
                    )
                ),
            )
        assert URL(url).path.endswith("/Chart/RealTimeChart")
        token = session.cookie_jar.filter_cookies(origin)["scope"].value
        reads.append(token)
        if token in expired_tokens:
            return Mock(status=expired_status, headers={})
        return Mock(
            status=200,
            content_type="application/json",
            json=AsyncMock(return_value=fixture_loader.realtime_api_response_obj),
        )

    monkeypatch.setattr(aiohttp.ClientSession, "_request", request)
    data = {"host": "ebmud", "username": "user-a", "password": "fixture"}
    await validate_input(hass, data)
    assert sessions[0].closed
    entries = []
    for username in ("user-a", "user-b"):
        entry = MockConfigEntry(domain=DOMAIN, data={**data, "username": username})
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entries.append(entry)
    await entries[0].runtime_data.coordinator.async_refresh()
    expired_tokens.add("2")
    await entries[0].runtime_data.coordinator.async_refresh()
    await entries[1].runtime_data.coordinator.async_refresh()
    assert all(entry.runtime_data.coordinator.last_update_success for entry in entries)
    assert reads == ["2", "3", "2", "2", "4", "3"]
    assert len({id(session.cookie_jar) for session in sessions}) == 3
    assert shared.cookie_jar.filter_cookies(origin)["scope"].value == "shared"


@pytest.mark.asyncio
async def test_remove_entry_clears_statistics(hass: HomeAssistant, init_integration):
    """Removing the config entry clears the external statistics series."""
    entry = init_integration

    mock_recorder = MagicMock()
    with patch(
        "custom_components.watersmart.statistics.get_instance",
        return_value=mock_recorder,
    ):
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()

    mock_recorder.async_clear_statistics.assert_called_once_with(
        [statistic_id_for(entry.entry_id)]
    )
