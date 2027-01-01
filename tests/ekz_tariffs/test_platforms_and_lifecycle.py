"""Comprehensive tests for platforms, lifecycle, repairs, API, coordinators, and statistics."""

from __future__ import annotations

import datetime as dt
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from custom_components.ekz_tariffs.api import (
    EkzAuthError,
    EkzTariffsApi,
    EkzTariffsOAuthApi,
)
from custom_components.ekz_tariffs.binary_sensor import (
    EkzEmsLinkStatusSensor,
    EkzVatIncludedSensor,
)
from custom_components.ekz_tariffs.button import (
    EkzCheckEmsLinkStatusButton,
    EkzRefreshTariffsButton,
)
from custom_components.ekz_tariffs.const import (
    API_BASE,
    API_CUSTOMER_TARIFFS_PATH,
    API_EMS_LINK_STATUS_PATH,
    API_TARIFFS_PATH,
    AUTH_IMPL_PUBLIC_CLIENT,
    AUTH_TYPE_OAUTH,
    AUTH_TYPE_PUBLIC,
    CONF_AUTH_TYPE,
    CONF_CLIENT_ID,
    CONF_EMS_INSTANCE_ID,
    CONF_INCLUDE_VAT,
    CONF_REGIONAL_FEE,
    CONF_TARIFF_NAME,
    DOMAIN,
    INTEGRATED_PREFIX,
    ISSUE_DEPRECATED_TARIFF_400D,
    ISSUE_EMS_LINK_REQUIRED,
    REGIONAL_FEE_NONE,
    SERVICE_CHECK_EMS_LINK_STATUS,
    SERVICE_REFRESH,
)
from custom_components.ekz_tariffs.coordinator import (
    EkzTariffsCoordinator,
    EkzTariffsOAuthCoordinator,
    EmsLinkStatusCoordinator,
)
from custom_components.ekz_tariffs.sensor import EkzEmsLinkingUrlSensor
from custom_components.ekz_tariffs.sensor_cheapest_hours import EkzHoursQuantileSensor
from custom_components.ekz_tariffs.sensor_in_window import EkzInConsecutiveWindowSensor
from custom_components.ekz_tariffs.sensor_window_extreme import EkzWindowExtremeSensor
from custom_components.ekz_tariffs.statistics import (
    _quantile,
    bucket_prices,
    rolling_window_extreme,
)
from custom_components.ekz_tariffs.storage import (
    make_store,
    slots_from_json,
    slots_to_json,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from tests.conftest import make_slots


class _FakeOAuthSession:
    def __init__(self, access_token: str = "tok", error: Exception | None = None):
        self._token = {"access_token": access_token}
        self._error = error

    @property
    def token(self) -> dict[str, str]:
        return self._token

    async def async_ensure_token_valid(self) -> None:
        if self._error is not None:
            raise self._error


@pytest.mark.asyncio
async def test_storage_roundtrip_and_invalid_entries(hass: HomeAssistant) -> None:
    base = dt_util.as_local(dt.datetime(2027, 1, 1, 0, 0, 0))
    slots = make_slots(base, [0.20, 0.25], feed_in=[0.08, None])
    raw = slots_to_json(slots)
    raw.append({"start": "invalid", "end": "invalid", "price": 0.1})

    parsed = slots_from_json(raw)
    assert len(parsed) == 2
    assert parsed[0].price_chf_per_kwh == 0.20
    assert parsed[0].feed_in_chf_per_kwh == 0.08
    assert parsed[1].feed_in_chf_per_kwh is None


@pytest.mark.asyncio
async def test_api_edge_cases_and_oauth_endpoints(
    hass: HomeAssistant, aioclient_mock
) -> None:
    base = dt_util.as_local(dt.datetime(2027, 1, 1, 0, 0, 0))
    end = base + dt.timedelta(minutes=30)
    url = f"{API_BASE}{API_TARIFFS_PATH}"

    # Regional fee with VAT + invalid/missing rows in prices
    aioclient_mock.get(
        f"{url}?tariff_name=regional_fees_lt500MWh_ZH",
        json={
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "regional_fees": [{"unit": "CHF_kWh", "value": 0.05}],
                }
            ]
        },
    )
    aioclient_mock.get(
        f"{url}?tariff_name={INTEGRATED_PREFIX}400F",
        json={
            "prices": [
                {"start_timestamp": "bad", "end_timestamp": "bad", "integrated": []},
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": [{"unit": "OTHER", "value": 1.0}],
                },
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": [{"unit": "CHF_kWh", "value": 0.20}],
                },
            ]
        },
    )
    api = EkzTariffsApi(async_get_clientsession(hass))
    slots = await api.fetch_tariffs(
        "400F", base, end, incl_vat=True, regional_fee="regional_fees_lt500MWh_ZH"
    )
    assert len(slots) == 1
    assert slots[0].price_chf_per_kwh == round(0.20 * 1.081 + 0.05 * 1.081, 4)

    # Regional fee fetch error and empty regional fee response
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{url}?tariff_name=regional_fees_Menzingen", status=500)
    assert (
        await api._fetch_regional_fee_price("regional_fees_Menzingen", base, end)
        is None
    )

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{url}?tariff_name=regional_fees_Einsiedeln",
        json={"prices": [{"regional_fees": []}]},
    )
    assert (
        await api._fetch_regional_fee_price("regional_fees_Einsiedeln", base, end)
        is None
    )

    # OAuth API: regional fee + invalid rows + token refresh failure + ems endpoints
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{API_BASE}{API_CUSTOMER_TARIFFS_PATH}",
        json={
            "prices": [
                {"start_timestamp": "bad", "end_timestamp": "bad"},
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": [],
                },
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": [{"unit": "CHF_kWh", "value": 0.20}],
                    "regional_fees": [{"unit": "CHF_kWh", "value": 0.02}],
                },
            ]
        },
    )
    oauth_api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    cust_slots = await oauth_api.fetch_customer_tariffs(
        "ems-1", base, end, incl_vat=False, regional_fee=True
    )
    assert len(cust_slots) == 1
    assert cust_slots[0].price_chf_per_kwh == 0.22

    # check_ems_link_status 200, 401, 500
    aioclient_mock.get(
        f"{API_BASE}{API_EMS_LINK_STATUS_PATH}",
        json={"link_status": "link_established"},
    )
    assert (await oauth_api.check_ems_link_status("ems-1", "https://redir"))[
        "link_status"
    ] == "link_established"

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE}{API_EMS_LINK_STATUS_PATH}", status=401)
    with pytest.raises(EkzAuthError):
        await oauth_api.check_ems_link_status("ems-1", "https://redir")

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE}{API_EMS_LINK_STATUS_PATH}", status=500)
    with pytest.raises(aiohttp.ClientResponseError):
        await oauth_api.check_ems_link_status("ems-1", "https://redir")

    # fetch_ems_link_status 200 and 401
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{API_BASE}{API_EMS_LINK_STATUS_PATH}",
        json={"is_linked": True, "ems_instance_id": "ems-1"},
    )
    status = await oauth_api.fetch_ems_link_status()
    assert status.is_linked is True
    assert status.ems_instance_id == "ems-1"

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE}{API_EMS_LINK_STATUS_PATH}", status=403)
    with pytest.raises(EkzAuthError):
        await oauth_api.fetch_ems_link_status()

    # Token refresh 400 -> EkzAuthError; 500 -> propagates ClientResponseError
    req_info = aiohttp.RequestInfo(
        url=aiohttp.client.URL("https://login.ekz.ch/token"),
        method="POST",
        headers={},
        real_url=aiohttp.client.URL("https://login.ekz.ch/token"),
    )
    failing_400 = EkzTariffsOAuthApi(
        _FakeOAuthSession(error=aiohttp.ClientResponseError(req_info, (), status=400)),
        async_get_clientsession(hass),
    )
    with pytest.raises(EkzAuthError):
        await failing_400._get_headers()

    failing_500 = EkzTariffsOAuthApi(
        _FakeOAuthSession(error=aiohttp.ClientResponseError(req_info, (), status=500)),
        async_get_clientsession(hass),
    )
    with pytest.raises(aiohttp.ClientResponseError):
        await failing_500._get_headers()


