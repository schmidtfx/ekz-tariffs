from __future__ import annotations

import contextlib
import datetime as dt
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .api import TariffSlot
from .const import AUTH_TYPE_OAUTH, DOMAIN
from .coordinator import EmsLinkStatusCoordinator
from .sensor_cheapest_hours import EkzHoursQuantileSensor
from .sensor_daily_average import EkzAverageTodaySensor, EkzAverageTomorrowSensor
from .sensor_in_window import EkzInConsecutiveWindowSensor
from .sensor_window_extreme import EkzWindowExtremeSensor
from .statistics import day_slot_prices
from .utils import FusedEvent, fuse_slots, next_midnight


def _find_current_slot(slots: list[FusedEvent], now: dt.datetime) -> FusedEvent | None:
    for s in slots:
        if s.start <= now < s.end:
            return s
    return None


def _find_next_boundary(
    slots: list[FusedEvent], now: dt.datetime
) -> dt.datetime | None:
    """
    Next moment when the price can change:
    - if currently in a slot: its end
    - else: the next slot start after now
    """
    cur = _find_current_slot(slots, now)
    if cur:
        return cur.end

    for s in slots:
        if s.start > now:
            return s.start
    return None


class EkzCurrentPriceSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "CHF/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:cash-100"
    # ~192 floats that change every 15 min would bloat the recorder database.
    _unrecorded_attributes = frozenset({"raw_today", "raw_tomorrow"})

    def __init__(
        self, hass: HomeAssistant, entry_id: str, tariff_name: str | None, coordinator
    ) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._tariff_name = tariff_name
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry_id}_current_price"
        self._attr_name = "Current price"
        self._unsub_boundary: Any | None = None
        self._unsub_midnight: Any | None = None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.async_add_listener(self._handle_coordinator_update)
        )
        self._schedule_midnight_update()
        self._handle_coordinator_update()

    async def async_will_remove_from_hass(self) -> None:
        self._clear_boundary_timer()
        self._clear_midnight_timer()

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
        slots: list[TariffSlot] = self._coordinator.data or []
        now = dt_util.now()

        fused_slots = fuse_slots(slots)
        next_boundary = _find_next_boundary(fused_slots, now)
        if not next_boundary or next_boundary <= now:
            return

        async def _on_boundary(_now: dt.datetime) -> None:
            # Recompute native_value/attributes and then schedule the *next* boundary.
            self.async_write_ha_state()
            self._schedule_next_boundary_update()

        self._unsub_boundary = async_track_point_in_time(
            self.hass, _on_boundary, next_boundary
        )

    def _handle_coordinator_update(self) -> None:
        # Tariff schedule changed (daily refresh) -> reschedule boundary updates
        self._schedule_next_boundary_update()
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        slots: list[TariffSlot] = self._coordinator.data or []
        now = dt_util.now()
        fused_slots = fuse_slots(slots)
        cur = _find_current_slot(fused_slots, now)
        if not cur:
            return None
        # avoid float noise; keep sensor stable
        return round(cur.price, 6)

    def _raw_prices(self, day: dt.date) -> list[float | None]:
        """15-minute prices for `day`, indexed from local midnight."""
        slots: list[TariffSlot] = self._coordinator.data or []
        return [
            round(p, 6) if p is not None else None for p in day_slot_prices(slots, day)
        ]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slots: list[TariffSlot] = self._coordinator.data or []
        now = dt_util.now()

        fused_slots = fuse_slots(slots)
        cur = _find_current_slot(fused_slots, now)
        next_boundary = _find_next_boundary(fused_slots, now)

        today = dt_util.as_local(now).date()
        published = getattr(self._coordinator, "last_fetched", None)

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

    # Not inherited by union: __init_subclass__ reads this attribute directly,
    # so the full set has to be restated here.
    _unrecorded_attributes = frozenset({"raw_today", "raw_tomorrow", "schedule"})

    def __init__(
        self, hass: HomeAssistant, entry_id: str, tariff_name: str | None, coordinator
    ) -> None:
        super().__init__(hass, entry_id, tariff_name, coordinator)
        self._attr_unique_id = f"{entry_id}_feed_in_price"
        self._attr_name = "Feed-in price"

    def _feed_in_slots(self) -> list[TariffSlot]:
        slots: list[TariffSlot] = self._coordinator.data or []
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
            if slot.start <= now < slot.end:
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
            ],
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        if cur:
            attrs["slot_start"] = cur.start.isoformat()
            attrs["slot_end"] = cur.end.isoformat()

        return attrs


class EkzNextChangeSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, hass: HomeAssistant, entry_id: str, tariff_name: str | None, coordinator
    ) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._tariff_name = tariff_name
        self._coordinator = coordinator
        self._attr_name = "Next change"
        self._attr_unique_id = f"{entry_id}_next_change"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._coordinator.async_add_listener(self._handle_update))
        self._handle_update()

    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> dt.datetime | None:
        slots: list[TariffSlot] = self._coordinator.data or []
        fused_slots = fuse_slots(slots)
        return _find_next_boundary(fused_slots, dt_util.now())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slots: list[TariffSlot] = self._coordinator.data or []
        now = dt_util.now()
        fused_slots = fuse_slots(slots)
        cur = _find_current_slot(fused_slots, now)
        attrs = {
            "slot_start": cur.start.isoformat() if cur else None,
            "slot_end": cur.end.isoformat() if cur else None,
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        return attrs


class EkzVatIncludedSensor(BinarySensorEntity):
    """Binary sensor showing if VAT is included in prices."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:percent"

    def __init__(self, hass: HomeAssistant, entry_id: str, include_vat: bool) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._include_vat = include_vat
        self._attr_unique_id = f"{entry_id}_vat_included"
        self._attr_name = "VAT included"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
        )

    @property
    def is_on(self) -> bool:
        """Return true if VAT is included."""
        return self._include_vat

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        from .const import VAT_RATE

        return {
            "vat_rate": f"{VAT_RATE * 100:.1f}%",
            "vat_multiplier": 1 + VAT_RATE if self._include_vat else 1.0,
        }


class EkzEmsLinkStatusSensor(BinarySensorEntity):
    """Binary sensor showing EMS linking status for OAuth configurations."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, hass: HomeAssistant, entry_id: str, coordinator: EmsLinkStatusCoordinator
    ) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry_id}_ems_link_status"
        self._attr_name = "EMS link status"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
        )

    async def async_added_to_hass(self) -> None:
        """Fetch initial status when added to hass."""
        self.async_on_remove(
            self._coordinator.async_add_listener(self._handle_coordinator_update)
        )
        await self._coordinator.async_refresh()

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Fetch EMS link status from coordinator."""
        await self._coordinator.async_request_refresh()

    @property
    def is_on(self) -> bool | None:
        """Return true if EMS is linked."""
        if not self._coordinator.data:
            return None

        result = self._coordinator.data
        return (
            not result.get("error") and result.get("link_status") == "link_established"
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        attrs = {
            "ems_instance_id": self._coordinator._ems_instance_id,
        }

        if self._coordinator.data:
            result = self._coordinator.data

            if result.get("link_status") == "link_required":
                linking_url = result.get("linking_process_redirect_uri")
                if linking_url:
                    attrs["linking_url"] = linking_url

            if result.get("error"):
                attrs["last_error"] = result.get("message", "Unknown error")

        return attrs


class EkzEmsLinkingUrlSensor(SensorEntity):
    """Sensor showing the EMS linking status with URL in attributes."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:link"

    def __init__(
        self, hass: HomeAssistant, entry_id: str, coordinator: EmsLinkStatusCoordinator
    ) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry_id}_ems_linking_url"
        self._attr_name = "EMS linking URL"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
        )

    async def async_added_to_hass(self) -> None:
        """Fetch initial URL when added to hass."""
        self.async_on_remove(
            self._coordinator.async_add_listener(self._handle_coordinator_update)
        )
        await self._coordinator.async_refresh()

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Fetch EMS linking URL from coordinator."""
        await self._coordinator.async_request_refresh()

    @property
    def native_value(self) -> str | None:
        """Return link status."""
        if not self._coordinator.data:
            return None

        result = self._coordinator.data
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
        attrs = {}

        if self._coordinator.data:
            result = self._coordinator.data

            if result.get("link_status") == "link_required":
                linking_url = result.get("linking_process_redirect_uri")
                if linking_url:
                    attrs["linking_url"] = linking_url

        return attrs

    @property
    def available(self) -> bool:
        """Return True only if there's a linking URL to display."""
        if not self._coordinator.data:
            return False

        result = self._coordinator.data
        return result.get("link_status") == "link_required"


