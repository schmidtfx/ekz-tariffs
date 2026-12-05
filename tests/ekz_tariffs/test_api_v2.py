from __future__ import annotations

import datetime as dt

import pytest
from custom_components.ekz_tariffs.api import (
    EkzTariffsApi,
    EkzTariffsOAuthApi,
    build_integrated_tariff_name,
)
from custom_components.ekz_tariffs.const import (
    API_BASE,
    API_CUSTOMER_TARIFFS_PATH,
    API_EMS_LINK_PATH,
    API_TARIFFS_PATH,
)
from custom_components.ekz_tariffs.coordinator import EkzTariffsOAuthCoordinator
from custom_components.ekz_tariffs.storage import make_store
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util


class _FakeOAuthSession:
    def __init__(self, access_token: str = "test-token") -> None:
        self.token = {"access_token": access_token}

    async def async_ensure_token_valid(self) -> None:
        pass


@pytest.mark.parametrize(
    ("tariff", "expected"),
    [
        ("400D", "integrated_400D_directNE7"),
        ("400D1", "integrated_400D1_directNE7"),
        ("400F", "integrated_400F_directNE7"),
        ("16L", "integrated_16L_indirectNE5"),
        ("16LS", "integrated_16LS_indirectNE5"),
        ("400D_E", "integrated_400D_directNE7_E"),
        ("400D_directNE7", "integrated_400D_directNE7"),
    ],
)
def test_build_integrated_tariff_name(tariff: str, expected: str):
    assert build_integrated_tariff_name(tariff) == expected


@pytest.mark.asyncio
async def test_public_v2_fetch_tariffs_and_negative_feed_in(
    hass: HomeAssistant, aioclient_mock
):
    base = dt_util.as_local(dt.datetime(2027, 4, 4, 12, 0, 0))
    mid = base + dt.timedelta(minutes=15)
    end = base + dt.timedelta(minutes=30)

    aioclient_mock.get(
        f"{API_BASE}{API_TARIFFS_PATH}?tariff_name=integrated_400D_directNE7",
        json={
            "publication_timestamp": "2027-04-03T17:59:04+02:00",
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": mid.isoformat(),
                    "integrated": {
                        "tariff_name": "integrated_400D_directNE7",
                        "base": {"unit": "CHF/m", "value": 8.0},
                        "energy": {"unit": "CHF/kWh", "value": 0.21209},
                    },
                    "feed_in": {
                        "tariff_name": "feed_in_spotmarket_HKN_preliminary",
                        "energy": {"unit": "CHF/kWh", "value": -0.045},
                    },
                },
                {
                    "start_timestamp": mid.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": {
                        "tariff_name": "integrated_400D_directNE7",
                        "base": {"unit": "CHF/m", "value": 8.0},
                        "energy": {"unit": "CHF/kWh", "value": 0.215},
                    },
                    "feed_in": {
                        "tariff_name": "feed_in_spotmarket_HKN_preliminary",
                        "energy": {"unit": "CHF/kWh", "value": 0.0},
                    },
                },
            ],
        },
    )

    api = EkzTariffsApi(session=async_get_clientsession(hass))
    slots = await api.fetch_tariffs("400D", base, end)

    assert len(slots) == 2
    assert slots[0].price_chf_per_kwh == 0.2121
    assert slots[0].feed_in_chf_per_kwh == -0.045
    assert slots[1].price_chf_per_kwh == 0.215
    assert slots[1].feed_in_chf_per_kwh == 0.0


