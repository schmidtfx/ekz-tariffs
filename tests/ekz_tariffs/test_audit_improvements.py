"""Regression tests for v0.9.0 codebase audit improvements (P0-P3)."""

from __future__ import annotations

import datetime as dt
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from custom_components.ekz_tariffs import async_migrate_entry, async_remove_entry
from custom_components.ekz_tariffs.api import EkzTariffsApi, TariffSlot
from custom_components.ekz_tariffs.binary_sensor import EkzEmsLinkStatusSensor
from custom_components.ekz_tariffs.calendar import EkzTariffsCalendar
from custom_components.ekz_tariffs.const import (
    API_BASE_V2,
    API_TARIFFS_PATH,
    AUTH_IMPL_PUBLIC_CLIENT,
    AUTH_TYPE_OAUTH,
    AUTH_TYPE_PUBLIC,
    CONF_AUTH_TYPE,
    CONF_CLIENT_ID,
    CONF_EMS_INSTANCE_ID,
    CONF_INCLUDE_VAT,
    CONF_OAUTH_CLIENT_TYPE,
    CONF_REGIONAL_FEE,
    CONF_TARIFF_NAME,
    DOMAIN,
    OAUTH_CLIENT_TYPE_PUBLIC,
    REGIONAL_FEE_NONE,
)
from custom_components.ekz_tariffs.coordinator import (
    EkzTariffsCoordinator,
    EmsLinkStatusCoordinator,
)
from custom_components.ekz_tariffs.oauth_impl import (
    EKZOAuth2Implementation,
    pkce_implementation_domain,
)
from custom_components.ekz_tariffs.sensor import (
    EkzCurrentPriceSensor,
    EkzEmsLinkingUrlSensor,
    EkzFeedInPriceSensor,
    EkzNextChangeSensor,
)
from custom_components.ekz_tariffs.sensor_cheapest_hours import EkzHoursQuantileSensor
from custom_components.ekz_tariffs.sensor_in_window import (
    EkzInConsecutiveWindowSensor,
)
from custom_components.ekz_tariffs.statistics import bucket_prices, daily_stats
from custom_components.ekz_tariffs.storage import (
    make_store,
    slots_from_json,
    slots_to_json,
)
from custom_components.ekz_tariffs.utils import (
    fuse_slots,
    next_hour_utc,
    next_midnight,
    slot_contains,
)
from homeassistant.components.calendar import CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

ZURICH = ZoneInfo("Europe/Zurich")


def _make_fall_back_day_slots() -> list[TariffSlot]:
    """Build all 100 15-minute slots for Europe/Zurich fall-back day 2027-10-31.

    Uses distinct prices for the repeated 02:00 CEST (fold=0 -> 0.10) and
    02:00 CET (fold=1 -> 0.50) hours so DST bugs surface immediately.
    """
    start_utc = dt.datetime(2027, 10, 30, 22, 0, tzinfo=dt.UTC)
    slots: list[TariffSlot] = []
    for idx in range(100):
        slot_start = (start_utc + dt.timedelta(minutes=15 * idx)).astimezone(ZURICH)
        slot_end = (start_utc + dt.timedelta(minutes=15 * (idx + 1))).astimezone(ZURICH)
        if slot_start.hour == 2 and slot_start.fold == 0:
            price = 0.10
            feed_in = 0.04
        elif slot_start.hour == 2 and slot_start.fold == 1:
            price = 0.50
            feed_in = 0.12
        else:
            price = 0.25
            feed_in = 0.08
        slots.append(
            TariffSlot(
                start=slot_start,
                end=slot_end,
                price_chf_per_kwh=price,
                feed_in_chf_per_kwh=feed_in,
            )
        )
    return slots


