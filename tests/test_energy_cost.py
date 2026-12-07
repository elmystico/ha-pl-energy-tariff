"""Cost statistics for the Energy dashboard, on a real recorder."""

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    async_import_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.pl_energy_tariff.const import DOMAIN
from custom_components.pl_energy_tariff.energy_cost import cost_statistic_id
from tests.test_init import SRC, tge_attrs

UTC = timezone.utc
H = timedelta(hours=1)
METER = "test_meter:zone_1"
PRICE = "sensor.dom_total_price"
T0 = datetime(2026, 11, 30, 23, tzinfo=UTC)   # 1.12 00:00 local


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """The recorder must start before hass (overrides the conftest fixture)."""
    yield


async def _import_meter(hass, kwh: list[float], first: datetime = T0, total: float = 0.0):
    rows, s = [], total
    for i, k in enumerate(kwh):
        s += k
        rows.append({"start": first + i * H, "state": s, "sum": s})
    async_add_external_statistics(hass, {
        "mean_type": StatisticMeanType.NONE, "has_sum": True, "name": "Zone 1",
        "source": "test_meter", "statistic_id": METER, "unit_class": "energy",
        "unit_of_measurement": "kWh"}, rows)
    await async_wait_recording_done(hass)


async def _import_prices(hass, prices: list[float], first: datetime = T0):
    async_import_statistics(hass, {
        "mean_type": StatisticMeanType.ARITHMETIC, "has_sum": False, "name": None,
        "source": "recorder", "statistic_id": PRICE, "unit_class": None,
        "unit_of_measurement": "PLN/kWh"},
        [{"start": first + i * H, "mean": p, "min": p, "max": p} for i, p in enumerate(prices)])
    await async_wait_recording_done(hass)


async def _cost_rows(hass, entry):
    sid = cost_statistic_id(entry.entry_id, METER)
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, T0 - H, None, {sid}, "hour", None, {"sum", "state"})
    return rows.get(sid, [])


@pytest.fixture
async def entry(recorder_mock, hass: HomeAssistant, freezer):
    await hass.config.async_set_time_zone("Europe/Warsaw")
    freezer.move_to("2026-12-03 12:30:00+01:00")
    hass.states.async_set(SRC, "536.09", tge_attrs())
    e = MockConfigEntry(
        domain=DOMAIN, title="Dom",
        data={"operator": "tauron", "group": "G13", "energy_mode": "dynamic"},
        options={"price_entity": SRC, "source_includes_vat": False,
                 "cost_meters": [METER], "cost_since": "2026-12-01"})
    e.add_to_hass(hass)
    await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    return e


async def test_cost_rows_follow_meter_and_price(hass: HomeAssistant, entry):
    await _import_prices(hass, [1.0, 2.0, 4.0])
    await _import_meter(hass, [0.5, 1.0, 0.25])
    imp = entry.runtime_data.energy_cost
    await imp.async_update(full=True)
    await async_wait_recording_done(hass)
    rows = await _cost_rows(hass, entry)
    assert [round(r["sum"], 6) for r in rows] == [0.5, 2.5, 3.5]
    found = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={cost_statistic_id(entry.entry_id, METER)}))
    (_, meta), = found.values()
    assert meta["unit_of_measurement"] == "PLN"
    assert meta["name"] == "Dom – koszt: Zone 1"

    # Late data: two more hours arrive; the hourly run continues the sum.
    await _import_prices(hass, [1.0, 1.0], first=T0 + 3 * H)
    await _import_meter(hass, [1.0, 2.0], first=T0 + 3 * H, total=1.75)
    await imp.async_update()
    await async_wait_recording_done(hass)
    rows = await _cost_rows(hass, entry)
    assert [round(r["sum"], 6) for r in rows] == [0.5, 2.5, 3.5, 4.5, 6.5]


async def test_fixed_charges_on_the_chosen_meter(hass: HomeAssistant, entry):
    hass.config_entries.async_update_entry(entry, options={**entry.options, "cost_fixed_meter": METER})
    await hass.async_block_till_done()
    await _import_prices(hass, [1.0] * 24)
    await _import_meter(hass, [0.0] * 24)
    await entry.runtime_data.energy_cost.async_update(full=True)
    await async_wait_recording_done(hass)
    rows = await _cost_rows(hass, entry)
    daily = hass.states.get("sensor.dom_fixed_daily_cost")
    assert len(rows) == 24
    assert rows[-1]["sum"] == pytest.approx(float(daily.state), abs=1e-3)


async def test_without_meters_nothing_runs(recorder_mock, hass: HomeAssistant):
    e = MockConfigEntry(domain=DOMAIN, title="Dom",
                        data={"operator": "tauron", "group": "G13", "energy_mode": "fixed"}, options={})
    e.add_to_hass(hass)
    await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    assert e.runtime_data.energy_cost.enabled is False
