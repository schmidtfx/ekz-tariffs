from __future__ import annotations

import datetime as dt
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import AUTH_TYPE_OAUTH
from .coordinator import (
    EkzTariffsBaseCoordinator,
    EkzTariffsConfigEntry,
    EmsLinkStatusCoordinator,
)
from .entity import EkzEmsEntity, EkzScheduledTariffsEntity
from .sensor_daily_average import EkzDailyAverageSensor
from .sensor_window_extreme import EkzWindowExtremeSensor
from .statistics import day_slot_prices
from .utils import FusedEvent, fuse_slots, slot_contains

PARALLEL_UPDATES = 0

# (day_offset, window_minutes, mode, unique_suffix)
WINDOW_SENSORS: tuple[tuple[int, int, str, str], ...] = (
    (0, 240, "min", "lowest_4h_today"),
    (0, 120, "min", "lowest_2h_today"),
    (0, 240, "max", "highest_4h_today"),
    (0, 120, "max", "highest_2h_today"),
    (1, 240, "min", "lowest_4h_tomorrow"),
    (1, 120, "min", "lowest_2h_tomorrow"),
    (1, 240, "max", "highest_4h_tomorrow"),
    (1, 120, "max", "highest_2h_tomorrow"),
)


def _find_current_slot(slots: list[FusedEvent], now: dt.datetime) -> FusedEvent | None:
    for s in slots:
        if slot_contains(s.start, s.end, now):
            return s
    return None


def _find_next_boundary(
    slots: list[FusedEvent], now: dt.datetime
) -> dt.datetime | None:
    """Return the next moment when the price can change (DST-safe UTC comparison)."""
    cur = _find_current_slot(slots, now)
    if cur:
        return cur.end

    now_utc = dt_util.as_utc(now)
    for s in slots:
        if dt_util.as_utc(s.start) > now_utc:
            return s.start
    return None


class EkzCurrentPriceSensor(EkzScheduledTariffsEntity, SensorEntity):
    """Sensor exposing the current EKZ consumption electricity price."""

    _tracks_midnight = True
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

    def _next_boundary_time(self) -> dt.datetime | None:
        return _find_next_boundary(
            fuse_slots(self.coordinator.data or []), dt_util.now()
        )

    @property
    def native_value(self) -> float | None:
        cur = _find_current_slot(fuse_slots(self.coordinator.data or []), dt_util.now())
        if not cur:
            return None
        return round(cur.price, 6)

    def _raw_prices(self, day: dt.date) -> list[float | None]:
        """Return 15-minute prices for `day`, indexed from local midnight."""
        prices = day_slot_prices(self.coordinator.data or [], day)
        return [round(p, 6) if p is not None else None for p in prices]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.now()
        fused_slots = fuse_slots(self.coordinator.data or [])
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


class EkzFeedInPriceSensor(EkzScheduledTariffsEntity, SensorEntity):
    """Current feed-in price with the full slot schedule as attribute."""

    _tracks_midnight = True
    _attr_native_unit_of_measurement = "CHF/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "feed_in_price"
    _unrecorded_attributes = frozenset({"schedule"})

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
    ) -> None:
        super().__init__(coordinator, entry_id, tariff_name)
        self._attr_unique_id = f"{entry_id}_feed_in_price"

    def _next_boundary_time(self) -> dt.datetime | None:
        return _find_next_boundary(
            fuse_slots(self.coordinator.data or [], feed_in=True), dt_util.now()
        )

    @property
    def native_value(self) -> float | None:
        cur = _find_current_slot(
            fuse_slots(self.coordinator.data or [], feed_in=True), dt_util.now()
        )
        if not cur:
            return None
        return round(cur.price, 6)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.now()
        fused_feed_in = fuse_slots(self.coordinator.data or [], feed_in=True)
        cur = _find_current_slot(fused_feed_in, now)
        next_boundary = _find_next_boundary(fused_feed_in, now)
        attrs: dict[str, Any] = {
            "schedule_date": dt_util.as_local(now).date().isoformat(),
            "next_change": next_boundary.isoformat() if next_boundary else None,
            "schedule": [
                {
                    "start": s.start.isoformat(),
                    "end": s.end.isoformat(),
                    "feed_in_chf_per_kwh": round(s.feed_in_chf_per_kwh, 6),
                }
                for s in (self.coordinator.data or [])
                if s.feed_in_chf_per_kwh is not None
            ],
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        if cur:
            attrs["slot_start"] = cur.start.isoformat()
            attrs["slot_end"] = cur.end.isoformat()

        return attrs


class EkzNextChangeSensor(EkzScheduledTariffsEntity, SensorEntity):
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

    def _next_boundary_time(self) -> dt.datetime | None:
        return _find_next_boundary(
            fuse_slots(self.coordinator.data or []), dt_util.now()
        )

    @property
    def native_value(self) -> dt.datetime | None:
        return _find_next_boundary(
            fuse_slots(self.coordinator.data or []), dt_util.now()
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        cur = _find_current_slot(fuse_slots(self.coordinator.data or []), dt_util.now())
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
    _unrecorded_attributes = frozenset({"linking_url"})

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

        status = self.coordinator.data.get("link_status")
        if status == "link_required":
            return "link_required"
        if status == "link_unavailable":
            return "link_unavailable"
        if status == "link_established":
            return "linked"
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the linking URL as an attribute when linking is required."""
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
        """Return True whenever the coordinator succeeded and returned valid status data."""
        return (
            super().available
            and bool(self.coordinator.data)
            and not self.coordinator.data.get("error")
        )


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
        EkzDailyAverageSensor(
            entry.entry_id,
            tariff_name,
            coordinator,
            day_offset=0,
            unique_suffix="avg_today",
            enabled_default=True,
        ),
        EkzDailyAverageSensor(
            entry.entry_id,
            tariff_name,
            coordinator,
            day_offset=1,
            unique_suffix="avg_tomorrow",
            enabled_default=False,
        ),
        *(
            EkzWindowExtremeSensor(
                entry.entry_id,
                tariff_name,
                coordinator,
                day_offset=day_offset,
                window_minutes=window_minutes,
                mode=mode,
                unique_suffix=unique_suffix,
            )
            for day_offset, window_minutes, mode, unique_suffix in WINDOW_SENSORS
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
