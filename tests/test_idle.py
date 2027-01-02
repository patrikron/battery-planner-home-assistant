"""The battery system's own consumption is a cost every hour it is awake.

Awake = charging, discharging or holding above the reserve. Empty at the reserve in Load
first the inverter goes to sleep and draws nothing.
"""

from datetime import timedelta

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.battery_planner.const import DOMAIN
from custom_components.battery_planner.coordinator import BatteryPlannerCoordinator
from custom_components.battery_planner.optimizer import (
    BatteryParams, HourPlan, apply_hour, awake, expected_saving, hour_idle, idle_cost, manual_hour, optimize, sell_hour,
    spare_energy,
)

PRICE = [1.0, 1.0, 3.0, 3.0, 1.5, 2.0]
SELL = [0.5] * 6
LOAD = [1.0, 1.0, 3.0, 3.0, 1.0, 1.0]
ZERO = [0.0] * 6
ROOM = [11.0] * 6


def _bp(idle_kw=0.0):
    return BatteryParams(capacity_kwh=10, min_soc=0.1, wear_cost=0.1, idle_kw=idle_kw)


def _idle_paid(plan, bp, price):
    return sum(hour_idle(price[h.index], bp, h.soc_start, h.soc_end) for h in plan.hours)


def test_awake_only_when_active_or_above_reserve():
    bp = _bp(0.16)
    assert not awake(1.0, 1.0, bp)            # empty at the reserve: asleep
    assert awake(1.0, 2.0, bp) and awake(2.0, 1.0, bp) and awake(3.0, 3.0, bp)
    assert hour_idle(2.0, bp, 1.0, 1.0) == 0.0
    assert abs(hour_idle(2.0, bp, 3.0, 3.0) - 0.32) < 1e-9


def test_idle_is_part_of_the_plan_cost():
    base = optimize(PRICE, SELL, LOAD, ZERO, ROOM, 1.0, _bp())
    bp = _bp(0.1)
    idle = optimize(PRICE, SELL, LOAD, ZERO, ROOM, 1.0, bp)
    paid = _idle_paid(idle, bp, PRICE)
    assert 0 < paid < 0.1 * sum(PRICE)        # not every hour: the battery sleeps when empty
    assert abs(idle.total_cost_without - base.total_cost_without) < 1e-9
    assert idle.saving <= base.saving + 1e-9


def test_asleep_at_reserve_costs_nothing():
    flat = [1.0] * 6
    r = optimize(flat, SELL, LOAD, ZERO, ROOM, 1.0, _bp(0.3))
    assert all(h.soc_end == 1.0 for h in r.hours)
    assert abs(r.total_cost - r.total_cost_without) < 1e-9


def test_small_spread_does_not_pay_for_waking_up():
    price = [1.0, 1.0, 1.0, 1.0, 1.6, 1.6]
    with_small = optimize(price, SELL, LOAD, ZERO, ROOM, 1.0, _bp(0.16))
    assert any(h.grid_charge > 0 for h in with_small.hours)
    # charging just in time, not early, so the battery is not kept awake while it waits
    assert all(h.soc_end == 1.0 for h in with_small.hours[:3])
    with_big = optimize(price, SELL, LOAD, ZERO, ROOM, 1.0, _bp(0.4))
    assert all(h.grid_charge == 0 and h.soc_end == 1.0 for h in with_big.hours)


def test_discharges_in_a_block_and_then_sleeps():
    price = [2.0, 1.2, 2.0, 1.2, 2.0, 1.2, 2.0, 2.0]
    n = len(price)
    args = (price, [0.3] * n, [0.5] * n, [0.0] * n, [11.0] * n, 3.0)
    spread = optimize(*args, _bp(), terminal_value=0.5)
    block = optimize(*args, _bp(0.16), terminal_value=0.5)
    first_empty = lambda r: next(k for k, h in enumerate(r.hours) if h.soc_end <= 1.0 + 1e-9)
    assert first_empty(block) < first_empty(spread)
    assert all(h.soc_end <= 1.0 + 1e-9 for h in block.hours[first_empty(block):])


