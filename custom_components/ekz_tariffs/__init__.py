from __future__ import annotations

import datetime as dt
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .api import EkzTariffsApi, EkzTariffsOAuthApi
from .const import (
    AUTH_IMPL_PUBLIC_CLIENT,
    AUTH_TYPE_OAUTH,
    AUTH_TYPE_PUBLIC,
    CONF_AUTH_TYPE,
    CONF_CLIENT_ID,
    CONF_EMS_INSTANCE_ID,
    CONF_INCLUDE_VAT,
    CONF_REGIONAL_FEE,
    CONF_TARIFF_NAME,
    DEFAULT_TARIFF_NAME,
    DOMAIN,
    FETCH_HOUR,
    FETCH_MINUTE,
    OAUTH2_AUTHORIZE,
    OAUTH2_TOKEN,
    PLATFORMS,
    REGIONAL_FEE_NONE,
    SERVICE_CHECK_EMS_LINK_STATUS,
    SERVICE_REFRESH,
)
from .coordinator import (
    EkzTariffsCoordinator,
    EkzTariffsOAuthCoordinator,
    EmsLinkStatusCoordinator,
)
from .oauth_impl import EKZOAuth2Implementation
from .statistics import day_slot_prices
from .storage import make_store, slots_from_json

_LOGGER = logging.getLogger(__name__)

RETRY_CHECK_INTERVAL = dt.timedelta(minutes=15)


def _needs_retry(
    coordinator: EkzTariffsCoordinator | EkzTariffsOAuthCoordinator,
    now: dt.datetime,
) -> bool:
    """Return True if a failed or incomplete tariff schedule warrants a retry."""
    if not coordinator.last_update_success:
        return True

    slots = coordinator.data or []
    # Leave intentionally empty responses (e.g. unlinked OAuth EMS) alone.
    if not slots:
        return False

    local_now = dt_util.as_local(now)
    today = local_now.date()
    if any(p is None for p in day_slot_prices(slots, today)):
        return True

    if (local_now.hour, local_now.minute) >= (FETCH_HOUR, FETCH_MINUTE):
        tomorrow = today + dt.timedelta(days=1)
        if any(p is None for p in day_slot_prices(slots, tomorrow)):
            return True

    return False


