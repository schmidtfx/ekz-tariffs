from __future__ import annotations

import datetime as dt
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.util import dt as dt_util

from .coordinator import EkzTariffsBaseCoordinator
from .entity import EkzScheduledTariffsEntity
from .statistics import daily_stats


def _iso(moment: dt.datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


class EkzDailyAverageSensor(EkzScheduledTariffsEntity, SensorEntity):
    """Daily average price sensor for today or tomorrow."""

    _tracks_midnight = True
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

    def _target_day(self) -> dt.date:
        return dt_util.as_local(dt_util.now()).date() + dt.timedelta(
            days=self._day_offset
        )

    @property
    def native_value(self) -> float | None:
        stats = daily_stats(self.coordinator.data or [], self._target_day())
        if stats["avg"] is None:
            return None
        return round(stats["avg"], 6)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        day = self._target_day()
        stats = daily_stats(self.coordinator.data or [], day)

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
