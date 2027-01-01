"""Tests for EKZ Dynamic Tariffs diagnostics."""

from __future__ import annotations

import datetime as dt
from unittest.mock import patch

import pytest
from custom_components.ekz_tariffs.const import (
    AUTH_IMPL_PUBLIC_CLIENT,
    AUTH_TYPE_OAUTH,
    AUTH_TYPE_PUBLIC,
    CONF_ACCOUNT_ID,
    CONF_AUTH_TYPE,
    CONF_CLIENT_ID,
    CONF_EMS_INSTANCE_ID,
    CONF_INCLUDE_VAT,
    CONF_REGIONAL_FEE,
    CONF_TARIFF_NAME,
    DOMAIN,
    REGIONAL_FEE_NONE,
)
from custom_components.ekz_tariffs.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests.conftest import make_slots


@pytest.mark.asyncio
async def test_public_entry_diagnostics(hass_time_zone: HomeAssistant) -> None:
    hass = hass_time_zone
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

    start = dt_util.as_local(dt.datetime(2027, 1, 1, 0, 0, 0))
    slots = make_slots(start, [0.21, 0.22], feed_in=[0.08, 0.08])

    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=slots,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["title"] == "EKZ 400D1"
    assert diag["entry"]["data"][CONF_TARIFF_NAME] == "400D1"
    assert diag["coordinator"]["auth_type"] == AUTH_TYPE_PUBLIC
    assert diag["coordinator"]["tariff_name"] == "400D1"
    assert diag["coordinator"]["last_update_success"] is True
    assert diag["coordinator"]["last_fetched"] is not None
    assert diag["coordinator"]["slots_count"] == 2
    assert "ems_link_status" not in diag


@pytest.mark.asyncio
async def test_oauth_entry_diagnostics_redacts_secrets(
    hass_time_zone: HomeAssistant,
) -> None:
    hass = hass_time_zone
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_ACCOUNT_ID: "secret-account-sub",
            CONF_EMS_INSTANCE_ID: "secret-ems-id-123",
            CONF_CLIENT_ID: "secret-client-id",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: False,
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {
                "access_token": "super-secret-access",
                "refresh_token": "super-secret-refresh",
                "expires_at": 9999999999,
            },
        },
        unique_id=f"{DOMAIN}_oauth",
    )
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.fetch_customer_tariffs",
            return_value=[],
        ),
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.check_ems_link_status",
            return_value={
                "link_status": "link_required",
                "linking_process_redirect_uri": "https://ekz.ch/secret-link?tok=abc",
            },
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["data"]["auth_implementation"] == "**REDACTED**"
    assert diag["entry"]["data"]["token"] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_ACCOUNT_ID] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_EMS_INSTANCE_ID] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_CLIENT_ID] == "**REDACTED**"
    assert (
        diag["ems_link_status"]["data"]["linking_process_redirect_uri"]
        == "**REDACTED**"
    )
    assert diag["ems_link_status"]["data"]["link_status"] == "link_required"


@pytest.mark.asyncio
async def test_ui_confidential_oauth_entry_redacts_auth_implementation(
    hass_time_zone: HomeAssistant,
) -> None:
    """UI-created confidential credential IDs in auth_implementation are redacted."""
    hass = hass_time_zone
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Confidential Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-conf-789",
            "auth_implementation": "ekz_tariffs_ui-client-id-secret-xyz",
            "token": {"access_token": "tok-conf"},
        },
        unique_id=f"{DOMAIN}_oauth_conf",
    )
    entry.add_to_hass(hass)

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["data"]["auth_implementation"] == "**REDACTED**"
    assert diag["entry"]["data"]["token"] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_EMS_INSTANCE_ID] == "**REDACTED**"
    assert "ui-client-id-secret-xyz" not in str(diag)


@pytest.mark.asyncio
async def test_diagnostics_without_runtime_data(
    hass_time_zone: HomeAssistant,
) -> None:
    """Diagnostics succeeds with redacted entry metadata when entry is unloaded."""
    hass = hass_time_zone
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_ACCOUNT_ID: "secret-account-sub",
            CONF_EMS_INSTANCE_ID: "secret-ems-id-456",
            CONF_CLIENT_ID: "secret-client-id",
            "token": {"access_token": "tok-secret"},
        },
        unique_id=f"{DOMAIN}_oauth_secret-account-sub",
    )
    entry.add_to_hass(hass)

    # Not yet set up -> runtime_data attribute is absent
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["entry_id"] == entry.entry_id
    assert diag["entry"]["title"] == "EKZ Customer Account"
    assert diag["entry"]["data"]["token"] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_ACCOUNT_ID] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_EMS_INSTANCE_ID] == "**REDACTED**"
    assert diag["entry"]["data"][CONF_CLIENT_ID] == "**REDACTED**"
    assert "coordinator" not in diag
    assert "ems_link_status" not in diag
