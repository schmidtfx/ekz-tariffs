from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from aiohttp import ClientResponseError, ClientSession, ClientTimeout
from homeassistant.util import dt as dt_util

from .const import (
    API_BASE,
    API_CUSTOMER_TARIFFS_PATH,
    API_EMS_LINK_STATUS_PATH,
    API_TARIFFS_PATH,
    INTEGRATED_PREFIX,
    REGIONAL_FEE_NONE,
    VAT_RATE,
)

_LOGGER = logging.getLogger(__name__)

_REQUEST_TIMEOUT = ClientTimeout(total=30)


class EkzAuthError(Exception):
    """Raised when EKZ OAuth authentication or token refresh fails."""


class OAuthSessionProtocol(Protocol):
    """Minimal protocol satisfied by HA's OAuth2Session and config-flow temp sessions."""

    @property
    def token(self) -> dict[str, Any]:
        """Return the current OAuth token dict."""

    async def async_ensure_token_valid(self) -> None:
        """Ensure the OAuth access token is valid, refreshing if needed."""


def _extract_chf_kwh(components: list[dict[str, Any]]) -> float | None:
    for comp in components:
        if comp.get("unit") == "CHF_kWh":
            value = comp.get("value")
            if value is not None:
                return float(value)
    return None


@dataclass(frozen=True)
class TariffSlot:
    """Single tariff slot with consumption and optional feed-in price."""

    start: datetime
    end: datetime
    price_chf_per_kwh: float
    feed_in_chf_per_kwh: float | None = None


@dataclass(frozen=True)
class CustomerTariff:
    """Customer-specific tariff information."""

    tariff_name: str
    metering_point_id: str | None = None


@dataclass(frozen=True)
class EMSLinkStatus:
    """EMS link status information."""

    is_linked: bool
    ems_instance_id: str | None = None


