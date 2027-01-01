from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Callable
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .api import TariffSlot
from .const import AUTH_TYPE_OAUTH
from .coordinator import (
    EkzTariffsBaseCoordinator,
    EkzTariffsConfigEntry,
    EmsLinkStatusCoordinator,
)
from .entity import EkzEmsEntity, EkzTariffsEntity
from .sensor_daily_average import EkzAverageTodaySensor, EkzAverageTomorrowSensor
from .sensor_window_extreme import EkzWindowExtremeSensor
from .statistics import day_slot_prices
from .utils import FusedEvent, fuse_slots, next_midnight

PARALLEL_UPDATES = 0


def _find_current_slot(slots: list[FusedEvent], now: dt.datetime) -> FusedEvent | None:
    for s in slots:
        if s.start <= now < s.end:
            return s
    return None


def _find_next_boundary(
    slots: list[FusedEvent], now: dt.datetime
) -> dt.datetime | None:
    """Return the next moment when the price can change."""
    cur = _find_current_slot(slots, now)
    if cur:
        return cur.end

    for s in slots:
        if s.start > now:
            return s.start
    return None


class EkzCurrentPriceSensor(EkzTariffsEntity, SensorEntity):
    """Sensor exposing the current EKZ consumption electricity price."""

    _attr_native_unit_of_measurement = "CHF/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "current_price"
    # ~192 floats that change every 15 min would bloat the recorder database.
    _unrecorded_attributes = frozenset({"raw_today", "raw_tomorrow"})

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
    ) -> None:
        super().__init__(coordinator, entry_id, tariff_name)
        self._attr_unique_id = f"{entry_id}_current_price"
        self._unsub_boundary: Callable[[], None] | None = None
        self._unsub_midnight: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._schedule_midnight_update()
        self._schedule_next_boundary_update()

    async def async_will_remove_from_hass(self) -> None:
        self._clear_boundary_timer()
        self._clear_midnight_timer()
        await super().async_will_remove_from_hass()

    def _clear_boundary_timer(self) -> None:
        if self._unsub_boundary:
            with contextlib.suppress(Exception):
                self._unsub_boundary()
            self._unsub_boundary = None

    def _clear_midnight_timer(self) -> None:
        if self._unsub_midnight:
            with contextlib.suppress(Exception):
                self._unsub_midnight()
            self._unsub_midnight = None

    def _schedule_midnight_update(self) -> None:
        """Roll raw_today/raw_tomorrow over at midnight.

        fuse_slots() merges adjacent equal prices, so when 23:45 and 00:00 share
        a price there is no price boundary at midnight to piggyback on.
        """
        self._clear_midnight_timer()

        async def _on_midnight(_now: dt.datetime) -> None:
            self.async_write_ha_state()
            self._schedule_midnight_update()

        self._unsub_midnight = async_track_point_in_time(
            self.hass, _on_midnight, next_midnight(dt_util.now())
        )

    def _schedule_next_boundary_update(self) -> None:
        self._clear_boundary_timer()
        slots: list[TariffSlot] = self.coordinator.data or []
        now = dt_util.now()

        fused_slots = fuse_slots(slots)
        next_boundary = _find_next_boundary(fused_slots, now)
        if not next_boundary or next_boundary <= now:
            return

        async def _on_boundary(_now: dt.datetime) -> None:
            self.async_write_ha_state()
            self._schedule_next_boundary_update()

        self._unsub_boundary = async_track_point_in_time(
            self.hass, _on_boundary, next_boundary
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_next_boundary_update()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> float | None:
        slots: list[TariffSlot] = self.coordinator.data or []
        now = dt_util.now()
        fused_slots = fuse_slots(slots)
        cur = _find_current_slot(fused_slots, now)
        if not cur:
            return None
        return round(cur.price, 6)

    def _raw_prices(self, day: dt.date) -> list[float | None]:
        """Return 15-minute prices for `day`, indexed from local midnight."""
        slots: list[TariffSlot] = self.coordinator.data or []
        return [
            round(p, 6) if p is not None else None for p in day_slot_prices(slots, day)
        ]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slots: list[TariffSlot] = self.coordinator.data or []
        now = dt_util.now()

        fused_slots = fuse_slots(slots)
        cur = _find_current_slot(fused_slots, now)
        next_boundary = _find_next_boundary(fused_slots, now)

        today = dt_util.as_local(now).date()
        published = self.coordinator.last_fetched

        attrs: dict[str, Any] = {
            "schedule_date": today.isoformat(),
            "next_change": next_boundary.isoformat() if next_boundary else None,
            "publication_timestamp": published.isoformat() if published else None,
            "raw_today": self._raw_prices(today),
            "raw_tomorrow": self._raw_prices(today + dt.timedelta(days=1)),
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        if cur:
            attrs.update(
                {
                    "slot_start": cur.start.isoformat(),
                    "slot_end": cur.end.isoformat(),
                }
            )

        return attrs


class EkzFeedInPriceSensor(EkzCurrentPriceSensor):
    """Current feed-in price with the full slot schedule as attribute."""

    _attr_translation_key = "feed_in_price"
    # Not inherited by union: __init_subclass__ reads this attribute directly,
    # so the full set has to be restated here.
    _unrecorded_attributes = frozenset({"raw_today", "raw_tomorrow", "schedule"})

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
    ) -> None:
        super().__init__(entry_id, tariff_name, coordinator)
        self._attr_unique_id = f"{entry_id}_feed_in_price"

    def _feed_in_slots(self) -> list[TariffSlot]:
        slots: list[TariffSlot] = self.coordinator.data or []
        return [s for s in slots if s.feed_in_chf_per_kwh is not None]

    def _next_feed_in_boundary(self, now: dt.datetime) -> dt.datetime | None:
        # fuse_slots() keys on the consumption price, so boundaries must be
        # derived from the feed-in slots directly.
        for slot in self._feed_in_slots():
            if slot.start > now:
                return slot.start
            if slot.end > now:
                return slot.end
        return None

    def _schedule_next_boundary_update(self) -> None:
        self._clear_boundary_timer()
        next_boundary = self._next_feed_in_boundary(dt_util.now())
        if not next_boundary:
            return

        async def _on_boundary(_now: dt.datetime) -> None:
            self.async_write_ha_state()
            self._schedule_next_boundary_update()

        self._unsub_boundary = async_track_point_in_time(
            self.hass, _on_boundary, next_boundary
        )

    @property
    def native_value(self) -> float | None:
        now = dt_util.now()
        for slot in self._feed_in_slots():
            if slot.start <= now < slot.end and slot.feed_in_chf_per_kwh is not None:
                return round(slot.feed_in_chf_per_kwh, 6)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.now()
        feed_slots = self._feed_in_slots()

        cur = None
        for slot in feed_slots:
            if slot.start <= now < slot.end:
                cur = slot
                break

        next_boundary = self._next_feed_in_boundary(now)
        attrs: dict[str, Any] = {
            "schedule_date": dt_util.as_local(now).date().isoformat(),
            "next_change": next_boundary.isoformat() if next_boundary else None,
            "schedule": [
                {
                    "start": s.start.isoformat(),
                    "end": s.end.isoformat(),
                    "feed_in_chf_per_kwh": round(s.feed_in_chf_per_kwh, 6),
                }
                for s in feed_slots
                if s.feed_in_chf_per_kwh is not None
            ],
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        if cur:
            attrs["slot_start"] = cur.start.isoformat()
            attrs["slot_end"] = cur.end.isoformat()

        return attrs


class EkzNextChangeSensor(EkzTariffsEntity, SensorEntity):
    """Timestamp sensor indicating when the price next changes."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "next_change"

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
    ) -> None:
        super().__init__(coordinator, entry_id, tariff_name)
        self._attr_unique_id = f"{entry_id}_next_change"
        self._unsub_boundary: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._schedule_next_boundary_update()

    async def async_will_remove_from_hass(self) -> None:
        self._clear_boundary_timer()
        await super().async_will_remove_from_hass()

    def _clear_boundary_timer(self) -> None:
        if self._unsub_boundary:
            with contextlib.suppress(Exception):
                self._unsub_boundary()
            self._unsub_boundary = None

    def _schedule_next_boundary_update(self) -> None:
        """Schedule a state refresh at the next price boundary without re-fetching."""
        self._clear_boundary_timer()
        slots: list[TariffSlot] = self.coordinator.data or []
        now = dt_util.now()

        fused_slots = fuse_slots(slots)
        next_boundary = _find_next_boundary(fused_slots, now)
        if not next_boundary or next_boundary <= now:
            return

        async def _on_boundary(_now: dt.datetime) -> None:
            self.async_write_ha_state()
            self._schedule_next_boundary_update()

        self._unsub_boundary = async_track_point_in_time(
            self.hass, _on_boundary, next_boundary
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_next_boundary_update()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> dt.datetime | None:
        slots: list[TariffSlot] = self.coordinator.data or []
        fused_slots = fuse_slots(slots)
        return _find_next_boundary(fused_slots, dt_util.now())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slots: list[TariffSlot] = self.coordinator.data or []
        now = dt_util.now()
        fused_slots = fuse_slots(slots)
        cur = _find_current_slot(fused_slots, now)
        attrs: dict[str, Any] = {
            "slot_start": cur.start.isoformat() if cur else None,
            "slot_end": cur.end.isoformat() if cur else None,
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        return attrs


class EkzEmsLinkingUrlSensor(EkzEmsEntity, SensorEntity):
    """Sensor showing the EMS linking status with URL in attributes."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "ems_linking_url"

    def __init__(
        self,
        entry_id: str,
        coordinator: EmsLinkStatusCoordinator,
    ) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_ems_linking_url"
        self._attr_options = ["link_required", "link_unavailable", "linked"]

    @property
    def native_value(self) -> str | None:
        """Return link status."""
        if not self.coordinator.data:
            return None

        result = self.coordinator.data
        status = result.get("link_status")
        if status == "link_required":
            return "link_required"
        if status == "link_unavailable":
            return "link_unavailable"
        if status == "link_established":
            return "linked"
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the linking URL as an attribute."""
        attrs: dict[str, Any] = {}

        if self.coordinator.data:
            result = self.coordinator.data
            if result.get("link_status") == "link_required":
                linking_url = result.get("linking_process_redirect_uri")
                if linking_url:
                    attrs["linking_url"] = linking_url

        return attrs

    @property
    def available(self) -> bool:
        """Return True only when coordinator succeeded and linking is required."""
        if not super().available or not self.coordinator.data:
            return False

        return bool(self.coordinator.data.get("link_status") == "link_required")


def _mk_windows(
    entry_id: str,
    tariff_name: str | None,
    coordinator: EkzTariffsBaseCoordinator,
    day_offset: int,
    suffix: str,
) -> list[SensorEntity]:
    return [
        EkzWindowExtremeSensor(
            entry_id,
            tariff_name,
            coordinator,
            day_offset,
            window_minutes=240,
            mode="min",
            unique_suffix=f"lowest_4h_{suffix}",
        ),
        EkzWindowExtremeSensor(
            entry_id,
            tariff_name,
            coordinator,
            day_offset,
            window_minutes=120,
            mode="min",
            unique_suffix=f"lowest_2h_{suffix}",
        ),
        EkzWindowExtremeSensor(
            entry_id,
            tariff_name,
            coordinator,
            day_offset,
            window_minutes=240,
            mode="max",
            unique_suffix=f"highest_4h_{suffix}",
        ),
        EkzWindowExtremeSensor(
            entry_id,
            tariff_name,
            coordinator,
            day_offset,
            window_minutes=120,
            mode="max",
            unique_suffix=f"highest_2h_{suffix}",
        ),
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EkzTariffsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up EKZ Tariffs sensor entities."""
    runtime_data = entry.runtime_data
    coordinator = runtime_data.coordinator
    tariff_name = runtime_data.tariff_name

    entities: list[SensorEntity] = [
        EkzCurrentPriceSensor(entry.entry_id, tariff_name, coordinator),
        EkzFeedInPriceSensor(entry.entry_id, tariff_name, coordinator),
        EkzNextChangeSensor(entry.entry_id, tariff_name, coordinator),
        EkzAverageTodaySensor(entry.entry_id, tariff_name, coordinator),
        EkzAverageTomorrowSensor(entry.entry_id, tariff_name, coordinator),
        *_mk_windows(
            entry.entry_id, tariff_name, coordinator, day_offset=0, suffix="today"
        ),
        *_mk_windows(
            entry.entry_id, tariff_name, coordinator, day_offset=1, suffix="tomorrow"
        ),
    ]

    if (
        runtime_data.auth_type == AUTH_TYPE_OAUTH
        and runtime_data.ems_coordinator is not None
    ):
        entities.append(
            EkzEmsLinkingUrlSensor(entry.entry_id, runtime_data.ems_coordinator)
        )

    async_add_entities(entities, update_before_add=False)
