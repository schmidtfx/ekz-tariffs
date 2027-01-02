"""Binary sensor for detecting if current hour is in the cheapest/most expensive hours of the day."""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.util import dt as dt_util

from .api import TariffSlot
from .coordinator import EkzTariffsBaseCoordinator
from .entity import EkzScheduledTariffsEntity
from .utils import next_hour_utc


class EkzHoursQuantileSensor(EkzScheduledTariffsEntity, BinarySensorEntity):
    """Binary sensor that indicates if the current hour is in a specific price quantile of today."""

    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
        quantile: float = 0.25,
        mode: Literal["cheapest", "most_expensive"] = "cheapest",
    ) -> None:
        """Initialize the sensor.

        Args:
            quantile: The quantile threshold (0.0-1.0). E.g., 0.25 for cheapest/most expensive 25%
            mode: "cheapest" for low prices, "most_expensive" for high prices
        """
        super().__init__(coordinator, entry_id, tariff_name)
        self._quantile = quantile
        self._mode = mode

        percent = int(quantile * 100)
        mode_label = "cheapest" if mode == "cheapest" else "most_expensive"
        key = f"{mode_label}_{percent}_percent"

        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_translation_key = key

    def _next_boundary_time(self) -> dt.datetime:
        """Schedule next update at the next exact UTC top-of-hour (DST-safe)."""
        return next_hour_utc(dt_util.now())

    def _get_today_slots(
        self, slots: list[TariffSlot], now: dt.datetime
    ) -> list[TariffSlot]:
        """Get all slots for today using UTC bounds (DST-safe)."""
        today = dt_util.as_local(now).date()
        today_start_utc = dt_util.as_utc(dt_util.start_of_local_day(today))
        today_end_utc = dt_util.as_utc(
            dt_util.start_of_local_day(today + dt.timedelta(days=1))
        )

        return [
            slot
            for slot in slots
            if today_start_utc <= dt_util.as_utc(slot.start) < today_end_utc
        ]

    def _calculate_hourly_prices_by_slot(
        self, slots: list[TariffSlot]
    ) -> dict[tuple[int, int], float]:
        """Calculate average price per (local hour, fold) so fall-back hours stay distinct."""
        hourly_prices: dict[tuple[int, int], list[float]] = {}

        for slot in slots:
            local_start = dt_util.as_local(slot.start)
            key = (local_start.hour, local_start.fold)
            hourly_prices.setdefault(key, []).append(slot.price_chf_per_kwh)

        return {key: sum(prices) / len(prices) for key, prices in hourly_prices.items()}

    def _get_quantile_price(self, hourly_prices: dict[Any, float]) -> float | None:
        """Calculate the quantile price from hourly prices."""
        if not hourly_prices:
            return None

        sorted_prices = sorted(hourly_prices.values())

        if self._mode == "cheapest":
            index = int(len(sorted_prices) * self._quantile)
        else:
            index = int(len(sorted_prices) * (1.0 - self._quantile))

        index = max(0, min(index, len(sorted_prices) - 1))

        return sorted_prices[index]

    @property
    def is_on(self) -> bool | None:
        """Return True if current hour is in the target quantile of today."""
        slots: list[TariffSlot] = self.coordinator.data or []
        if not slots:
            return None

        now = dt_util.as_local(dt_util.now())
        current_key = (now.hour, now.fold)

        today_slots = self._get_today_slots(slots, now)
        if not today_slots:
            return None

        hourly_prices = self._calculate_hourly_prices_by_slot(today_slots)
        if current_key not in hourly_prices:
            return None

        threshold_price = self._get_quantile_price(hourly_prices)
        if threshold_price is None:
            return None

        current_price = hourly_prices[current_key]
        if self._mode == "cheapest":
            return current_price <= threshold_price
        return current_price >= threshold_price

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        slots: list[TariffSlot] = self.coordinator.data or []
        now = dt_util.as_local(dt_util.now())
        current_hour = now.hour
        current_key = (current_hour, now.fold)
        percent = int(self._quantile * 100)

        attrs: dict[str, Any] = {
            "current_hour": current_hour,
            "quantile": self._quantile,
            "mode": self._mode,
        }

        if self._tariff_name:
            attrs["tariff_name"] = self._tariff_name

        if not slots:
            return attrs

        today_slots = self._get_today_slots(slots, now)
        if not today_slots:
            return attrs

        hourly_prices = self._calculate_hourly_prices_by_slot(today_slots)
        threshold_price = self._get_quantile_price(hourly_prices)

        if current_key in hourly_prices:
            attrs["current_hour_price"] = round(hourly_prices[current_key], 6)

        if threshold_price is not None:
            attrs[f"threshold_price_{percent}th_percentile"] = round(threshold_price, 6)

        # Keep hourly_prices keyed by hour 0-23 for backward compatibility with attributes.
        attrs["hourly_prices"] = {
            hour: round(price, 6)
            for (hour, _fold), price in sorted(hourly_prices.items())
        }

        if threshold_price is not None:
            if self._mode == "cheapest":
                matching_hours = {
                    hour
                    for (hour, _fold), price in hourly_prices.items()
                    if price <= threshold_price
                }
                attrs["cheap_hours"] = sorted(matching_hours)
            else:
                matching_hours = {
                    hour
                    for (hour, _fold), price in hourly_prices.items()
                    if price >= threshold_price
                }
                attrs["expensive_hours"] = sorted(matching_hours)

        return attrs