def test_dst_fall_back_utils_and_statistics(hass_time_zone: HomeAssistant) -> None:
    """UTC-safe helpers, fusing, and statistics handle PEP 495 fall-back accurately."""
    slots = _make_fall_back_day_slots()
    assert len(slots) == 100

    # Slot 11 is [02:45+02:00, 02:00+01:00); naive Python `start <= now < end` is False!
    boundary_slot = slots[11]
    assert boundary_slot.start.isoformat() == "2027-10-31T02:45:00+02:00"
    assert boundary_slot.end.isoformat() == "2027-10-31T02:00:00+01:00"
    moment = dt.datetime(2027, 10, 31, 2, 50, tzinfo=ZURICH, fold=0)
    assert slot_contains(boundary_slot.start, boundary_slot.end, moment) is True
    assert (
        slot_contains(
            boundary_slot.start,
            boundary_slot.end,
            dt.datetime(2027, 10, 31, 2, 5, tzinfo=ZURICH, fold=1),
        )
        is False
    )

    # Shuffled slots still fuse in strict chronological UTC order
    reversed_slots = list(reversed(slots))
    fused = fuse_slots(reversed_slots)
    assert [ev.price for ev in fused] == [0.25, 0.10, 0.50, 0.25]
    assert fused[1].start.isoformat() == "2027-10-31T02:00:00+02:00"
    assert fused[1].end.isoformat() == "2027-10-31T02:00:00+01:00"
    assert fused[2].start.isoformat() == "2027-10-31T02:00:00+01:00"
    assert fused[2].end.isoformat() == "2027-10-31T03:00:00+01:00"

    fused_feed = fuse_slots(reversed_slots, feed_in=True)
    assert [ev.price for ev in fused_feed] == [0.08, 0.04, 0.12, 0.08]
    assert fused_feed[1].end.isoformat() == "2027-10-31T02:00:00+01:00"

    # next_midnight produces exact local midnight across fall-back (25h) & spring-forward (23h)
    fall_back_mid = next_midnight(moment)
    assert fall_back_mid.isoformat() == "2027-11-01T00:00:00+01:00"
    spring_mid = next_midnight(dt.datetime(2027, 3, 28, 1, 30, tzinfo=ZURICH))
    assert spring_mid.isoformat() == "2027-03-29T00:00:00+02:00"

    # next_hour_utc advances 30 min from 02:30+02:00 to 02:00+01:00 (01:00Z), not 90 min
    t_0230_cest = dt.datetime(2027, 10, 31, 2, 30, tzinfo=ZURICH, fold=0)
    nxt = next_hour_utc(t_0230_cest)
    assert nxt == dt.datetime(2027, 10, 31, 1, 0, tzinfo=dt.UTC)
    assert nxt.astimezone(ZURICH).isoformat() == "2027-10-31T02:00:00+01:00"

    # JSON round-trip and statistics preserve all 100 buckets without interleaving fold=0/1
    restored = slots_from_json(slots_to_json(reversed_slots))
    assert len(restored) == 100
    assert restored[8].price_chf_per_kwh == 0.10
    assert restored[12].price_chf_per_kwh == 0.50

    buckets, midnight = bucket_prices(reversed_slots, dt.date(2027, 10, 31))
    assert midnight.isoformat() == "2027-10-31T00:00:00+02:00"
    assert len(buckets) == 100
    assert buckets[8:12] == [0.10] * 4
    assert buckets[12:16] == [0.50] * 4

    stats = daily_stats(reversed_slots, dt.date(2027, 10, 31))
    assert stats["slots_count"] == 100
    assert stats["covered_minutes"] == 1500
    assert stats["min"] == 0.10
    assert stats["min_start"].isoformat() == "2027-10-31T02:00:00+02:00"
    assert stats["min_end"].isoformat() == "2027-10-31T02:00:00+01:00"
    assert stats["max"] == 0.50
    assert stats["max_start"].isoformat() == "2027-10-31T02:00:00+01:00"
    assert stats["max_end"].isoformat() == "2027-10-31T03:00:00+01:00"


