from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Callable
from typing import Any

from homeassistant.components.sensor import (
    SensorEntity,
    SensorStateClass,
)
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .api import TariffSlot
from .coordinator import EkzTariffsBaseCoordinator
from .entity import EkzTariffsEntity
from .statistics import bucket_prices, rolling_window_extreme
from .utils import next_midnight


class EkzWindowExtremeSensor(EkzTariffsEntity, SensorEntity):
    """Sensor exposing the average price of the cheapest/most expensive consecutive window."""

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

        prices, day_start = bucket_prices(slots, day)
        res = rolling_window_extreme(
            prices, day_start, self._window_minutes, self._mode
        )
        if res is None:
            return None
        return round(res.avg, 6)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slots: list[TariffSlot] = self.coordinator.data or []
        day = dt_util.as_local(dt_util.now()).date() + dt.timedelta(
            days=self._day_offset
        )

        prices, day_start = bucket_prices(slots, day)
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
