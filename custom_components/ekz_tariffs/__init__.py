from __future__ import annotations

import datetime as dt
import logging
import random

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.typing import ConfigType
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
    DEPRECATED_TARIFF_400D,
    DOMAIN,
    FETCH_HOUR,
    FETCH_MINUTE,
    ISSUE_DEPRECATED_TARIFF_400D,
    ISSUE_EMS_LINK_REQUIRED,
    OAUTH2_AUTHORIZE,
    OAUTH2_TOKEN,
    PLATFORMS,
    REGIONAL_FEE_NONE,
)
from .coordinator import (
    EkzTariffsBaseCoordinator,
    EkzTariffsConfigEntry,
    EkzTariffsCoordinator,
    EkzTariffsOAuthCoordinator,
    EkzTariffsRuntimeData,
    EmsLinkStatusCoordinator,
)
from .oauth_impl import EKZOAuth2Implementation, pkce_implementation_domain
from .services import async_setup_services
from .statistics import day_slot_prices
from .storage import make_store, slots_from_json

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

RETRY_CHECK_INTERVAL = dt.timedelta(minutes=15)

LEGACY_BINARY_SENSOR_SUFFIXES: tuple[str, ...] = (
    "cheapest_25_percent",
    "cheapest_10_percent",
    "cheapest_50_percent",
    "most_expensive_25_percent",
    "most_expensive_10_percent",
    "in_cheapest_2h_window",
    "in_cheapest_4h_window",
    "in_most_expensive_2h_window",
    "in_most_expensive_4h_window",
    "vat_included",
    "ems_link_status",
)


def _async_migrate_legacy_binary_sensors(
    hass: HomeAssistant, entry: EkzTariffsConfigEntry
) -> None:
    """Migrate binary sensor entities previously registered under the sensor domain.

    Earlier versions added BinarySensorEntity classes inside sensor.py, which
    registered them under ``sensor.*``. Transfer user settings (enabled state,
    custom name, icon, area, labels, aliases, categories, hidden state, and
    object ID) to ``binary_sensor.*``, then remove the obsolete ``sensor.*``
    registry entries so no orphans remain.
    """
    entity_registry = er.async_get(hass)
    expected_unique_ids = {
        f"{entry.entry_id}_{suffix}": suffix for suffix in LEGACY_BINARY_SENSOR_SUFFIXES
    }

    for reg_entry in list(
        er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    ):
        if (
            reg_entry.domain != Platform.SENSOR
            or reg_entry.platform != DOMAIN
            or reg_entry.unique_id not in expected_unique_ids
        ):
            continue

        suffix = expected_unique_ids[reg_entry.unique_id]
        old_object_id = reg_entry.entity_id.split(".", 1)[1]
        existing_entity_id = entity_registry.async_get_entity_id(
            Platform.BINARY_SENSOR, DOMAIN, reg_entry.unique_id
        )
        if existing_entity_id is None:
            new_entry = entity_registry.async_get_or_create(
                Platform.BINARY_SENSOR,
                DOMAIN,
                reg_entry.unique_id,
                suggested_object_id=old_object_id,
                config_entry=entry,
                device_id=reg_entry.device_id,
                disabled_by=reg_entry.disabled_by,
                hidden_by=reg_entry.hidden_by,
                has_entity_name=True,
                original_name=reg_entry.original_name,
                translation_key=suffix,
            )
            target_entity_id = new_entry.entity_id
        else:
            target_entity_id = existing_entity_id

        entity_registry.async_update_entity(
            target_entity_id,
            disabled_by=reg_entry.disabled_by,
            hidden_by=reg_entry.hidden_by,
            name=reg_entry.name,
            icon=reg_entry.icon,
            area_id=reg_entry.area_id,
            labels=reg_entry.labels,
            aliases=reg_entry.aliases,
            categories=reg_entry.categories,
        )
        entity_registry.async_remove(reg_entry.entity_id)
        _LOGGER.info(
            "Migrated legacy entity %s to %s",
            reg_entry.entity_id,
            target_entity_id,
        )


def _async_register_pkce_implementation(
    hass: HomeAssistant, entry: EkzTariffsConfigEntry
) -> None:
    """Register the per-client PKCE OAuth implementation for a public-client entry."""
    public_client_id: str | None = entry.data.get(CONF_CLIENT_ID)
    if not public_client_id:
        return
    impl_domain = str(
        entry.data.get("auth_implementation")
        or pkce_implementation_domain(public_client_id)
    )
    config_entry_oauth2_flow.async_register_implementation(
        hass,
        DOMAIN,
        EKZOAuth2Implementation(
            hass,
            impl_domain,
            public_client_id,
            "",
            OAUTH2_AUTHORIZE,
            OAUTH2_TOKEN,
        ),
    )


