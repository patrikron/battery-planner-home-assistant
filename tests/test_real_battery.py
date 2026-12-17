from datetime import timedelta

from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.components.recorder.models import StatisticMetaData, StatisticData
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.battery_planner.const import DOMAIN
from custom_components.battery_planner.coordinator import BatteryPlannerCoordinator
from custom_components.battery_planner.optimizer import without_battery


def test_no_battery_unchanged():
    assert without_battery(1.5, 0.2, 0.4, 0.0, 0.0) == (1.5, 0.2)


def test_discharge_to_house_adds_import():
    # house 1.3 kWh, battery covered 1.1 of it
    assert without_battery(0.2, 0.0, 0.0, 0.0, 1.1) == (1.3, 0.0)


def test_discharge_sold_reduces_export():
    imp, exp = without_battery(0.0, 3.0, 0.0, 0.0, 4.0)
    assert (round(imp, 6), round(exp, 6)) == (1.0, 0.0)


def test_grid_charge_removed_from_import():
    imp, exp = without_battery(6.0, 0.0, 0.0, 5.0, 0.0)
    assert (round(imp, 6), exp) == (1.0, 0.0)


def test_solar_charge_goes_back_to_export():
    # PV 5, house 1, battery took 3, 1 exported
    imp, exp = without_battery(0.0, 1.0, 5.0, 3.0, 0.0)
    assert (imp, round(exp, 6)) == (0.0, 4.0)


def test_net_preserved_mixed_hour():
    imp, exp = without_battery(2.0, 0.5, 1.0, 1.5, 0.7)
    assert abs((imp - exp) - (2.0 - 0.5 - 1.5 + 0.7)) < 1e-9


async def test_history_removes_real_battery(hass):
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=10)
    for eid, per_hour in (("sensor.imp", 0.3), ("sensor.exp", 0.0), ("sensor.bin", 0.0), ("sensor.bout", 1.0)):
        meta = StatisticMetaData(has_mean=False, has_sum=True, name=None, source="recorder",
                                 statistic_id=eid, unit_of_measurement="kWh", mean_type=0, unit_class="energy")
        rows = [StatisticData(start=start + timedelta(hours=i), state=per_hour * (i + 1), sum=per_hour * (i + 1)) for i in range(10)]
        async_import_statistics(hass, meta, rows)
    await async_wait_recording_done(hass)
    entry = MockConfigEntry(domain=DOMAIN, data={
        "grid_import_entity": "sensor.imp", "grid_export_entity": "sensor.exp",
        "battery_energy_in_entity": "sensor.bin", "battery_energy_out_entity": "sensor.bout"})
    entry.add_to_hass(hass)
    c = BatteryPlannerCoordinator(hass, entry)
    hist = await c._history()
    c.async_shutdown_listeners()
    vals = list(hist.values())[1:]
    assert vals and all(abs(v["imp"] - 1.3) < 1e-6 and abs(v["imp_raw"] - 0.3) < 1e-6 for v in vals)
