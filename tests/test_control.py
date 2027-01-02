from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.battery_planner.const import DOMAIN
from custom_components.battery_planner.control import (
    BATTERY_FIRST, CONTROL_FULL, CONTROL_GRID_CHARGE, GRID_FIRST, LOAD_FIRST, Command, InverterControl, plan_command,
)

P = "inv"
TIMES = [f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 15, 30, 45)] + ["23:59"]


def _rows(day, spec):
    """spec: list of (grid_charge, to_load, to_grid, load, soc_end) per hour from midnight."""
    base = dt_util.start_of_local_day(day)
    return [{"start": (base + timedelta(hours=h)).isoformat(), "grid_charge": g, "solar_charge": 0.0,
             "to_load": tl, "to_grid": tg, "load": ld, "soc_end": s} for h, (g, tl, tg, ld, s) in enumerate(spec)]


def _cmd(rows, hour, mode, day=None):
    day = day or dt_util.now().date()
    now = dt_util.start_of_local_day(day) + timedelta(hours=hour, minutes=5)
    return plan_command(rows, now, 30.0, 3.0, 100, mode, 6.0, 10.0)


def test_grid_charge_block_rate_and_stop():
    day = dt_util.now().date()
    spec = [(0, 0, 0, 1, 3)] * 2 + [(3.0, 0, 0, 1, 6), (3.0, 0, 0, 1, 9), (0.2, 0, 0, 1, 9.2)] + [(0, 1, 0, 1, 8)] * 19
    rows = _rows(day, spec)
    c = _cmd(rows, 2, CONTROL_GRID_CHARGE)
    assert c.priority == BATTERY_FIRST
    assert (c.start, c.end) == ("02:00", "04:00")   # the 0.2 kWh at 04 is rounding noise
    assert c.charge_pct == 50                        # 3 kW of 6 kW
    assert c.stop_pct == 20                          # 6 of 30 kWh
    c = _cmd(rows, 3, CONTROL_GRID_CHARGE)
    assert (c.start, c.end, c.stop_pct) == ("03:00", "04:00", 30)
    assert _cmd(rows, 4, CONTROL_GRID_CHARGE).priority == LOAD_FIRST


def test_block_stops_at_midnight_and_missing_plan():
    day = dt_util.now().date()
    rows = _rows(day, [(0, 0, 0, 1, 3)] * 22 + [(2.0, 0, 0, 1, 5)] * 2) + \
        _rows(day + timedelta(days=1), [(2.0, 0, 0, 1, 7)] * 3)
    c = _cmd(rows, 22, CONTROL_GRID_CHARGE)
    assert (c.start, c.end) == ("22:00", "23:59")
    assert _cmd([], 3, CONTROL_GRID_CHARGE).reason == "planen saknas"


def test_full_mode_holds_and_sells_grid_charge_mode_does_not():
    day = dt_util.now().date()
    spec = [(0, 0, 0, 1.0, 20)] * 2 + [(0, 1, 4, 1, 15)] + [(0, 1, 0, 1, 14)] + [(0, 0, 0, 0, 14)] * 20
    rows = _rows(day, spec)
    hold = _cmd(rows, 0, CONTROL_FULL)
    assert (hold.priority, hold.discharge_pct, hold.end) == (GRID_FIRST, 0, "02:00")
    sell = _cmd(rows, 2, CONTROL_FULL)
    assert (sell.priority, sell.discharge_pct) == (GRID_FIRST, 50)
    assert _cmd(rows, 3, CONTROL_FULL).priority == LOAD_FIRST      # battery covers the house
    assert _cmd(rows, 5, CONTROL_FULL).priority == LOAD_FIRST      # nothing to do
    assert _cmd(rows, 0, CONTROL_GRID_CHARGE).priority == LOAD_FIRST
    assert _cmd(rows, 2, CONTROL_GRID_CHARGE).priority == LOAD_FIRST


def _inverter(hass, slot1=("on", "02:00", "06:00", "Battery first"), stop_on_grid="10"):
    for n in range(1, 5):
        en, start, end, prio = slot1 if n == 1 else ("off", "00:00", "00:00", "Load first")
        hass.states.async_set(f"switch.{P}_work_mode_slot_{n}_enabled", en)
        hass.states.async_set(f"select.{P}_work_mode_slot_{n}_start", start, {"options": TIMES})
        hass.states.async_set(f"select.{P}_work_mode_slot_{n}_end", end, {"options": TIMES})
        hass.states.async_set(f"select.{P}_work_mode_slot_{n}_priority", prio,
                              {"options": ["Load first", "Battery first", "Grid first"]})
    hass.states.async_set(f"select.{P}_battery_first_grid_charge", "Enabled", {"options": ["Disabled", "Enabled"]})
    hass.states.async_set(f"number.{P}_battery_first_charge_rate", "30")
    hass.states.async_set(f"number.{P}_battery_first_stop_charge", "60")
    hass.states.async_set(f"number.{P}_grid_first_discharge_rate", "0")
    hass.states.async_set(f"number.{P}_grid_first_stop_discharge", "10")
    hass.states.async_set(f"number.{P}_grid_first_stop_discharge_on_grid", stop_on_grid)


def _services(hass):
    return {
        "select": async_mock_service(hass, "select", "select_option"),
        "number": async_mock_service(hass, "number", "set_value"),
        "on": async_mock_service(hass, "switch", "turn_on"),
        "off": async_mock_service(hass, "switch", "turn_off"),
    }


def _calls(svc):
    out = []
    for c in svc["select"]:
        out.append((c.data["entity_id"], c.data["option"]))
    for c in svc["number"]:
        out.append((c.data["entity_id"], c.data["value"]))
    for k in ("on", "off"):
        for c in svc[k]:
            out.append((c.data["entity_id"], k))
    return dict(out)


async def test_writes_only_what_differs(hass):
    _inverter(hass, stop_on_grid="30")
    svc = _services(hass)
    store = {}
    ctl = InverterControl(hass, P, 1, CONTROL_GRID_CHARGE, 10, store)
    written = await ctl.async_apply(Command(BATTERY_FIRST, "02:00", "05:00", charge_pct=30, stop_pct=40))
    calls = _calls(svc)
    assert calls == {
        f"number.{P}_grid_first_stop_discharge_on_grid": 10,   # lowered to the reserve, never raised
        f"number.{P}_battery_first_stop_charge": 40,
        f"select.{P}_work_mode_slot_1_end": "05:00",
    }
    assert len(written) == 3 and store["owned"] is True and ctl.error is None


async def test_load_first_turns_slot_off_and_grid_charge_off(hass):
    _inverter(hass)
    hass.states.async_set(f"switch.{P}_work_mode_slot_2_enabled", "on")
    svc = _services(hass)
    ctl = InverterControl(hass, P, 1, CONTROL_GRID_CHARGE, 10, {})
    await ctl.async_apply(Command(reason="vanlig drift"))
    calls = _calls(svc)
    assert calls == {f"switch.{P}_work_mode_slot_1_enabled": "off",
                     f"select.{P}_battery_first_grid_charge": "Disabled"}
    assert ctl.info()["andra_aktiva_slottar"] == [2]   # left alone in this mode

    # The whole day takes over: other slots off
    svc = _services(hass)
    ctl = InverterControl(hass, P, 1, CONTROL_FULL, 10, {})
    await ctl.async_apply(Command(GRID_FIRST, "15:00", "17:00", discharge_pct=0))
    calls = _calls(svc)
    assert calls[f"switch.{P}_work_mode_slot_2_enabled"] == "off"
    assert calls[f"select.{P}_work_mode_slot_1_priority"] == "Grid first"
    assert calls[f"select.{P}_battery_first_grid_charge"] == "Disabled"


async def test_missing_entity_stops_without_writing(hass):
    svc = _services(hass)
    ctl = InverterControl(hass, P, 1, CONTROL_GRID_CHARGE, 10, {})
    assert await ctl.async_apply(Command(BATTERY_FIRST, "02:00", "05:00", charge_pct=30, stop_pct=40)) == []
    assert "saknas" in ctl.error and _calls(svc) == {}