@pytest.mark.asyncio
async def test_coordinators_error_handling_and_repair_issues(
    hass: HomeAssistant, aioclient_mock
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="EKZ OAuth", data={})
    entry.add_to_hass(hass)

    # EmsLinkStatusCoordinator without API
    ems_no_api = EmsLinkStatusCoordinator(hass, None, "ems-1", config_entry=entry)
    with pytest.raises(UpdateFailed):
        await ems_no_api._async_update_data()

    # EmsLinkStatusCoordinator auth error, client error, unexpected error
    oauth_api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    ems_coord = EmsLinkStatusCoordinator(hass, oauth_api, "ems-1", config_entry=entry)

    aioclient_mock.get(f"{API_BASE}{API_EMS_LINK_STATUS_PATH}", status=401)
    with pytest.raises(ConfigEntryAuthFailed):
        await ems_coord._async_update_data()

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE}{API_EMS_LINK_STATUS_PATH}", status=500)
    with pytest.raises(UpdateFailed):
        await ems_coord._async_update_data()

    with (
        patch.object(
            oauth_api, "check_ems_link_status", side_effect=RuntimeError("boom")
        ),
        pytest.raises(UpdateFailed),
    ):
        await ems_coord._async_update_data()

    # Repair issue created on link_required and deleted on link_established
    issue_reg = ir.async_get(hass)
    issue_id = f"{ISSUE_EMS_LINK_REQUIRED}_{entry.entry_id}"
    with patch.object(
        oauth_api,
        "check_ems_link_status",
        return_value={
            "link_status": "link_required",
            "linking_process_redirect_uri": "https://ekz.ch/link?token=secret123",
        },
    ):
        await ems_coord._async_update_data()
    issue = issue_reg.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert not issue.translation_placeholders

    with patch.object(
        oauth_api,
        "check_ems_link_status",
        return_value={"link_status": "link_established"},
    ):
        await ems_coord._async_update_data()
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None

    # Public coordinator failure -> UpdateFailed
    pub_api = EkzTariffsApi(async_get_clientsession(hass))
    pub_coord = EkzTariffsCoordinator(hass, pub_api, "400F", make_store(hass, "p1"))
    with (
        patch.object(pub_api, "fetch_tariffs", side_effect=RuntimeError("fail")),
        pytest.raises(UpdateFailed),
    ):
        await pub_coord._async_update_data()

    # OAuth coordinator generic Exception & ClientResponseError 401
    oauth_coord = EkzTariffsOAuthCoordinator(
        hass, oauth_api, make_store(hass, "o1"), "ems-1"
    )
    with (
        patch.object(
            oauth_api, "fetch_customer_tariffs", side_effect=RuntimeError("fail")
        ),
        pytest.raises(UpdateFailed),
    ):
        await oauth_coord._async_update_data()

    req_info = aiohttp.RequestInfo(
        url=aiohttp.client.URL("https://api.tariffs.ekz.ch/v1/customerTariffs"),
        method="GET",
        headers={},
        real_url=aiohttp.client.URL("https://api.tariffs.ekz.ch/v1/customerTariffs"),
    )
    with (
        patch.object(
            oauth_api,
            "fetch_customer_tariffs",
            side_effect=aiohttp.ClientResponseError(req_info, (), status=401),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await oauth_coord._async_update_data()


@pytest.mark.asyncio
async def test_oauth_full_setup_services_buttons_and_repairs(
    hass_time_zone: HomeAssistant,
) -> None:
    hass = hass_time_zone

    # Missing ems_instance_id -> ConfigEntryError (SETUP_ERROR)
    bad_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Bad OAuth",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_CLIENT_ID: "pkce-client",
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {"access_token": "tok", "expires_at": 9999999999},
        },
        unique_id=f"{DOMAIN}_oauth_bad",
    )
    bad_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(bad_entry.entry_id)
    assert bad_entry.state is ConfigEntryState.SETUP_ERROR

    # Missing implementation -> ConfigEntryNotReady (SETUP_RETRY)
    retry_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Missing Impl",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-missing",
            "auth_implementation": "nonexistent_impl",
            "token": {"access_token": "tok", "expires_at": 9999999999},
        },
        unique_id=f"{DOMAIN}_oauth_retry",
    )
    retry_entry.add_to_hass(hass)
    with patch(
        "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
        side_effect=config_entry_oauth2_flow.ImplementationUnavailableError(),
    ):
        assert not await hass.config_entries.async_setup(retry_entry.entry_id)
    assert retry_entry.state is ConfigEntryState.SETUP_RETRY

    # Valid OAuth PKCE entry with cached store restoration
    oauth_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-123",
            CONF_CLIENT_ID: "pkce-client",
            CONF_INCLUDE_VAT: True,
            CONF_REGIONAL_FEE: True,
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {"access_token": "tok", "expires_at": 9999999999},
        },
        unique_id=f"{DOMAIN}_oauth",
    )
    oauth_entry.add_to_hass(hass)

    base = dt_util.as_local(dt.datetime(2027, 1, 1, 0, 0, 0))
    cached_slots = make_slots(base, [0.20, 0.21])
    await make_store(hass, oauth_entry.entry_id).async_save(
        {"slots": slots_to_json(cached_slots), "fetched_at": base.isoformat()}
    )

    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.fetch_customer_tariffs",
            return_value=cached_slots,
        ),
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.check_ems_link_status",
            return_value={
                "link_status": "link_required",
                "linking_process_redirect_uri": "https://ekz.ch/link",
            },
        ),
    ):
        assert await hass.config_entries.async_setup(oauth_entry.entry_id)
        await hass.async_block_till_done()

    # Transition link_required -> link_established triggers tariff refresh
    ems_coord = oauth_entry.runtime_data.ems_coordinator
    tariff_coord = oauth_entry.runtime_data.coordinator
    assert ems_coord is not None

    with (
        patch.object(
            tariff_coord, "async_request_refresh", new=AsyncMock()
        ) as refresh_spy,
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.check_ems_link_status",
            return_value={"link_status": "link_established"},
        ),
    ):
        # First update records previous_status = link_required
        ems_coord.async_set_updated_data({"link_status": "link_required"})
        # Second update transitions to link_established
        await ems_coord.async_refresh()
        await hass.async_block_till_done()
        assert refresh_spy.await_count == 1

    # Service check_ems_link_status: all OAuth entries & specific entry_id
    with patch.object(
        ems_coord, "async_request_refresh", new=AsyncMock()
    ) as ems_refresh_spy:
        await hass.services.async_call(
            DOMAIN, SERVICE_CHECK_EMS_LINK_STATUS, {}, blocking=True
        )
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CHECK_EMS_LINK_STATUS,
            {"entry_id": oauth_entry.entry_id},
            blocking=True,
        )
        assert ems_refresh_spy.await_count == 2

    # Service check_ems_link_status failure raises HomeAssistantError
    ems_coord.last_update_success = False
    ems_coord.last_exception = UpdateFailed("boom")
    with (
        patch.object(ems_coord, "async_request_refresh", new=AsyncMock()),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CHECK_EMS_LINK_STATUS,
            {"entry_id": oauth_entry.entry_id},
            blocking=True,
        )
    ems_coord.last_update_success = True

    # Refresh service failure raises HomeAssistantError
    tariff_coord.last_update_success = False
    tariff_coord.last_exception = UpdateFailed("boom")
    with (
        patch.object(tariff_coord, "async_request_refresh", new=AsyncMock()),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_REFRESH,
            {"entry_id": oauth_entry.entry_id},
            blocking=True,
        )
    tariff_coord.last_update_success = True

    # Press buttons (success & failure)
    refresh_btn = EkzRefreshTariffsButton(oauth_entry.entry_id, tariff_coord)
    ems_btn = EkzCheckEmsLinkStatusButton(oauth_entry.entry_id, ems_coord)
    assert refresh_btn.available is True
    assert ems_btn.available is True

    with patch.object(tariff_coord, "async_request_refresh", new=AsyncMock()) as spy:
        await refresh_btn.async_press()
        assert spy.await_count == 1

    with patch.object(ems_coord, "async_request_refresh", new=AsyncMock()) as spy:
        await ems_btn.async_press()
        assert spy.await_count == 1

    tariff_coord.last_update_success = False
    with (
        patch.object(tariff_coord, "async_request_refresh", new=AsyncMock()),
        pytest.raises(HomeAssistantError),
    ):
        await refresh_btn.async_press()
    tariff_coord.last_update_success = True

    ems_coord.last_update_success = False
    with (
        patch.object(ems_coord, "async_request_refresh", new=AsyncMock()),
        pytest.raises(HomeAssistantError),
    ):
        await ems_btn.async_press()
    ems_coord.last_update_success = True

    # Check EMS link status sensor & URL sensor attributes and availability
    ems_status_sensor = EkzEmsLinkStatusSensor(oauth_entry.entry_id, ems_coord)
    ems_url_sensor = EkzEmsLinkingUrlSensor(oauth_entry.entry_id, ems_coord)
    ems_coord.data = None
    assert ems_status_sensor.is_on is None
    assert ems_url_sensor.native_value is None
    assert ems_url_sensor.available is False

    ems_coord.data = {
        "link_status": "link_required",
        "linking_process_redirect_uri": "https://ekz.ch/link",
        "error": True,
        "message": "err",
    }
    assert (
        ems_status_sensor.extra_state_attributes["linking_url"] == "https://ekz.ch/link"
    )
    assert ems_status_sensor.extra_state_attributes["last_error"] == "err"
    assert ems_url_sensor.extra_state_attributes["linking_url"] == "https://ekz.ch/link"

    # Remove entry cleans up repair issues and storage
    await hass.config_entries.async_remove(oauth_entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_deprecated_400d_repair_issue_and_non_oauth_service_errors(
    hass_time_zone: HomeAssistant,
) -> None:
    hass = hass_time_zone
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D",
        data={CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC, CONF_TARIFF_NAME: "400D"},
        unique_id=f"{DOMAIN}_public_400D",
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=[],
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    issue_reg = ir.async_get(hass)
    issue_id = f"{ISSUE_DEPRECATED_TARIFF_400D}_{entry.entry_id}"
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is not None

    # Calling check_ems_link_status on a public entry raises ServiceValidationError
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CHECK_EMS_LINK_STATUS,
            {"entry_id": entry.entry_id},
            blocking=True,
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, SERVICE_CHECK_EMS_LINK_STATUS, {}, blocking=True
        )

    # Switching to 400D1 removes the deprecated repair issue
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_TARIFF_NAME: "400D1"}
    )
    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=[],
    ):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None

    # Scheduled 18:30 refresh and 15-min retry interval callbacks
    coord = entry.runtime_data.coordinator
    with patch.object(coord, "async_request_refresh", new=AsyncMock()) as spy:
        coord.last_update_success = False
        async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(minutes=16))
        await hass.async_block_till_done()
        assert spy.await_count >= 1
        coord.last_update_success = True


