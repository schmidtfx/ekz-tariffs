from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import TariffSlot

STORAGE_VERSION = 1


def slots_to_json(slots: list[TariffSlot]) -> list[dict[str, Any]]:
    return [
        {
            "start": s.start.isoformat(),
            "end": s.end.isoformat(),
            "price": s.price_chf_per_kwh,
            "feed_in": s.feed_in_chf_per_kwh,
        }
        for s in slots
    ]


def slots_from_json(raw: Any) -> list[TariffSlot]:
    """Deserialize cached tariff slots, skipping malformed entries."""
    if not isinstance(raw, list):
        return []

    out: list[TariffSlot] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        raw_start = item.get("start")
        raw_end = item.get("end")
        raw_price = item.get("price")
        if (
            not isinstance(raw_start, str)
            or not isinstance(raw_end, str)
            or raw_price is None
        ):
            continue
        start = dt_util.parse_datetime(raw_start)
        end = dt_util.parse_datetime(raw_end)
        if start is None or end is None:
            continue
        try:
            price = float(raw_price)
            feed_in_raw = item.get("feed_in")
            feed_in = float(feed_in_raw) if feed_in_raw is not None else None
        except (TypeError, ValueError):
            continue
        out.append(
            TariffSlot(
                start=dt_util.as_local(start),
                end=dt_util.as_local(end),
                price_chf_per_kwh=price,
                feed_in_chf_per_kwh=feed_in,
            )
        )
    out.sort(key=lambda s: dt_util.as_utc(s.start))
    return out


def make_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    # Unique key per config entry
    return Store(hass, STORAGE_VERSION, f"ekz_tariffs.{entry_id}")
