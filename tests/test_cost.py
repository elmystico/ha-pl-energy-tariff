"""Hourly cost of a delayed meter (pure functions)."""

from datetime import date, datetime, timedelta, timezone

import pytest

from custom_components.pl_energy_tariff.cost import (
    MAX_PRICE_GAP,
    day_hours,
    fixed_per_hour,
    hourly_costs,
    hourly_price,
)

UTC = timezone.utc
H = timedelta(hours=1)
T0 = datetime(2026, 12, 1, 0, tzinfo=UTC)


def test_cost_is_energy_times_price_of_the_same_hour():
    energy = {T0: 1.0, T0 + H: 0.5, T0 + 2 * H: 0.0}
    prices = {T0: 1.2, T0 + H: 4.0, T0 + 2 * H: 9.9}
    r = hourly_costs(energy, prices, base_sum=10.0)
    assert r.missing_price is None
    assert [round(x.cost, 6) for x in r.rows] == [1.2, 2.0, 0.0]
    assert [round(x.sum, 6) for x in r.rows] == [11.2, 13.2, 13.2]


def test_short_price_gap_uses_last_earlier_price():
    energy = {T0: 1.0, T0 + H: 1.0}
    r = hourly_costs(energy, {T0: 2.0})
    assert r.missing_price is None
    assert r.rows[-1].sum == pytest.approx(4.0)


def test_long_price_gap_stops_without_skipping_hours():
    late = T0 + MAX_PRICE_GAP + H
    energy = {T0: 1.0, late: 1.0, late + H: 1.0}
    r = hourly_costs(energy, {T0: 2.0, late + H: 3.0})
    assert r.missing_price == late
    assert len(r.rows) == 1      # the hour after the gap is not priced before the gap is


def test_no_price_at_all():
    r = hourly_costs({T0: 1.0}, {})
    assert r.rows == [] and r.missing_price == T0


@pytest.mark.parametrize(("day", "hours"), [
    (date(2026, 12, 1), 24),
    (date(2026, 3, 29), 23),    # spring forward
    (date(2026, 10, 25), 25),   # fall back
])
def test_day_hours(day, hours):
    assert day_hours(day) == hours


def test_fixed_charges_sum_to_the_daily_amount_on_dst_days():
    per_hour = fixed_per_hour(lambda d: 2.5)
    start = datetime(2026, 10, 24, 22, tzinfo=UTC)   # 25.10 00:00 local (CEST)
    hours = [start + i * H for i in range(25)]
    assert sum(per_hour(h) for h in hours) == pytest.approx(2.5)
    r = hourly_costs({h: 0.0 for h in hours}, {h: 1.0 for h in hours}, fixed=per_hour)
    assert r.rows[-1].sum == pytest.approx(2.5)


def test_hourly_price_from_quarter_hour_slots():
    q = timedelta(minutes=15)
    slots = [(T0 + i * q, T0 + (i + 1) * q, p) for i, p in enumerate([1.0, 2.0, 3.0, 4.0])]
    assert hourly_price(slots, T0) == pytest.approx(2.5)
    assert hourly_price(slots[:3], T0) is None     # hour not fully covered
