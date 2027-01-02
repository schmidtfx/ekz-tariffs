from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from homeassistant.util import dt as dt_util

from .api import TariffSlot


@dataclass
class FusedEvent:
    start: dt.datetime
    end: dt.datetime
    price: float


def slot_contains(start: dt.datetime, end: dt.datetime, moment: dt.datetime) -> bool:
    """Return True if moment is in [start, end) using UTC (immune to PEP 495 fold)."""
    return dt_util.as_utc(start) <= dt_util.as_utc(moment) < dt_util.as_utc(end)


def fuse_slots(slots: list[TariffSlot], *, feed_in: bool = False) -> list[FusedEvent]:
    """Merge contiguous consumption or feed-in price slots with equal prices (DST-safe)."""
    items = sorted(
        (
            (s, price)
            for s in slots
            if (price := (s.feed_in_chf_per_kwh if feed_in else s.price_chf_per_kwh))
            is not None
        ),
        key=lambda item: dt_util.as_utc(item[0].start),
    )
    if not items:
        return []

    first_slot, first_price = items[0]
    cur = FusedEvent(
        start=first_slot.start,
        end=first_slot.end,
        price=round(first_price, 6),
    )
    fused: list[FusedEvent] = []
    for s, val in items[1:]:
        p = round(val, 6)
        if p == cur.price and dt_util.as_utc(s.start) == dt_util.as_utc(cur.end):
            cur.end = s.end
        else:
            fused.append(cur)
            cur = FusedEvent(start=s.start, end=s.end, price=p)
    fused.append(cur)
    return fused


def next_midnight(now: dt.datetime) -> dt.datetime:
    """Return the next local midnight after `now` (DST-safe)."""
    tomorrow = dt_util.as_local(now).date() + dt.timedelta(days=1)
    return dt_util.start_of_local_day(tomorrow)


def next_hour_utc(now: dt.datetime) -> dt.datetime:
    """Return the next exact UTC top-of-hour instant (DST fall-back safe)."""
    return dt_util.as_utc(now).replace(
        minute=0, second=0, microsecond=0
    ) + dt.timedelta(hours=1)
