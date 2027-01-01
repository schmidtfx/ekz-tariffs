"""Base entity classes for EKZ Dynamic Tariffs."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import EkzTariffsBaseCoordinator, EmsLinkStatusCoordinator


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
