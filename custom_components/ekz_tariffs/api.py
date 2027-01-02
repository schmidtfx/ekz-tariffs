from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from aiohttp import ClientResponse, ClientResponseError, ClientSession, ClientTimeout
from homeassistant.util import dt as dt_util

from .const import (
    API_BASE_V1,
    API_BASE_V2,
    API_CUSTOMER_TARIFFS_PATH,
    API_EMS_LINK_PATH,
    API_EMS_LINK_STATUS_PATH,
    API_TARIFFS_PATH,
    INTEGRATED_PREFIX,
    METERING_DIRECT_NE7,
    METERING_INDIRECT_NE5,
    REGIONAL_FEE_NONE,
    VAT_RATE,
)

_LOGGER = logging.getLogger(__name__)

_REQUEST_TIMEOUT = ClientTimeout(total=30)

type ApiVersion = Literal["v1", "v2"]

# HTTP statuses indicating an API v2 endpoint is not deployed on the server yet.
V2_UNAVAILABLE_STATUSES: frozenset[int] = frozenset({404, 410, 501})
V2_FALLBACK_TTL = timedelta(hours=12)


class EkzAuthError(Exception):
    """Raised when EKZ OAuth authentication or token refresh fails."""


class EkzEmsNotLinkedError(Exception):
    """Raised when EKZ reports that the EMS instance is not yet linked."""


class OAuthSessionProtocol(Protocol):
    """Minimal protocol satisfied by HA's OAuth2Session and config-flow temp sessions."""

    @property
    def token(self) -> dict[str, Any]:
        """Return the current OAuth token dict."""

    async def async_ensure_token_valid(self) -> None:
        """Ensure the OAuth access token is valid, refreshing if needed."""


def _extract_chf_kwh(component: Any) -> float | None:
    """Extract a CHF/kWh energy price from either a v2 object or a v1 list."""
    if isinstance(component, dict):
        energy = component.get("energy")
        if isinstance(energy, dict) and energy.get("unit") in ("CHF/kWh", "CHF_kWh"):
            value = energy.get("value")
            return float(value) if value is not None else None
        return None
    if isinstance(component, list):
        for comp in component:
            if isinstance(comp, dict) and comp.get("unit") in ("CHF_kWh", "CHF/kWh"):
                value = comp.get("value")
                if value is not None:
                    return float(value)
    return None


def build_integrated_tariff_name(tariff_name: str) -> str:
    """Build the EKZ API v2 integrated tariff name including metering suffix."""
    suffix = "_E" if tariff_name.endswith("_E") else ""
    base = tariff_name.removesuffix("_E")
    if base.endswith((f"_{METERING_DIRECT_NE7}", f"_{METERING_INDIRECT_NE5}")):
        return f"{INTEGRATED_PREFIX}{tariff_name}"
    metering = METERING_INDIRECT_NE5 if base.startswith("16") else METERING_DIRECT_NE7
    return f"{INTEGRATED_PREFIX}{base}_{metering}{suffix}"


@dataclass(frozen=True)
class TariffSlot:
    """Single tariff slot with consumption and optional feed-in price."""

    start: datetime
    end: datetime
    price_chf_per_kwh: float
    feed_in_chf_per_kwh: float | None = None