def test_sell_hour_and_expected_saving_take_off_idle():
    a = sell_hour(5.0, 3.0, 1.0, 1.0, 0.0, _bp())
    b = sell_hour(5.0, 3.0, 1.0, 1.0, 0.0, _bp(0.5))
    # The battery feeds itself first and sells that much less
    assert b.soc_end == a.soc_end and abs(a.to_grid - b.to_grid - 0.5) < 1e-9 and b.own == 0.5
    assert abs(b.cost - a.cost - 0.5) < 1e-9
    hours = [HourPlan(0, 5.0, 5.0), HourPlan(1, 5.0, 5.0)]
    args = (hours, 5.0, 0.0, 0.0, [2.0, 3.0], [0.0, 0.0], [1.0, 1.0], [0.0, 0.0], [11.0, 11.0])
    assert abs(expected_saving(*args, _bp()) - expected_saving(*args, _bp(0.2)) - 0.2 * 5.0) < 1e-9
    assert idle_cost(2.0, _bp(0.3), 0.5) == 0.3 * 0.5 * 2.0
    # empty at the reserve the whole time: nothing to pay
    low = [HourPlan(0, 1.0, 1.0), HourPlan(1, 1.0, 1.0)]
    low_args = (low, 1.0, 0.0, 0.0, [2.0, 3.0], [0.0, 0.0], [1.0, 1.0], [0.0, 0.0], [11.0, 11.0])
    assert abs(expected_saving(*low_args, _bp(0.2))) < 1e-9
    assert sell_hour(1.0, 3.0, 1.0, 1.0, 0.0, _bp(0.5)).cost == sell_hour(1.0, 3.0, 1.0, 1.0, 0.0, _bp()).cost


async def test_booked_hour_pays_for_idle(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"capacity_kwh": 10, "min_soc_pct": 10, "wear_cost": 0.0},
                            options={"idle_consumption_w": 250})
    entry.add_to_hass(hass)
    c = BatteryPlannerCoordinator(hass, entry)

    async def _empty():
        return None

    c._store.async_load = _empty
    await c.async_load()
    c.async_shutdown_listeners()
    bp = c.params
    assert abs(bp.idle_kw - 0.25) < 1e-9
    t = dt_util.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    c.state["last_hour"] = (t - timedelta(hours=1)).isoformat()
    c.state["soc"] = 5.0
    c._book_finished_hours({t: {"imp": 1.0, "exp": 0.0, "heat": 0.0, "pv": None}}, {t: 2.0}, {t: 0.5}, bp)
    day = t.date().isoformat()
    assert abs(c.state["savings"][day] + 0.5) < 1e-9          # 0.25 kWh at 2 kr, nothing else happened
    assert abs(c.state["days"][day]["idle"] - 0.5) < 1e-9
    assert c.state["soc"] == 5.0
    # The next hour starts at the reserve and nothing happens: the battery sleeps
    c.state["soc"] = bp.lo
    c.state["last_hour"] = (t - timedelta(hours=1)).isoformat()
    before = c.state["savings"][day]
    c._book_finished_hours({t: {"imp": 1.0, "exp": 0.0, "heat": 0.0, "pv": None}}, {t: 2.0}, {t: 0.5}, bp)
    assert abs(c.state["savings"][day] - before) < 1e-9
    assert abs(c.state["days"][day]["idle"] - 0.5) < 1e-9


def test_saving_breakdown_adds_up():
    """The card's details box: the parts add up to the saving, split per day."""
    bp = _bp(0.2)
    surplus = [0.0, 2.0, 0.0, 0.0, 0.0, 0.0]
    plan = optimize(PRICE, SELL, LOAD, surplus, ROOM, bp.lo, bp)
    args = (plan.hours, bp.lo, 0.0, 0.0, PRICE, SELL, LOAD, surplus, ROOM, bp)
    parts = [{}, {}]
    total = expected_saving(*args, parts=parts, part_of=lambda k: 0 if k < 3 else 1)
    assert abs(total - expected_saving(*args)) < 1e-9
    assert abs(parts[0]["besparing_kr"] + parts[1]["besparing_kr"] - total) < 1e-9
    for p in parts:
        items = (p["till_huset_kr"] + p["salt_kr"] - p["natladdning_kr"] - p["sol_kr"]
                 - p["slitage_kr"] - p["egenforbrukning_kr"] + p["lager_kr"])
        assert abs(items - p["besparing_kr"]) < 1e-9
    assert parts[0]["natladdning_kwh"] + parts[0]["sol_kwh"] > 0
    assert parts[1]["till_huset_kwh"] > 0 and parts[1]["vaken_h"] > 0