class EkzTariffsApi:
    """API client for EKZ public tariffs."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session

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

        params = {
            "tariff_name": f"{INTEGRATED_PREFIX}{tariff_name}",
            "start_timestamp": start.isoformat(timespec="seconds"),
            "end_timestamp": end.isoformat(timespec="seconds"),
        }

        url = f"{API_BASE}{API_TARIFFS_PATH}"

        async with self._session.get(
            url, params=params, timeout=_REQUEST_TIMEOUT
        ) as resp:
            resp.raise_for_status()
            data: dict[str, Any] = await resp.json()

        slots = self._parse_tariff_slots(data, incl_vat=incl_vat)

        if regional_fee and regional_fee != REGIONAL_FEE_NONE:
            regional_price = await self._fetch_regional_fee_price(
                regional_fee, start, end
            )
            if regional_price is not None:
                if incl_vat:
                    regional_price = regional_price * (1 + VAT_RATE)
                slots = [
                    replace(
                        s,
                        price_chf_per_kwh=round(
                            s.price_chf_per_kwh + regional_price, 4
                        ),
                    )
                    for s in slots
                ]

        return slots

    async def _fetch_regional_fee_price(
        self, fee_name: str, start: datetime, end: datetime
    ) -> float | None:
        """Fetch a regional fee tariff and return its CHF_kWh price."""
        params = {
            "tariff_name": fee_name,
            "start_timestamp": start.isoformat(timespec="seconds"),
            "end_timestamp": end.isoformat(timespec="seconds"),
        }
        url = f"{API_BASE}{API_TARIFFS_PATH}"

        try:
            async with self._session.get(
                url, params=params, timeout=_REQUEST_TIMEOUT
            ) as resp:
                resp.raise_for_status()
                data: dict[str, Any] = await resp.json()
        except Exception:
            _LOGGER.warning("Failed to fetch regional fee %s", fee_name, exc_info=True)
            return None

        # Regional fee responses use the "regional_fees" key instead of "integrated"
        for item in data.get("prices", []):
            fee = _extract_chf_kwh(item.get("regional_fees", []))
            if fee is not None:
                return fee

        return None

    def _parse_tariff_slots(
        self, data: dict[str, Any], incl_vat: bool = False
    ) -> list[TariffSlot]:
        """Parse tariff slots from API response."""
        slots: list[TariffSlot] = []
        for item in data.get("prices", []):
            start_ts = dt_util.parse_datetime(item["start_timestamp"])
            end_ts = dt_util.parse_datetime(item["end_timestamp"])
            if start_ts is None or end_ts is None:
                continue
            price_val = _extract_chf_kwh(item.get("integrated", []))
            if price_val is None:
                continue
            if incl_vat:
                price_val = price_val * (1 + VAT_RATE)

            # Feed-in compensation is paid without VAT to private Swiss PV producers.
            feed_in_val = _extract_chf_kwh(item.get("feed_in", []))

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

        slots.sort(key=lambda s: s.start)
        return slots


class EkzTariffsOAuthApi:
    """API client for EKZ authenticated endpoints using OAuth2."""

    def __init__(
        self, oauth_session: OAuthSessionProtocol, session: ClientSession
    ) -> None:
        self._oauth_session = oauth_session
        self._session = session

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

    async def fetch_customer_tariffs(
        self,
        ems_instance_id: str,
        start: datetime,
        end: datetime,
        incl_vat: bool = False,
        regional_fee: str | bool | None = None,
    ) -> list[TariffSlot]:
        """Fetch customer-specific tariffs from authenticated API."""
        start = dt_util.as_local(start)
        end = dt_util.as_local(end)

        params = {
            "ems_instance_id": ems_instance_id,
            "start_timestamp": start.isoformat(timespec="seconds"),
            "end_timestamp": end.isoformat(timespec="seconds"),
        }

        url = f"{API_BASE}{API_CUSTOMER_TARIFFS_PATH}"
        headers = await self._get_headers()

        async with self._session.get(
            url, params=params, headers=headers, timeout=_REQUEST_TIMEOUT
        ) as resp:
            if resp.status in (401, 403):
                error_text = await resp.text()
                _LOGGER.debug(
                    "Customer tariffs auth failed with %s: %s",
                    resp.status,
                    error_text,
                )
                raise EkzAuthError(
                    f"Customer tariffs request unauthorized (HTTP {resp.status})"
                )
            if resp.status != 200:
                error_text = await resp.text()
                _LOGGER.debug(
                    "Customer tariffs request failed with %s: %s",
                    resp.status,
                    error_text,
                )
            resp.raise_for_status()
            data: dict[str, Any] = await resp.json()

        # Parse the response — /customerTariffs returns all tariff types
        # (integrated, regional_fees, etc.) in one response when no
        # tariff_type filter is given.
        slots: list[TariffSlot] = []
        for item in data.get("prices", []):
            start_ts = dt_util.parse_datetime(item["start_timestamp"])
            end_ts = dt_util.parse_datetime(item["end_timestamp"])
            if start_ts is None or end_ts is None:
                continue
            price_val = _extract_chf_kwh(item.get("integrated", []))
            if price_val is None:
                continue

            feed_in_val = _extract_chf_kwh(item.get("feed_in", []))

            # Sum regional fees from the same response (no extra API call)
            if regional_fee and regional_fee != REGIONAL_FEE_NONE:
                price_val += _extract_chf_kwh(item.get("regional_fees", [])) or 0.0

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

        slots.sort(key=lambda s: s.start)
        return slots

    async def check_ems_link_status(
        self, ems_instance_id: str, redirect_uri: str
    ) -> dict[str, Any]:
        """Check EMS link status and get linking URL if needed."""
        url = f"{API_BASE}{API_EMS_LINK_STATUS_PATH}"
        headers = await self._get_headers()

        params = {
            "ems_instance_id": ems_instance_id,
            "redirect_uri": redirect_uri,
        }

        _LOGGER.debug("Checking EMS link status for instance: %s", ems_instance_id)

        async with self._session.get(
            url, params=params, headers=headers, timeout=_REQUEST_TIMEOUT
        ) as resp:
            if resp.status in (401, 403):
                error_text = await resp.text()
                _LOGGER.debug(
                    "EMS link status auth failed with %s: %s",
                    resp.status,
                    error_text,
                )
                raise EkzAuthError(
                    f"EMS link status request unauthorized (HTTP {resp.status})"
                )
            if resp.status != 200:
                error_text = await resp.text()
                _LOGGER.debug(
                    "EMS link status check failed with %s: %s",
                    resp.status,
                    error_text,
                )
            resp.raise_for_status()
            data: dict[str, Any] = await resp.json()

        _LOGGER.debug("EMS link status response: %s", data)
        return data

    async def fetch_ems_link_status(self) -> EMSLinkStatus:
        """Fetch EMS link status from authenticated API (simple check)."""
        url = f"{API_BASE}{API_EMS_LINK_STATUS_PATH}"
        headers = await self._get_headers()

        async with self._session.get(
            url, headers=headers, timeout=_REQUEST_TIMEOUT
        ) as resp:
            if resp.status in (401, 403):
                raise EkzAuthError(
                    f"EMS link status request unauthorized (HTTP {resp.status})"
                )
            resp.raise_for_status()
            data: dict[str, Any] = await resp.json()

        return EMSLinkStatus(
            is_linked=bool(data.get("is_linked", False)),
            ems_instance_id=data.get("ems_instance_id"),
        )
