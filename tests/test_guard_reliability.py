"""The fuse guard keeps working when values stand still, writes fail or measurements are old."""

from datetime import timedelta
from unittest.mock import patch

import asyncio

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.battery_planner.control import BATTERY_FIRST, CONTROL_GRID_CHARGE, Command, InverterControl

from .test_control import P, _calls, _inverter, _services
from .test_fuse_source import RATE, _charging, _rates, _setup

PHASES = ["sensor.fas1", "sensor.fas2", "sensor.fas3"]


def _phases(hass, *amps):
    for eid, a in zip(PHASES, amps):
        hass.states.async_set(eid, str(a))


@pytest.fixture(autouse=True)
def _away_from_the_hour(freezer):
    """No new plan (every whole hour) in the middle of a test."""
    freezer.move_to(dt_util.now().replace(minute=20, second=0, microsecond=0))


async def _tick(hass, freezer, seconds):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _rate_follows(hass):
    """The inverter shows what is written to it."""
    async def handle(call):
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))
    hass.services.async_register("number", "set_value", handle)


async def test_steady_overload_lowers_the_rate_without_any_change(hass, freezer):
    _phases(hass, 3, 3, 3)
    c, _svc = await _setup(hass, phase_current_entities=PHASES, phase_margin_a=1.0)
    _rate_follows(hass)
    _charging(c)
    await _tick(hass, freezer, 5)      # charging while there is room
    _phases(hass, 3, 17, 3)
    await hass.async_block_till_done()
    assert c.guard.limit_pct == 100
    for _ in range(10):                # the same values are reported, no state change events
        freezer.tick(timedelta(seconds=5))
        _phases(hass, 3, 17, 3)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert c.guard.limit_pct == 0
    assert float(hass.states.get(RATE).state) == 1


async def test_failed_rate_write_is_tried_again_and_warned_about(hass, freezer):
    _phases(hass, 3, 3, 3)
    c, _svc = await _setup(hass, phase_current_entities=PHASES, phase_margin_a=1.0)
    hass.states.async_set(RATE, "100")
    tries = []

    async def fail(call):
        tries.append(call.data["value"])
        raise HomeAssistantError("timeout")
    hass.services.async_register("number", "set_value", fail)
    _charging(c)
    c.guard.charging_kw, c.guard.limit_pct = 6.0, 40
    with patch.object(c.guard, "update", return_value=False):      # the limit stays at 40 %
        for _ in range(14):
            await _tick(hass, freezer, 5)
        assert 3 <= len(tries) <= 5 and set(tries) == {40}         # every 20 s, not every 5 s
        assert [e.get("fel") for e in c.state["control"]["log"]].count(f"{RATE}: timeout") == 1
        st = hass.states.get("sensor.batteriplanerare_plan").attributes["styrning"]
        assert st["takt_ej_bekraftad"] == {"begard_pct": 40, "visar_pct": 100.0}

        # Unavailable and back: sent again, and the warning goes away when the inverter shows it
        hass.states.async_set(RATE, "unavailable")
        await _tick(hass, freezer, 25)
        _rate_follows(hass)
        hass.states.async_set(RATE, "100")
        for _ in range(6):
            await _tick(hass, freezer, 5)
    assert float(hass.states.get(RATE).state) == 40
    st = hass.states.get("sensor.batteriplanerare_plan").attributes["styrning"]
    assert st["takt_ej_bekraftad"] is None


async def _first_command(hass, c):
    """The first command after a start charges with full power."""
    c.guard.room_kw, c.guard.limit_pct, c.guard.charging_kw, c._command = None, 100, 0.0, None
    c.control.last = None
    svc = _services(hass)
    cmd = Command(BATTERY_FIRST, "02:00", "03:00", charge_pct=100, stop_pct=80, charge_kw=5.0, reason="laddar")
    with patch.object(c, "_make_command", return_value=cmd):
        await c._async_control()
    return _rates(svc)


async def test_first_command_after_a_start_knows_the_phases(hass):
    _phases(hass, 11, 11, 11)
    c, _svc = await _setup(hass, phase_current_entities=PHASES, phase_margin_a=1.0)
    assert c.guard.room_kw is not None                     # measured before the first plan was sent
    assert await _first_command(hass, c) == [54]           # 4 A free = 2.76 of 5 kW, in 2 % steps
    for eid in PHASES:                                     # no measurement at all yet
        hass.states.async_set(eid, "unavailable")
    assert await _first_command(hass, c) == [1]
    assert c._phase_source == "ingen"


async def test_old_inverter_values_are_not_trusted(hass, freezer):
    _phases(hass, 3, 3, 3)
    c, _svc = await _setup(hass, phase_current_entities=PHASES, phase_margin_a=1.0,
                           battery_power_entity="sensor.batt")
    hass.states.async_set("sensor.batt", "5000")
    hass.states.async_set(f"sensor.{P}_grid_power", "0")
    _phases(hass, 11, 11, 11)
    await hass.async_block_till_done()
    fresh = c.guard.room_kw
    freezer.tick(timedelta(seconds=100))
    _phases(hass, 11, 11, 11)
    c._check_phases()                                      # the phases are fresh, the battery's 5 kW is old
    assert c._phase_source == "fas" and round(fresh - c.guard.room_kw, 2) == 5.0
    freezer.tick(timedelta(seconds=100))
    c._check_phases()                                      # everything is old
    assert c._phase_source == "ingen" and c.guard.room_kw == 0.0
    hass.states.async_set(f"sensor.{P}_grid_power", "1")
    c._check_phases()
    assert c._phase_source == "nat" and c.guard.room_kw > 5


