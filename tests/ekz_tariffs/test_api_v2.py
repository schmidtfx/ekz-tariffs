"""Tests for EKZ Tariffs API v2 and automatic v1 fallback compatibility."""

from __future__ import annotations

import datetime as dt
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from custom_components.ekz_tariffs import async_remove_entry
from custom_components.ekz_tariffs.api import (
    V2_FALLBACK_TTL,
    EkzAuthError,
    EkzEmsNotLinkedError,
    EkzTariffsApi,
    EkzTariffsOAuthApi,
    _extract_chf_kwh,
    build_integrated_tariff_name,
)
from custom_components.ekz_tariffs.const import (
    API_BASE_V1,
    API_BASE_V2,
    API_CUSTOMER_TARIFFS_PATH,
    API_EMS_LINK_PATH,
    API_EMS_LINK_STATUS_PATH,
    API_TARIFFS_PATH,
    AUTH_IMPL_PUBLIC_CLIENT,
    AUTH_TYPE_OAUTH,
    CONF_AUTH_TYPE,
    CONF_CLIENT_ID,
    CONF_EMS_INSTANCE_ID,
    DOMAIN,
    INTEGRATED_PREFIX,
)
from custom_components.ekz_tariffs.coordinator import EkzTariffsOAuthCoordinator
from custom_components.ekz_tariffs.storage import make_store
from homeassistant.components.application_credentials import (
    ClientCredential,
    async_import_client_credential,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry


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
        ("16L_indirectNE5", "integrated_16L_indirectNE5"),
    ],
)
def test_build_integrated_tariff_name(tariff: str, expected: str) -> None:
    assert build_integrated_tariff_name(tariff) == expected


def test_extract_chf_kwh_handles_v2_and_v1_formats() -> None:
    assert _extract_chf_kwh(None) is None
    assert _extract_chf_kwh("invalid") is None
    assert _extract_chf_kwh({"energy": {"unit": "CHF/m", "value": 8.0}}) is None
    assert _extract_chf_kwh({"energy": {"unit": "CHF/kWh", "value": 0.0}}) == 0.0
    assert _extract_chf_kwh({"energy": {"unit": "CHF/kWh", "value": -0.045}}) == -0.045
    assert _extract_chf_kwh([{"unit": "CHF_kWh", "value": 0.25}]) == 0.25
    assert _extract_chf_kwh([{"unit": "CHF_kWh", "value": 0.0}]) == 0.0
    assert _extract_chf_kwh([{"unit": "CHF_m", "value": 8.0}]) is None


@pytest.mark.asyncio
async def test_public_v2_fetch_tariffs_and_negative_feed_in(
    hass: HomeAssistant, aioclient_mock
) -> None:
    base = dt_util.as_local(dt.datetime(2027, 4, 4, 12, 0, 0))
    mid = base + dt.timedelta(minutes=15)
    end = base + dt.timedelta(minutes=30)

    aioclient_mock.get(
        f"{API_BASE_V2}{API_TARIFFS_PATH}?tariff_name=integrated_400D1_directNE7",
        json={
            "publication_timestamp": "2027-04-03T17:59:04+02:00",
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": mid.isoformat(),
                    "integrated": {
                        "tariff_name": "integrated_400D1_directNE7",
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
                        "tariff_name": "integrated_400D1_directNE7",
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
    slots = await api.fetch_tariffs("400D1", base, end)

    assert api.detected_version == "v2"
    assert len(slots) == 2
    assert slots[0].price_chf_per_kwh == 0.2121
    assert slots[0].feed_in_chf_per_kwh == -0.045
    assert slots[1].price_chf_per_kwh == 0.215
    assert slots[1].feed_in_chf_per_kwh == 0.0


@pytest.mark.asyncio
async def test_public_v2_falls_back_to_v1_and_reprobes_after_ttl(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """When v2 returns 404, client falls back to v1, caches it, and upgrades once v2 is live."""
    base = dt_util.as_local(dt.datetime(2027, 1, 15, 12, 0, 0))
    end = base + dt.timedelta(minutes=15)

    # Phase 1: v2 returns 404, v1 returns 200 (with regional fee)
    aioclient_mock.get(
        f"{API_BASE_V2}{API_TARIFFS_PATH}?tariff_name=integrated_400D1_directNE7",
        status=404,
    )
    aioclient_mock.get(
        f"{API_BASE_V1}{API_TARIFFS_PATH}?tariff_name={INTEGRATED_PREFIX}400D1",
        json={
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": [{"unit": "CHF_kWh", "value": 0.20}],
                    "feed_in": [{"unit": "CHF_kWh", "value": 0.07}],
                }
            ]
        },
    )
    aioclient_mock.get(
        f"{API_BASE_V1}{API_TARIFFS_PATH}?tariff_name=regional_fees_lt500MWh_ZH",
        json={
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "regional_fees": [{"unit": "CHF_kWh", "value": 0.01}],
                }
            ]
        },
    )

    api = EkzTariffsApi(session=async_get_clientsession(hass))
    slots = await api.fetch_tariffs(
        "400D1", base, end, regional_fee="regional_fees_lt500MWh_ZH"
    )
    assert api.detected_version == "v1"
    assert len(slots) == 1
    assert slots[0].price_chf_per_kwh == 0.21
    assert slots[0].feed_in_chf_per_kwh == 0.07
    # Regional fee went straight to v1 (only 1 v2 probe + 2 v1 calls)
    assert len(aioclient_mock.mock_calls) == 3

    # Phase 2: After TTL expires and EKZ enables v2, client upgrades automatically to v2
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{API_BASE_V2}{API_TARIFFS_PATH}?tariff_name=integrated_400D1_directNE7",
        json={
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": {
                        "tariff_name": "integrated_400D1_directNE7",
                        "energy": {"unit": "CHF/kWh", "value": 0.23},
                    },
                }
            ]
        },
    )
    future = dt_util.utcnow() + V2_FALLBACK_TTL + dt.timedelta(minutes=1)
    with patch("custom_components.ekz_tariffs.api.dt_util.utcnow", return_value=future):
        slots_v2 = await api.fetch_tariffs("400D1", base, end)

    assert api.detected_version == "v2"
    assert slots_v2[0].price_chf_per_kwh == 0.23


