from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Callable
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .api import TariffSlot
from .coordinator import EkzTariffsBaseCoordinator
from .entity import EkzTariffsEntity
from .statistics import daily_stats
from .utils import next_midnight


def _iso(moment: dt.datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


class _EkzDailyAverageSensor(EkzTariffsEntity, SensorEntity):
    _attr_native_unit_of_measurement = "CHF/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
        day_offset: int,
        unique_suffix: str,
        enabled_default: bool = True,
    ) -> None:
        super().__init__(coordinator, entry_id, tariff_name)
        self._day_offset = day_offset
        self._attr_translation_key = unique_suffix
        self._attr_unique_id = f"{entry_id}_{unique_suffix}"
        self._attr_entity_registry_enabled_default = enabled_default
        self._unsub_midnight: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._schedule_midnight_update()

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_midnight:
            with contextlib.suppress(Exception):
                self._unsub_midnight()
            self._unsub_midnight = None
        await super().async_will_remove_from_hass()

    def _schedule_midnight_update(self) -> None:
        if self._unsub_midnight:
            with contextlib.suppress(Exception):
                self._unsub_midnight()
            self._unsub_midnight = None

        when = next_midnight(dt_util.now())

        async def _on_midnight(_now: dt.datetime) -> None:
            self.async_write_ha_state()
            self._schedule_midnight_update()

        self._unsub_midnight = async_track_point_in_time(self.hass, _on_midnight, when)

    @property
    def native_value(self) -> float | None:
        slots: list[TariffSlot] = self.coordinator.data or []
        day = dt_util.as_local(dt_util.now()).date() + dt.timedelta(
            days=self._day_offset
        )
        stats = daily_stats(slots, day)
        if stats["avg"] is None:
            return None
        return round(stats["avg"], 6)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slots: list[TariffSlot] = self.coordinator.data or []
        day = dt_util.as_local(dt_util.now()).date() + dt.timedelta(
            days=self._day_offset
        )
        stats = daily_stats(slots, day)

        attrs: dict[str, Any] = {
            "day": day.isoformat(),
            "slots_count": stats["slots_count"],
            "covered_minutes": stats["covered_minutes"],
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        attrs["min_price_chf_per_kwh"] = (
            round(stats["min"], 6) if stats["min"] is not None else None
        )
        attrs["min_price_start"] = _iso(stats["min_start"])
        attrs["min_price_end"] = _iso(stats["min_end"])
        attrs["max_price_chf_per_kwh"] = (
            round(stats["max"], 6) if stats["max"] is not None else None
        )
        attrs["max_price_start"] = _iso(stats["max_start"])
        attrs["max_price_end"] = _iso(stats["max_end"])
        attrs["median_price_chf_per_kwh"] = (
            round(stats["median"], 6) if stats["median"] is not None else None
        )
        attrs["q25_price_chf_per_kwh"] = (
            round(stats["q25"], 6) if stats["q25"] is not None else None
        )
        attrs["q75_price_chf_per_kwh"] = (
            round(stats["q75"], 6) if stats["q75"] is not None else None
        )

        return attrs


class EkzAverageTodaySensor(_EkzDailyAverageSensor):
    """Daily average price sensor for today."""

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
    ) -> None:
        super().__init__(
            entry_id,
            tariff_name,
            coordinator,
            day_offset=0,
            unique_suffix="avg_today",
        )


class EkzAverageTomorrowSensor(_EkzDailyAverageSensor):
    """Daily average price sensor for tomorrow."""

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
    ) -> None:
        super().__init__(
            entry_id,
            tariff_name,
            coordinator,
            day_offset=1,
            unique_suffix="avg_tomorrow",
            enabled_default=False,
        )
