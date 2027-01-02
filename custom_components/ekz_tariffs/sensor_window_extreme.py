from __future__ import annotations

import datetime as dt
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.util import dt as dt_util

from .coordinator import EkzTariffsBaseCoordinator
from .entity import EkzScheduledTariffsEntity
from .statistics import bucket_prices, rolling_window_extreme


class EkzWindowExtremeSensor(EkzScheduledTariffsEntity, SensorEntity):
    """Sensor exposing the average price of the cheapest/most expensive consecutive window."""

    _tracks_midnight = True
    _attr_native_unit_of_measurement = "CHF/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
        day_offset: int,
        window_minutes: int,
        mode: str,
        unique_suffix: str,
    ) -> None:
        super().__init__(coordinator, entry_id, tariff_name)
        self._day_offset = day_offset
        self._window_minutes = window_minutes
        self._mode = mode
        self._attr_translation_key = unique_suffix
        self._attr_unique_id = f"{entry_id}_{unique_suffix}"

    def _target_day(self) -> dt.date:
        return dt_util.as_local(dt_util.now()).date() + dt.timedelta(
            days=self._day_offset
        )

    @property
    def native_value(self) -> float | None:
        prices, day_start = bucket_prices(
            self.coordinator.data or [], self._target_day()
        )
        res = rolling_window_extreme(
            prices, day_start, self._window_minutes, self._mode
        )
        if res is None:
            return None
        return round(res.avg, 6)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        day = self._target_day()
        prices, day_start = bucket_prices(self.coordinator.data or [], day)
        res = rolling_window_extreme(
            prices, day_start, self._window_minutes, self._mode
        )

        attrs: dict[str, Any] = {
            "date": day.isoformat(),
            "window_minutes": self._window_minutes,
            "mode": self._mode,
            "missing_buckets": prices.count(None),
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        if res is not None:
            attrs["window_start"] = res.start.isoformat()
            attrs["window_end"] = res.end.isoformat()
        else:
            attrs["window_start"] = None
            attrs["window_end"] = None

        return attrs