def _raw(day_offset, values):
    base = dt_util.start_of_local_day() + timedelta(days=day_offset)
    return [{"start": (base + timedelta(hours=h)).isoformat(),
             "end": (base + timedelta(hours=h + 1)).isoformat(), "value": v} for h, v in enumerate(values)]


async def _setup(hass, mode, owned=False):
    prices = [1.0] * 24          # flat: nothing worth doing, so the plan wants Load first
    hass.states.async_set("sensor.price", "1.0", {"raw_today": _raw(0, prices), "raw_tomorrow": _raw(1, prices)})
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hist = {now_h - timedelta(hours=i): {"imp": 1.0, "exp": 0.0, "heat": 0.0, "out": None, "fire": None}
            for i in range(1, 24 * 28)}
    entry = MockConfigEntry(domain=DOMAIN, data={
        "price_entity": "sensor.price", "grid_import_entity": "sensor.imp", "grid_export_entity": "sensor.exp",
        "capacity_kwh": 30, "min_soc_pct": 10, "max_charge_kw": 5, "max_discharge_kw": 5,
        "roundtrip_efficiency_pct": 90, "main_fuse_a": 16, "wear_cost": 0.0, "allow_export": False,
        "control_mode": mode, "inverter_prefix": P, "control_slot": 1,
    })
    entry.add_to_hass(hass)
    _inverter(hass)
    svc = _services(hass)
    store = {"control": {"owned": owned, "log": []}} if owned else None
    with patch("custom_components.battery_planner.coordinator.BatteryPlannerCoordinator._history", return_value=hist), \
            patch("homeassistant.helpers.storage.Store.async_load", return_value=store):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, svc


async def test_shadow_mode_writes_nothing_but_shows_the_command(hass):
    _entry, svc = await _setup(hass, "av")
    assert _calls(svc) == {}
    st = hass.states.get("sensor.batteriplanerare_vaxelriktarlage")
    assert st.state == LOAD_FIRST and st.attributes["skriver"] is False


async def test_shadow_mode_hands_back_its_own_slot(hass):
    _entry, svc = await _setup(hass, "av", owned=True)
    assert _calls(svc) == {f"switch.{P}_work_mode_slot_1_enabled": "off",
                           f"select.{P}_battery_first_grid_charge": "Disabled"}


async def test_control_mode_falls_back_to_load_first(hass):
    entry, svc = await _setup(hass, CONTROL_GRID_CHARGE)
    calls = _calls(svc)
    assert calls[f"switch.{P}_work_mode_slot_1_enabled"] == "off"
    assert calls[f"select.{P}_battery_first_grid_charge"] == "Disabled"
    plan = hass.states.get("sensor.batteriplanerare_plan")
    assert plan.attributes["lage"] == "styr"
    assert plan.attributes["styrning"]["lage"] == CONTROL_GRID_CHARGE


async def test_full_mode_load_first_restores_discharge_rate(hass):
    _inverter(hass)
    svc = _services(hass)
    ctl = InverterControl(hass, P, 1, CONTROL_FULL, 10, {})
    assert ctl.info()["urladdning_pct"] == 0
    await ctl.async_apply(Command(reason="vanlig drift"))
    assert _calls(svc)[f"number.{P}_grid_first_discharge_rate"] == 100


@pytest.mark.parametrize("cmd", [Command(), Command(hold_stop_pct=45), Command(discharge_pct=100)])
async def test_load_first_raises_a_low_charge_rate_last(hass, cmd):
    """At 1 % (left by a wake-up or the fuse guard) the battery never fell asleep."""
    rate = f"number.{P}_battery_first_charge_rate"
    ctl = InverterControl(hass, P, 1, CONTROL_GRID_CHARGE, 10, {})
    for state, expected in (("1", 10), ("9", 10), ("10", None), ("30", None)):
        _inverter(hass)
        hass.states.async_set(rate, state)
        svc = _services(hass)
        await ctl.async_apply(cmd)
        assert _calls(svc).get(rate) == expected
    assert ctl.steps(cmd)[-1][0] == rate           # after grid charge is off

    # Without the entity everything else is still written, and it is no error
    hass.states.async_remove(rate)
    svc = _services(hass)
    await ctl.async_apply(cmd)
    assert ctl.error is None and _calls(svc)[f"select.{P}_battery_first_grid_charge"] == "Disabled"


async def test_low_charge_rate_is_kept_while_charging_and_raised_on_release(hass):
    _inverter(hass)
    rate = f"number.{P}_battery_first_charge_rate"
    ctl = InverterControl(hass, P, 1, CONTROL_GRID_CHARGE, 10, {})
    svc = _services(hass)
    await ctl.async_apply(Command(BATTERY_FIRST, "02:00", "05:00", charge_pct=1, stop_pct=40))
    assert _calls(svc)[rate] == 1
    hass.states.async_set(rate, "1")
    svc = _services(hass)
    await ctl.async_release()
    assert _calls(svc)[rate] == 10


async def test_sleep_hold_sets_on_grid_stop_after_grid_charge_off(hass):
    _inverter(hass)
    svc = _services(hass)
    ctl = InverterControl(hass, P, 1, CONTROL_FULL, 10, {})
    steps = ctl.steps(Command(hold_stop_pct=45))
    ids = [e for e, _v in steps]
    on_grid = f"number.{P}_grid_first_stop_discharge_on_grid"
    assert ids.count(on_grid) == 1                     # not lowered to the reserve first
    assert ids.index(f"select.{P}_battery_first_grid_charge") < ids.index(on_grid)
    await ctl.async_apply(Command(hold_stop_pct=45))
    calls = _calls(svc)
    assert calls[on_grid] == 45
    assert calls[f"select.{P}_battery_first_grid_charge"] == "Disabled"
    assert calls[f"switch.{P}_work_mode_slot_1_enabled"] == "off"

    # The next plain Load first or a charge lowers it back to the reserve before anything else
    hass.states.async_set(on_grid, "45")
    svc = _services(hass)
    await ctl.async_apply(Command(BATTERY_FIRST, "02:00", "05:00", charge_pct=30, stop_pct=60))
    assert _calls(svc)[on_grid] == 10