@pytest.mark.asyncio
async def test_dst_fall_back_sensors_and_calendar(
    hass_time_zone: HomeAssistant,
) -> None:
    """Sensors, quantile/window binary sensors, and calendar work during DST fall-back."""
    hass = hass_time_zone
    slots = _make_fall_back_day_slots()

    api = EkzTariffsApi(session=None)
    coord = EkzTariffsCoordinator(hass, api, make_store(hass, "dst-entry"), "400D")
    coord.async_set_updated_data(slots)

    current_sensor = EkzCurrentPriceSensor("dst-entry", "400D", coord)
    feed_in_sensor = EkzFeedInPriceSensor("dst-entry", "400D", coord)
    next_change_sensor = EkzNextChangeSensor("dst-entry", "400D", coord)
    cheapest_hour_sensor = EkzHoursQuantileSensor(
        "dst-entry", "400D", coord, quantile=0.10, mode="cheapest"
    )
    cheapest_window_sensor = EkzInConsecutiveWindowSensor(
        "dst-entry", "400D", coord, window_hours=1, mode="cheapest"
    )
    calendar = EkzTariffsCalendar("dst-entry", "400D", coord)
    calendar.hass = hass
    calendar._rebuild_events()

    # At 02:50+02:00 (inside [02:45 CEST, 02:00 CET) where fold=0 price=0.10)
    moment_fold0 = dt.datetime(2027, 10, 31, 2, 50, tzinfo=ZURICH, fold=0)
    with patch("homeassistant.util.dt.now", return_value=moment_fold0):
        assert current_sensor.native_value == 0.10
        assert feed_in_sensor.native_value == 0.04
        assert (
            next_change_sensor.native_value.isoformat() == "2027-10-31T02:00:00+01:00"
        )
        assert cheapest_hour_sensor.is_on is True
        assert cheapest_hour_sensor._next_boundary_time() == dt.datetime(
            2027, 10, 31, 1, 0, tzinfo=dt.UTC
        )
        assert cheapest_window_sensor.is_on is True
        assert (
            cheapest_window_sensor._next_boundary_time().isoformat()
            == "2027-10-31T02:00:00+01:00"
        )
        ev = calendar.event
        assert ev is not None
        assert "0.1000" in ev.summary

    # At 02:30+01:00 (fold=1 repeated hour, price=0.50 — must NOT collide with fold=0!)
    moment_fold1 = dt.datetime(2027, 10, 31, 2, 30, tzinfo=ZURICH, fold=1)
    with patch("homeassistant.util.dt.now", return_value=moment_fold1):
        assert current_sensor.native_value == 0.50
        assert feed_in_sensor.native_value == 0.12
        assert cheapest_hour_sensor.is_on is False
        assert cheapest_hour_sensor.extra_state_attributes["current_hour_price"] == 0.50
        assert cheapest_window_sensor.is_on is False

    # Before the cheapest window starts (00:30+02:00) -> boundary is window start
    moment_before = dt.datetime(2027, 10, 31, 0, 30, tzinfo=ZURICH)
    with patch("homeassistant.util.dt.now", return_value=moment_before):
        assert (
            cheapest_window_sensor._next_boundary_time().isoformat()
            == "2027-10-31T02:00:00+02:00"
        )

    # Calendar async_get_events filters events strictly outside [start, end)
    # and ignores defensive non-datetime events
    calendar._events.append(
        CalendarEvent(
            start=dt.date(2027, 10, 31),
            end=dt.date(2027, 11, 1),
            summary="all-day-ignored",
        )
    )
    events = await calendar.async_get_events(
        hass,
        dt.datetime(2027, 10, 31, 2, 0, tzinfo=ZURICH, fold=0),
        dt.datetime(2027, 10, 31, 2, 30, tzinfo=ZURICH, fold=1),
    )
    assert len(events) == 2
    assert "0.1000" in events[0].summary
    assert "0.5000" in events[1].summary
    # Clean up scheduled calendar timers before teardown
    calendar._clear_scheduled_callbacks()