@pytest.mark.asyncio
async def test_all_secondary_sensors_binary_sensors_and_calendar(
    hass_time_zone: HomeAssistant,
) -> None:
    hass = hass_time_zone
    now = dt_util.as_local(dt.datetime(2026, 6, 15, 10, 30, 0))
    midnight = dt_util.start_of_local_day(now)

    # 96 slots for today with a clear cheap block at 02:00-06:00 and expensive block at 10:00-14:00
    prices = [0.25] * 96
    for i in range(8, 24):  # 02:00-06:00
        prices[i] = 0.05
    for i in range(40, 56):  # 10:00-14:00
        prices[i] = 0.50
    slots = make_slots(midnight, prices, feed_in=[0.08] * 96)

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D1",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400D1",
            CONF_INCLUDE_VAT: True,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400D1",
    )
    entry.add_to_hass(hass)

    with (
        patch("homeassistant.util.dt.now", return_value=now),
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
            return_value=slots,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coord = entry.runtime_data.coordinator

        # Enable all disabled-by-default entities via registry and reload
        registry = er.async_get(hass)
        for reg_entry in list(registry.entities.values()):
            if reg_entry.config_entry_id == entry.entry_id and reg_entry.disabled:
                registry.async_update_entity(reg_entry.entity_id, disabled_by=None)

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        coord = entry.runtime_data.coordinator

        # Verify VAT binary sensor
        vat_entity_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_vat_included"
        )
        assert vat_entity_id is not None
        vat_state = hass.states.get(vat_entity_id)
        assert vat_state is not None
        assert vat_state.state == "on"
        assert vat_state.attributes["vat_rate"] == "8.1%"

        # Verify quantile binary sensors (10:30 is in the 0.50 expensive block!)
        cheap_25_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_cheapest_25_percent"
        )
        exp_25_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_most_expensive_25_percent"
        )
        assert cheap_25_id is not None and exp_25_id is not None
        assert hass.states.get(cheap_25_id).state == "off"
        assert hass.states.get(exp_25_id).state == "on"
        assert "cheap_hours" in hass.states.get(cheap_25_id).attributes
        assert "expensive_hours" in hass.states.get(exp_25_id).attributes

        # Verify in-window binary sensors
        in_cheap_2h_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_in_cheapest_2h_window"
        )
        in_exp_4h_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_in_most_expensive_4h_window"
        )
        assert in_cheap_2h_id is not None and in_exp_4h_id is not None
        assert hass.states.get(in_cheap_2h_id).state == "off"
        assert hass.states.get(in_exp_4h_id).state == "on"
        assert hass.states.get(in_exp_4h_id).attributes["in_window"] is True

        # Verify window extreme sensors
        low_4h_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_lowest_4h_today"
        )
        high_4h_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_highest_4h_today"
        )
        low_4h_tmrw_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_lowest_4h_tomorrow"
        )
        assert (
            low_4h_id is not None
            and high_4h_id is not None
            and low_4h_tmrw_id is not None
        )
        assert float(hass.states.get(low_4h_id).state) == 0.05
        assert float(hass.states.get(high_4h_id).state) == 0.50
        assert hass.states.get(low_4h_tmrw_id).state == "unknown"
        assert hass.states.get(low_4h_tmrw_id).attributes["window_start"] is None

        # Verify calendar async_get_events and event property
        cal_entity_id = registry.async_get_entity_id(
            "calendar", DOMAIN, f"{entry.entry_id}_calendar"
        )
        assert cal_entity_id is not None
        cal_component = hass.data["entity_components"]["calendar"]
        cal_entity = cal_component.get_entity(cal_entity_id)
        assert cal_entity is not None
        assert cal_entity.event is not None
        events = await cal_entity.async_get_events(
            hass, midnight + dt.timedelta(hours=1), midnight + dt.timedelta(hours=12)
        )
        assert len(events) >= 2

        # Trigger coordinator update to exercise _handle_coordinator_update across all entities
        coord.async_set_updated_data(slots)
        await hass.async_block_till_done()

        # Verify entities become unavailable when coordinator fails
        coord.last_update_success = False
        coord.async_update_listeners()
        await hass.async_block_till_done()
        cur_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_current_price"
        )
        assert cur_id is not None
        assert hass.states.get(cur_id).state == "unavailable"
        assert hass.states.get(cheap_25_id).state == "unavailable"

        # Restore success and test empty-data edge cases directly
        coord.last_update_success = True
        coord.async_set_updated_data([])
        await hass.async_block_till_done()

        q_sensor = EkzHoursQuantileSensor(entry.entry_id, "400D1", coord)
        assert q_sensor.is_on is None
        assert q_sensor._get_quantile_price({}) is None
        assert "current_hour_price" not in q_sensor.extra_state_attributes

        w_sensor = EkzInConsecutiveWindowSensor(entry.entry_id, "400D1", coord)
        assert w_sensor.is_on is None
        assert w_sensor.extra_state_attributes["window_start"] is None

        ext_sensor = EkzWindowExtremeSensor(
            entry.entry_id, "400D1", coord, 0, 120, "min", "lowest_2h_today"
        )
        assert ext_sensor.native_value is None

        vat_sensor = EkzVatIncludedSensor(entry.entry_id, coord, False)
        assert vat_sensor.is_on is False
        assert vat_sensor.extra_state_attributes["vat_multiplier"] == 1.0


