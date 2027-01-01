from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from custom_components.ekz_tariffs import _needs_retry
from custom_components.ekz_tariffs.api import EkzTariffsOAuthApi
from custom_components.ekz_tariffs.binary_sensor import EkzEmsLinkStatusSensor
from custom_components.ekz_tariffs.const import (
    API_BASE_V1,
    API_BASE_V2,
    API_CUSTOMER_TARIFFS_PATH,
    CONF_TARIFF_NAME,
    DOMAIN,
    SERVICE_REFRESH,
)
from custom_components.ekz_tariffs.coordinator import (
    EkzTariffsOAuthCoordinator,
    EmsLinkStatusCoordinator,
)
from custom_components.ekz_tariffs.sensor import EkzEmsLinkingUrlSensor
from custom_components.ekz_tariffs.storage import make_store
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests.conftest import make_slots


class _FakeOAuthSession:
    def __init__(self, access_token: str = "test-token") -> None:
        self.token = {"access_token": access_token}

    async def async_ensure_token_valid(self) -> None:
        pass


@pytest.mark.asyncio
async def test_oauth_coordinator_v2_403_returns_empty(
    hass: HomeAssistant, aioclient_mock
):
    aioclient_mock.get(
        f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}",
        status=403,
        json={"error": "EMS not linked."},
    )
    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    coordinator = EkzTariffsOAuthCoordinator(
        hass, api, make_store(hass, "entry-403"), "ems-1"
    )

    assert await coordinator._async_update_data() == []
    assert api.detected_version == "v2"


@pytest.mark.asyncio
async def test_oauth_coordinator_v1_400_returns_empty(
    hass: HomeAssistant, aioclient_mock
):
    aioclient_mock.get(f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}", status=404)
    aioclient_mock.get(
        f"{API_BASE_V1}{API_CUSTOMER_TARIFFS_PATH}",
        status=400,
        json={"error": "EMS not linked."},
    )
    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    coordinator = EkzTariffsOAuthCoordinator(
        hass, api, make_store(hass, "entry-400"), "ems-1"
    )

    assert await coordinator._async_update_data() == []
    assert api.detected_version == "v1"