def test_cheapest_hours_missing_today_and_current_hour(
    hass_time_zone: HomeAssistant,
) -> None:
    """EkzHoursQuantileSensor handles dates without matching slots or current hour."""
    hass = hass_time_zone
    api = EkzTariffsApi(session=None)
    coord = EkzTariffsCoordinator(hass, api, make_store(hass, "ch-edge"), "400D")
    sensor = EkzHoursQuantileSensor(
        "ch-edge", "400D", coord, quantile=0.25, mode="cheapest"
    )

    # Slots only exist for yesterday -> no today slots
    yesterday = dt.datetime(2027, 1, 14, 10, 0, tzinfo=ZURICH)
    coord.async_set_updated_data(
        [
            TariffSlot(
                start=yesterday,
                end=yesterday + dt.timedelta(minutes=15),
                price_chf_per_kwh=0.20,
            )
        ]
    )
    now = dt.datetime(2027, 1, 15, 12, 0, tzinfo=ZURICH)
    with patch("homeassistant.util.dt.now", return_value=now):
        assert sensor.is_on is None
        attrs = sensor.extra_state_attributes
        assert "hourly_prices" not in attrs

    # Today has only hour 08:00, while now is 12:00 -> current_key missing
    today_08 = dt.datetime(2027, 1, 15, 8, 0, tzinfo=ZURICH)
    coord.async_set_updated_data(
        [
            TariffSlot(
                start=today_08,
                end=today_08 + dt.timedelta(minutes=15),
                price_chf_per_kwh=0.20,
            )
        ]
    )
    with patch("homeassistant.util.dt.now", return_value=now):
        assert sensor.is_on is None

    # Defensive check when _get_quantile_price returns None
    with (
        patch("homeassistant.util.dt.now", return_value=today_08),
        patch.object(sensor, "_get_quantile_price", return_value=None),
    ):
        assert sensor.is_on is None


def test_slots_from_json_skips_malformed_entries(
    hass_time_zone: HomeAssistant,
) -> None:
    """slots_from_json handles non-list inputs and skips invalid entries safely."""
    assert slots_from_json("not-a-list") == []
    assert slots_from_json(None) == []

    valid_start = "2027-01-15T00:00:00+01:00"
    valid_end = "2027-01-15T00:15:00+01:00"
    raw = [
        "not-a-dict",
        {"start": valid_start},  # missing end & price
        {"start": "bad-ts", "end": valid_end, "price": 0.2},  # unparseable start
        {"start": valid_start, "end": valid_end, "price": "not-a-float"},
        {
            "start": valid_start,
            "end": valid_end,
            "price": 0.25,
            "feed_in": "not-a-float",
        },
        {
            "start": valid_start,
            "end": valid_end,
            "price": 0.25,
            "feed_in": 0.08,
        },
    ]
    slots = slots_from_json(raw)
    assert len(slots) == 1
    assert slots[0].price_chf_per_kwh == 0.25
    assert slots[0].feed_in_chf_per_kwh == 0.08