@pytest.mark.asyncio
async def test_statistics_rolling_window_and_quantile_edge_cases(
    hass_time_zone: HomeAssistant,
) -> None:
    day = dt.date(2026, 6, 15)
    midnight = dt_util.start_of_local_day(
        dt_util.as_local(dt.datetime.combine(day, dt.time.min))
    )

    assert _quantile([], 0.5) is None
    assert _quantile([1.0, 2.0, 3.0], 0.0) == 1.0
    assert _quantile([1.0, 2.0, 3.0], 1.0) == 3.0

    with pytest.raises(ValueError):
        rolling_window_extreme([0.1] * 10, midnight, window_minutes=10, mode="min")

    assert (
        rolling_window_extreme([0.1, 0.2], midnight, window_minutes=60, mode="min")
        is None
    )

    # Prices with None hole in the middle
    prices: list[float | None] = [0.3, 0.3, None, 0.1, 0.1, 0.5, 0.5]
    res_min = rolling_window_extreme(prices, midnight, window_minutes=30, mode="min")
    assert res_min is not None
    assert res_min.avg == pytest.approx(0.1)

    res_max = rolling_window_extreme(prices, midnight, window_minutes=30, mode="max")
    assert res_max is not None
    assert res_max.avg == pytest.approx(0.5)

    # Full-day bucket_prices + rolling_window_extreme
    slots = make_slots(midnight, [0.20] * 96)
    day_prices, day_start = bucket_prices(slots, day)
    res = rolling_window_extreme(day_prices, day_start, window_minutes=120, mode="min")
    assert res is not None
    assert res.avg == pytest.approx(0.20)


