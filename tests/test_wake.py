"""A sleeping battery is woken only when that gains enough ("Minsta vinst för att väcka batteriet")."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.battery_planner.coordinator import BatteryPlannerCoordinator
from custom_components.battery_planner.optimizer import BatteryParams, optimize


def _bp(**kw):
    return BatteryParams(**{**dict(
        capacity_kwh=30, min_soc=0.1, eff_charge=0.97, eff_discharge=0.97, wear_cost=0.15,
        idle_kw=0.16, hold_sleeps=True, high_soc=0.8, hold_cost=0.002), **kw})


# A night and day where the cheap evening hours cannot fill the battery within the fuse:
# the last 6 kWh cost 2.31 at 03 or 2.34 at 20.
PRICE = [2.45, 2.42, 2.40, 2.311, 2.36, 2.45] + [2.9] * 14 + [2.34, 2.184, 1.871, 1.607]
ROOM = [7.0] * 21 + [6.7, 7.22, 7.74]


def _night(price=PRICE, **kw):
    awake_now = kw.pop("awake_now", False)
    n = len(price)
    return optimize(price, [0.5] * n, [2.0] * n, [0.0] * n, ROOM[:n], 3.0, _bp(**kw), 3.2, awake_now=awake_now)


def _charges(r):
    return [h.index for h in r.hours if h.grid_charge > 0.05]


def _value(r):
    return r.total_cost - r.hours[-1].soc_end * 3.2


def test_small_gain_does_not_wake_the_battery():
    before, after = _night(), _night(wake_cost=1.0)
    assert 3 in _charges(before)
    assert _charges(after) == [20, 21, 22, 23]
    # As much energy, for less than the limit more
    assert after.hours[-1].soc_end == pytest.approx(before.hours[-1].soc_end, abs=0.3)
    assert 0 <= _value(after) - _value(before) < 1.0


def test_large_gain_still_wakes_it():
    price = list(PRICE)
    price[3] = 1.5
    assert 3 in _charges(_night(price, wake_cost=1.0))


def test_charge_that_has_begun_is_kept():
    kw = dict(price=PRICE[3:], wake_cost=1.0)
    n = len(kw["price"])
    args = (kw["price"], [0.5] * n, [2.0] * n, [0.0] * n, ROOM[3:], 3.0, _bp(wake_cost=1.0), 3.2)
    assert 0 not in _charges(optimize(*args))
    assert 0 in _charges(optimize(*args, awake_now=True))


def test_solar_charge_is_not_a_wake_up():
    price, sell = [1.0] * 4, [0.2] * 4
    r = optimize(price, sell, [0.0] * 4, [0.0, 1.0, 0.0, 0.0], [7.0] * 4, 3.0, _bp(idle_kw=0.0, wake_cost=5.0), 0.9)
    assert r.hours[1].solar_charge > 0.5
    assert not _charges(r)


def test_wake_cost_is_not_in_the_reported_cost():
    r = _night(wake_cost=1.0)
    assert r.total_cost == pytest.approx(sum(h.cost for h in r.hours))
    bp = _bp()
    paid = sum(PRICE[h.index] * (2.0 + h.grid_charge + (bp.idle_kw if h.action != "idle" else 0)) for h in r.hours)
    assert r.total_cost == pytest.approx(paid)


@pytest.mark.parametrize("controlling,volt,rows,made_h,expected", [
    (True, "23.0", [], 0, False),                    # asleep
    (True, "74.0", [], 0, True),                     # awake
    (True, "23.0", [(0, "charge")], 0, True),        # the charge has begun, the battery is on its way up
    (True, "23.0", [(0, "charge")], -1, False),      # only planned the hour before
    (False, None, [(-1, "charge"), (0, "idle")], -1, True),   # shadow mode: used the hour before
    (False, None, [(-1, "idle"), (0, "charge")], -1, False),
])
def test_awake_now(controlling, volt, rows, made_h, expected):
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    states = {} if volt is None else {"sensor.x_battery_voltage": SimpleNamespace(state=volt)}
    opts = {"inverter_prefix": "x"}
    c = SimpleNamespace(
        state={"plan_time": (now_h + timedelta(hours=made_h, minutes=20)).isoformat(),
               "plan": [{"start": (now_h + timedelta(hours=h)).isoformat(), "action": a} for h, a in rows]},
        _opt=opts.get, controlling=controlling, hass=SimpleNamespace(states=states),
        _battery_asleep=lambda: float(volt) < 50)
    assert BatteryPlannerCoordinator._awake_now(c, now_h) is expected