class _EkzApiBase:
    """Shared v2-first with automatic v1 fallback state for EKZ API clients."""

    def __init__(
        self,
        session: ClientSession,
        api_version: ApiVersion | None = None,
    ) -> None:
        self._session = session
        self._forced_version: ApiVersion | None = api_version
        self._detected_version: ApiVersion | None = api_version
        self._v2_retry_after: datetime | None = None

    @property
    def detected_version(self) -> ApiVersion | None:
        """Return the active/detected EKZ API version ('v1' or 'v2')."""
        return self._detected_version

    def _should_try_v2(self) -> bool:
        """Return True if the next request should target EKZ API v2."""
        if self._forced_version == "v1":
            return False
        if self._forced_version == "v2" or self._detected_version == "v2":
            return True
        return self._v2_retry_after is None or dt_util.utcnow() >= self._v2_retry_after

    def _mark_v2_active(self) -> None:
        self._detected_version = "v2"
        self._v2_retry_after = None

    def _mark_v1_fallback(self) -> None:
        self._detected_version = "v1"
        self._v2_retry_after = dt_util.utcnow() + V2_FALLBACK_TTL

    async def _get_json_with_fallback(
        self,
        *,
        v2_url: str,
        v2_params: dict[str, str] | None,
        v1_url: str,
        v1_params: dict[str, str] | None,
        headers: dict[str, str] | None = None,
        on_response: Callable[[ClientResponse, ApiVersion], Awaitable[None]]
        | None = None,
    ) -> dict[str, Any]:
        """GET v2 first and fall back to v1 on 404/410/501."""
        if self._should_try_v2():
            async with self._session.get(
                v2_url,
                params=v2_params,
                headers=headers,
                timeout=_REQUEST_TIMEOUT,
            ) as resp:
                if (
                    resp.status in V2_UNAVAILABLE_STATUSES
                    and self._forced_version != "v2"
                ):
                    _LOGGER.debug(
                        "EKZ API v2 endpoint %s unavailable (HTTP %s); falling back to v1",
                        v2_url,
                        resp.status,
                    )
                else:
                    if on_response is not None:
                        await on_response(resp, "v2")
                    resp.raise_for_status()
                    self._mark_v2_active()
                    data_v2: dict[str, Any] = await resp.json()
                    return data_v2

        async with self._session.get(
            v1_url,
            params=v1_params,
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        ) as resp:
            if on_response is not None:
                await on_response(resp, "v1")
            resp.raise_for_status()
            if self._forced_version != "v1":
                self._mark_v1_fallback()
            data_v1: dict[str, Any] = await resp.json()
            return data_v1


