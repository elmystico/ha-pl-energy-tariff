"""Imports hourly cost statistics for the Energy dashboard, one per configured energy meter.

The Energy dashboard needs a cost statistic for each grid source that is itself a statistic
without an entity (e.g. ``tauron_importer:..._consumption_zone_1``): it cannot multiply such
a source by a price entity. This module builds that statistic: energy of each hour × total
price of the same hour, plus (optionally, on one meter) the fixed charges.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import (
    CONF_COST_FIXED_METER,
    CONF_COST_METERS,
    CONF_COST_SINCE,
    DOMAIN,
)
from .cost import HOUR, CostRow, fixed_per_hour, hourly_costs, hourly_price
from .pricing import TZ, daily_fixed

_LOGGER = logging.getLogger(__name__)

# Hours recomputed on every run, so late corrections of the meter data are picked up.
RECALC = timedelta(hours=48)
CURRENCY = "PLN"


def cost_statistic_id(entry_id: str, meter: str) -> str:
    """``pl_energy_tariff:<entry>_<meter>_cost``; both parts are lowercase slugs."""
    return f"{DOMAIN}:{slugify(entry_id)}_{slugify(meter)}_cost"


def default_since(today: date) -> date:
    return today.replace(day=1)


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc)


def _hour_floor(t: datetime) -> datetime:
    return t.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


class EnergyCostImporter:
    """Keeps one cost statistic per meter in step with the meter statistic."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, coordinator: Any) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        o = entry.options
        self.meters: list[str] = list(o.get(CONF_COST_METERS) or [])
        self.fixed_meter: str | None = o.get(CONF_COST_FIXED_METER) or None
        since = o.get(CONF_COST_SINCE)
        self.since: date = (
            date.fromisoformat(since) if since else default_since(dt_util.now(TZ).date())
        )
        self._lock = asyncio.Lock()
        self._warned: set[str] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.meters)

    def _price_statistic(self) -> str | None:
        return er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.entry.entry_id}_total_price"
        )

    async def _db(self, fn: Callable, *args: Any) -> Any:
        return await get_instance(self.hass).async_add_executor_job(fn, *args)

    async def async_update(self, full: bool = False) -> None:
        """Import cost rows for all meters. ``full`` rebuilds from the start date."""
        if not self.enabled:
            return
        async with self._lock:
            for meter in self.meters:
                try:
                    await self._update_meter(meter, full)
                except Exception:  # noqa: BLE001 – one meter must not stop the others
                    _LOGGER.exception("Tariff %s: cost of %s failed", self.entry.title, meter)

    async def _update_meter(self, meter: str, full: bool) -> None:
        hass = self.hass
        stat_id = cost_statistic_id(self.entry.entry_id, meter)
        since = datetime.combine(self.since, time(0), TZ).astimezone(timezone.utc)
        now = _hour_floor(dt_util.utcnow())

        start = since
        base = await self._sum_before(stat_id, since, timedelta(days=31))
        if not full:
            last = await self._db(get_last_statistics, hass, 1, stat_id, False, {"sum"})
            rows = last.get(stat_id)
            if rows:
                last_start = _utc(rows[0]["start"])
                start = max(since, min(last_start + HOUR, now - RECALC))
        if start > since:
            prev = await self._sum_before(stat_id, start, timedelta(days=7))
            if prev is None:
                start = since  # no row to continue from: rebuild from the start date
            else:
                base = prev
        base = base or 0.0

        energy_rows = await self._db(
            statistics_during_period, hass, start, None, {meter}, "hour",
            {"energy": "kWh"}, {"change"},
        )
        energy = {
            _utc(r["start"]): r["change"]
            for r in energy_rows.get(meter, [])
            if r.get("change") is not None
        }
        if not energy:
            return

        prices = await self._prices(start, max(energy) + HOUR)
        fixed = None
        if meter == self.fixed_meter:
            cfg = self.coordinator.cfg
            fixed = fixed_per_hour(lambda d: daily_fixed(cfg, d)["total"])
        result = hourly_costs(energy, prices, base, fixed)

        if result.missing_price is not None and meter not in self._warned:
            self._warned.add(meter)
            _LOGGER.warning(
                "Tariff %s: no price for %s, cost of %s stops there until the price is known",
                self.entry.title, dt_util.as_local(result.missing_price), meter,
            )
        elif result.missing_price is None:
            self._warned.discard(meter)
        if not result.rows:
            return
        async_add_external_statistics(hass, await self._metadata(meter, stat_id),
                                      [_stat(r) for r in result.rows])

    async def _sum_before(self, stat_id: str, t: datetime, lookback: timedelta) -> float | None:
        """Sum of the last cost row before ``t``: rows before the start date keep their sums."""
        rows = await self._db(
            statistics_during_period, self.hass, t - lookback, t, {stat_id}, "hour", None, {"sum"},
        )
        prev = rows.get(stat_id) or []
        return prev[-1].get("sum") if prev else None

    async def _prices(self, start: datetime, end: datetime) -> dict[datetime, float]:
        """Total price per hour: recorded hourly means, refined by the live price slots."""
        prices: dict[datetime, float] = {}
        if entity_id := self._price_statistic():
            rows = await self._db(
                statistics_during_period, self.hass, start - timedelta(hours=6), end,
                {entity_id}, "hour", None, {"mean"},
            )
            for r in rows.get(entity_id, []):
                if r.get("mean") is not None:
                    prices[_utc(r["start"])] = r["mean"]
        data = self.coordinator.data
        if data and data.series:
            slots = [(s.start, s.end, s.total) for s in data.series]
            hour = _hour_floor(slots[0][0])
            while hour < min(slots[-1][1], end):
                if hour >= start and (p := hourly_price(slots, hour)) is not None:
                    prices[hour] = p
                hour += HOUR
        return prices

    async def _metadata(self, meter: str, stat_id: str) -> dict[str, Any]:
        meta = await self._db(partial(get_metadata, self.hass, statistic_ids={meter}))
        meter_name = (meta.get(meter, (None, {}))[1].get("name")) or meter
        return {
            "mean_type": StatisticMeanType.NONE,
            "has_sum": True,
            "name": f"{self.entry.title} – koszt: {meter_name}",
            "source": DOMAIN,
            "statistic_id": stat_id,
            "unit_class": None,
            "unit_of_measurement": CURRENCY,
        }


def _stat(r: CostRow) -> dict[str, Any]:
    return {"start": r.start, "state": round(r.cost, 6), "sum": round(r.sum, 6)}
