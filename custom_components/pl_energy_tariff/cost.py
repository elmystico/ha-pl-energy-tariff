"""Hourly energy cost from a delayed meter. Pure Python, no HA imports.

The grid meter (e.g. TAURON eLicznik) reports hourly energy a day or more late, so the
cost of an hour can only be known after its energy arrives. Each hour is priced with
the total price of that same hour, not the price at the time the data arrives.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from .pricing import TZ

HOUR = timedelta(hours=1)
# A missing hourly price is bridged with the last earlier price at most this old.
MAX_PRICE_GAP = timedelta(hours=6)


@dataclass(frozen=True)
class CostRow:
    start: datetime  # UTC, hour boundary
    cost: float      # PLN for this hour
    sum: float       # PLN accumulated since the first row of the statistic


@dataclass(frozen=True)
class CostResult:
    rows: list[CostRow]
    missing_price: datetime | None = None  # first hour that stopped the run


def day_hours(day: date) -> int:
    """Hours in a local day: 23, 24 or 25 (DST)."""
    start = datetime.combine(day, time(0), TZ).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time(0), TZ).astimezone(timezone.utc)
    return round((end - start) / HOUR)


def fixed_per_hour(daily: Callable[[date], float]) -> Callable[[datetime], float]:
    """Spread a daily fixed charge evenly over the hours of each local day."""

    def per_hour(start: datetime) -> float:
        day = start.astimezone(TZ).date()
        return daily(day) / day_hours(day)

    return per_hour


def hourly_price(slots: list[tuple[datetime, datetime, float]], hour: datetime) -> float | None:
    """Time-weighted mean of the price slots covering one hour, or None if not fully covered."""
    end = hour + HOUR
    covered = timedelta()
    total = 0.0
    for s, e, p in slots:
        lo, hi = max(s, hour), min(e, end)
        if hi > lo:
            covered += hi - lo
            total += p * (hi - lo).total_seconds()
    if covered < HOUR:
        return None
    return total / HOUR.total_seconds()


def hourly_costs(
    energy: Mapping[datetime, float],
    prices: Mapping[datetime, float],
    base_sum: float = 0.0,
    fixed: Callable[[datetime], float] | None = None,
) -> CostResult:
    """Cost rows for the hours present in ``energy`` (kWh per hour, keyed by UTC hour start).

    ``prices`` holds the total price per hour (PLN/kWh). An hour without a price takes the
    last earlier price if it is at most MAX_PRICE_GAP old; otherwise the run stops there, so
    the accumulated sum never skips an hour it could not price.
    """
    rows: list[CostRow] = []
    total = base_sum
    known = sorted(prices.items())
    for hour in sorted(energy):
        price = prices.get(hour)
        if price is None:
            earlier = [(t, p) for t, p in known if t < hour]
            if earlier and hour - earlier[-1][0] <= MAX_PRICE_GAP:
                price = earlier[-1][1]
            else:
                return CostResult(rows, missing_price=hour)
        cost = energy[hour] * price + (fixed(hour) if fixed else 0.0)
        total += cost
        rows.append(CostRow(hour, cost, total))
    return CostResult(rows)