@pytest.mark.asyncio
async def test_oauth_coordinator_v2_401_raises_config_entry_auth_failed(
    hass: HomeAssistant, aioclient_mock
):
    aioclient_mock.get(
        f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}",
        status=401,
        json={"error": "Unauthorized."},
    )
    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    coordinator = EkzTariffsOAuthCoordinator(
        hass, api, make_store(hass, "entry-v2-401"), "ems-1"
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_oauth_coordinator_v1_auth_errors_raise_config_entry_auth_failed(
    hass: HomeAssistant, aioclient_mock, status: int
):
    aioclient_mock.get(f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}", status=404)
    aioclient_mock.get(
        f"{API_BASE_V1}{API_CUSTOMER_TARIFFS_PATH}",
        status=status,
        json={"error": "Unauthorized."},
    )
    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    coordinator = EkzTariffsOAuthCoordinator(
        hass, api, make_store(hass, f"entry-v1-{status}"), "ems-1"
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 429, 500, 503])
async def test_oauth_coordinator_transient_errors_raise_update_failed(
    hass: HomeAssistant, aioclient_mock, status: int
):
    aioclient_mock.get(
        f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}",
        status=status,
        json={"error": "Transient error."},
    )
    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    coordinator = EkzTariffsOAuthCoordinator(
        hass, api, make_store(hass, f"entry-{status}"), "ems-1"
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize(
    ("payload", "expected_is_on", "expected_url_state", "expected_url_available"),
    [
        ({"link_status": "link_established"}, True, "linked", False),
        (
            {
                "link_status": "link_required",
                "linking_process_redirect_uri": "https://ekz.ch/link",
            },
            False,
            "link_required",
            True,
        ),
        ({"link_status": "link_unavailable"}, False, "link_unavailable", False),
        ({"error": True, "message": "HTTP 500"}, False, None, False),
    ],
)
def test_ems_link_status_sensors_handle_all_statuses(
    hass: HomeAssistant,
    payload: dict,
    expected_is_on: bool,
    expected_url_state: str | None,
    expected_url_available: bool,
):
    ems_coord = EmsLinkStatusCoordinator(hass, api=None, ems_instance_id="ems-1")
    ems_coord.data = payload

    status_sensor = EkzEmsLinkStatusSensor("entry-1", ems_coord)
    url_sensor = EkzEmsLinkingUrlSensor("entry-1", ems_coord)

    assert status_sensor.is_on is expected_is_on
    assert url_sensor.native_value == expected_url_state
    assert url_sensor.available is expected_url_available


def test_needs_retry_conditions(hass_time_zone):
    day_start = dt_util.as_local(dt.datetime(2026, 12, 28, 0, 0, 0))
    today_full = make_slots(day_start, [0.25] * 96)
    tomorrow_full = make_slots(day_start + dt.timedelta(days=1), [0.24] * 96)
    before_fetch = day_start.replace(hour=14, minute=0)
    after_fetch = day_start.replace(hour=18, minute=45)

    # Failed last update always retries
    coord_failed = SimpleNamespace(last_update_success=False, data=[])
    assert _needs_retry(coord_failed, before_fetch) is True

    # Intentionally empty data (e.g. unlinked EMS) with successful fetch does not retry
    coord_unlinked = SimpleNamespace(last_update_success=True, data=[])
    assert _needs_retry(coord_unlinked, after_fetch) is False

    # Complete today before 18:30 does not retry
    coord_today_only = SimpleNamespace(last_update_success=True, data=today_full)
    assert _needs_retry(coord_today_only, before_fetch) is False

    # Missing tomorrow after 18:30 retries
    assert _needs_retry(coord_today_only, after_fetch) is True

    # Complete today + tomorrow after 18:30 does not retry
    coord_both = SimpleNamespace(
        last_update_success=True, data=today_full + tomorrow_full
    )
    assert _needs_retry(coord_both, after_fetch) is False

    # Stale data (only yesterday's slots after midnight) retries
    yesterday_full = make_slots(day_start - dt.timedelta(days=1), [0.25] * 96)
    coord_stale = SimpleNamespace(last_update_success=True, data=yesterday_full)
    assert _needs_retry(coord_stale, before_fetch) is True


@pytest.mark.asyncio
async def test_refresh_service_multi_entry_and_entry_id(hass: HomeAssistant):
    entry_a = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400F",
        data={CONF_TARIFF_NAME: "400F"},
        unique_id="ekz_tariffs_400F",
    )
    entry_b = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400ST",
        data={CONF_TARIFF_NAME: "400ST"},
        unique_id="ekz_tariffs_400ST",
    )
    entry_a.add_to_hass(hass)

    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=[],
    ):
        assert await hass.config_entries.async_setup(entry_a.entry_id)
        entry_b.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()

    coord_a = entry_a.runtime_data.coordinator
    coord_b = entry_b.runtime_data.coordinator

    with (
        patch.object(coord_a, "async_request_refresh", new=AsyncMock()) as spy_a,
        patch.object(coord_b, "async_request_refresh", new=AsyncMock()) as spy_b,
    ):
        # Without entry_id: refreshes all entries
        await hass.services.async_call(DOMAIN, SERVICE_REFRESH, {}, blocking=True)
        assert spy_a.await_count == 1
        assert spy_b.await_count == 1

        # With entry_id: refreshes only that entry
        await hass.services.async_call(
            DOMAIN, SERVICE_REFRESH, {"entry_id": entry_a.entry_id}, blocking=True
        )
        assert spy_a.await_count == 2
        assert spy_b.await_count == 1

        # Unknown entry_id: raises ServiceValidationError
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, SERVICE_REFRESH, {"entry_id": "nonexistent"}, blocking=True
            )

    # Actions stay registered in async_setup; unloaded entries raise ServiceValidationError
    assert await hass.config_entries.async_unload(entry_a.entry_id)
    assert hass.services.has_service(DOMAIN, SERVICE_REFRESH)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, SERVICE_REFRESH, {"entry_id": entry_a.entry_id}, blocking=True
        )

    assert await hass.config_entries.async_unload(entry_b.entry_id)
    assert hass.services.has_service(DOMAIN, SERVICE_REFRESH)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, SERVICE_REFRESH, {}, blocking=True)