def _mk_windows(hass, entry_id, tariff_name, coordinator, day_offset: int, suffix: str):
    label = "today" if day_offset == 0 else "tomorrow"
    return [
        EkzWindowExtremeSensor(
            hass,
            entry_id,
            tariff_name,
            coordinator,
            day_offset,
            window_minutes=240,
            mode="min",
            name=f"Lowest 4h window {label}",
            unique_suffix=f"lowest_4h_{suffix}",
        ),
        EkzWindowExtremeSensor(
            hass,
            entry_id,
            tariff_name,
            coordinator,
            day_offset,
            window_minutes=120,
            mode="min",
            name=f"Lowest 2h window {label}",
            unique_suffix=f"lowest_2h_{suffix}",
        ),
        EkzWindowExtremeSensor(
            hass,
            entry_id,
            tariff_name,
            coordinator,
            day_offset,
            window_minutes=240,
            mode="max",
            name=f"Highest 4h window {label}",
            unique_suffix=f"highest_4h_{suffix}",
        ),
        EkzWindowExtremeSensor(
            hass,
            entry_id,
            tariff_name,
            coordinator,
            day_offset,
            window_minutes=120,
            mode="max",
            name=f"Highest 2h window {label}",
            unique_suffix=f"highest_2h_{suffix}",
        ),
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]

    entities = [
        EkzCurrentPriceSensor(
            hass, entry.entry_id, data["tariff_name"], data["coordinator"]
        ),
        EkzFeedInPriceSensor(
            hass, entry.entry_id, data["tariff_name"], data["coordinator"]
        ),
        EkzNextChangeSensor(
            hass, entry.entry_id, data["tariff_name"], data["coordinator"]
        ),
        EkzAverageTodaySensor(
            hass, entry.entry_id, data["tariff_name"], data["coordinator"]
        ),
        EkzAverageTomorrowSensor(
            hass, entry.entry_id, data["tariff_name"], data["coordinator"]
        ),
        # Quantile sensors for cheap hours
        EkzHoursQuantileSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            quantile=0.25,
            mode="cheapest",
        ),
        EkzHoursQuantileSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            quantile=0.10,
            mode="cheapest",
        ),
        EkzHoursQuantileSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            quantile=0.50,
            mode="cheapest",
        ),
        # Quantile sensors for expensive hours
        EkzHoursQuantileSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            quantile=0.25,
            mode="most_expensive",
        ),
        EkzHoursQuantileSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            quantile=0.10,
            mode="most_expensive",
        ),
        # Consecutive window sensors - detect if currently in the cheapest/most expensive consecutive window
        EkzInConsecutiveWindowSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            window_hours=2,
            mode="cheapest",
        ),
        EkzInConsecutiveWindowSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            window_hours=4,
            mode="cheapest",
        ),
        EkzInConsecutiveWindowSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            window_hours=2,
            mode="most_expensive",
        ),
        EkzInConsecutiveWindowSensor(
            hass,
            entry.entry_id,
            data["tariff_name"],
            data["coordinator"],
            window_hours=4,
            mode="most_expensive",
        ),
    ]

    entities += _mk_windows(
        hass,
        entry.entry_id,
        data["tariff_name"],
        data["coordinator"],
        day_offset=0,
        suffix="today",
    )
    entities += _mk_windows(
        hass,
        entry.entry_id,
        data["tariff_name"],
        data["coordinator"],
        day_offset=1,
        suffix="tomorrow",
    )

    # Add VAT included diagnostic sensor
    from .const import CONF_INCLUDE_VAT

    include_vat = entry.data.get(CONF_INCLUDE_VAT, False)
    entities.append(EkzVatIncludedSensor(hass, entry.entry_id, include_vat))

    # Add EMS link status and linking URL sensors for OAuth configurations
    if data.get("auth_type") == AUTH_TYPE_OAUTH:
        # Use shared coordinator from hass.data
        ems_coordinator = data.get("ems_coordinator")

        if ems_coordinator:
            entities.extend(
                [
                    EkzEmsLinkStatusSensor(hass, entry.entry_id, ems_coordinator),
                    EkzEmsLinkingUrlSensor(hass, entry.entry_id, ems_coordinator),
                ]
            )

    async_add_entities(entities, update_before_add=False)