SLOT = f"switch.{P}_work_mode_slot_1_enabled"
GRID_CHARGE = f"select.{P}_battery_first_grid_charge"


def _all_follow(hass):
    """The inverter shows every value written to it."""
    _rate_follows(hass)

    async def select(call):
        st = hass.states.get(call.data["entity_id"])
        hass.states.async_set(call.data["entity_id"], call.data["option"], st.attributes)
    hass.services.async_register("select", "select_option", select)
    for state in ("on", "off"):
        async def switch(call, state=state):
            hass.states.async_set(call.data["entity_id"], state)
        hass.services.async_register("switch", f"turn_{state}", switch)


async def test_a_command_that_failed_half_way_is_sent_again_in_full(hass, freezer):
    _phases(hass, 3, 3, 3)
    c, _svc = await _setup(hass, phase_current_entities=PHASES, phase_margin_a=1.0)
    hass.states.async_set(SLOT, "off")
    hass.states.async_set(GRID_CHARGE, "Disabled", {"options": ["Disabled", "Enabled"]})
    hass.states.async_set(RATE, "unavailable")
    _all_follow(hass)
    cmd = Command(BATTERY_FIRST, "00:00", "23:59", charge_pct=80, stop_pct=80, charge_kw=4.0, reason="laddar")
    with patch.object(c, "_make_command", return_value=cmd), patch.object(c, "_charge_ahead", return_value=cmd):
        await c._async_control()
        assert c.control.unfinished and hass.states.get(SLOT).state == "off"
        hass.states.async_set(RATE, "30")
        await c.control.async_set_rate(80)                  # the rate alone finishes nothing
        assert "charge_rate" in c.control.error and hass.states.get(GRID_CHARGE).state == "Disabled"
        for _ in range(5):
            await _tick(hass, freezer, 5)
    assert float(hass.states.get(RATE).state) == 80
    assert hass.states.get(GRID_CHARGE).state == "Enabled" and hass.states.get(SLOT).state == "on"
    assert hass.states.get(f"select.{P}_work_mode_slot_1_end").state == "23:59"
    assert c.control.error is None and not c.control.unfinished and c._unsub_resend is None


async def test_the_resent_command_is_the_newest_and_not_a_slot_that_has_ended(hass):
    c, _svc = await _setup(hass)
    svc = _services(hass)
    c.control.unfinished = True
    c._command = Command(BATTERY_FIRST, "00:00", "00:15", charge_pct=80, stop_pct=80, charge_kw=4.0)
    await c._resend()                                       # the time is hh:20
    assert not _calls(svc) or dt_util.now().hour == 0 and dt_util.now().minute < 15
    c._command = Command(reason="vanlig drift")             # a newer decision
    await c._resend()
    assert _calls(svc)[SLOT] == "off" and not svc["on"]
    c.async_shutdown_listeners()


async def test_a_newer_command_stops_an_older_one(hass):
    _inverter(hass, slot1=("off", "00:00", "00:00", "Load first"))
    hass.states.async_set(GRID_CHARGE, "Disabled", {"options": ["Disabled", "Enabled"]})
    _all_follow(hass)
    gate, waiting = asyncio.Event(), asyncio.Event()

    async def slow(call):
        waiting.set()
        await gate.wait()
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))
    hass.services.async_register("number", "set_value", slow)
    ctl = InverterControl(hass, P, 1, CONTROL_GRID_CHARGE, 10, {})
    old = hass.async_create_task(ctl.async_apply(Command(BATTERY_FIRST, "02:00", "05:00", charge_pct=80, stop_pct=90)))
    await waiting.wait()
    new = hass.async_create_task(ctl.async_apply(Command(reason="vanlig drift")))
    rate = hass.async_create_task(ctl.async_set_rate(50))   # asked for the old command
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(old, new, rate)
    assert hass.states.get(GRID_CHARGE).state == "Disabled" and hass.states.get(SLOT).state == "off"
    assert float(hass.states.get(RATE).state) == 30 and ctl.error is None


async def test_a_value_not_shown_yet_is_written_over(hass):
    _inverter(hass, slot1=("off", "02:00", "05:00", "Battery first"))
    svc = _services(hass)                                   # written, but the states stay as they were
    ctl = InverterControl(hass, P, 1, CONTROL_GRID_CHARGE, 10, {})
    await ctl.async_apply(Command(BATTERY_FIRST, "02:00", "05:00", charge_pct=30, stop_pct=60))
    assert [x.data["entity_id"] for x in svc["on"]] == [SLOT]
    await ctl.async_apply(Command(reason="vanlig drift"))
    assert [x.data["entity_id"] for x in svc["off"]] == [SLOT]   # although it still shows off