async def test_coordinator_sleep_hold_keeps_level_for_the_block(hass):
    entry, _svc = await _setup(hass, CONTROL_FULL)
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.config_entries.async_update_entry(entry, options={**entry.data, "sleep_hold": True, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("sensor.soc", "60")
    hold = Command(GRID_FIRST, "17:00", "21:00", discharge_pct=0)
    first = coord._sleep_hold(hold)
    assert first.priority == LOAD_FIRST and first.hold_stop_pct == 59
    hass.states.async_set("sensor.soc", "55")
    later = coord._sleep_hold(Command(GRID_FIRST, "20:00", "21:00", discharge_pct=0))
    assert later.hold_stop_pct == 59                  # same block: the level does not creep down
    short = coord._sleep_hold(Command(GRID_FIRST, "22:00", "23:00", discharge_pct=0))
    assert short.priority == GRID_FIRST               # one hour: not worth sleeping
    coord.state.pop("sleep_hold", None)
    hass.states.async_set("sensor.soc", "11")
    assert coord._sleep_hold(hold).priority == GRID_FIRST   # nothing above the reserve to hold


async def test_manual_stop_and_use_buttons(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    coord = hass.data[DOMAIN][entry.entry_id]
    rate = f"number.{P}_grid_first_discharge_rate"
    hass.states.async_set(rate, "100")
    stop, use = "switch.batteriplanerare_stoppa_batteriet", "switch.batteriplanerare_anvand_batteriet"

    # (the switch services are mocked here, so press the buttons through the coordinator)
    svc = _services(hass)
    await coord.async_set_manual("stop")
    await hass.async_block_till_done()
    assert _calls(svc)[rate] == 0
    assert hass.states.get(stop).state == "on" and hass.states.get(use).state == "off"
    plan = hass.states.get("sensor.batteriplanerare_plan").attributes
    assert plan["styrning"]["for_hand"] == "stop"
    assert plan["plan"][0]["to_load"] == 0          # the plan knows the battery stands still this hour

    # Back to the plan: the rate the stop left behind is set back to 100 %
    hass.states.async_set(rate, "0")
    svc = _services(hass)
    await coord.async_set_manual(None)
    await hass.async_block_till_done()
    assert _calls(svc)[rate] == 100 and coord.manual is None

    # Use, then a planned grid charge ends the override
    hass.states.async_set(rate, "0")
    svc = _services(hass)
    await coord.async_set_manual("use")
    await hass.async_block_till_done()
    assert _calls(svc)[rate] == 100 and coord.manual == "use"
    charge = Command(BATTERY_FIRST, "02:00", "05:00", charge_pct=30, stop_pct=60)
    assert coord._manual(charge) is charge and coord.manual is None


async def test_manual_buttons_do_nothing_in_shadow_mode(hass):
    _entry, svc = await _setup(hass, "av")
    st = hass.states.get("switch.batteriplanerare_stoppa_batteriet")
    assert st.state == "unavailable"
    assert _calls(svc) == {}


def test_manual_hour_stop_and_use():
    from custom_components.battery_planner.optimizer import BatteryParams, manual_hour
    bp = BatteryParams(capacity_kwh=30, min_soc=0.1, max_charge_kw=5, max_discharge_kw=5)
    stop = manual_hour(12.0, 1.5, 0.5, 2.0, 0.0, bp, use=False)
    assert stop.to_load == 0 and stop.soc_end == 12.0 and stop.action == "idle"
    sun = manual_hour(12.0, 1.5, 0.5, 0.0, 1.0, bp, use=False)
    assert sun.solar_charge == 1.0 and sun.soc_end > 12.0      # the sun may still charge it
    use = manual_hour(12.0, 1.5, 0.5, 2.0, 0.0, bp, use=True)
    assert use.to_load == 2.0 and use.soc_end < 12.0 and use.cost < use.cost_without


async def test_plans_again_when_an_inverter_entity_comes_back(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    stop = f"number.{P}_grid_first_stop_discharge"
    hass.states.async_set(stop, "unavailable")
    coord = hass.data[DOMAIN][entry.entry_id]
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert "saknas" in hass.states.get("sensor.batteriplanerare_plan").attributes["styrning"]["fel"]
    hass.states.async_set(stop, "10")     # MQTT is back
    await hass.async_block_till_done()
    assert hass.states.get("sensor.batteriplanerare_plan").attributes["styrning"]["fel"] is None


async def test_manual_stop_uses_the_on_grid_stop_level(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.config_entries.async_update_entry(entry, options={**entry.data, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("sensor.soc", "37")
    hass.states.async_set(f"number.{P}_grid_first_discharge_rate", "100")
    on_grid = f"number.{P}_grid_first_stop_discharge_on_grid"
    svc = _services(hass)
    await coord.async_set_manual("stop")
    await hass.async_block_till_done()
    calls = _calls(svc)
    assert calls[on_grid] == 36                                    # stops 1 % under, inverter can sleep
    assert f"number.{P}_grid_first_discharge_rate" not in calls    # the rate stays at 100 %
    hass.states.async_set("sensor.soc", "36")
    hass.states.async_set(on_grid, "36")
    assert coord._manual(Command()).hold_stop_pct == 36            # fixed while stopped

    # Back to the plan: the stop level goes back to the reserve
    svc = _services(hass)
    await coord.async_set_manual(None)
    await hass.async_block_till_done()
    assert _calls(svc)[on_grid] == 10


async def test_save_cheap_holds_kept_energy_in_every_mode(hass):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.config_entries.async_update_entry(entry, options={**entry.data, "save_cheap": True, "soc_entity": "sensor.soc",
                                                           "capacity_kwh": 30, "min_soc_pct": 10})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("sensor.soc", "60")
    h0 = dt_util.now().replace(minute=0, second=0, microsecond=0)

    def row(k, action, soc, load=1.0):
        return {"start": (h0 + timedelta(hours=k)).isoformat(), "action": action, "soc_end": soc, "load": load}

    coord.state["plan"] = [row(0, "idle", 18), row(1, "idle", 18), row(2, "idle", 18), row(3, "discharge", 15)]
    held = coord._save_hold(Command(reason="ingen nätladdning"))
    assert held.priority == LOAD_FIRST and held.hold_stop_pct == 59
    hass.states.async_set("sensor.soc", "55")
    assert coord._save_hold(Command()).hold_stop_pct == 55        # never above the state of charge (grid charge)
    coord.state["plan"] = [row(0, "discharge", 15), row(1, "idle", 15)]
    assert coord._save_hold(Command()).hold_stop_pct is None      # the plan uses the energy now
    coord.state["plan"] = [row(0, "idle", 18), row(1, "discharge", 15)]
    assert coord._save_hold(Command()).hold_stop_pct is None      # one hour: not worth sleeping
    # A grid charge too small to write, right before a real one: held, not used and bought back
    hass.states.async_set("sensor.soc", "81")
    small = {**row(0, "charge", 25), "grid_charge": 0.26}
    coord.state["plan"] = [small, {**row(1, "charge", 30), "grid_charge": 4.9}]
    assert coord._save_hold(Command(reason="ingen nätladdning")).hold_stop_pct == 80


async def test_hold_that_goes_on_after_a_replan_keeps_its_level(hass):
    """Every replan that moved the end of the block took 1 % off again, so the battery sank a step at a time."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.config_entries.async_update_entry(entry, options={**entry.data, "save_cheap": True, "soc_entity": "sensor.soc",
                                                           "capacity_kwh": 30, "min_soc_pct": 10})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    h0 = dt_util.now().replace(minute=0, second=0, microsecond=0)

    def hold(soc, hours):
        hass.states.async_set("sensor.soc", str(soc))
        coord.state["plan"] = [{"start": (h0 + timedelta(hours=k)).isoformat(), "action": "idle", "soc_end": 28, "load": 1.0}
                               for k in range(hours)]
        return coord._save_hold(Command()).hold_stop_pct

    assert hold(96, 3) == 95      # a new hold: 1 % under
    assert hold(95, 4) == 95      # standing at its level, new end: kept
    assert hold(94, 5) == 94      # the inverter took a little itself: not above the charge, no further 1 %
    assert hold(94, 6) == 94
    assert hold(95, 7) == 94
    assert hold(98, 8) == 97      # charged by the sun: follows up
    coord.state["plan"] = [{"start": h0.isoformat(), "action": "discharge", "soc_end": 25, "load": 1.0}]
    assert coord._save_hold(Command()).hold_stop_pct is None
    assert hold(94, 9) == 93      # the plan used the battery in between: a new hold


async def test_hold_stays_through_hours_with_expected_solar_surplus(hass):
    """An hour the sun was expected to cover let go of the hold, and the battery covered the rest."""
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.config_entries.async_update_entry(entry, options={**entry.data, "save_cheap": True, "soc_entity": "sensor.soc",
                                                           "capacity_kwh": 30, "min_soc_pct": 10})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    h0 = dt_util.now().replace(minute=0, second=0, microsecond=0)
    idle = {"action": "idle", "soc_end": 28, "load": 1.0}
    sun = {"action": "charge", "solar_charge": 0.77, "surplus": 0.83, "soc_end": 28, "load": 0.0}
    full = {"action": "idle", "surplus": 0.83, "soc_end": 30, "load": 0.0}   # the surplus is sold
    use = {"action": "discharge", "to_load": 1.0, "soc_end": 25, "load": 1.0}
    grid = {"action": "charge", "grid_charge": 4.0, "soc_end": 30, "load": 1.0}

    def hold(soc, *rows):
        hass.states.async_set("sensor.soc", str(soc))
        coord.state["plan"] = [{**r, "start": (h0 + timedelta(hours=k)).isoformat()} for k, r in enumerate(rows)]
        return coord._save_hold(Command()).hold_stop_pct

    assert hold(94, idle, sun, idle, idle) == 93      # one hour left before the sun: still held
    assert hold(93, idle, sun, idle, idle) == 93
    assert hold(93, sun, idle, idle) == 93            # the sunny hour itself
    assert coord.state["plan"][0]["held"]
    assert hold(96, sun, idle, idle) == 95            # the sun charged: the level follows up in the block
    assert hold(95, sun, idle, idle) == 95            # and stays there
    assert hold(94, sun, idle, idle) == 94            # but never above the state of charge
    assert hold(94, full, full, idle) == 94
    assert hold(94, sun, use) is None                 # the energy is used after the sun: as before
    assert "held" not in coord.state["plan"][0]
    assert hold(94, idle, sun, use) is None
    assert hold(94, idle, idle, sun, use) == 93
    assert hold(94, sun, grid) == 93                  # not used and bought back
    assert hold(94, sun, sun) is None                 # nothing known after the sun
    assert hold(11, sun, idle, idle) is None          # nothing above the reserve to hold


@pytest.fixture
def _load_history():
    """1 kWh per hour in the house, also after the entry is loaded again."""
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hist = {now_h - timedelta(hours=i): {"imp": 1.0, "exp": 0.0, "heat": 0.0, "out": None, "fire": None}
            for i in range(1, 24 * 28)}
    with patch("custom_components.battery_planner.coordinator.BatteryPlannerCoordinator._history", return_value=hist):
        yield


async def _held_at_97(hass):
    """The plan keeps the battery for later, held with the on-grid stop level 96 %."""
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", "97")
    hass.config_entries.async_update_entry(entry, options={**entry.data, "save_cheap": True, "min_grid_gain_kr": 1000,
                                                           "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord._command.hold_stop_pct == 96
    hass.states.async_set(f"number.{P}_grid_first_stop_discharge_on_grid", "96")
    return coord


async def test_short_zero_state_of_charge_does_not_let_go_of_the_hold(hass, _load_history):
    """The inverter reports 0 % for some seconds when it restarts, and a plan can be made just then."""
    on_grid = f"number.{P}_grid_first_stop_discharge_on_grid"
    coord = await _held_at_97(hass)
    hass.states.async_set("sensor.soc", "0")
    svc = _services(hass)
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert on_grid not in _calls(svc)
    assert coord._command.hold_stop_pct == 96
    assert hass.states.get("sensor.batteriplanerare_plan").attributes["riktig_laddniva"] == 97


async def test_zero_state_of_charge_that_lasts_is_believed(hass, freezer, _load_history):
    coord = await _held_at_97(hass)
    hass.states.async_set("sensor.soc", "0")
    freezer.tick(timedelta(seconds=599))
    assert coord.real_soc_pct() == 97
    freezer.tick(timedelta(seconds=2))
    assert coord.real_soc_pct() == 0


async def test_charge_cheap_button_fills_the_battery(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    coord = hass.data[DOMAIN][entry.entry_id]
    await coord.async_set_manual("charge")
    await hass.async_block_till_done()
    assert hass.states.get("switch.batteriplanerare_ladda_billigt").state == "on"
    plan = hass.states.get("sensor.batteriplanerare_plan").attributes["plan"]
    bp = coord.params
    assert max(r["soc_end"] for r in plan) >= bp.hi - 0.5    # filled in the cheapest hours
    assert plan[-1]["soc_end"] >= bp.hi - 0.5                 # and kept
    assert coord._manual(Command(BATTERY_FIRST, "02:00", "05:00", charge_pct=30)).priority == BATTERY_FIRST
    assert coord.manual == "charge"                           # a planned charge does not end it


async def test_use_wakes_a_sleeping_battery(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.config_entries.async_update_entry(entry, options={**entry.data, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("sensor.soc", "21")
    volt = f"sensor.{P}_battery_voltage"
    hass.states.async_set(volt, "23.1")           # disconnected in standby
    hass.states.async_set(f"number.{P}_grid_first_discharge_rate", "100")
    prio = f"select.{P}_work_mode_slot_1_priority"
    hass.states.async_set(prio, "Load first", {"options": ["Load first", "Battery first", "Grid first"]})
    hass.states.async_set(f"switch.{P}_work_mode_slot_1_enabled", "off")
    hass.states.async_set(f"select.{P}_battery_first_grid_charge", "Disabled", {"options": ["Disabled", "Enabled"]})

    # Asleep: a short Battery first with grid charge (1 %, stop 1 % over) wakes it
    svc = _services(hass)
    await coord.async_set_manual("use")
    await hass.async_block_till_done()
    calls = _calls(svc)
    assert calls[prio] == "Battery first"
    assert calls[f"select.{P}_battery_first_grid_charge"] == "Enabled"
    assert calls[f"number.{P}_battery_first_charge_rate"] == 1
    assert calls[f"number.{P}_battery_first_stop_charge"] == 22
    assert coord.manual == "use"                  # the wake does not end the override

    # Awake: back to Load first, the battery covers the house
    hass.states.async_set(volt, "74.6")
    hass.states.async_set(prio, "Battery first")
    hass.states.async_set(f"switch.{P}_work_mode_slot_1_enabled", "on")
    hass.states.async_set(f"number.{P}_battery_first_charge_rate", "1")
    hass.states.async_set(f"select.{P}_battery_first_grid_charge", "Enabled")
    svc = _services(hass)
    await coord._async_control()
    calls = _calls(svc)
    assert calls[f"switch.{P}_work_mode_slot_1_enabled"] == "off"
    assert calls[f"select.{P}_battery_first_grid_charge"] == "Disabled"
    assert calls[f"number.{P}_battery_first_charge_rate"] == 10   # at 1 % it would never fall asleep again
    assert "wake_until" not in coord.state["control"]

    # Still asleep after the time is up: give up for this press
    hass.states.async_set(volt, "23.1")
    coord.state["control"]["wake_until"] = (dt_util.now() - timedelta(seconds=1)).isoformat()
    assert coord._manual(Command()).priority == LOAD_FIRST
    assert coord.state["control"].get("wake_done") is True

    # At the reserve there is nothing to wake it for
    await coord.async_set_manual("use")
    hass.states.async_set("sensor.soc", "10")
    assert coord._manual(Command()).priority == LOAD_FIRST
    if coord._wake_unsub:
        coord._wake_unsub()


async def test_wakes_the_battery_when_a_hold_ends(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.config_entries.async_update_entry(entry, options={**entry.data, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("sensor.soc", "40")
    hass.states.async_set(f"number.{P}_grid_first_discharge_rate", "100")
    prio = f"select.{P}_work_mode_slot_1_priority"
    hass.states.async_set(prio, "Load first", {"options": ["Load first", "Battery first", "Grid first"]})
    hass.states.async_set(f"switch.{P}_work_mode_slot_1_enabled", "off")
    hass.states.async_set(f"select.{P}_battery_first_grid_charge", "Disabled", {"options": ["Disabled", "Enabled"]})

    await coord.async_set_manual("stop")           # held at 39 %
    await hass.async_block_till_done()
    assert coord.state["control"]["held"] is True
    hass.states.async_set(f"sensor.{P}_battery_voltage", "23.1")   # fell asleep

    # The hold ends while the plan wants the battery to cover the house: wake it
    start = dt_util.now().replace(minute=0, second=0, microsecond=0)
    coord.state["plan"] = [{"start": start.isoformat(), "grid_charge": 0.0, "solar_charge": 0.0,
                            "to_load": 1.2, "to_grid": 0.0, "load": 1.2, "soc_end": 10.0, "action": "discharge"}]
    svc = _services(hass)
    coord.state["control"]["manual"] = None        # (a refresh would plan again over this plan)
    await coord._async_control()
    assert _calls(svc)[prio] == "Battery first"

    # Awake: Load first, nothing more to wake
    hass.states.async_set(f"sensor.{P}_battery_voltage", "74.6")
    await coord._async_control()
    assert coord._command.priority == LOAD_FIRST and "wake_after_hold" not in coord.state["control"]

    # A hold that ends while the plan keeps the battery idle does not wake it
    coord.state["control"]["held"] = True
    hass.states.async_set(f"sensor.{P}_battery_voltage", "23.1")
    coord.state["plan"][0]["to_load"] = 0.0
    await coord._async_control()
    assert coord._command.priority == LOAD_FIRST
    if coord._wake_unsub:
        coord._wake_unsub()


async def test_car_target_field_and_charging_outside_the_plan(hass):
    entry, _svc = await _setup(hass, "av")
    hass.states.async_set("sensor.car_soc", "60")
    hass.states.async_set("sensor.car_target", "100")
    hass.states.async_set("binary_sensor.car_plug", "unknown")      # often unknown in practice
    hass.states.async_set("sensor.car_e", "100.0")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "car_soc_entity": "sensor.car_soc", "car_target_entity": "sensor.car_target",
        "car_plug_entity": "binary_sensor.car_plug", "car_energy_entity": "sensor.car_e", "car_target_pct": 70})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hist = {now_h - timedelta(hours=i): {"imp": 1.0, "exp": 0.0, "heat": 0.0, "out": None, "fire": None}
            for i in range(1, 24 * 28)}
    hist_patch = patch("custom_components.battery_planner.coordinator.BatteryPlannerCoordinator._history",
                       return_value=hist)
    with hist_patch:
        await coord.async_refresh()
    car = hass.states.get("sensor.batteriplanerare_plan").attributes["elbil"]
    assert car["mal"] == 70 and car["inkopplad"] is False and car["planerat_kwh"] == 0

    # The charger starts (another app chose this hour): plan again with the car as load
    with patch.object(coord, "async_request_refresh") as refresh:
        hass.states.async_set("sensor.car_e", "100.3")
        await hass.async_block_till_done()
    assert refresh.called
    with hist_patch:
        await coord.async_refresh()
    car = hass.states.get("sensor.batteriplanerare_plan").attributes["elbil"]
    assert car["inkopplad"] is True and car["laddar_nu_kw"] > 0
    assert car["perioder"] and dt_util.parse_datetime(car["perioder"][0]["start"]) == now_h
    assert car["behov_kwh"] == round(10 / 100 * 77.4 / 0.9, 1)


async def test_charges_the_battery_while_the_car_pauses(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.car_e", "100.0")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "soc_entity": "sensor.soc", "car_energy_entity": "sensor.car_e",
        "phase_current_entities": ["sensor.l1", "sensor.l2", "sensor.l3"]})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("sensor.soc", "40")
    hass.states.async_set(f"sensor.{P}_battery_voltage", "74.6")
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    row = {"grid_charge": 0.0, "solar_charge": 0.0, "to_load": 0.0, "to_grid": 0.0, "load": 1.0,
           "soc_end": 12.0, "action": "idle"}
    coord.state["plan"] = [{**row, "start": now_h.isoformat(), "price": 1.0},
                           {**row, "start": (now_h + timedelta(hours=1)).isoformat(), "price": 1.5, "grid_charge": 6.0},
                           {**row, "start": (now_h + timedelta(hours=2)).isoformat(), "price": 0.5, "grid_charge": 3.0}]
    coord._car_info = {"perioder": [{"start": now_h.isoformat(), "end": (now_h + timedelta(hours=1)).isoformat(), "kwh": 8.0}]}
    coord.guard.room_kw = 7.0

    # The plan gave the car this hour but it stands still: the battery takes the room
    cmd = coord._fill_while_car_pauses(Command())
    assert cmd.priority == BATTERY_FIRST and cmd.reason == "laddar medan bilen pausar"
    assert cmd.stop_pct == 60          # 40 % + the 6 kWh bought later at a higher price (not the cheaper 3)
    assert cmd.charge_kw == 5.0        # the battery's max charge, under the room minus the margin

    # Too little room, the battery asleep, or the car charging: nothing
    coord.guard.room_kw = 1.2
    assert coord._fill_while_car_pauses(Command()).priority == LOAD_FIRST
    coord.guard.room_kw = 7.0
    hass.states.async_set(f"sensor.{P}_battery_voltage", "23.5")
    assert coord._fill_while_car_pauses(Command()).priority == LOAD_FIRST
    hass.states.async_set(f"sensor.{P}_battery_voltage", "74.6")
    hass.states.async_set("sensor.car_e", "100.4")
    await hass.async_block_till_done()
    assert coord._fill_while_car_pauses(Command()).priority == LOAD_FIRST


async def test_charges_ahead_while_the_phases_have_room(hass):
    from homeassistant.helpers import entity_registry as er
    entry, svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", "30")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "capacity_kwh": 30, "min_soc_pct": 10, "max_charge_kw": 10, "charge_full_kw": 14.5,
        "roundtrip_efficiency_pct": 100, "soc_entity": "sensor.soc",
        "phase_current_entities": ["sensor.l1", "sensor.l2", "sensor.l3"]})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    svc = _services(hass)
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)

    def row(k, price, grid, to_load=0.0, soc_end=12.0):
        return {"start": (now_h + timedelta(hours=k)).isoformat(), "price": price, "grid_charge": grid,
                "solar_charge": 0.0, "to_load": to_load, "to_grid": 0.0, "load": 1.0, "soc_end": soc_end,
                "action": "charge" if grid else "idle"}

    # Now 1.37: the hours at 1.27 and 1.17 are within 20 öre, 1.10 is not, and after a discharge nothing counts
    coord.state["plan"] = [row(0, 1.37, 3.0), row(1, 1.27, 6.0, soc_end=18), row(2, 1.17, 3.0, soc_end=21),
                           row(3, 1.10, 3.0, soc_end=24), row(4, 2.5, 0.0, to_load=5.0, soc_end=19),
                           row(5, 1.9, 3.0, soc_end=22)]
    coord.guard.room_kw = 7.0
    await coord._async_control()
    await hass.async_block_till_done()
    cmd = coord._command
    assert cmd.priority == BATTERY_FIRST and cmd.charge_kw == 10 and cmd.plan_kw == 3.0
    assert cmd.stop_pct == 70                   # the hour's 40 % + 9 of 30 kWh
    rate = f"number.{P}_battery_first_charge_rate"
    assert _calls(svc)[rate] == 48              # 7 kW of 14.5: the room from the start, not 10 kW
    assert coord.charge_request()["kw"] == 3.0
    assert coord._guard_summary()["begransar"] is False    # the plan's 3 kW fits

    # The phase balancer holds a heater back: only the plan's power, until the heater is let go
    pb = MockConfigEntry(domain="phase_balancer", data={})
    pb.add_to_hass(hass)
    held = er.async_get(hass).async_get_or_create("binary_sensor", "phase_balancer", "x_begransad", config_entry=pb)
    hass.states.async_set(held.entity_id, "on", {"lastbalanserad": True})
    assert coord._charge_pct(cmd) == 20         # 3 of 14.5 kW
    hass.states.async_set(held.entity_id, "off", {"lastbalanserad": False})
    assert coord._charge_pct(cmd) == 48

    # A grid service has just turned on: leave room for the car to start
    hass.states.async_set("binary_sensor.reward", "on")
    real = coord._opt
    with patch.object(coord, "_opt", side_effect=lambda k: "binary_sensor.reward" if k == "grid_reward_entity" else real(k)):
        assert coord._charge_pct(cmd) == 20
        with patch("custom_components.battery_planner.coordinator.dt_util.utcnow",
                   return_value=dt_util.utcnow() + timedelta(minutes=4)):
            assert coord._charge_pct(cmd) == 48

    # Off with 0
    plain = Command(BATTERY_FIRST, "00:00", "01:00", charge_pct=21, stop_pct=40, charge_kw=3.0, reason="laddar")
    assert coord._charge_ahead(plain).plan_kw == 3.0
    hass.config_entries.async_update_entry(entry, options={**entry.options, "charge_ahead_kr": 0})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    coord.guard.room_kw = 7.0
    assert coord._charge_ahead(plain) == plain


async def test_starts_before_and_goes_on_after_the_planned_charge(hass):
    entry, svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", "30")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "capacity_kwh": 30, "min_soc_pct": 10, "max_charge_kw": 10, "charge_full_kw": 14.5,
        "roundtrip_efficiency_pct": 100, "wear_cost": 0.15, "soc_entity": "sensor.soc",
        "phase_current_entities": ["sensor.l1", "sensor.l2", "sensor.l3"]})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    _services(hass)
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)

    def row(k, price, grid=0.0, to_load=0.0, soc_end=9.0):
        return {"start": (now_h + timedelta(hours=k)).isoformat(), "price": price, "grid_charge": grid,
                "solar_charge": 0.0, "to_load": to_load, "to_grid": 0.0, "load": 1.0, "soc_end": soc_end,
                "action": "charge" if grid else "idle"}

    async def command(plan, room=5.0):
        coord.state["plan"] = plan
        coord.guard.room_kw = room
        await coord._async_control()
        await hass.async_block_till_done()
        return coord._command

    night = [row(0, 1.45), row(1, 1.35, 6.0, soc_end=15), row(2, 1.20, 6.0, soc_end=21), row(3, 2.6, to_load=3.0)]
    # Too little room to start
    assert (await command(night, room=0.5)).priority == LOAD_FIRST
    # 10 öre dearer than the next hour: start now, but only with what that hour would buy (1.20 is too far off)
    cmd = await command(night)
    assert cmd.priority == BATTERY_FIRST and cmd.reason.startswith("börjar ladda tidigare")
    assert cmd.stop_pct == 50 and cmd.charge_kw == 10 and cmd.plan_kw == 0.0
    # Once it runs, a full phase only lowers the rate
    assert (await command(night, room=0.2)).priority == BATTERY_FIRST
    # More than 20 öre dearer, or the charge is too far away: wait
    assert (await command([row(0, 1.70), *night[1:]])).priority == LOAD_FIRST
    far = [row(0, 1.45), *(row(k, 1.5) for k in range(1, 5)), row(5, 1.35, 6.0, soc_end=15)]
    assert (await command(far)).priority == LOAD_FIRST
    # The plan uses the battery first: that energy cannot be bought ahead
    assert (await command([row(0, 1.45), row(1, 1.4, to_load=2.0), row(2, 1.35, 6.0)])).priority == LOAD_FIRST

    # The planned charge: remembers how full and at what price
    coord.state.pop("charge_goal", None)
    await command([row(0, 1.30, 9.0, soc_end=18), row(1, 2.6, to_load=3.0)])
    assert coord.state["charge_goal"]["pct"] == 60 and coord.state["charge_goal"]["price"] == 1.30
    # Its hours are over and the battery only got to 45 %: go on when it is not much dearer
    hass.states.async_set("sensor.soc", "45")
    cmd = await command([row(0, 1.45), row(1, 2.6, to_load=3.0)])
    assert cmd.priority == BATTERY_FIRST and cmd.reason.startswith("laddar vidare") and cmd.stop_pct == 60
    assert (await command([row(0, 1.55), row(1, 2.6, to_load=3.0)])).priority == LOAD_FIRST   # too dear
    assert (await command([row(0, 1.45), row(1, 1.55, to_load=3.0)])).priority == LOAD_FIRST  # no dearer hour to use it in
    # The minute check starts it again without a new plan, and stops when the level is reached
    coord.state["plan"] = [row(0, 1.45), row(1, 2.6, to_load=3.0)]
    coord.guard.room_kw = 5.0
    await coord._check_fill()
    assert coord._command.reason.startswith("laddar vidare")
    hass.states.async_set("sensor.soc", "60")
    coord.guard.room_kw = 5.0
    await coord._check_fill()
    assert coord._command.priority == LOAD_FIRST
    # The plan uses the battery: the old level is forgotten
    hass.states.async_set("sensor.soc", "45")
    await command([row(0, 2.6, to_load=3.0), row(1, 2.7, to_load=3.0)])
    assert "charge_goal" not in coord.state


async def test_hold_after_charging_while_the_car_pauses_uses_the_new_level(hass):
    """The battery charged in the car's room during a hold: the next hold keeps that energy too."""
    entry, svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.car_e", "100.0")
    hass.states.async_set("sensor.soc", "60")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "save_cheap": True, "capacity_kwh": 30, "min_soc_pct": 10, "soc_entity": "sensor.soc",
        "car_energy_entity": "sensor.car_e", "phase_current_entities": ["sensor.l1", "sensor.l2", "sensor.l3"]})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    svc = _services(hass)
    hass.states.async_set(f"sensor.{P}_battery_voltage", "74.6")
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    row = {"grid_charge": 0.0, "solar_charge": 0.0, "to_load": 0.0, "to_grid": 0.0, "load": 1.0,
           "soc_end": 18.0, "action": "idle"}
    coord.state["plan"] = [{**row, "start": now_h.isoformat(), "price": 1.0},
                           {**row, "start": (now_h + timedelta(hours=1)).isoformat(), "price": 1.0},
                           {**row, "start": (now_h + timedelta(hours=2)).isoformat(), "price": 1.5,
                            "action": "charge", "grid_charge": 6.0}]
    coord._car_info = {"perioder": [{"start": now_h.isoformat(), "end": (now_h + timedelta(hours=1)).isoformat(),
                                     "kwh": 8.0}]}
    on_grid = f"number.{P}_grid_first_stop_discharge_on_grid"

    coord.guard.room_kw = 0.5                       # no room yet: hold at 60 - 1
    await coord._async_control()
    assert coord._command.hold_stop_pct == 59
    coord.guard.room_kw = 7.0                       # the car pauses: the battery takes the room
    await coord._async_control()
    assert coord._command.reason == "laddar medan bilen pausar"
    hass.states.async_set("sensor.soc", "63")
    coord.guard.room_kw = 0.5                       # the car is back, same block as before
    await coord._async_control()
    await hass.async_block_till_done()
    assert coord._command.hold_stop_pct == 62
    assert _calls(svc)[on_grid] == 62
    hass.states.async_set("sensor.soc", "62")
    await coord._async_control()
    assert coord._command.hold_stop_pct == 62       # still fixed for the block


async def test_keeps_the_last_state_of_charge_while_the_battery_sleeps(hass):
    """In deep sleep the state of charge is unknown, but it does not change: keep the last one."""
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.config_entries.async_update_entry(entry, options={**entry.data, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("sensor.soc", "81")
    assert coord.real_soc_pct() == 81 and coord.real_soc_since() is None
    hass.states.async_set("sensor.soc", "unknown")
    assert coord.real_soc_pct() == 81
    assert coord.real_soc_since() is not None
    assert abs(coord.real_soc_kwh() - 0.81 * 30) < 1e-9
    await coord.async_refresh()
    assert coord.data["real_soc_pct"] == 81
    coord.state["last_soc"]["t"] = (dt_util.now() - timedelta(hours=25)).isoformat()
    assert coord.real_soc_pct() is None       # too old to trust


async def test_virtual_battery_follows_the_real_one_in_control_mode(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.config_entries.async_update_entry(entry, options={**entry.data, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    coord.state["stock"] = {"kwh": 10.0, "value": 20.0}    # 2 kr/kWh
    hass.states.async_set("sensor.soc", "50")
    await coord.async_refresh()
    assert coord.state["soc"] == 15.0
    assert coord.state["stock"]["kwh"] == 12.0 and abs(coord.state["stock"]["value"] - 24.0) < 1e-9


async def _reward_setup(hass):
    """Control mode with a full battery, prices that fall, and a car on the charger."""
    entry, svc = await _setup(hass, CONTROL_GRID_CHARGE)
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hist = {now_h - timedelta(hours=i): {"imp": 1.0, "exp": 0.0, "heat": 0.0, "out": None, "fire": None}
            for i in range(1, 24 * 28)}
    hass.states.async_set("sensor.soc", "60")
    hass.states.async_set("sensor.car_e", "100.0")
    hass.states.async_set("binary_sensor.reward", "off")
    hass.states.async_set(f"sensor.{P}_battery_voltage", "74.6")
    hass.states.async_set(f"number.{P}_grid_first_discharge_rate", "100")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "soc_entity": "sensor.soc", "car_energy_entity": "sensor.car_e",
        "grid_reward_entity": "binary_sensor.reward"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]

    async def history():
        return hist
    coord._history = history
    await coord.async_refresh()
    for s in svc.values():
        s.clear()
    return coord, svc


async def test_battery_rests_while_a_grid_reward_charges_the_car(hass):
    coord, svc = await _reward_setup(hass)
    rate = f"number.{P}_grid_first_discharge_rate"

    # The session alone is not enough: it may have paused the car (shortage), then the battery is used
    hass.states.async_set("binary_sensor.reward", "on")
    await hass.async_block_till_done()
    assert not coord._resting and rate not in _calls(svc)

    hass.states.async_set("sensor.car_e", "100.3")
    await hass.async_block_till_done()
    assert coord._resting and _calls(svc)[rate] == 0
    assert coord._command.reason == "vilar medan Grid Rewards laddar bilen"
    assert coord.state["control"]["paused"]
    hass.states.async_set(rate, "0")

    # The plan keeps the battery this hour, and that is not mistaken for "Spara billig el"
    await coord.async_refresh()
    first = coord.state["plan"][0]
    assert first["reward_rest"] and first["to_load"] == 0 and first["soc_end"] == 18.0
    assert len(coord.state["plan"]) == len({r["start"] for r in coord.state["plan"]})
    assert any(r["to_load"] > 0.05 for r in coord.state["plan"][1:])
    assert coord._command.priority == LOAD_FIRST and coord._command.discharge_pct == 0

    # The session ends: the rate goes back at once, without a wake-up (its power is silent because we stopped it)
    for s in svc.values():
        s.clear()
    old = dt_util.utcnow() - timedelta(minutes=10)
    hass.states.async_set(f"sensor.{P}_battery_power", "0", timestamp=old.timestamp())
    hass.states.async_set("binary_sensor.reward", "off")
    await hass.async_block_till_done()
    assert not coord._resting and _calls(svc)[rate] == 100
    assert not coord._battery_asleep()


async def test_grid_reward_goes_before_use_but_not_stop(hass):
    coord, svc = await _reward_setup(hass)
    hass.states.async_set("binary_sensor.reward", "on")
    hass.states.async_set("sensor.car_e", "100.3")
    await hass.async_block_till_done()
    assert coord._resting

    await coord.async_set_manual("use")
    assert coord._command.discharge_pct == 0 and coord.manual == "use"
    assert coord.state["plan"][0]["reward_rest"]
    assert coord._rest(Command(BATTERY_FIRST, charge_pct=30)).priority == LOAD_FIRST   # the car goes first
    held = coord._rest(Command(hold_stop_pct=59, reason="sparar"))
    assert held.hold_stop_pct == 59 and held.discharge_pct == 0                # still above the stop level
    assert coord._rest(Command(hold_stop_pct=60)).discharge_pct is None        # already down at it
    assert coord._rest(Command(GRID_FIRST, discharge_pct=50)).priority == LOAD_FIRST   # no selling

    hass.states.async_set("binary_sensor.reward", "off")
    await hass.async_block_till_done()
    assert coord.manual == "use" and coord._command.discharge_pct == 100       # the button continues

    hass.states.async_set("binary_sensor.reward", "on")
    await hass.async_block_till_done()
    await coord.async_set_manual("stop")
    assert coord._command.hold_stop_pct == 59 and "för hand" in coord._command.reason


async def test_battery_is_used_again_when_the_car_stops_during_the_session(hass):
    coord, _svc = await _reward_setup(hass)
    hass.states.async_set("binary_sensor.reward", "on")
    hass.states.async_set("sensor.car_e", "100.3")
    await hass.async_block_till_done()
    now = dt_util.utcnow()
    # A meter that reports every second: silent for two minutes means the car stopped
    coord._car_samples = [(now - timedelta(seconds=240 - k), 100 + k * 0.002) for k in range(120)]
    assert coord._car_charging_kw() > 0 and not coord._reward_charging()
    await coord._check_fill()
    assert not coord._resting
    # A slow meter (every 2 min) is given longer
    coord._car_samples = [(now - timedelta(seconds=120 * k), 100 - k * 0.2) for k in (3, 2, 1)]
    assert coord._reward_charging()


async def _waiting_setup(hass, **extra):
    """As _reward_setup(), with a plan that charges the battery from the grid now."""
    coord, svc = await _reward_setup(hass)
    entry = coord.entry
    hass.states.async_set("sensor.reason", "unknown")
    hass.config_entries.async_update_entry(entry, options={**entry.options, **extra})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    charge = Command(BATTERY_FIRST, "00:00", "23:59", charge_pct=30, stop_pct=90, charge_kw=3.0, reason="laddar")
    coord._make_command = lambda plan_ok: charge

    async def no_refresh():
        return None
    coord.async_request_refresh = no_refresh
    await coord._async_control()
    assert coord._command.priority == BATTERY_FIRST and not coord.waiting_for_car
    for s in svc.values():
        s.clear()
    return coord, svc


def _later(minutes):
    return patch("custom_components.battery_planner.coordinator.dt_util.utcnow",
                 return_value=dt_util.utcnow() + timedelta(minutes=minutes))


async def test_grid_charge_waits_while_a_grid_reward_wants_the_car(hass):
    coord, svc = await _waiting_setup(hass)
    # Waits at once, before the car has started
    hass.states.async_set("binary_sensor.reward", "on")
    await hass.async_block_till_done()
    assert coord.waiting_for_car and coord._command.priority == LOAD_FIRST
    assert coord._command.discharge_pct == 0 and "väntar med nätladdningen" in coord._command.reason
    assert _calls(svc)[f"select.{P}_battery_first_grid_charge"] == "Disabled"
    assert coord._planned_grid_kw(dt_util.now()) == 0
    # Without a reason the wait is short when the car does not start
    with _later(4):
        await coord._check_fill()
        assert not coord.waiting_for_car and coord._command.priority == BATTERY_FIRST
    # It starts after all: wait until the session ends, then go on at once
    hass.states.async_set("sensor.car_e", "100.3")
    await hass.async_block_till_done()
    assert coord.waiting_for_car and coord._command.priority == LOAD_FIRST
    hass.states.async_set("binary_sensor.reward", "off")
    await hass.async_block_till_done()
    assert not coord.waiting_for_car and coord._command.priority == BATTERY_FIRST


async def test_grid_charge_waits_for_excess_but_not_shortage(hass):
    coord, _svc = await _waiting_setup(hass, grid_reward_reason_entity="sensor.reason")
    hass.states.async_set("sensor.reason", "shortage")
    hass.states.async_set("binary_sensor.reward", "on")
    await hass.async_block_till_done()
    assert not coord.waiting_for_car and coord._command.priority == BATTERY_FIRST
    # The reason can change within one session
    hass.states.async_set("sensor.reason", "excess")
    await hass.async_block_till_done()
    assert coord.waiting_for_car and coord._command.priority == LOAD_FIRST
    with _later(9):
        assert coord._reward_wants_car()
    with _later(11):                    # the car never came: the battery is not blocked
        assert not coord._reward_wants_car()
    hass.states.async_set("sensor.reason", "shortage")
    await hass.async_block_till_done()
    assert not coord.waiting_for_car and coord._command.priority == BATTERY_FIRST


async def test_no_wait_when_the_car_is_unplugged(hass):
    hass.states.async_set("binary_sensor.plug", "off")
    coord, _svc = await _waiting_setup(hass, car_plug_entity="binary_sensor.plug")
    hass.states.async_set("binary_sensor.reward", "on")
    await hass.async_block_till_done()
    assert not coord.waiting_for_car and coord._command.priority == BATTERY_FIRST


async def test_grid_reward_writes_nothing_in_shadow_mode(hass):
    entry, svc = await _setup(hass, "av")
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.config_entries.async_update_entry(entry, options={**entry.data, "grid_reward_entity": "binary_sensor.reward"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("binary_sensor.reward", "on")
    await hass.async_block_till_done()
    assert not coord._resting and not _calls(svc)


async def test_a_charge_that_began_is_finished_under_the_limit(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", "30")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "capacity_kwh": 30, "min_soc_pct": 10, "max_charge_kw": 5, "wear_cost": 0.15,
        "save_cheap": True, "min_grid_gain_kr": 8, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    _services(hass)

    async def plan(soc):
        hass.states.async_set("sensor.soc", str(soc))
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert coord.last_update_success
        return coord.data["grid_gain"]

    # About 1 kr, slowly rising so that now is always cheapest
    rising = [1.0 + 0.002 * h for h in range(48)]
    hass.states.async_set("sensor.price", "1.0", {"raw_today": _raw(0, rising[:24]), "raw_tomorrow": _raw(1, rising[24:])})
    # 2 kr on a normal day: filling the battery is worth it, the last 4 kWh alone are not
    with patch.object(type(coord), "_typical_price", return_value=2.0):
        gain = await plan(86)
        assert gain["hoppad"] and not gain["laddar_klart"] and coord._command.priority == LOAD_FIRST
        # The details box shows the charge that was left out, and its items add up
        alt = coord.data["saving_parts"]["om_natladdat"]
        assert alt["vinst"] == gain["vinst"] and alt["grans"] == 8 and alt["laddar"]
        items = (alt["till_huset_kr"] + alt["salt_kr"] - alt["natladdning_kr"] - alt["sol_kr"] - alt["slitage_kr"]
                 - alt["egenforbrukning_kr"] + alt["lager_kr"])
        assert abs(items - alt["besparing_kr"]) < 0.05
        assert (await plan(30))["vinst"] > 8
        assert coord.data["saving_parts"]["om_natladdat"] is None
        assert coord._command.priority == BATTERY_FIRST and 1.0 <= coord.state["grid_run"]["price"] < 1.1
        gain = await plan(86)
        assert 0 < gain["vinst"] < 8 and gain["laddar_klart"] and not gain["hoppad"]
        assert coord._command.priority == BATTERY_FIRST
        # Full: the charge is over, and a small top-up later must pass the limit again
        await plan(100)
        assert "grid_run" not in coord.state
        assert (await plan(86))["hoppad"] and coord._command.priority == LOAD_FIRST

        # Too dear compared with what the plan was willing to pay, or a raised limit: stops
        await plan(30)
        coord.state["grid_run"]["price"] = 0.7
        assert (await plan(86))["hoppad"]
        await plan(30)
        coord.state["grid_run"]["limit"] = 5
        assert (await plan(86))["hoppad"]


async def test_goes_on_after_the_plan_when_the_energy_is_saved_for_a_dearer_day(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", "86")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "capacity_kwh": 30, "min_soc_pct": 10, "wear_cost": 0.15, "save_cheap": True,
        "soc_entity": "sensor.soc", "phase_current_entities": ["sensor.l1", "sensor.l2", "sensor.l3"]})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    now = dt_util.now()
    now_h = now.replace(minute=0, second=0, microsecond=0)
    coord.state["plan"] = [{"start": (now_h + timedelta(hours=k)).isoformat(), "price": 0.93, "grid_charge": 0.0,
                            "to_load": 0.0, "to_grid": 0.0, "soc_end": 25.75} for k in range(12)]
    coord.state["charge_goal"] = {"pct": 100, "price": 0.95, "t": now.isoformat()}
    coord.guard.room_kw = 5.0
    with patch.object(type(coord), "_typical_price", return_value=1.0):
        assert coord._charge_around_plan(Command()).priority == LOAD_FIRST   # not worth more another day
    with patch.object(type(coord), "_typical_price", return_value=2.0):
        cmd = coord._charge_around_plan(Command())
        assert cmd.priority == BATTERY_FIRST and cmd.stop_pct == 100 and cmd.reason.startswith("laddar vidare")


async def test_charge_cheap_goes_before_the_limit(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", "86")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "capacity_kwh": 30, "min_soc_pct": 10, "wear_cost": 0.15,
        "min_grid_gain_kr": 50, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    _services(hass)

    async def bought():
        await coord.async_refresh()
        await hass.async_block_till_done()
        return sum(r["grid_charge"] for r in coord.state["plan"])

    assert await bought() < 0.05
    coord.state["control"]["manual"] = "charge"
    assert await bought() > 3.5
    coord.state["control"]["manual"] = None
    assert await bought() < 0.05            # the button is off: the limit counts again


async def test_shows_the_charge_that_was_left_out_beside_a_larger_one(hass):
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", "25")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "capacity_kwh": 12, "min_soc_pct": 25, "max_charge_kw": 10, "main_fuse_a": 25, "wear_cost": 0.15, "wake_gain_kr": 0,
        "min_grid_gain_kr": 8, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    # Cheap now, one dear hour, cheap again and then dear for the rest of the time
    h0 = dt_util.now().hour
    prices = [1.0 if k - h0 in (0, 1, 3, 4) else 2.7 if k - h0 == 2 else 3.0 for k in range(48)]
    hass.states.async_set("sensor.price", "1.0", {"raw_today": _raw(0, prices[:24]), "raw_tomorrow": _raw(1, prices[24:])})
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hist = {now_h - timedelta(hours=i): {"imp": 1.0, "exp": 0.0, "heat": 0.0, "out": None, "fire": None}
            for i in range(1, 24 * 28)}
    with patch.object(type(coord), "_history", return_value=hist):
        await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.last_update_success
    gain = hass.states.get("sensor.batteriplanerare_plan").attributes["natladdning_vinst"]
    (left,) = gain["hoppade_laddningar"]
    assert now_h <= dt_util.parse_datetime(left["start"]) < dt_util.parse_datetime(left["end"]) <= now_h + timedelta(hours=2)
    assert 0 < left["vinst"] < 8 < gain["vinst"] and not gain["hoppad"]
    assert coord._command.priority == LOAD_FIRST


@pytest.mark.parametrize(("save_cheap", "joins"), [(True, True), (False, False)])
async def test_two_small_charges_become_one_only_when_the_battery_can_be_held(hass, save_cheap, joins):
    from custom_components.battery_planner import coordinator as module
    entry, _svc = await _setup(hass, CONTROL_GRID_CHARGE)
    hass.states.async_set("sensor.soc", "30")
    hass.config_entries.async_update_entry(entry, options={
        **entry.data, "min_grid_gain_kr": 8, "save_cheap": save_cheap, "soc_entity": "sensor.soc"})
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    real, seen = module.optimize, []

    def spy(*args, **kw):
        seen.append(kw)
        res = real(*args, **kw)
        res.hours[0].grid_charge = 1.0          # a joined charge that begins now
        res.hours[0].to_load = res.hours[0].to_grid = 0.0
        res.grid_joined = [1] if kw["can_hold"] else []
        res.grid_run = False
        return res
    with patch.object(module, "optimize", spy):
        await coord.async_refresh()
        assert seen[-1]["can_hold"] is joins
        assert coord.state["grid_run"]["joined"] == ([(now_h + timedelta(hours=1)).isoformat()] if joins else [])
        await coord.async_refresh()
        assert seen[-1]["joined"] == ([1] if joins else [])      # the next plan knows what to hold
