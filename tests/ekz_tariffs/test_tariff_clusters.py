from __future__ import annotations

import datetime as dt
from unittest.mock import patch

import pytest
from custom_components.ekz_tariffs.api import (
    EkzTariffsApi,
    build_integrated_tariff_name,
)
from custom_components.ekz_tariffs.const import (
    API_BASE,
    API_TARIFFS_PATH,
    AUTH_TYPE_OAUTH,
    AUTH_TYPE_PUBLIC,
    CONF_AUTH_TYPE,
    CONF_EMS_INSTANCE_ID,
    CONF_INCLUDE_VAT,
    CONF_REGIONAL_FEE,
    CONF_TARIFF_NAME,
    DOMAIN,
    REGIONAL_FEE_NONE,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry


@pytest.mark.asyncio
@pytest.mark.parametrize("tariff", ["400D1", "400D2", "400D3", "400D4", "400D_E"])
async def test_public_config_flow_accepts_400d_clusters(
    hass: HomeAssistant, tariff: str
):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "public_config"
    tariff_key = next(
        k for k in result["data_schema"].schema if k.schema == CONF_TARIFF_NAME
    )
    assert tariff_key.default() == "400F"

    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
            return_value=[],
        ),
        patch(
            "custom_components.ekz_tariffs.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_NAME: tariff,
                CONF_INCLUDE_VAT: False,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == f"EKZ {tariff}"
    assert result["data"][CONF_TARIFF_NAME] == tariff


@pytest.mark.asyncio
@pytest.mark.parametrize("tariff", ["400D1", "400D4", "400D_E"])
async def test_fetch_tariffs_uses_integrated_cluster_name(
    hass: HomeAssistant, aioclient_mock, tariff: str
):
    base = dt_util.as_local(dt.datetime(2027, 1, 1, 0, 0, 0))
    end = base + dt.timedelta(minutes=15)
    url = f"{API_BASE}{API_TARIFFS_PATH}"

    integrated_name = build_integrated_tariff_name(tariff)
    aioclient_mock.get(
        f"{url}?tariff_name={integrated_name}",
        json={
            "publication_timestamp": "2026-12-31T18:00:00+01:00",
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": {
                        "tariff_name": integrated_name,
                        "energy": {"unit": "CHF/kWh", "value": 0.2134},
                    },
                }
            ],
        },
    )

    api = EkzTariffsApi(session=async_get_clientsession(hass))
    slots = await api.fetch_tariffs(tariff, base, end)

    assert len(slots) == 1
    assert slots[0].price_chf_per_kwh == 0.2134


@pytest.mark.asyncio
async def test_public_options_flow_switches_400d_to_cluster(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400D",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400D",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"
    schema_keys = {k.schema for k in result["data_schema"].schema}
    assert CONF_TARIFF_NAME in schema_keys

    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
            return_value=[],
        ),
        patch.object(hass.config_entries, "async_reload", return_value=True) as reload,
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_NAME: "400D2",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_TARIFF_NAME] == "400D2"
    assert entry.data[CONF_INCLUDE_VAT] is True
    assert entry.title == "EKZ 400D2"
    assert entry.unique_id == f"{DOMAIN}_public_400D2"
    reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_oauth_options_flow_omits_tariff_name(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-123",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: False,
        },
        unique_id=f"{DOMAIN}_oauth",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    schema_keys = {k.schema for k in result["data_schema"].schema}
    assert CONF_TARIFF_NAME not in schema_keys
