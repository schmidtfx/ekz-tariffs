from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from aiohttp import ClientSession
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session
from homeassistant.util import dt as dt_util

from .const import (
    API_BASE,
    API_CUSTOMER_TARIFFS_PATH,
    API_EMS_LINK_PATH,
    API_TARIFFS_PATH,
    INTEGRATED_PREFIX,
    METERING_DIRECT_NE7,
    METERING_INDIRECT_NE5,
    REGIONAL_FEE_NONE,
    VAT_RATE,
)

_LOGGER = logging.getLogger(__name__)


def _extract_chf_kwh(component: dict[str, Any] | None) -> float | None:
    if not isinstance(component, dict):
        return None
    energy = component.get("energy")
    if not isinstance(energy, dict) or energy.get("unit") != "CHF/kWh":
        return None
    value = energy.get("value")
    return float(value) if value is not None else None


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

    def __init__(self, session: ClientSession):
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
            "tariff_name": build_integrated_tariff_name(tariff_name),
            "start_timestamp": start.isoformat(timespec="seconds"),
            "end_timestamp": end.isoformat(timespec="seconds"),
        }

        url = f"{API_BASE}{API_TARIFFS_PATH}"

        async with self._session.get(url, params=params, timeout=30) as resp:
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
        """Fetch a regional fee tariff and return its CHF/kWh price."""
        params = {
            "tariff_name": fee_name,
            "start_timestamp": start.isoformat(timespec="seconds"),
            "end_timestamp": end.isoformat(timespec="seconds"),
        }
        url = f"{API_BASE}{API_TARIFFS_PATH}"

        try:
            async with self._session.get(url, params=params, timeout=30) as resp:
                resp.raise_for_status()
                data: dict[str, Any] = await resp.json()
        except Exception:
            _LOGGER.exception("Failed to fetch regional fee %s", fee_name)
            return None

        # Regional fee responses use the "regional_fees" key instead of "integrated"
        for item in data.get("prices", []):
            fee = _extract_chf_kwh(item.get("regional_fees"))
            if fee is not None:
                return fee

        return None

    def _parse_tariff_slots(
        self, data: dict[str, Any], incl_vat: bool = False
    ) -> list[TariffSlot]:
        """Parse tariff slots from API v2 response."""
        slots: list[TariffSlot] = []
        for item in data.get("prices", []):
            start_ts = dt_util.parse_datetime(item["start_timestamp"])
            end_ts = dt_util.parse_datetime(item["end_timestamp"])
            if start_ts is None or end_ts is None:
                continue

            price_val = _extract_chf_kwh(item.get("integrated"))
            if price_val is None:
                continue
            if incl_vat:
                price_val = price_val * (1 + VAT_RATE)

            feed_in_val = _extract_chf_kwh(item.get("feed_in"))
            if feed_in_val is not None and incl_vat:
                feed_in_val = feed_in_val * (1 + VAT_RATE)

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

    def __init__(self, oauth_session: OAuth2Session, session: ClientSession):
        self._oauth_session = oauth_session
        self._session = session

    async def _get_headers(self) -> dict[str, str]:
        """Get authorization headers with valid access token."""
        await self._oauth_session.async_ensure_token_valid()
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
            url, params=params, headers=headers, timeout=30
        ) as resp:
            if resp.status != 200:
                error_text = await resp.text()
                _LOGGER.error(
                    "Customer tariffs request failed with %s: %s",
                    resp.status,
                    error_text,
                )
            resp.raise_for_status()
            data: dict[str, Any] = await resp.json()

        # Parse the response — /v2/customerTariffs returns all tariff types
        # (integrated, integrated_complete, regional_fees, feed_in, etc.) in one
        # response when no tariff_type filter is given.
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

            if incl_vat:
                price_val = price_val * (1 + VAT_RATE)
                if feed_in_val is not None:
                    feed_in_val = feed_in_val * (1 + VAT_RATE)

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
        url = f"{API_BASE}{API_EMS_LINK_PATH}"
        headers = await self._get_headers()

        params = {
            "ems_instance_id": ems_instance_id,
            "redirect_uri": redirect_uri,
        }

        _LOGGER.debug("Checking EMS link status for instance: %s", ems_instance_id)

        async with self._session.get(
            url, params=params, headers=headers, timeout=30
        ) as resp:
            if resp.status != 200:
                error_text = await resp.text()
                _LOGGER.error(
                    "EMS link status check failed with %s: %s",
                    resp.status,
                    error_text,
                )
                _LOGGER.error("Request URL: %s", url)
                _LOGGER.error("Request params: %s", params)
                # Don't raise, return error info instead
                return {
                    "error": True,
                    "status": resp.status,
                    "message": error_text,
                }
            data: dict[str, Any] = await resp.json()

        _LOGGER.debug("EMS link status response: %s", data)
        return data

    async def unlink_ems(self, ems_instance_id: str) -> dict[str, Any]:
        """Unlink an EMS instance via DELETE /v2/emsLink."""
        url = f"{API_BASE}{API_EMS_LINK_PATH}"
        headers = await self._get_headers()
        params = {"ems_instance_id": ems_instance_id}

        async with self._session.delete(
            url, params=params, headers=headers, timeout=30
        ) as resp:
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
            data: dict[str, Any] = await resp.json()

        return data

    async def fetch_ems_link_status(self) -> EMSLinkStatus:
        """Fetch EMS link status from authenticated API (simple check)."""
        url = f"{API_BASE}{API_EMS_LINK_PATH}"
        headers = await self._get_headers()

        async with self._session.get(url, headers=headers, timeout=30) as resp:
            resp.raise_for_status()
            data: dict[str, Any] = await resp.json()

        return EMSLinkStatus(
            is_linked=data.get("link_status") == "link_established",
            ems_instance_id=data.get("ems_instance_id"),
        )
