"""A full battery: the last percent is charged and then held at 100 %."""
from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.battery_planner.const import DOMAIN
from custom_components.battery_planner.control import BATTERY_FIRST, CONTROL_GRID_CHARGE, LOAD_FIRST, Command

from .test_control import P, _calls, _services, _setup

ON_GRID = f"number.{P}_grid_first_stop_discharge_on_grid"


async def _full_setup(hass, soc="99", **options):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", soc)
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "save_cheap": True, "soc_entity": "sensor.soc", "capacity_kwh": 30, "min_soc_pct": 10, **options})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)

    def plan(*rows):
        coord.state["plan"] = [
            {"start": (now_h + timedelta(hours=k)).isoformat(), "price": 1.0, "grid_charge": 0.0, "solar_charge": 0.0,
             "to_load": 0.0, "to_grid": 0.0, "load": 1.0, "soc_end": 29.75, "action": "idle", **r}
            for k, r in enumerate(rows)]

    async def run():
        svc = _services(hass)
        await coord._async_control()
        await hass.async_block_till_done()
        return coord._command, _calls(svc)
    return coord, plan, run


async def test_charges_the_last_percent_and_holds_at_100(hass):
    coord, plan, run = await _full_setup(hass)
    plan({"action": "charge", "grid_charge": 3.0}, {}, {})
    cmd, _ = await run()
    assert cmd.priority == BATTERY_FIRST and cmd.stop_pct == 100

    plan({}, {}, {})                                   # the plan's hour is over at 99 %
    cmd, _ = await run()
    assert cmd.priority == BATTERY_FIRST and cmd.reason == "laddar det sista till 100 %"
    assert cmd.stop_pct == 100 and cmd.charge_kw == 1.0

    hass.states.async_set("sensor.soc", "100")
    await coord._check_fill()                          # the minute check ends it
    await hass.async_block_till_done()
    assert coord._command.priority == LOAD_FIRST and coord._command.hold_stop_pct == 100
    cmd, calls = await run()
    assert cmd.hold_stop_pct == 100 and calls[ON_GRID] == 100
    hass.states.async_set("sensor.soc", "99")          # sinks by itself: the level stays
    coord._full_charge = None
    assert (await run())[0].hold_stop_pct == 100


async def test_no_top_up_without_a_charge_or_when_the_battery_is_used(hass):
    coord, plan, run = await _full_setup(hass)
    plan({}, {}, {})
    assert (await run())[0].hold_stop_pct == 98        # no charge before: 1 % under, as always
    coord._full_charge = dt_util.utcnow()
    plan({"action": "discharge", "to_load": 1.0}, {}, {})
    assert (await run())[0].priority == LOAD_FIRST
    plan({}, {}, {})
    coord._full_charge = dt_util.utcnow() - timedelta(minutes=61)
    assert (await run())[0].priority == LOAD_FIRST     # took too long: hold what there is
    coord._full_charge = dt_util.utcnow()
    hass.states.async_set("sensor.soc", "90")
    assert (await run())[0].priority == LOAD_FIRST     # more than a last percent is not for this


async def test_a_charge_to_a_lower_level_is_not_topped_up(hass):
    coord, plan, run = await _full_setup(hass, soc="97", max_soc_pct=97)
    plan({"action": "charge", "grid_charge": 3.0, "soc_end": 29.0}, {}, {})
    assert (await run())[0].stop_pct == 97
    plan({}, {}, {})
    cmd, _ = await run()
    assert cmd.priority == LOAD_FIRST and cmd.hold_stop_pct == 96


@pytest.mark.parametrize(("soc", "level"), [("100", 100), ("99", 98), ("60", 59)])
async def test_stop_button_holds_a_full_battery_at_100(hass, soc, level):
    coord, _plan, _run = await _full_setup(hass, soc=soc)
    await coord.async_set_manual("stop")
    await hass.async_block_till_done()
    assert coord._manual(Command()).hold_stop_pct == level