def _register_services(hass: HomeAssistant, auth_type: str) -> None:
    """Register domain-wide services once across all config entries."""
    if not hass.services.has_service(DOMAIN, SERVICE_REFRESH):

        async def _handle_refresh(call: ServiceCall) -> None:
            entries: dict[str, dict] = hass.data.get(DOMAIN, {})
            entry_id = call.data.get("entry_id")
            if entry_id is not None:
                entry_data = entries.get(entry_id)
                if entry_data is None:
                    raise ServiceValidationError(
                        f"Unknown EKZ Tariffs config entry_id: {entry_id}"
                    )
                await entry_data["coordinator"].async_request_refresh()
                return

            for entry_data in list(entries.values()):
                await entry_data["coordinator"].async_request_refresh()

        hass.services.async_register(DOMAIN, SERVICE_REFRESH, _handle_refresh)

    if auth_type == AUTH_TYPE_OAUTH and not hass.services.has_service(
        DOMAIN, SERVICE_CHECK_EMS_LINK_STATUS
    ):

        async def _handle_check_ems_link_status(call: ServiceCall) -> None:
            entries: dict[str, dict] = hass.data.get(DOMAIN, {})
            entry_id = call.data.get("entry_id")
            if entry_id is not None:
                entry_data = entries.get(entry_id)
                if entry_data is None or "ems_coordinator" not in entry_data:
                    raise ServiceValidationError(
                        f"Unknown EKZ Tariffs OAuth config entry_id: {entry_id}"
                    )
                _LOGGER.info("Checking EMS link status for %s", entry_id)
                await entry_data["ems_coordinator"].async_request_refresh()
                return

            for entry_data in list(entries.values()):
                ems_coord = entry_data.get("ems_coordinator")
                if ems_coord is not None:
                    _LOGGER.info("Checking EMS link status")
                    await ems_coord.async_request_refresh()

        hass.services.async_register(
            DOMAIN,
            SERVICE_CHECK_EMS_LINK_STATUS,
            _handle_check_ems_link_status,
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up EKZ Tariffs from a config entry."""
    auth_type = entry.data.get(CONF_AUTH_TYPE, AUTH_TYPE_PUBLIC)
    store = make_store(hass, entry.entry_id)

    # Register device
    device_registry = dr.async_get(hass)

    # Setup based on authentication type
    if auth_type == AUTH_TYPE_OAUTH:
        # OAuth setup — public-client entries (PKCE, no client_secret) don't
        # go through Application Credentials, so their implementation must be
        # re-registered here on each startup from the stored client_id.
        public_client_id = entry.data.get(CONF_CLIENT_ID)
        if public_client_id:
            config_entry_oauth2_flow.async_register_implementation(
                hass,
                DOMAIN,
                EKZOAuth2Implementation(
                    hass,
                    AUTH_IMPL_PUBLIC_CLIENT,
                    public_client_id,
                    "",
                    OAUTH2_AUTHORIZE,
                    OAUTH2_TOKEN,
                ),
            )

        implementation = (
            await config_entry_oauth2_flow.async_get_config_entry_implementation(
                hass, entry
            )
        )
        oauth_session = config_entry_oauth2_flow.OAuth2Session(
            hass, entry, implementation
        )

        # Get the EMS instance ID from config entry
        ems_instance_id = entry.data.get(CONF_EMS_INSTANCE_ID)
        if not ems_instance_id:
            _LOGGER.error("No EMS instance ID found in config entry")
            return False

        session = async_get_clientsession(hass)
        api = EkzTariffsOAuthApi(oauth_session, session)
        include_vat = entry.data.get(CONF_INCLUDE_VAT, False)
        regional_fee = entry.data.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE)
        coordinator = EkzTariffsOAuthCoordinator(
            hass,
            api,
            store,
            ems_instance_id,
            incl_vat=include_vat,
            regional_fee=regional_fee,
        )

        # Create EMS link status coordinator
        ems_coordinator = EmsLinkStatusCoordinator(hass, api, ems_instance_id)

        # Add listener to refresh tariff coordinator when EMS linking completes
        def _handle_ems_link_change() -> None:
            """Trigger tariff refresh when EMS link status changes."""
            if ems_coordinator.data:
                previous_status = getattr(
                    _handle_ems_link_change, "_previous_status", None
                )
                current_status = ems_coordinator.data.get("link_status")

                # Refresh tariffs once linking completes (not on link_unavailable)
                if (
                    previous_status == "link_required"
                    and current_status == "link_established"
                ):
                    _LOGGER.info("EMS linking completed, refreshing tariff data")
                    hass.async_create_task(coordinator.async_request_refresh())

                _handle_ems_link_change._previous_status = current_status

        ems_coordinator.async_add_listener(_handle_ems_link_change)

        device_name = "EKZ Customer Tariff"
        device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name=device_name,
            manufacturer="EKZ",
            model="Dynamic Tariff (OAuth)",
            serial_number=ems_instance_id,
            configuration_url="https://www.ekz.ch/",
        )

        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "coordinator": coordinator,
            "auth_type": AUTH_TYPE_OAUTH,
            "oauth_session": oauth_session,
            "tariff_name": None,  # For OAuth, don't populate tariff_name
            "ems_instance_id": ems_instance_id,
            "device_id": device.id,
            "api": api,  # Pass API for EMS link status sensor
            "ems_coordinator": ems_coordinator,  # Share coordinator with sensors
        }
    else:
        # Public API setup
        tariff_name = entry.data.get(CONF_TARIFF_NAME, DEFAULT_TARIFF_NAME)
        include_vat = entry.data.get(CONF_INCLUDE_VAT, False)
        regional_fee = entry.data.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE)
        session = async_get_clientsession(hass)
        api = EkzTariffsApi(session)
        coordinator = EkzTariffsCoordinator(
            hass,
            api,
            tariff_name,
            store,
            incl_vat=include_vat,
            regional_fee=regional_fee,
        )

        device_name = f"EKZ Tariff {tariff_name}"
        device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name=device_name,
            manufacturer="EKZ",
            model=f"Dynamic Tariff ({tariff_name})",
            configuration_url="https://www.ekz.ch/",
        )

        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "coordinator": coordinator,
            "tariff_name": tariff_name,
            "auth_type": AUTH_TYPE_PUBLIC,
            "device_id": device.id,
        }

    # Load saved data
    saved = await store.async_load()
    if saved and "slots" in saved:
        # Restore the fetch time first so the initial state already carries a
        # correct publication_timestamp. Absent on caches written before 0.8.0.
        fetched_at = saved.get("fetched_at")
        if fetched_at:
            coordinator.last_fetched = dt_util.parse_datetime(fetched_at)
        coordinator.async_set_updated_data(slots_from_json(saved["slots"]))

    await coordinator.async_config_entry_first_refresh()

    # Setup scheduled refresh
    async def _scheduled_refresh(_now: dt.datetime) -> None:
        _LOGGER.debug("Scheduled refresh triggered")
        await coordinator.async_request_refresh()

    unsub = async_track_time_change(
        hass,
        _scheduled_refresh,
        hour=FETCH_HOUR,
        minute=FETCH_MINUTE,
        second=0,
    )
    entry.async_on_unload(unsub)

    async def _retry_if_incomplete(now: dt.datetime) -> None:
        if _needs_retry(coordinator, now):
            _LOGGER.debug("Tariff data incomplete or previous fetch failed; retrying")
            await coordinator.async_request_refresh()

    unsub_retry = async_track_time_interval(
        hass,
        _retry_if_incomplete,
        RETRY_CHECK_INTERVAL,
    )
    entry.async_on_unload(unsub_retry)

    _register_services(hass, auth_type)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        domain_data: dict[str, dict] = hass.data.get(DOMAIN, {})
        domain_data.pop(entry.entry_id, None)
        if not domain_data:
            hass.services.async_remove(DOMAIN, SERVICE_REFRESH)
        if not any("ems_coordinator" in d for d in domain_data.values()):
            hass.services.async_remove(DOMAIN, SERVICE_CHECK_EMS_LINK_STATUS)
    return unload_ok
