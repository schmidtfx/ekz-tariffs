from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from aiohttp import ClientError, ClientResponseError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import EkzAuthError, EkzTariffsApi, EkzTariffsOAuthApi, TariffSlot
from .const import DOMAIN, ISSUE_EMS_LINK_REQUIRED
from .storage import slots_to_json

_LOGGER = logging.getLogger(__name__)


@dataclass
class EkzTariffsRuntimeData:
    """Runtime data stored on each EKZ Tariffs config entry."""

    coordinator: EkzTariffsBaseCoordinator
    auth_type: str
    tariff_name: str | None = None
    ems_instance_id: str | None = None
    ems_coordinator: EmsLinkStatusCoordinator | None = None
    oauth_session: OAuth2Session | None = None
    api: EkzTariffsApi | EkzTariffsOAuthApi | None = None


type EkzTariffsConfigEntry = ConfigEntry[EkzTariffsRuntimeData]


class EmsLinkStatusCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator to fetch and share EMS link status data."""

    config_entry: EkzTariffsConfigEntry | None

    def __init__(
        self,
        hass: HomeAssistant,
        api: EkzTariffsOAuthApi | None,
        ems_instance_id: str,
        config_entry: EkzTariffsConfigEntry | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="EKZ EMS Link Status",
            update_interval=None,
        )
        self._api = api
        self.ems_instance_id = ems_instance_id

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch EMS link status."""
        if self._api is None:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="ems_status_failed",
                translation_placeholders={"error": "API client not initialized"},
            )

        redirect_uri = (
            f"https://my.home-assistant.io/redirect/ekz-ems-linking?domain={DOMAIN}"
        )

        try:
            result = await self._api.check_ems_link_status(
                self.ems_instance_id, redirect_uri
            )
        except EkzAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_expired",
            ) from err
        except (ClientError, TimeoutError) as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="ems_status_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except Exception as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="ems_status_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        if self.config_entry is not None:
            issue_id = f"{ISSUE_EMS_LINK_REQUIRED}_{self.config_entry.entry_id}"
            status = result.get("link_status")
            linking_url = result.get("linking_process_redirect_uri")
            if status == "link_required" and linking_url:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_EMS_LINK_REQUIRED,
                    translation_placeholders={"linking_url": str(linking_url)},
                )
            elif status == "link_established":
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

        return result


class EkzTariffsBaseCoordinator(DataUpdateCoordinator[list[TariffSlot]]):
    """Base coordinator shared by Public API and OAuth tariff coordinators."""

    config_entry: EkzTariffsConfigEntry | None

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        store: Store[dict[str, Any]],
        config_entry: EkzTariffsConfigEntry | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=name,
            update_interval=None,
        )
        self._store = store
        self.last_fetched: dt.datetime | None = None

    def _current_fetch_range(self) -> tuple[dt.datetime, dt.datetime]:
        now = dt_util.now()
        today = dt_util.as_local(now).date()
        start = dt_util.start_of_local_day(
            dt_util.as_local(dt.datetime.combine(today, dt.time.min))
        )
        return start, start + timedelta(days=2)

    async def _async_save_slots(self, slots: list[TariffSlot]) -> None:
        self.last_fetched = dt_util.now()
        await self._store.async_save(
            {
                "slots": slots_to_json(slots),
                "fetched_at": self.last_fetched.isoformat(),
            }
        )


class EkzTariffsCoordinator(EkzTariffsBaseCoordinator):
    """Coordinator for public API (requires tariff name)."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: EkzTariffsApi,
        tariff_name: str,
        store: Store[dict[str, Any]],
        incl_vat: bool = False,
        regional_fee: str | None = None,
        config_entry: EkzTariffsConfigEntry | None = None,
    ) -> None:
        super().__init__(
            hass,
            name="EKZ Tariffs",
            store=store,
            config_entry=config_entry,
        )
        self._api = api
        self._tariff_name = tariff_name
        self._incl_vat = incl_vat
        self._regional_fee = regional_fee

    async def _async_update_data(self) -> list[TariffSlot]:
        try:
            start, end = self._current_fetch_range()
            slots = await self._api.fetch_tariffs(
                tariff_name=self._tariff_name,
                start=start,
                end=end,
                incl_vat=self._incl_vat,
                regional_fee=self._regional_fee,
            )
            await self._async_save_slots(slots)
            return slots
        except Exception as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="tariff_update_failed",
                translation_placeholders={"error": str(err)},
            ) from err


class EkzTariffsOAuthCoordinator(EkzTariffsBaseCoordinator):
    """Coordinator for OAuth API (customer-specific tariffs)."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: EkzTariffsOAuthApi,
        store: Store[dict[str, Any]],
        ems_instance_id: str,
        incl_vat: bool = False,
        regional_fee: str | bool | None = None,
        config_entry: EkzTariffsConfigEntry | None = None,
    ) -> None:
        super().__init__(
            hass,
            name="EKZ Customer Tariffs",
            store=store,
            config_entry=config_entry,
        )
        self._api = api
        self._ems_instance_id = ems_instance_id
        self._incl_vat = incl_vat
        self._regional_fee = regional_fee

    async def _async_update_data(self) -> list[TariffSlot]:
        try:
            start, end = self._current_fetch_range()
            slots = await self._api.fetch_customer_tariffs(
                ems_instance_id=self._ems_instance_id,
                start=start,
                end=end,
                incl_vat=self._incl_vat,
                regional_fee=self._regional_fee,
            )
            await self._async_save_slots(slots)
            return slots
        except EkzAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_expired",
            ) from err
        except ClientResponseError as err:
            if err.status in (401, 403):
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key="auth_expired",
                ) from err
            # 400 indicates the EMS instance is not linked yet.
            if err.status == 400:
                _LOGGER.warning(
                    "EMS not linked yet for instance %s. "
                    "Please complete EMS linking process. Tariff data unavailable until linked.",
                    self._ems_instance_id,
                )
                return []
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="customer_tariff_update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except Exception as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="customer_tariff_update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