class EkzTariffsApi(_EkzApiBase):
    """API client for EKZ public tariffs (v2 with automatic v1 fallback)."""

    async def _fetch_public_endpoint(
        self,
        v2_tariff_name: str,
        v1_tariff_name: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        """Fetch /tariffs using v2 first, falling back to v1 if v2 is unavailable."""
        base_params = {
            "start_timestamp": start.isoformat(timespec="seconds"),
            "end_timestamp": end.isoformat(timespec="seconds"),
        }
        return await self._get_json_with_fallback(
            v2_url=f"{API_BASE_V2}{API_TARIFFS_PATH}",
            v2_params={"tariff_name": v2_tariff_name, **base_params},
            v1_url=f"{API_BASE_V1}{API_TARIFFS_PATH}",
            v1_params={"tariff_name": v1_tariff_name, **base_params},
        )

    async def fetch_tariffs(
        self,
        tariff_name: str,
        start: datetime,
        end: datetime,
        incl_vat: bool = False,
        regional_fee: str | None = None,
    ) -> list[TariffSlot]:
        """Fetch tariff slots from EKZ public API for time range."""
        start = dt_util.as_local(start)
        end = dt_util.as_local(end)

        data = await self._fetch_public_endpoint(
            v2_tariff_name=build_integrated_tariff_name(tariff_name),
            v1_tariff_name=f"{INTEGRATED_PREFIX}{tariff_name}",
            start=start,
            end=end,
        )

        regional_price = 0.0
        if regional_fee and regional_fee != REGIONAL_FEE_NONE:
            fetched_fee = await self._fetch_regional_fee_price(regional_fee, start, end)
            if fetched_fee is not None:
                regional_price = fetched_fee

        return self._parse_tariff_slots(
            data, incl_vat=incl_vat, regional_price=regional_price
        )

    async def _fetch_regional_fee_price(
        self, fee_name: str, start: datetime, end: datetime
    ) -> float | None:
        """Fetch a regional fee tariff and return its CHF/kWh price."""
        try:
            data = await self._fetch_public_endpoint(
                v2_tariff_name=fee_name,
                v1_tariff_name=fee_name,
                start=start,
                end=end,
            )
        except Exception:
            _LOGGER.warning("Failed to fetch regional fee %s", fee_name, exc_info=True)
            return None

        # Regional fee responses use the "regional_fees" key instead of "integrated"
        for item in data.get("prices", []):
            fee = _extract_chf_kwh(item.get("regional_fees"))
            if fee is not None:
                return fee

        return None

    def _parse_tariff_slots(
        self,
        data: dict[str, Any],
        incl_vat: bool = False,
        regional_price: float = 0.0,
    ) -> list[TariffSlot]:
        """Parse tariff slots from an API v1 or v2 response."""
        slots: list[TariffSlot] = []
        for item in data.get("prices", []):
            start_ts = dt_util.parse_datetime(item["start_timestamp"])
            end_ts = dt_util.parse_datetime(item["end_timestamp"])
            if start_ts is None or end_ts is None:
                continue
            price_val = _extract_chf_kwh(item.get("integrated"))
            if price_val is None:
                continue
            price_val += regional_price
            if incl_vat:
                price_val = price_val * (1 + VAT_RATE)

            # Feed-in compensation is paid without VAT to private Swiss PV producers.
            feed_in_val = _extract_chf_kwh(item.get("feed_in"))

            slots.append(
                TariffSlot(
                    start=dt_util.as_local(start_ts),
                    end=dt_util.as_local(end_ts),
                    price_chf_per_kwh=round(price_val, 4),
                    feed_in_chf_per_kwh=(
                        round(feed_in_val, 4) if feed_in_val is not None else None
                    ),
                )
            )

        slots.sort(key=lambda s: dt_util.as_utc(s.start))
        return slots


class EkzTariffsOAuthApi(_EkzApiBase):
    """API client for EKZ authenticated endpoints using OAuth2 (v2 with v1 fallback)."""

    def __init__(
        self,
        oauth_session: OAuthSessionProtocol,
        session: ClientSession,
        api_version: ApiVersion | None = None,
    ) -> None:
        super().__init__(session, api_version=api_version)
        self._oauth_session = oauth_session

    async def _get_headers(self) -> dict[str, str]:
        """Get authorization headers with valid access token."""
        try:
            await self._oauth_session.async_ensure_token_valid()
        except ClientResponseError as err:
            if err.status in (400, 401, 403):
                raise EkzAuthError(
                    f"OAuth token refresh failed with HTTP {err.status}"
                ) from err
            raise
        return {
            "Authorization": f"Bearer {self._oauth_session.token['access_token']}",
        }

    def _record_version_for_error(self, version: ApiVersion) -> None:
        if version == "v2":
            self._mark_v2_active()
        elif self._forced_version != "v1":
            self._mark_v1_fallback()

    async def _handle_customer_tariffs_response(
        self, resp: ClientResponse, version: ApiVersion
    ) -> None:
        if resp.status == 200:
            return
        error_text = await resp.text()
        if resp.status == 401 or (version == "v1" and resp.status == 403):
            _LOGGER.debug(
                "Customer tariffs %s auth failed with %s: %s",
                version,
                resp.status,
                error_text,
            )
            self._record_version_for_error(version)
            raise EkzAuthError(
                f"Customer tariffs request unauthorized (HTTP {resp.status})"
            )
        if (version == "v2" and resp.status == 403) or (
            version == "v1" and resp.status == 400
        ):
            _LOGGER.debug(
                "Customer tariffs %s EMS not linked (HTTP %s): %s",
                version,
                resp.status,
                error_text,
            )
            self._record_version_for_error(version)
            raise EkzEmsNotLinkedError(
                f"EMS instance is not linked (HTTP {resp.status})"
            )
        _LOGGER.debug(
            "Customer tariffs %s request failed with %s: %s",
            version,
            resp.status,
            error_text,
        )

    async def _handle_ems_link_response(
        self, resp: ClientResponse, version: ApiVersion
    ) -> None:
        if resp.status == 200:
            return
        error_text = await resp.text()
        if resp.status in (401, 403):
            _LOGGER.debug(
                "EMS link status %s auth failed with %s: %s",
                version,
                resp.status,
                error_text,
            )
            self._record_version_for_error(version)
            raise EkzAuthError(
                f"EMS link status request unauthorized (HTTP {resp.status})"
            )
        _LOGGER.debug(
            "EMS link status %s check failed with %s: %s",
            version,
            resp.status,
            error_text,
        )

    async def fetch_customer_tariffs(
        self,
        ems_instance_id: str,
        start: datetime,
        end: datetime,
        incl_vat: bool = False,
        regional_fee: str | bool | None = None,
    ) -> list[TariffSlot]:
        """Fetch customer-specific tariffs from authenticated API (v2 with v1 fallback)."""
        start = dt_util.as_local(start)
        end = dt_util.as_local(end)

        params = {
            "ems_instance_id": ems_instance_id,
            "start_timestamp": start.isoformat(timespec="seconds"),
            "end_timestamp": end.isoformat(timespec="seconds"),
        }
        headers = await self._get_headers()
        data = await self._get_json_with_fallback(
            v2_url=f"{API_BASE_V2}{API_CUSTOMER_TARIFFS_PATH}",
            v2_params=params,
            v1_url=f"{API_BASE_V1}{API_CUSTOMER_TARIFFS_PATH}",
            v1_params=params,
            headers=headers,
            on_response=self._handle_customer_tariffs_response,
        )

        # Parse the response — /customerTariffs returns all tariff types
        # (integrated, integrated_complete [v2], regional_fees, feed_in, etc.)
        # in one response when no tariff_type filter is given.
        include_regional = bool(regional_fee and regional_fee != REGIONAL_FEE_NONE)
        slots: list[TariffSlot] = []
        for item in data.get("prices", []):
            start_ts = dt_util.parse_datetime(item["start_timestamp"])
            end_ts = dt_util.parse_datetime(item["end_timestamp"])
            if start_ts is None or end_ts is None:
                continue

            if include_regional:
                price_val = _extract_chf_kwh(item.get("integrated_complete"))
                if price_val is None:
                    base_val = _extract_chf_kwh(item.get("integrated"))
                    if base_val is not None:
                        price_val = base_val + (
                            _extract_chf_kwh(item.get("regional_fees")) or 0.0
                        )
            else:
                price_val = _extract_chf_kwh(item.get("integrated"))

            if price_val is None:
                continue

            feed_in_val = _extract_chf_kwh(item.get("feed_in"))

            # Feed-in compensation is paid without VAT to private Swiss PV producers.
            if incl_vat:
                price_val = price_val * (1 + VAT_RATE)

            slots.append(
                TariffSlot(
                    start=dt_util.as_local(start_ts),
                    end=dt_util.as_local(end_ts),
                    price_chf_per_kwh=round(price_val, 4),
                    feed_in_chf_per_kwh=(
                        round(feed_in_val, 4) if feed_in_val is not None else None
                    ),
                )
            )

        slots.sort(key=lambda s: dt_util.as_utc(s.start))
        return slots

    async def check_ems_link_status(
        self, ems_instance_id: str, redirect_uri: str
    ) -> dict[str, Any]:
        """Check EMS link status and get linking URL if needed."""
        params = {
            "ems_instance_id": ems_instance_id,
            "redirect_uri": redirect_uri,
        }
        _LOGGER.debug("Checking EMS link status for instance: %s", ems_instance_id)
        headers = await self._get_headers()
        data = await self._get_json_with_fallback(
            v2_url=f"{API_BASE_V2}{API_EMS_LINK_PATH}",
            v2_params=params,
            v1_url=f"{API_BASE_V1}{API_EMS_LINK_STATUS_PATH}",
            v1_params=params,
            headers=headers,
            on_response=self._handle_ems_link_response,
        )
        _LOGGER.debug("EMS link status response: %s", data)
        return data

    async def unlink_ems(self, ems_instance_id: str) -> dict[str, Any]:
        """Unlink an EMS instance via DELETE /v2/emsLink (no-op on API v1)."""
        if not self._should_try_v2():
            _LOGGER.debug(
                "Skipping EMS unlink for %s because API v1 is active",
                ems_instance_id,
            )
            return {"unlink_status": "unsupported"}

        url = f"{API_BASE_V2}{API_EMS_LINK_PATH}"
        headers = await self._get_headers()
        params = {"ems_instance_id": ems_instance_id}

        async with self._session.delete(
            url, params=params, headers=headers, timeout=_REQUEST_TIMEOUT
        ) as resp:
            if resp.status in V2_UNAVAILABLE_STATUSES | {405}:
                _LOGGER.debug(
                    "EKZ API v2 EMS unlink unavailable (HTTP %s); skipping",
                    resp.status,
                )
                return {"unlink_status": "unsupported"}
            if resp.status != 200:
                error_text = await resp.text()
                _LOGGER.warning(
                    "EMS unlink failed with %s: %s",
                    resp.status,
                    error_text,
                )
                return {
                    "error": True,
                    "status": resp.status,
                    "message": error_text,
                }
            self._mark_v2_active()
            data: dict[str, Any] = await resp.json()
            return data