@pytest.mark.asyncio
async def test_forced_api_versions_on_public_client(
    hass: HomeAssistant, aioclient_mock
) -> None:
    base = dt_util.as_local(dt.datetime(2027, 1, 15, 12, 0, 0))
    end = base + dt.timedelta(minutes=15)

    aioclient_mock.get(
        f"{API_BASE_V1}{API_TARIFFS_PATH}?tariff_name={INTEGRATED_PREFIX}400F",
        json={
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": [{"unit": "CHF_kWh", "value": 0.19}],
                }
            ]
        },
    )
    api_v1 = EkzTariffsApi(session=async_get_clientsession(hass), api_version="v1")
    slots = await api_v1.fetch_tariffs("400F", base, end)
    assert len(slots) == 1
    assert api_v1.detected_version == "v1"

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{API_BASE_V2}{API_TARIFFS_PATH}?tariff_name=integrated_400F_directNE7",
        status=404,
    )
    api_v2 = EkzTariffsApi(session=async_get_clientsession(hass), api_version="v2")
    with pytest.raises(aiohttp.ClientResponseError):
        await api_v2.fetch_tariffs("400F", base, end)


@pytest.mark.asyncio
async def test_customer_v2_uses_integrated_complete_when_regional_fee_enabled(
    hass: HomeAssistant, aioclient_mock
) -> None:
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

    aioclient_mock.get(f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}", json=payload)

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
) -> None:
    base = dt_util.as_local(dt.datetime(2027, 4, 4, 0, 0, 0))
    end = base + dt.timedelta(minutes=15)

    aioclient_mock.get(
        f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}",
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
async def test_oauth_v2_falls_back_to_v1_for_tariffs_and_ems_link(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """OAuth client falls back seamlessly from v2 to v1 on 404 across all endpoints."""
    base = dt_util.as_local(dt.datetime(2027, 1, 15, 0, 0, 0))
    end = base + dt.timedelta(minutes=15)

    aioclient_mock.get(f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}", status=404)
    aioclient_mock.get(
        f"{API_BASE_V1}{API_CUSTOMER_TARIFFS_PATH}",
        json={
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": [{"unit": "CHF_kWh", "value": 0.22}],
                    "regional_fees": [{"unit": "CHF_kWh", "value": 0.01}],
                }
            ]
        },
    )
    aioclient_mock.get(
        f"{API_BASE_V1}{API_EMS_LINK_STATUS_PATH}",
        json={"link_status": "link_established", "ems_instance_id": "ems-1"},
    )

    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    slots = await api.fetch_customer_tariffs("ems-1", base, end, regional_fee=True)
    assert api.detected_version == "v1"
    assert len(slots) == 1
    assert slots[0].price_chf_per_kwh == 0.23

    # Subsequent EMS check goes directly to v1 emsLinkStatus without probing v2
    link_status = await api.check_ems_link_status("ems-1", "https://cb")
    assert link_status["link_status"] == "link_established"
    assert link_status["ems_instance_id"] == "ems-1"

    # Unlink is a clean no-op while v1 is active
    unlink_res = await api.unlink_ems("ems-1")
    assert unlink_res == {"unlink_status": "unsupported"}

    # v1 customerTariffs HTTP 500 raises ClientResponseError
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE_V1}{API_CUSTOMER_TARIFFS_PATH}", status=500)
    with pytest.raises(aiohttp.ClientResponseError):
        await api.fetch_customer_tariffs("ems-1", base, end)

    # Fresh OAuth client probing v2 emsLink 404 -> falls back to v1 emsLinkStatus
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE_V2}{API_EMS_LINK_PATH}", status=404)
    aioclient_mock.get(
        f"{API_BASE_V1}{API_EMS_LINK_STATUS_PATH}",
        json={
            "link_status": "link_required",
            "linking_process_redirect_uri": "https://ekz.ch/l",
        },
    )
    api2 = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    res = await api2.check_ems_link_status("ems-1", "https://cb")
    assert res["link_status"] == "link_required"
    assert api2.detected_version == "v1"

    # v1 emsLinkStatus 401 -> EkzAuthError, 500 -> ClientResponseError
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE_V1}{API_EMS_LINK_STATUS_PATH}", status=401)
    with pytest.raises(EkzAuthError):
        await api2.check_ems_link_status("ems-1", "https://cb")

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE_V1}{API_EMS_LINK_STATUS_PATH}", status=500)
    with pytest.raises(aiohttp.ClientResponseError):
        await api2.check_ems_link_status("ems-1", "https://cb")


