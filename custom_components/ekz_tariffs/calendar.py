from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Callable, Coroutine
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .const import EVENT_TARIFF_START, EVENT_TYPE
from .coordinator import EkzTariffsBaseCoordinator, EkzTariffsConfigEntry
from .entity import EkzTariffsEntity
from .utils import FusedEvent, fuse_slots, slot_contains

PARALLEL_UPDATES = 0


class EkzTariffsCalendar(EkzTariffsEntity, CalendarEntity):
    """Calendar exposing EKZ dynamic tariff windows as events."""

    _attr_translation_key = "ekz_tariffs"

    def __init__(
        self,
        entry_id: str,
        tariff_name: str | None,
        coordinator: EkzTariffsBaseCoordinator,
    ) -> None:
        super().__init__(coordinator, entry_id, tariff_name)
        self._attr_unique_id = f"{entry_id}_calendar"
        self._events: list[CalendarEvent] = []
        self._fused: list[FusedEvent] = []
        self._unsubs: list[Callable[[], None]] = []

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._rebuild_events()

    async def async_will_remove_from_hass(self) -> None:
        self._clear_scheduled_callbacks()
        await super().async_will_remove_from_hass()

    def _clear_scheduled_callbacks(self) -> None:
        for unsub in self._unsubs:
            with contextlib.suppress(Exception):
                unsub()
        self._unsubs.clear()

    def _schedule_callbacks(self) -> None:
        self._clear_scheduled_callbacks()
        now_utc = dt_util.as_utc(dt_util.now())

        for fe in self._fused:
            if dt_util.as_utc(fe.start) <= now_utc:
                continue

            def _make_cb(
                start: dt.datetime, end: dt.datetime, price: float
            ) -> Callable[[dt.datetime], Coroutine[Any, Any, None]]:
                async def _cb(_now: dt.datetime) -> None:
                    event_data: dict[str, Any] = {
                        "type": EVENT_TARIFF_START,
                        "entry_id": self._entry_id,
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "price_chf_per_kwh": price,
                    }
                    if self._tariff_name:
                        event_data["tariff_name"] = self._tariff_name
                    self.hass.bus.async_fire(EVENT_TYPE, event_data)
                    self.async_write_ha_state()

                return _cb

            unsub = async_track_point_in_time(
                self.hass, _make_cb(fe.start, fe.end, fe.price), fe.start
            )
            self._unsubs.append(unsub)

    def _rebuild_events(self) -> None:
        self._fused = fuse_slots(self.coordinator.data or [])

        events: list[CalendarEvent] = []
        for idx, fe in enumerate(self._fused):
            tariff_label = f"EKZ {self._tariff_name}" if self._tariff_name else "EKZ"
            summary = f"{tariff_label}: {fe.price:.5f} CHF/kWh"
            desc_parts = [
                f"Price: {fe.price:.6f} CHF/kWh",
                f"From: {fe.start.isoformat()}",
                f"To: {fe.end.isoformat()}",
            ]
            if self._tariff_name:
                desc_parts.insert(0, f"Tariff: {self._tariff_name}")
            desc = "\n".join(desc_parts) + "\n"
            events.append(
                CalendarEvent(
                    start=fe.start,
                    end=fe.end,
                    summary=summary,
                    description=desc,
                    uid=f"{self._entry_id}:{fe.start.isoformat()}:{idx}",
                )
            )

        self._events = events
        self._schedule_callbacks()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._rebuild_events()
        super()._handle_coordinator_update()

    @property
    def event(self) -> CalendarEvent | None:
        now = dt_util.now()
        now_utc = dt_util.as_utc(now)
        for ev in self._events:
            if isinstance(ev.start, dt.datetime) and isinstance(ev.end, dt.datetime):
                if slot_contains(ev.start, ev.end, now):
                    return ev
                if dt_util.as_utc(ev.start) > now_utc:
                    return ev
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: dt.datetime, end_date: dt.datetime
    ) -> list[CalendarEvent]:
        start_utc = dt_util.as_utc(start_date)
        end_utc = dt_util.as_utc(end_date)
        out: list[tuple[dt.datetime, CalendarEvent]] = []
        for ev in self._events:
            if not isinstance(ev.start, dt.datetime) or not isinstance(
                ev.end, dt.datetime
            ):
                continue
            ev_start_utc = dt_util.as_utc(ev.start)
            if dt_util.as_utc(ev.end) <= start_utc:
                continue
            if ev_start_utc >= end_utc:
                continue
            out.append((ev_start_utc, ev))
        out.sort(key=lambda item: item[0])
        return [ev for _, ev in out]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EkzTariffsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up EKZ Tariffs calendar entity."""
    runtime_data = entry.runtime_data
    async_add_entities(
        [
            EkzTariffsCalendar(
                entry.entry_id, runtime_data.tariff_name, runtime_data.coordinator
            )
        ],
        update_before_add=False,
    )