@pytest.mark.asyncio
async def test_corrupt_cache_recovery_scheduled_refresh_and_public_remove(
    hass_time_zone: HomeAssistant,
) -> None:
    """Corrupt cache does not block setup; 18:30 callback refreshes; public remove succeeds."""
    hass = hass_time_zone
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D",
        version=1,
        minor_version=2,
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400D",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400D",
    )
    entry.add_to_hass(hass)

    corrupt_store = make_store(hass, entry.entry_id)
    corrupt_store.async_load = AsyncMock(side_effect=ValueError("corrupt json"))
    corrupt_store.async_save = AsyncMock()
    corrupt_store.async_remove = AsyncMock()

    scheduled_callbacks = []

    def _capture_time_change(_hass, action, **kwargs):
        scheduled_callbacks.append((action, kwargs))
        return lambda: None

    with (
        patch(
            "custom_components.ekz_tariffs.make_store",
            return_value=corrupt_store,
        ),
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
            return_value=[],
        ),
        patch(
            "custom_components.ekz_tariffs.async_track_time_change",
            side_effect=_capture_time_change,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # Scheduled 18:30 refresh has jitter second in 0..59 and calls coordinator.async_request_refresh
    assert len(scheduled_callbacks) == 1
    callback_fn, kwargs = scheduled_callbacks[0]
    assert 0 <= kwargs["second"] <= 59
    with patch.object(
        entry.runtime_data.coordinator, "async_request_refresh", new_callable=AsyncMock
    ) as mock_refresh:
        await callback_fn(dt_util.now())
        mock_refresh.assert_awaited_once()

    # Unload and remove public entry cleanly (no OAuth unlink attempted)
    assert await hass.config_entries.async_unload(entry.entry_id)
    with patch("custom_components.ekz_tariffs.make_store", return_value=corrupt_store):
        await async_remove_entry(hass, entry)
    corrupt_store.async_remove.assert_awaited_once()


@pytest.mark.asyncio
async def test_public_api_single_rounding_with_regional_fee_and_vat(
    hass_time_zone: HomeAssistant, aioclient_mock
) -> None:
    """Public API adds regional_price before applying VAT and rounds once (matching OAuth)."""
    hass = hass_time_zone
    base = dt.datetime(2027, 1, 15, 0, 0, tzinfo=ZURICH)
    end = base + dt.timedelta(minutes=15)

    # 0.1005 + 0.0005 = 0.1010 -> * 1.081 = 0.109181 -> 0.1092 (single rounding)
    # Double rounding would have yielded round(0.1086405, 4) + round(0.0005405, 4) = 0.1091
    aioclient_mock.get(
        f"{API_BASE_V2}{API_TARIFFS_PATH}",
        json={
            "prices": [
                {
                    "start_timestamp": base.isoformat(),
                    "end_timestamp": end.isoformat(),
                    "integrated": [{"unit": "CHF_kWh", "value": 0.1005}],
                    "regional_fees": [{"unit": "CHF_kWh", "value": 0.0005}],
                }
            ]
        },
    )

    api = EkzTariffsApi(session=async_get_clientsession(hass))
    slots = await api.fetch_tariffs(
        "400D", base, end, incl_vat=True, regional_fee="regional_fees_lt500MWh_ZH"
    )
    assert len(slots) == 1
    assert slots[0].price_chf_per_kwh == 0.1092


@pytest.mark.asyncio
async def test_options_flow_duplicate_and_connection_error(
    hass: HomeAssistant,
) -> None:
    """OptionsFlow rejects duplicate tariff unique_ids and surfaces connection errors."""
    entry_a = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D",
        version=1,
        minor_version=2,
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400D",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400D",
    )
    entry_b = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400D2",
        version=1,
        minor_version=2,
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400D2",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
        unique_id=f"{DOMAIN}_public_400D2",
    )
    entry_a.add_to_hass(hass)
    entry_b.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry_a.entry_id)
    assert result["type"] == FlowResultType.FORM

    # Switching entry_a to 400D2 collides with entry_b -> already_configured
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_TARIFF_NAME: "400D2",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "already_configured"}

    # Switching to 400D3 when API fails -> cannot_connect, preserving form
    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        side_effect=aiohttp.ClientError("offline"),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_NAME: "400D3",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    # Retry succeeds and updates title + unique_id + data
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
                CONF_TARIFF_NAME: "400D3",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: REGIONAL_FEE_NONE,
            },
        )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry_a.title == "EKZ 400D3"
    assert entry_a.unique_id == f"{DOMAIN}_public_400D3"
    assert entry_a.data[CONF_TARIFF_NAME] == "400D3"
    reload.assert_awaited_once_with(entry_a.entry_id)


@pytest.mark.asyncio
async def test_multi_pkce_isolation_and_config_entry_migration(
    hass: HomeAssistant, current_request_with_host
) -> None:
    """Multiple PKCE client_ids register distinct implementations and v1.1 entries migrate."""
    # Start two public-client flows with different client_ids
    for cid in ("client-alpha", "client-beta"):
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_AUTH_TYPE: AUTH_TYPE_OAUTH}
        )
        res = await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_OAUTH_CLIENT_TYPE: OAUTH_CLIENT_TYPE_PUBLIC}
        )
        await hass.config_entries.flow.async_configure(
            res["flow_id"], {CONF_CLIENT_ID: cid}
        )

    impls = await config_entry_oauth2_flow.async_get_implementations(hass, DOMAIN)
    key_a = pkce_implementation_domain("client-alpha")
    key_b = pkce_implementation_domain("client-beta")
    assert key_a in impls
    assert key_b in impls
    assert isinstance(impls[key_a], EKZOAuth2Implementation)
    assert isinstance(impls[key_b], EKZOAuth2Implementation)
    assert impls[key_a].client_id == "client-alpha"
    assert impls[key_b].client_id == "client-beta"

    # Migrate a legacy v1.1 PKCE config entry to v1.2
    legacy_entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ Customer Account",
        version=1,
        minor_version=1,
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_OAUTH,
            CONF_OAUTH_CLIENT_TYPE: OAUTH_CLIENT_TYPE_PUBLIC,
            CONF_CLIENT_ID: "legacy-pkce-client",
            CONF_EMS_INSTANCE_ID: "ems-123",
            "auth_implementation": AUTH_IMPL_PUBLIC_CLIENT,
        },
        unique_id=f"{DOMAIN}_oauth",
    )
    legacy_entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, legacy_entry) is True
    assert legacy_entry.minor_version == 2
    assert legacy_entry.data["auth_implementation"] == pkce_implementation_domain(
        "legacy-pkce-client"
    )

    # Second call on minor_version == 2 is an idempotent no-op
    assert await async_migrate_entry(hass, legacy_entry) is True


