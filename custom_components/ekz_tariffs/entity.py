"""Base entity classes for EKZ Dynamic Tariffs."""

from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Callable

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import EkzTariffsBaseCoordinator, EmsLinkStatusCoordinator
from .utils import next_midnight


class EkzTariffsEntity(CoordinatorEntity[EkzTariffsBaseCoordinator]):
    """Base entity backed by the EKZ tariff coordinator."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EkzTariffsBaseCoordinator,
        entry_id: str,
        tariff_name: str | None = None,
    ) -> None:
        """Initialize the base tariff entity."""
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._tariff_name = tariff_name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
        )


class EkzScheduledTariffsEntity(EkzTariffsEntity):
    """Base tariff entity with shared DST-safe midnight and boundary timers."""

    _tracks_midnight: bool = False

    def __init__(
        self,
        coordinator: EkzTariffsBaseCoordinator,
        entry_id: str,
        tariff_name: str | None = None,
    ) -> None:
        """Initialize scheduled tariff entity."""
        super().__init__(coordinator, entry_id, tariff_name)
        self._unsub_boundary: Callable[[], None] | None = None
        self._unsub_midnight: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._tracks_midnight:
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
        """Schedule a state refresh at the next local midnight."""
        self._clear_midnight_timer()

        async def _on_midnight(_now: dt.datetime) -> None:
            self.async_write_ha_state()
            self._schedule_midnight_update()
            self._schedule_next_boundary_update()

        self._unsub_midnight = async_track_point_in_time(
            self.hass, _on_midnight, next_midnight(dt_util.now())
        )

    def _next_boundary_time(self) -> dt.datetime | None:
        """Return the next boundary instant when state changes without re-fetching."""
        return None

    def _schedule_next_boundary_update(self) -> None:
        """Schedule a state refresh at the next boundary instant."""
        self._clear_boundary_timer()
        next_boundary = self._next_boundary_time()
        if next_boundary is None or dt_util.as_utc(next_boundary) <= dt_util.as_utc(
            dt_util.now()
        ):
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


class EkzEmsEntity(CoordinatorEntity[EmsLinkStatusCoordinator]):
    """Base entity backed by the EKZ EMS link status coordinator."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EmsLinkStatusCoordinator,
        entry_id: str,
    ) -> None:
        """Initialize the base EMS entity."""
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
        )