@pytest.mark.asyncio
async def test_customer_v2_uses_integrated_complete_when_regional_fee_enabled(
    hass: HomeAssistant, aioclient_mock
):
    base = dt_util.as_local(dt.datetime(2027, 4, 4, 0, 0, 0))
    end = base + dt.timedelta(minutes=15)

    payload = {
        "publication_timestamp": "2027-04-03T17:59:04+02:00",
        "prices": [
            {
                "start_timestamp": base.isoformat(),
                "end_timestamp": end.isoformat(),
                "integrated": {
                    "tariff_name": "integrated_400D1_directNE7",
                    "base": {"unit": "CHF/m", "value": 8.0},
                    "energy": {"unit": "CHF/kWh", "value": 0.21209},
                },
                "integrated_complete": {
                    "tariff_name": "integrated_complete_400D1_directNE7_lt500MWh_ZH",
                    "base": {"unit": "CHF/m", "value": 8.0},
                    "energy": {"unit": "CHF/kWh", "value": 0.21369},
                },
                "regional_fees": {
                    "tariff_name": "regional_fees_lt500MWh_ZH",
                    "energy": {"unit": "CHF/kWh", "value": 0.0016},
                },
                "feed_in": {
                    "tariff_name": "feed_in_spotmarket_HKN_preliminary",
                    "energy": {"unit": "CHF/kWh", "value": 0.06234},
                },
            }
        ],
    }

    url = f"{API_BASE}{API_CUSTOMER_TARIFFS_PATH}"
    aioclient_mock.get(url, json=payload)

    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))

    with_regional = await api.fetch_customer_tariffs(
        "ems-1", base, end, regional_fee=True
    )
    assert len(with_regional) == 1
    assert with_regional[0].price_chf_per_kwh == 0.2137
    assert with_regional[0].feed_in_chf_per_kwh == 0.0623

    without_regional = await api.fetch_customer_tariffs(
        "ems-1", base, end, regional_fee=False
    )
    assert len(without_regional) == 1
    assert without_regional[0].price_chf_per_kwh == 0.2121


@pytest.mark.asyncio
async def test_customer_v2_falls_back_to_integrated_plus_regional_fees(
    hass: HomeAssistant, aioclient_mock
):
    base = dt_util.as_local(dt.datetime(2027, 4, 4, 0, 0, 0))
    end = base + dt.timedelta(minutes=15)

    aioclient_mock.get(
        f"{API_BASE}{API_CUSTOMER_TARIFFS_PATH}",
        json={
            "publication_timestamp": "2027-04-03T17:59:04+02:00",
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": {
                        "tariff_name": "integrated_400D1_directNE7",
                        "energy": {"unit": "CHF/kWh", "value": 0.20},
                    },
                    "regional_fees": {
                        "tariff_name": "regional_fees_lt500MWh_ZH",
                        "energy": {"unit": "CHF/kWh", "value": 0.0016},
                    },
                }
            ],
        },
    )

    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    slots = await api.fetch_customer_tariffs("ems-1", base, end, regional_fee=True)

    assert len(slots) == 1
    assert slots[0].price_chf_per_kwh == 0.2016


@pytest.mark.asyncio
async def test_v2_ems_link_check_and_unlink(hass: HomeAssistant, aioclient_mock):
    url = f"{API_BASE}{API_EMS_LINK_PATH}"
    aioclient_mock.get(
        url,
        json={
            "link_status": "link_established",
            "linking_process_redirect_uri": "https://myekz.ekz.ch/link",
        },
    )
    aioclient_mock.delete(
        url,
        json={"unlink_status": "link_removed"},
    )

    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    status = await api.check_ems_link_status("ems-1", "https://example.com/cb")
    assert status["link_status"] == "link_established"

    unlink = await api.unlink_ems("ems-1")
    assert unlink["unlink_status"] == "link_removed"


@pytest.mark.asyncio
async def test_oauth_coordinator_returns_empty_on_v2_403_unlinked(
    hass: HomeAssistant, aioclient_mock
):
    aioclient_mock.get(
        f"{API_BASE}{API_CUSTOMER_TARIFFS_PATH}",
        status=403,
        json={"error": "EMS not linked."},
    )

    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    coordinator = EkzTariffsOAuthCoordinator(
        hass, api, make_store(hass, "entry-1"), "ems-1"
    )

    assert await coordinator._async_update_data() == []


@pytest.mark.asyncio
async def test_oauth_coordinator_raises_update_failed_on_500(
    hass: HomeAssistant, aioclient_mock
):
    aioclient_mock.get(
        f"{API_BASE}{API_CUSTOMER_TARIFFS_PATH}",
        status=500,
        json={"error": "Internal error."},
    )

    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    coordinator = EkzTariffsOAuthCoordinator(
        hass, api, make_store(hass, "entry-2"), "ems-1"
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