def test_own_consumption_does_not_count_when_the_sun_shines():
    from custom_components.battery_planner.optimizer import HourPlan, idle_share, manual_hour
    bp = _bp(0.2)
    assert idle_share(None, 0) == 1 and idle_share([True, False], 0) == 0 and idle_share([True, False], 1) == 1
    # Two hours that hold the battery above the reserve, then the same with sun in the first
    held = [HourPlan(0, 5.0, 5.0), HourPlan(1, 5.0, 5.0)]
    args = (held, 5.0, 5.0 - bp.lo, 0.0, [2.0] * 2, [0.5] * 2, [1.0] * 2, [0.0] * 2, [11.0] * 2, bp)
    assert abs(expected_saving(*args) + 0.8) < 1e-9
    parts = [{}]
    assert abs(expected_saving(*args, parts=parts, part_of=lambda k: 0, sun=[True, False]) + 0.4) < 1e-9
    assert parts[0]["vaken_h"] == 1 and parts[0]["vaken_sol_h"] == 1
    dark, sunny = (manual_hour(5.0, 2.0, 0.5, 1.0, 0.0, bp, False, s).cost for s in (False, True))
    assert abs(dark - sunny - 0.4) < 1e-9


def test_plan_charges_when_sunny_waiting_hours_are_free():
    # Cheap hour, six hours of waiting, one dear hour: the wait costs more than the gain in the dark
    price, n = [1.0] + [2.0] * 6 + [2.5], 8
    bp = _bp(0.3)
    args = (price, [0.5] * n, [0.0] * 7 + [2.0], [0.0] * n, [11.0] * n, bp.lo, bp, 0.0)
    assert sum(h.grid_charge for h in optimize(*args).hours) == 0
    sunny = optimize(*args, sun=[False] + [True] * 6 + [False])
    assert sum(h.grid_charge for h in sunny.hours) > 1


def test_own_consumption_empties_the_battery():
    """A discharging battery feeds itself too, so a flat load empties it sooner than the load alone."""
    n = 12
    args = ([3.0] * n, [0.3] * n, [0.6] * n, [0.0] * n, [0.0] * n, 7.0)
    hours = {kw: optimize(*args, _bp(kw), terminal_value=0.0).hours for kw in (0.0, 0.2)}
    used = {kw: sum(h.to_load for h in hs) for kw, hs in hours.items()}
    assert hours[0.2][-1].soc_end < hours[0.0][-1].soc_end + 1e-9
    assert max(h.to_load for h in hours[0.2]) <= 0.6 + 1e-9
    for h in hours[0.2]:
        if h.to_load > 0:
            assert abs((h.soc_start - h.soc_end) * 0.95 - h.to_load - h.own) < 1e-9 and h.own == 0.2
    empty = {kw: next((h.index for h in hs if h.soc_end <= 1.0 + 1e-9), n) for kw, hs in hours.items()}
    assert empty[0.2] < empty[0.0] and used[0.2] < used[0.0]


def test_simulated_hour_takes_own_consumption_from_the_battery():
    bp = _bp(0.2)
    hp = HourPlan(0, 5.0, 4.0, to_load=0.95)
    det = {}
    soc, cost_with, _ = apply_hour(hp, 5.0, 3.0, 1.0, 1.0, 0.0, 10.0, bp, det)
    assert det["own"] == 0.2 and det["to_load"] == 1.0
    assert abs(soc - (5.0 - 1.2 / 0.95)) < 1e-9
    assert abs(cost_with - 1.2 * bp.wear_cost) < 1e-9
    # With sun the inverter is awake anyway, and never more than what is left above the reserve
    assert abs(apply_hour(hp, 5.0, 3.0, 1.0, 1.0, 0.0, 10.0, bp, det, 0.0)[0] - (5.0 - 1.0 / 0.95)) < 1e-9
    assert abs(apply_hour(hp, 1.1, 3.0, 1.0, 1.0, 0.0, 10.0, bp, det)[0] - 1.0) < 1e-9
    assert abs(det["own"] - 0.095) < 1e-9 and det["to_load"] == 0.0


def test_use_button_and_spare_energy_count_own_consumption():
    bp = _bp(0.2)
    h = manual_hour(5.0, 2.0, 0.5, 1.0, 0.0, bp, True)
    assert h.to_load == 1.0 and h.own == 0.2 and abs(h.soc_end - (5.0 - 1.2 / 0.95)) < 1e-9
    plain = manual_hour(5.0, 2.0, 0.5, 1.0, 0.0, _bp(), True)
    assert abs(spare_energy([plain], 5.0, bp)[0] - spare_energy([h], 5.0, bp)[0] - 0.2) < 1e-9


def test_an_hour_is_never_used_only_to_feed_the_battery():
    # 0.3 kW needs more than the smallest step: nothing would be left for the house
    plan = optimize([3.0] * 4, [0.3] * 4, [0.1] * 4, [0.0] * 4, [0.0] * 4, 3.0, _bp(0.3), terminal_value=0.0)
    assert all(h.to_load > 0.05 or h.soc_end == h.soc_start for h in plan.hours)
