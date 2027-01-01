"""Button platform for EKZ Tariffs."""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import AUTH_TYPE_OAUTH, DOMAIN
from .coordinator import (
    EkzTariffsBaseCoordinator,
    EkzTariffsConfigEntry,
    EmsLinkStatusCoordinator,
)
from .entity import EkzEmsEntity, EkzTariffsEntity

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1


class EkzRefreshTariffsButton(EkzTariffsEntity, ButtonEntity):
    """Button to refresh tariff data."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "refresh_tariffs"

    def __init__(
        self,
        entry_id: str,
        coordinator: EkzTariffsBaseCoordinator,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_refresh_tariffs"

    @property
    def available(self) -> bool:
        """Allow pressing the refresh button even after a failed update."""
        return True

    async def async_press(self) -> None:
        """Handle the button press."""
        _LOGGER.debug("Refresh tariffs button pressed")
        await self.coordinator.async_request_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="refresh_failed",
                translation_placeholders={
                    "error": str(self.coordinator.last_exception or "Unknown error")
                },
            )


class EkzCheckEmsLinkStatusButton(EkzEmsEntity, ButtonEntity):
    """Button to check EMS link status."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "check_ems_link_status"

    def __init__(
        self,
        entry_id: str,
        ems_coordinator: EmsLinkStatusCoordinator,
    ) -> None:
        """Initialize the button."""
        super().__init__(ems_coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_check_ems_link_status"

    @property
    def available(self) -> bool:
        """Allow pressing the check button even after a failed update."""
        return True

    async def async_press(self) -> None:
        """Handle the button press."""
        _LOGGER.debug("Check EMS link status button pressed")
        await self.coordinator.async_request_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ems_status_failed",
                translation_placeholders={
                    "error": str(self.coordinator.last_exception or "Unknown error")
                },
            )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EkzTariffsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up EKZ Tariffs button entities."""
    runtime_data = entry.runtime_data

    entities: list[ButtonEntity] = [
        EkzRefreshTariffsButton(entry.entry_id, runtime_data.coordinator),
    ]

    if (
        runtime_data.auth_type == AUTH_TYPE_OAUTH
        and runtime_data.ems_coordinator is not None
    ):
        entities.append(
            EkzCheckEmsLinkStatusButton(entry.entry_id, runtime_data.ems_coordinator)
        )

    async_add_entities(entities)
