from __future__ import annotations

import datetime as dt
from unittest.mock import patch

import pytest
from custom_components.ekz_tariffs.const import CONF_TARIFF_NAME, DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry


@pytest.fixture(autouse=True)
async def auto_enable_custom_integrations(
    enable_custom_integrations, hass: HomeAssistant
):
    yield
    # Unload loaded entries before hass.async_stop() so entity-owned
    # async_track_point_in_time timers are cancelled cleanly on HA 2026.12+.
    for entry in list(hass.config_entries.async_entries(DOMAIN)):
        if entry.state.recoverable or entry.state.name == "LOADED":
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D",
        data={CONF_TARIFF_NAME: "400D"},
        unique_id="ekz_tariffs_400D",
    )


@pytest.fixture
async def hass_time_zone(hass: HomeAssistant):
    await hass.config.async_set_time_zone("Europe/Zurich")
    return hass


def make_slots(start: dt.datetime, prices: list[float], minutes=15, feed_in=None):
    """Create contiguous TariffSlot-like dicts."""
    from custom_components.ekz_tariffs.api import TariffSlot

    out = []
    cur = start
    for i, p in enumerate(prices):
        nxt = cur + dt.timedelta(minutes=minutes)
        fi = feed_in[i] if feed_in is not None else None
        out.append(
            TariffSlot(start=cur, end=nxt, price_chf_per_kwh=p, feed_in_chf_per_kwh=fi)
        )
        cur = nxt
    return out


@pytest.fixture
def fixed_now():
    # A stable "now" inside today so sensors can evaluate current slot.
    return dt_util.as_local(
        dt.datetime(2025, 12, 28, 12, 7, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    )


@pytest.fixture
def patch_now(fixed_now):
    # Patch dt_util.now() used by your integration.
    with patch("homeassistant.util.dt.now", return_value=fixed_now):
        yield
