from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from custom_components.ekz_tariffs.const import (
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
    REGIONAL_FEE_NONE,
    SERVICE_CHECK_EMS_LINK_STATUS,
    SERVICE_REFRESH,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry


@pytest.mark.asyncio
async def test_refresh_service_calls_coordinator(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    mock_config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=[],
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data.coordinator

    # Spy on async_request_refresh
    with patch.object(coordinator, "async_request_refresh", new=AsyncMock()) as spy:
        await hass.services.async_call(DOMAIN, SERVICE_REFRESH, {}, blocking=True)
        assert spy.await_count == 1


@pytest.mark.asyncio
async def test_refresh_service_continues_after_first_entry_fails(
    hass: HomeAssistant,
) -> None:
    """When entry_id is omitted, a failed entry does not prevent later entries refreshing."""
    entry1 = MockConfigEntry(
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
    entry2 = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400F",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400F",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400F",
    )
    entry1.add_to_hass(hass)
    entry2.add_to_hass(hass)

    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=[],
    ):
        assert await hass.config_entries.async_setup(entry1.entry_id)
        await hass.async_block_till_done()

    coord1 = entry1.runtime_data.coordinator
    coord2 = entry2.runtime_data.coordinator

    async def _fail_first() -> None:
        coord1.last_update_success = False
        coord1.last_exception = RuntimeError("entry1 down")

    with (
        patch.object(coord1, "async_request_refresh", side_effect=_fail_first) as spy1,
        patch.object(coord2, "async_request_refresh", new=AsyncMock()) as spy2,
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(DOMAIN, SERVICE_REFRESH, {}, blocking=True)

    assert spy1.await_count == 1
    assert spy2.await_count == 1


@pytest.mark.asyncio
async def test_check_ems_link_status_service_continues_after_first_entry_fails(
    hass: HomeAssistant,
) -> None:
    """When entry_id is omitted, a failed EMS check still checks later OAuth entries."""
    oauth1 = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Account 1",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-1",
            CONF_CLIENT_ID: "pkce-1",
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {"access_token": "tok-1", "expires_at": 9999999999},
        },
        unique_id=f"{DOMAIN}_oauth_1",
    )
    oauth2 = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Account 2",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-2",
            CONF_CLIENT_ID: "pkce-2",
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {"access_token": "tok-2", "expires_at": 9999999999},
        },
        unique_id=f"{DOMAIN}_oauth_2",
    )
    oauth1.add_to_hass(hass)
    oauth2.add_to_hass(hass)

    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.fetch_customer_tariffs",
            return_value=[],
        ),
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.check_ems_link_status",
            return_value={"link_status": "link_established"},
        ),
    ):
        assert await hass.config_entries.async_setup(oauth1.entry_id)
        await hass.async_block_till_done()

    ems1 = oauth1.runtime_data.ems_coordinator
    ems2 = oauth2.runtime_data.ems_coordinator
    assert ems1 is not None and ems2 is not None

    async def _fail_first() -> None:
        ems1.last_update_success = False
        ems1.last_exception = RuntimeError("ems1 timeout")

    with (
        patch.object(ems1, "async_request_refresh", side_effect=_fail_first) as spy1,
        patch.object(ems2, "async_request_refresh", new=AsyncMock()) as spy2,
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            DOMAIN, SERVICE_CHECK_EMS_LINK_STATUS, {}, blocking=True
        )

    assert spy1.await_count == 1
    assert spy2.await_count == 1