def test_unrecorded_attributes_for_recorder_hygiene(hass: HomeAssistant) -> None:
    """High-churn and sensitive URL attributes are excluded from Recorder."""
    ems_coord = EmsLinkStatusCoordinator(hass, api=None, ems_instance_id="ems-1")
    assert (
        "linking_url" in EkzEmsLinkStatusSensor("e1", ems_coord)._unrecorded_attributes
    )
    assert (
        "linking_url" in EkzEmsLinkingUrlSensor("e1", ems_coord)._unrecorded_attributes
    )
    assert "schedule" in EkzFeedInPriceSensor._unrecorded_attributes
    assert {"raw_today", "raw_tomorrow"}.issubset(
        EkzCurrentPriceSensor._unrecorded_attributes
    )


@pytest.mark.asyncio
async def test_regional_fee_selector_round_trip_and_hassfest_keys(
    hass: HomeAssistant,
) -> None:
    """Lowercase selector keys satisfy Hassfest and map to/from canonical API fee names."""
    import json
    import pathlib
    import re

    hassfest_key_re = re.compile(r"^[a-z0-9](?:[a-z0-9-_]*[a-z0-9])?$")
    trans_dir = (
        pathlib.Path(__file__).resolve().parents[2]
        / "custom_components"
        / "ekz_tariffs"
        / "translations"
    )

    def _walk_keys(obj: dict) -> list[str]:
        keys: list[str] = []
        for k, v in obj.items():
            keys.append(k)
            if isinstance(v, dict):
                keys.extend(_walk_keys(v))
        return keys

    for lang in ("en", "de", "fr", "it"):
        data = json.loads((trans_dir / f"{lang}.json").read_text(encoding="utf-8"))
        for key in _walk_keys(data):
            assert hassfest_key_re.match(key), (
                f"Invalid Hassfest key {key!r} in {lang}.json"
            )

    # Existing entry with canonical mixed-case API regional fee opens & updates cleanly
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400F",
        version=1,
        minor_version=2,
        data={
            CONF_AUTH_TYPE: AUTH_TYPE_PUBLIC,
            CONF_TARIFF_NAME: "400F",
            CONF_INCLUDE_VAT: False,
            CONF_REGIONAL_FEE: "regional_fees_lt500MWh_ZH",
        },
        unique_id=f"{DOMAIN}_public_400F",
    )
    entry.add_to_hass(hass)

    res = await hass.config_entries.options.async_init(entry.entry_id)
    assert res["type"] == FlowResultType.FORM
    with (
        patch(
            "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
            return_value=[],
        ) as mock_fetch,
        patch.object(hass.config_entries, "async_reload", return_value=True),
    ):
        res = await hass.config_entries.options.async_configure(
            res["flow_id"],
            {
                CONF_TARIFF_NAME: "400F",
                CONF_INCLUDE_VAT: True,
                CONF_REGIONAL_FEE: "regional_fees_gt500mwh_zh",
            },
        )
    assert res["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_REGIONAL_FEE] == "regional_fees_gt500MWh_ZH"
    assert mock_fetch.await_args.kwargs["regional_fee"] == "regional_fees_gt500MWh_ZH"