async def async_migrate_entry(
    hass: HomeAssistant, entry: EkzTariffsConfigEntry
) -> bool:
    """Migrate config entries from earlier minor versions."""
    if entry.version == 1 and entry.minor_version < 2:
        _LOGGER.debug(
            "Migrating %s config entry %s from 1.%s to 1.2",
            DOMAIN,
            entry.entry_id,
            entry.minor_version,
        )
        _async_migrate_legacy_binary_sensors(hass, entry)

        new_data = dict(entry.data)
        public_client_id: str | None = new_data.get(CONF_CLIENT_ID)
        if (
            public_client_id
            and new_data.get("auth_implementation") == AUTH_IMPL_PUBLIC_CLIENT
        ):
            new_data["auth_implementation"] = pkce_implementation_domain(
                public_client_id
            )

        hass.config_entries.async_update_entry(
            entry,
            data=new_data,
            minor_version=2,
        )
    return True


def _needs_retry(
    coordinator: EkzTariffsBaseCoordinator,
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


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the EKZ Dynamic Tariffs integration."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: EkzTariffsConfigEntry) -> bool:
    """Set up EKZ Tariffs from a config entry."""
    auth_type: str = entry.data.get(CONF_AUTH_TYPE, AUTH_TYPE_PUBLIC)
    store = make_store(hass, entry.entry_id)
    device_registry = dr.async_get(hass)
    session = async_get_clientsession(hass)

    coordinator: EkzTariffsBaseCoordinator
    ems_coordinator: EmsLinkStatusCoordinator | None = None

    if auth_type == AUTH_TYPE_OAUTH:
        # Public-client entries (PKCE, no client_secret) don't go through
        # Application Credentials, so their implementation must be
        # re-registered here on each startup from the stored client_id.
        _async_register_pkce_implementation(hass, entry)

        try:
            implementation = (
                await config_entry_oauth2_flow.async_get_config_entry_implementation(
                    hass, entry
                )
            )
        except config_entry_oauth2_flow.ImplementationUnavailableError as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="oauth_implementation_unavailable",
            ) from err

        oauth_session = config_entry_oauth2_flow.OAuth2Session(
            hass, entry, implementation
        )

        ems_instance_id: str | None = entry.data.get(CONF_EMS_INSTANCE_ID)
        if not ems_instance_id:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="missing_ems_instance_id",
            )

        oauth_api = EkzTariffsOAuthApi(oauth_session, session)
        include_vat = bool(entry.data.get(CONF_INCLUDE_VAT, False))
        regional_fee = entry.data.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE)
        coordinator = EkzTariffsOAuthCoordinator(
            hass,
            oauth_api,
            store,
            ems_instance_id,
            incl_vat=include_vat,
            regional_fee=regional_fee,
            config_entry=entry,
        )

        ems_coordinator = EmsLinkStatusCoordinator(
            hass,
            oauth_api,
            ems_instance_id,
            config_entry=entry,
        )

        previous_status: str | None = None

        def _handle_ems_link_change() -> None:
            """Trigger tariff refresh when EMS link status transitions to linked."""
            nonlocal previous_status
            if ems_coordinator is not None and ems_coordinator.data:
                current_status: str | None = ems_coordinator.data.get("link_status")
                if (
                    previous_status == "link_required"
                    and current_status == "link_established"
                ):
                    _LOGGER.info("EMS linking completed, refreshing tariff data")
                    entry.async_create_task(
                        hass,
                        coordinator.async_request_refresh(),
                        name=f"{DOMAIN}_{entry.entry_id}_ems_linked_refresh",
                    )
                previous_status = current_status

        entry.async_on_unload(
            ems_coordinator.async_add_listener(_handle_ems_link_change)
        )

        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=dr.DeviceEntryType.SERVICE,
            name="EKZ Customer Tariff",
            manufacturer="EKZ",
            model="Dynamic Tariff (OAuth)",
            serial_number=ems_instance_id,
            configuration_url="https://www.ekz.ch/",
        )

        entry.runtime_data = EkzTariffsRuntimeData(
            coordinator=coordinator,
            auth_type=AUTH_TYPE_OAUTH,
            tariff_name=None,
            ems_instance_id=ems_instance_id,
            api=oauth_api,
            ems_coordinator=ems_coordinator,
        )
    else:
        tariff_name: str = entry.data.get(CONF_TARIFF_NAME, DEFAULT_TARIFF_NAME)
        include_vat = bool(entry.data.get(CONF_INCLUDE_VAT, False))
        regional_fee = entry.data.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE)
        public_api = EkzTariffsApi(session)
        coordinator = EkzTariffsCoordinator(
            hass,
            public_api,
            tariff_name,
            store,
            incl_vat=include_vat,
            regional_fee=regional_fee,
            config_entry=entry,
        )

        issue_id = f"{ISSUE_DEPRECATED_TARIFF_400D}_{entry.entry_id}"
        if tariff_name == DEPRECATED_TARIFF_400D:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_DEPRECATED_TARIFF_400D,
                translation_placeholders={"tariff_name": tariff_name},
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, issue_id)

        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=dr.DeviceEntryType.SERVICE,
            name=f"EKZ Tariff {tariff_name}",
            manufacturer="EKZ",
            model=f"Dynamic Tariff ({tariff_name})",
            configuration_url="https://www.ekz.ch/",
        )

        entry.runtime_data = EkzTariffsRuntimeData(
            coordinator=coordinator,
            tariff_name=tariff_name,
            auth_type=AUTH_TYPE_PUBLIC,
            api=public_api,
        )

    # Restore cached slots before first refresh so publication_timestamp is preserved.
    # Corrupt cache files are logged and ignored so they never block startup.
    try:
        saved = await store.async_load()
        if isinstance(saved, dict) and "slots" in saved:
            fetched_at = saved.get("fetched_at")
            if isinstance(fetched_at, str) and fetched_at:
                coordinator.last_fetched = dt_util.parse_datetime(fetched_at)
            coordinator.async_set_updated_data(slots_from_json(saved["slots"]))
    except Exception as err:
        _LOGGER.warning(
            "Ignoring corrupt cached tariffs for %s: %s", entry.entry_id, err
        )

    await coordinator.async_config_entry_first_refresh()

    if ems_coordinator is not None:
        await ems_coordinator.async_config_entry_first_refresh()

    async def _scheduled_refresh(_now: dt.datetime) -> None:
        _LOGGER.debug("Scheduled refresh triggered")
        await coordinator.async_request_refresh()

    # Spread daily 18:30 fetches across a 60-second window to avoid thundering herd.
    entry.async_on_unload(
        async_track_time_change(
            hass,
            _scheduled_refresh,
            hour=FETCH_HOUR,
            minute=FETCH_MINUTE,
            second=random.randint(0, 59),
        )
    )

    async def _retry_if_incomplete(now: dt.datetime) -> None:
        if _needs_retry(coordinator, now):
            _LOGGER.debug("Tariff data incomplete or previous fetch failed; retrying")
            await coordinator.async_request_refresh()

    entry.async_on_unload(
        async_track_time_interval(
            hass,
            _retry_if_incomplete,
            RETRY_CHECK_INTERVAL,
        )
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: EkzTariffsConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: EkzTariffsConfigEntry) -> None:
    """Clean up repair issues, cached storage, and EKZ EMS link when removed."""
    ir.async_delete_issue(
        hass, DOMAIN, f"{ISSUE_DEPRECATED_TARIFF_400D}_{entry.entry_id}"
    )
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_EMS_LINK_REQUIRED}_{entry.entry_id}")
    await make_store(hass, entry.entry_id).async_remove()

    if entry.data.get(CONF_AUTH_TYPE) != AUTH_TYPE_OAUTH:
        return

    ems_instance_id: str | None = entry.data.get(CONF_EMS_INSTANCE_ID)
    if not ems_instance_id:
        return

    try:
        _async_register_pkce_implementation(hass, entry)
        implementation = (
            await config_entry_oauth2_flow.async_get_config_entry_implementation(
                hass, entry
            )
        )
        oauth_session = config_entry_oauth2_flow.OAuth2Session(
            hass, entry, implementation
        )
        api = EkzTariffsOAuthApi(oauth_session, async_get_clientsession(hass))
        await api.unlink_ems(ems_instance_id)
    except Exception as err:
        _LOGGER.warning("Could not unlink EMS instance %s: %s", ems_instance_id, err)
