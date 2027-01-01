"""Binary sensor platform for EKZ Dynamic Tariffs."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import AUTH_TYPE_OAUTH, CONF_INCLUDE_VAT, VAT_RATE
from .coordinator import (
    EkzTariffsBaseCoordinator,
    EkzTariffsConfigEntry,
    EmsLinkStatusCoordinator,
)
from .entity import EkzEmsEntity, EkzTariffsEntity
from .sensor_cheapest_hours import EkzHoursQuantileSensor
from .sensor_in_window import EkzInConsecutiveWindowSensor

PARALLEL_UPDATES = 0


class EkzVatIncludedSensor(EkzTariffsEntity, BinarySensorEntity):
    """Binary sensor showing if VAT is included in prices."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "vat_included"

    def __init__(
        self,
        entry_id: str,
        coordinator: EkzTariffsBaseCoordinator,
        include_vat: bool,
    ) -> None:
        super().__init__(coordinator, entry_id)
        self._include_vat = include_vat
        self._attr_unique_id = f"{entry_id}_vat_included"

    @property
    def is_on(self) -> bool:
        """Return true if VAT is included."""
        return self._include_vat

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        return {
            "vat_rate": f"{VAT_RATE * 100:.1f}%",
            "vat_multiplier": 1 + VAT_RATE if self._include_vat else 1.0,
        }


class EkzEmsLinkStatusSensor(EkzEmsEntity, BinarySensorEntity):
    """Binary sensor showing EMS linking status for OAuth configurations."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "ems_link_status"

    def __init__(
        self,
        entry_id: str,
        coordinator: EmsLinkStatusCoordinator,
    ) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_ems_link_status"

    @property
    def is_on(self) -> bool | None:
        """Return true if EMS is linked."""
        if not self.coordinator.data:
            return None

        result = self.coordinator.data
        return (
            not result.get("error") and result.get("link_status") == "link_established"
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        attrs: dict[str, Any] = {
            "ems_instance_id": self.coordinator.ems_instance_id,
        }

        if self.coordinator.data:
            result = self.coordinator.data

            if result.get("link_status") == "link_required":
                linking_url = result.get("linking_process_redirect_uri")
                if linking_url:
                    attrs["linking_url"] = linking_url

            if result.get("error"):
                attrs["last_error"] = result.get("message", "Unknown error")

        return attrs


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EkzTariffsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up EKZ Tariffs binary sensor entities."""
    runtime_data = entry.runtime_data
    coordinator = runtime_data.coordinator
    tariff_name = runtime_data.tariff_name
    include_vat = bool(entry.data.get(CONF_INCLUDE_VAT, False))

    entities: list[BinarySensorEntity] = [
        EkzHoursQuantileSensor(
            entry.entry_id, tariff_name, coordinator, quantile=0.25, mode="cheapest"
        ),
        EkzHoursQuantileSensor(
            entry.entry_id, tariff_name, coordinator, quantile=0.10, mode="cheapest"
        ),
        EkzHoursQuantileSensor(
            entry.entry_id, tariff_name, coordinator, quantile=0.50, mode="cheapest"
        ),
        EkzHoursQuantileSensor(
            entry.entry_id,
            tariff_name,
            coordinator,
            quantile=0.25,
            mode="most_expensive",
        ),
        EkzHoursQuantileSensor(
            entry.entry_id,
            tariff_name,
            coordinator,
            quantile=0.10,
            mode="most_expensive",
        ),
        EkzInConsecutiveWindowSensor(
            entry.entry_id, tariff_name, coordinator, window_hours=2, mode="cheapest"
        ),
        EkzInConsecutiveWindowSensor(
            entry.entry_id, tariff_name, coordinator, window_hours=4, mode="cheapest"
        ),
        EkzInConsecutiveWindowSensor(
            entry.entry_id,
            tariff_name,
            coordinator,
            window_hours=2,
            mode="most_expensive",
        ),
        EkzInConsecutiveWindowSensor(
            entry.entry_id,
            tariff_name,
            coordinator,
            window_hours=4,
            mode="most_expensive",
        ),
        EkzVatIncludedSensor(entry.entry_id, coordinator, include_vat),
    ]

    if (
        runtime_data.auth_type == AUTH_TYPE_OAUTH
        and runtime_data.ems_coordinator is not None
    ):
        entities.append(
            EkzEmsLinkStatusSensor(entry.entry_id, runtime_data.ems_coordinator)
        )

    async_add_entities(entities, update_before_add=False)
