"""Diagnostics support for EKZ Dynamic Tariffs."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_ACCOUNT_ID, CONF_CLIENT_ID, CONF_EMS_INSTANCE_ID
from .coordinator import EkzTariffsConfigEntry, EkzTariffsRuntimeData
from .storage import slots_to_json

TO_REDACT: set[str] = {
    "auth_implementation",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "client_secret",
    CONF_ACCOUNT_ID,
    CONF_CLIENT_ID,
    CONF_EMS_INSTANCE_ID,
    "linking_process_redirect_uri",
    "linking_url",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: EkzTariffsConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for an EKZ Dynamic Tariffs config entry."""
    diagnostics: dict[str, Any] = {
        "entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "version": entry.version,
            "state": str(entry.state),
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
    }

    runtime_data: EkzTariffsRuntimeData | None = getattr(entry, "runtime_data", None)
    if runtime_data is None:
        return diagnostics

    coordinator = runtime_data.coordinator
    slots = coordinator.data or []
    diagnostics["coordinator"] = {
        "auth_type": runtime_data.auth_type,
        "api_version": (
            runtime_data.api.detected_version if runtime_data.api is not None else None
        ),
        "tariff_name": runtime_data.tariff_name,
        "last_update_success": coordinator.last_update_success,
        "last_fetched": (
            coordinator.last_fetched.isoformat()
            if coordinator.last_fetched is not None
            else None
        ),
        "slots_count": len(slots),
        "slots": slots_to_json(slots),
    }

    if runtime_data.ems_coordinator is not None:
        ems_coord = runtime_data.ems_coordinator
        diagnostics["ems_link_status"] = {
            "last_update_success": ems_coord.last_update_success,
            "data": (
                async_redact_data(ems_coord.data, TO_REDACT)
                if ems_coord.data is not None
                else None
            ),
        }

    return diagnostics