@pytest.mark.asyncio
async def test_v2_ems_link_check_and_unlink(
    hass: HomeAssistant, aioclient_mock
) -> None:
    url = f"{API_BASE_V2}{API_EMS_LINK_PATH}"
    aioclient_mock.get(
        url,
        json={
            "link_status": "link_established",
            "linking_process_redirect_uri": "https://myekz.ekz.ch/link",
        },
    )
    aioclient_mock.delete(url, json={"unlink_status": "link_removed"})

    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    status = await api.check_ems_link_status("ems-1", "https://example.com/cb")
    assert status["link_status"] == "link_established"
    assert api.detected_version == "v2"

    unlink = await api.unlink_ems("ems-1")
    assert unlink["unlink_status"] == "link_removed"

    # 404 / 405 on DELETE /v2/emsLink treated as unsupported
    aioclient_mock.clear_requests()
    aioclient_mock.delete(url, status=404)
    assert await api.unlink_ems("ems-1") == {"unlink_status": "unsupported"}

    # 500 on DELETE /v2/emsLink returns structured error dict
    aioclient_mock.clear_requests()
    aioclient_mock.delete(url, status=500, text="server error")
    err = await api.unlink_ems("ems-1")
    assert err["error"] is True
    assert err["status"] == 500


@pytest.mark.asyncio
async def test_oauth_coordinator_v2_403_and_500(
    hass: HomeAssistant, aioclient_mock
) -> None:
    aioclient_mock.get(
        f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}",
        status=403,
        json={"error": "EMS not linked."},
    )
    api = EkzTariffsOAuthApi(_FakeOAuthSession(), async_get_clientsession(hass))
    with pytest.raises(EkzEmsNotLinkedError):
        await api.fetch_customer_tariffs(
            "ems-1", dt_util.now(), dt_util.now() + dt.timedelta(hours=1)
        )

    coordinator = EkzTariffsOAuthCoordinator(
        hass, api, make_store(hass, "entry-v2-403"), "ems-1"
    )
    assert await coordinator._async_update_data() == []

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}",
        status=500,
        json={"error": "Internal error."},
    )
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_async_remove_entry_unlinks_oauth_ems_best_effort(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """Removing an OAuth entry calls DELETE /v2/emsLink for both PKCE and confidential entries."""
    # 1. Public PKCE OAuth entry
    pkce_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_CLIENT_ID: "pkce-client",
            CONF_EMS_INSTANCE_ID: "ems-pkce-1",
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
            "token": {"access_token": "tok", "expires_at": 9999999999},
        },
    )
    pkce_entry.add_to_hass(hass)

    aioclient_mock.delete(
        f"{API_BASE_V2}{API_EMS_LINK_PATH}",
        json={"unlink_status": "link_removed"},
    )
    await async_remove_entry(hass, pkce_entry)
    assert len(aioclient_mock.mock_calls) == 1
    assert aioclient_mock.mock_calls[0][0] == "DELETE"

    # 2. Confidential OAuth entry whose unlink raises still completes cleanly
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("cid", "csecret")
    )
    conf_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Confidential",
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_EMS_INSTANCE_ID: "ems-conf-1",
            "auth_implementation": DOMAIN,
            "token": {"access_token": "tok", "expires_at": 9999999999},
        },
    )
    conf_entry.add_to_hass(hass)
    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsOAuthApi.unlink_ems",
        new=AsyncMock(side_effect=RuntimeError("network down")),
    ):
        await async_remove_entry(hass, conf_entry)

    # 3. OAuth entry without ems_instance_id returns early without error
    no_ems_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ No EMS",
        data={CONF_AUTH_TYPE: AUTH_TYPE_OAUTH},
    )
    no_ems_entry.add_to_hass(hass)
    await async_remove_entry(hass, no_ems_entry)