@pytest.mark.asyncio
async def test_legacy_binary_sensor_migration_on_upgrade(
    hass_time_zone: HomeAssistant,
) -> None:
    """Upgrading from v0.8.0 migrates sensor.* binary sensors to binary_sensor.*."""
    hass = hass_time_zone
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400F",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400F",
            CONF_INCLUDE_VAT: True,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400F",
    )
    entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    # 1. Legacy enabled & user-customized quantile sensor previously registered under sensor.*
    legacy_cheap = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_cheapest_25_percent",
        suggested_object_id="my_custom_cheap_hours",
        config_entry=entry,
        disabled_by=None,
    )
    ent_reg.async_update_entity(
        legacy_cheap.entity_id,
        name="My Cheap Hours",
        icon="mdi:flash",
        area_id="utility_room",
        labels={"energy"},
        aliases={"cheap power"},
    )

    # 2. Legacy disabled-by-integration window sensor under sensor.*
    legacy_window = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_in_cheapest_2h_window",
        suggested_object_id="ekz_400f_in_cheapest_2h_window",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )

    # 3. Legacy sensor where a binary_sensor entry already exists
    legacy_vat = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_vat_included",
        suggested_object_id="ekz_400f_vat_included",
        config_entry=entry,
        disabled_by=None,
    )
    ent_reg.async_update_entity(legacy_vat.entity_id, name="Custom VAT Flag")
    existing_vat = ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{entry.entry_id}_vat_included",
        suggested_object_id="ekz_400f_vat_included",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )

    # 4. Regular sensor (not a binary sensor) must remain untouched
    legacy_price = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_current_price",
        suggested_object_id="ekz_400f_current_price",
        config_entry=entry,
    )

    today = dt_util.as_local(dt_util.now()).date()
    midnight = dt_util.start_of_local_day(
        dt_util.as_local(dt.datetime.combine(today, dt.time.min))
    )
    slots = make_slots(midnight, [0.10 + (i % 4) * 0.05 for i in range(96)])

    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=slots,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # Obsolete sensor.* entries were removed
    assert ent_reg.async_get(legacy_cheap.entity_id) is None
    assert ent_reg.async_get(legacy_window.entity_id) is None
    assert ent_reg.async_get(legacy_vat.entity_id) is None

    # True sensor entry remains intact
    assert ent_reg.async_get(legacy_price.entity_id) is not None

    # Migrated enabled quantile binary_sensor kept object_id, settings, and is active!
    migrated_cheap_id = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_cheapest_25_percent"
    )
    assert migrated_cheap_id == "binary_sensor.my_custom_cheap_hours"
    migrated_cheap = ent_reg.async_get(migrated_cheap_id)
    assert migrated_cheap is not None
    assert migrated_cheap.disabled_by is None
    assert migrated_cheap.name == "My Cheap Hours"
    assert migrated_cheap.icon == "mdi:flash"
    assert migrated_cheap.area_id == "utility_room"
    assert migrated_cheap.labels == {"energy"}
    assert migrated_cheap.aliases == {"cheap power"}
    state = hass.states.get(migrated_cheap_id)
    assert state is not None
    assert state.state in ("on", "off")

    # Migrated disabled window binary_sensor stayed disabled without leaving an orphan
    migrated_win_id = ent_reg.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_in_cheapest_2h_window"
    )
    assert migrated_win_id is not None
    migrated_win = ent_reg.async_get(migrated_win_id)
    assert migrated_win is not None
    assert migrated_win.disabled_by == er.RegistryEntryDisabler.INTEGRATION

    # Pre-existing binary_sensor target received legacy settings and enabled state
    migrated_vat = ent_reg.async_get(existing_vat.entity_id)
    assert migrated_vat is not None
    assert migrated_vat.disabled_by is None
    assert migrated_vat.name == "Custom VAT Flag"
    vat_state = hass.states.get(existing_vat.entity_id)
    assert vat_state is not None
    assert vat_state.state == "on"


