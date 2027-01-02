"""Service actions for EKZ Dynamic Tariffs."""

from __future__ import annotations

import logging
from typing import cast

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN, SERVICE_CHECK_EMS_LINK_STATUS, SERVICE_REFRESH
from .coordinator import EkzTariffsConfigEntry, EmsLinkStatusCoordinator

_LOGGER = logging.getLogger(__name__)

ATTR_ENTRY_ID = "entry_id"

SERVICE_ENTRY_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }
)


def _get_loaded_entry(hass: HomeAssistant, entry_id: str) -> EkzTariffsConfigEntry:
    """Return a loaded EKZ Tariffs config entry or raise ServiceValidationError."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_entry_id",
            translation_placeholders={"entry_id": entry_id},
        )
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
            translation_placeholders={"entry_id": entry_id},
        )
    return cast(EkzTariffsConfigEntry, entry)


def _get_loaded_entries(hass: HomeAssistant) -> list[EkzTariffsConfigEntry]:
    """Return all loaded EKZ Tariffs config entries."""
    return [
        cast(EkzTariffsConfigEntry, entry)
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register domain-wide actions for EKZ Dynamic Tariffs."""

    async def _handle_refresh(call: ServiceCall) -> None:
        entry_id: str | None = call.data.get(ATTR_ENTRY_ID)
        targets = (
            [_get_loaded_entry(hass, entry_id)]
            if entry_id is not None
            else _get_loaded_entries(hass)
        )
        if not targets:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_loaded_entries",
            )

        failures: list[str] = []
        for entry in targets:
            coordinator = entry.runtime_data.coordinator
            await coordinator.async_request_refresh()
            if not coordinator.last_update_success:
                failures.append(
                    f"{entry.title} ({entry.entry_id}): "
                    f"{coordinator.last_exception or 'Unknown error'}"
                )
        if failures:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="refresh_failed",
                translation_placeholders={"error": "; ".join(failures)},
            )

    async def _handle_check_ems_link_status(call: ServiceCall) -> None:
        entry_id: str | None = call.data.get(ATTR_ENTRY_ID)
        targets: list[tuple[EkzTariffsConfigEntry, EmsLinkStatusCoordinator]]
        if entry_id is not None:
            entry = _get_loaded_entry(hass, entry_id)
            ems_coordinator = entry.runtime_data.ems_coordinator
            if ems_coordinator is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="not_oauth_entry",
                    translation_placeholders={"entry_id": entry_id},
                )
            targets = [(entry, ems_coordinator)]
        else:
            targets = [
                (entry, entry.runtime_data.ems_coordinator)
                for entry in _get_loaded_entries(hass)
                if entry.runtime_data.ems_coordinator is not None
            ]
            if not targets:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="no_oauth_entries",
                )

        failures: list[str] = []
        for entry, ems_coordinator in targets:
            _LOGGER.debug("Checking EMS link status for %s", entry.entry_id)
            await ems_coordinator.async_request_refresh()
            if not ems_coordinator.last_update_success:
                failures.append(
                    f"{entry.title} ({entry.entry_id}): "
                    f"{ems_coordinator.last_exception or 'Unknown error'}"
                )
        if failures:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ems_status_failed",
                translation_placeholders={"error": "; ".join(failures)},
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH,
        _handle_refresh,
        schema=SERVICE_ENTRY_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CHECK_EMS_LINK_STATUS,
        _handle_check_ems_link_status,
        schema=SERVICE_ENTRY_SCHEMA,
    )
