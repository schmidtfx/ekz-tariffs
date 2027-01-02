"""Binary sensor for detecting if current time is in the cheapest/most expensive consecutive hour window."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.util import dt as dt_util

from .coordinator import EkzTariffsBaseCoordinator
from .entity import EkzScheduledTariffsEntity
from .statistics import WindowResult, bucket_prices, rolling_window_extreme
from .utils import slot_contains


class EkzInConsecutiveWindowSensor(EkzScheduledTariffsEntity, BinarySensorEntity):
    """Binary sensor that indicates if current time is in the cheapest/most expensive consecutive window."""

    _tracks_midnight = True
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
        window_hours: int = 2,
        mode: Literal["cheapest", "most_expensive"] = "cheapest",
    ) -> None:
        """Initialize the sensor.

        Args:
            window_hours: Number of consecutive hours (e.g., 2 for 2-hour window, 4 for 4-hour window)
            mode: "cheapest" for lowest prices, "most_expensive" for highest prices
        """
        super().__init__(coordinator, entry_id, tariff_name)
        self._window_hours = window_hours
        self._window_minutes = window_hours * 60
        self._mode = mode
        self._stat_mode = "min" if mode == "cheapest" else "max"

        mode_label = "cheapest" if mode == "cheapest" else "most_expensive"
        key = f"in_{mode_label}_{window_hours}h_window"

        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_translation_key = key

    def _next_boundary_time(self) -> dt.datetime | None:
        """Return the next window start/end boundary in UTC-safe order."""
        window_result = self._get_window_result()
        if window_result is None:
            return None

        now_utc = dt_util.as_utc(dt_util.now())
        if now_utc < dt_util.as_utc(window_result.start):
            return window_result.start
        if now_utc < dt_util.as_utc(window_result.end):
            return window_result.end
        return None

    def _get_window_result(self) -> WindowResult | None:
        """Compute the window extreme for today."""
        day = dt_util.as_local(dt_util.now()).date()
        prices, day_start = bucket_prices(self.coordinator.data or [], day)
        return rolling_window_extreme(
            prices, day_start, self._window_minutes, self._stat_mode
        )

    @property
    def is_on(self) -> bool | None:
        """Return True if current time is in the target consecutive window."""
        window_result = self._get_window_result()
        if window_result is None:
            return None

        return slot_contains(window_result.start, window_result.end, dt_util.now())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        now = dt_util.now()
        day = dt_util.as_local(now).date()

        attrs: dict[str, Any] = {
            "window_hours": self._window_hours,
            "mode": self._mode,
            "date": day.isoformat(),
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        window_result = self._get_window_result()
        if window_result is not None:
            attrs["window_start"] = window_result.start.isoformat()
            attrs["window_end"] = window_result.end.isoformat()
            attrs["window_average_price"] = round(window_result.avg, 6)
            attrs["in_window"] = slot_contains(
                window_result.start, window_result.end, now
            )
        else:
            attrs["window_start"] = None
            attrs["window_end"] = None
            attrs["window_average_price"] = None
            attrs["in_window"] = None

        return attrs