@pytest.mark.asyncio
async def test_next_change_sensor_updates_at_price_boundary_without_refetching(
    hass_time_zone: HomeAssistant,
) -> None:
    """EkzNextChangeSensor updates on price boundary without fetching tariffs again."""
    hass = hass_time_zone
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D1",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400D1",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400D1",
    )
    entry.add_to_hass(hass)

    t0 = dt_util.as_local(dt.datetime(2026, 6, 15, 10, 0, 0))
    t1 = t0 + dt.timedelta(hours=1)
    t2 = t0 + dt.timedelta(hours=2)
    current_time = t0 + dt.timedelta(minutes=30)

    # Two distinct 1-hour blocks: 10:00-11:00 @ 0.20, 11:00-12:00 @ 0.35
    slots = make_slots(t0, [0.20, 0.20, 0.20, 0.20, 0.35, 0.35, 0.35, 0.35])

    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
            return_value=slots,
        ) as mock_fetch,
        patch("homeassistant.util.dt.now", side_effect=lambda: current_time),
        patch(
            "custom_components.ekz_tariffs.sensor.dt_util.now",
            side_effect=lambda: current_time,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert mock_fetch.call_count == 1

        ent_reg = er.async_get(hass)
        next_change_id = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_next_change"
        )
        assert next_change_id is not None

        initial = hass.states.get(next_change_id)
        assert initial is not None
        assert dt_util.parse_datetime(initial.state) == t1
        assert initial.attributes["slot_start"] == t0.isoformat()
        assert initial.attributes["slot_end"] == t1.isoformat()

        # Advance past the 11:00 price boundary; timer updates state without refetching
        current_time = t1 + dt.timedelta(seconds=1)
        async_fire_time_changed(hass, t1 + dt.timedelta(seconds=1))
        await hass.async_block_till_done()

        assert mock_fetch.call_count == 1
        updated = hass.states.get(next_change_id)
        assert updated is not None
        assert dt_util.parse_datetime(updated.state) == t2
        assert updated.attributes["slot_start"] == t1.isoformat()
        assert updated.attributes["slot_end"] == t2.isoformat()

        # Triggering coordinator update with empty slots exercises no-boundary branch
        entry.runtime_data.coordinator.async_set_updated_data([])
        await hass.async_block_till_done()
        empty_state = hass.states.get(next_change_id)
        assert empty_state is not None
        assert empty_state.state == "unknown"

        # Unload cleanly cancels boundary timers
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
