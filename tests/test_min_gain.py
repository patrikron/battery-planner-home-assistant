"""Minsta vinst för nätladdning."""
from custom_components.battery_planner.optimizer import BatteryParams, optimize


def _bp(**kw):
    return BatteryParams(capacity_kwh=30, min_soc=0.1, max_charge_kw=5, max_discharge_kw=5,
                         eff_charge=0.97, eff_discharge=0.97, wear_cost=0.15, idle_kw=0.16, **kw)


def _day(spread):
    # cheap night, dear evening; 24 hours with 1 kWh load each
    price = [1.0] * 6 + [1.0 + spread] * 18
    return price, [0.3] * 24, [1.0] * 24, [0.0] * 24, [11.0] * 24


def test_small_gain_skips_grid_charging():
    price, sell, load, surplus, room = _day(0.6)
    plan = optimize(price, sell, load, surplus, room, 3.0, _bp())
    assert sum(h.grid_charge for h in plan.hours) > 1
    gated = optimize(price, sell, load, surplus, room, 3.0, _bp(min_grid_gain=50))
    assert sum(h.grid_charge for h in gated.hours) == 0
    assert gated.grid_skipped and 0 < gated.grid_gain < 50


def test_large_gain_keeps_grid_charging():
    price, sell, load, surplus, room = _day(1.5)
    gated = optimize(price, sell, load, surplus, room, 3.0, _bp(min_grid_gain=5))
    assert sum(h.grid_charge for h in gated.hours) > 1
    assert not gated.grid_skipped and gated.grid_gain >= 5


def test_no_limit_changes_nothing():
    price, sell, load, surplus, room = _day(0.6)
    a = optimize(price, sell, load, surplus, room, 3.0, _bp())
    assert a.grid_gain is None and not a.grid_skipped


def test_saved_value_keeps_cheap_energy_for_later():
    from custom_components.battery_planner.optimizer import awake, saved_value
    bp = _bp(hold_sleeps=True)
    assert not awake(15.0, 15.0, bp) and awake(15.0, 14.0, bp)
    # flat prices: nothing to gain today, but energy is worth 2 kr later
    price, sell, load, surplus, room = [1.0] * 24, [0.3] * 24, [1.0] * 24, [0.0] * 24, [11.0] * 24
    keep = optimize(price, sell, load, surplus, room, 3.0, bp, terminal_value=saved_value(2.0, bp))
    assert keep.hours[-1].soc_end > 20
    plain = optimize(price, sell, load, surplus, room, 3.0, _bp())
    assert plain.hours[-1].soc_end < 5


def test_small_use_gain_keeps_the_battery_that_day():
    # Day 1: one hour a bit dearer than the value of kept energy; day 2: much dearer
    price = [2.0] * 16 + [2.6] + [2.0] * 7 + [2.0] * 16 + [4.0] * 4 + [2.0] * 4
    n = len(price)
    sell, load, surplus, room = [0.3] * n, [1.5] * n, [0.0] * n, [0.0] * n
    days = [0] * 24 + [1] * 24
    plain = optimize(price, sell, load, surplus, room, 20.0, _bp(), 2.0)
    assert sum(h.to_load for h in plain.hours[:24]) > 0.5           # without a limit it uses day 1's hour
    gated = optimize(price, sell, load, surplus, room, 20.0, _bp(min_grid_gain=3), 2.0, days=days)
    assert sum(h.to_load for h in gated.hours[:24]) == 0            # day 1 gains too little: kept
    assert sum(h.to_load for h in gated.hours[24:]) > 3             # day 2 pays: used
    assert [d["dag"] for d in gated.use_skipped] == ["0"] and gated.use_skipped[0]["vinst"] < 3
    alt = gated.use_alt["0"]                                        # the plan had day 1 been used
    assert len(alt) == n and sum(h.to_load for h in alt[:24]) > 0.5


def test_keeping_a_later_day_rechecks_the_days_before():
    # The energy left is wanted most on day 2. Keeping day 2 frees it for day 1's last hour,
    # which also gains too little, so day 1 must be checked again and kept too.
    price = [2.0] * 23 + [2.5] + [2.0] * 16 + [2.7] * 4 + [2.0] * 4
    n = len(price)
    sell, load, surplus, room = [0.3] * n, [1.5] * n, [0.0] * n, [0.0] * n
    days = [0] * 24 + [1] * 24
    bp = _bp(min_grid_gain=3, hold_sleeps=True)
    soc0 = bp.lo + 6.5
    plain = optimize(price, sell, load, surplus, room, soc0, _bp(hold_sleeps=True), 2.0)
    assert sum(h.to_load for h in plain.hours[:24]) < 0.05 < sum(h.to_load for h in plain.hours[24:])
    gated = optimize(price, sell, load, surplus, room, soc0, bp, 2.0, days=days)
    assert sum(h.to_load + h.to_grid for h in gated.hours) < 0.05   # neither day gains 3 kr
    assert [d["dag"] for d in gated.use_skipped] == ["0", "1"]


def test_a_day_that_started_is_not_stopped_when_little_is_left():
    # The evening gains more than the limit as a whole, but its last hours do not
    price = [3.5] * 6 + [2.0] * 24
    n = len(price)
    sell, load, surplus, room = [0.3] * n, [1.5] * n, [0.0] * n, [0.0] * n
    days = [0] * 6 + [1] * 24
    bp = _bp(min_grid_gain=5, hold_sleeps=True)

    def used(k, **kw):
        r = optimize(price[k:], sell[k:], load[k:], surplus[k:], room[k:], 25.0 - 1.55 * k, bp, 2.2, days=days[k:], **kw)
        return r, sum(h.to_load for h in r.hours[:6 - k])

    assert used(0)[1] > 5                                  # the whole evening pays
    stopped, kwh = used(4)
    assert kwh == 0 and stopped.use_skipped                # what is left alone does not
    kept_on, kwh = used(4, run_days={0})
    assert kwh > 2 and not kept_on.use_skipped
    # Only the started day is let through: another day under the limit is still kept
    other, kwh = used(4, run_days={1})
    assert kwh == 0


def test_a_charge_that_began_may_finish_under_the_limit():
    # Flat cheap prices and energy worth more later: the whole charge passes, its last part does not
    n = 24
    price, sell, load, surplus, room = [1.0] * n, [0.3] * n, [1.0] * n, [0.0] * n, [11.0] * n
    bp = _bp(min_grid_gain=8, hold_sleeps=True)

    def plan(soc, price=price, **kw):
        return optimize(price, sell, load, surplus, room, soc, bp, 1.6, awake_now=True, **kw)

    assert plan(3.0).hours[-1].soc_end > 29
    stopped = plan(25.75)
    assert stopped.grid_skipped and 0 < stopped.grid_gain < 8
    done = plan(25.75, run_grid=[True] * 12 + [False] * 12)
    assert done.grid_run and not done.grid_skipped and done.hours[-1].soc_end > 29
    assert 0 < done.grid_gain < 8
    # Only in the hours it may go on, and only when it pays
    waits = plan(25.75, run_grid=[False, True] + [False] * 22)
    assert waits.hours[0].grid_charge == 0 and waits.hours[1].grid_charge > 3
    dear = plan(25.75, price=[2.0] * n, run_grid=[True] * n)
    assert not dear.grid_run and sum(h.grid_charge for h in dear.hours) == 0


def test_a_later_charge_must_pass_the_limit_by_itself():
    # The battery is used in the evening; the charge after that is a new one
    price = [1.0] * 2 + [1.9] * 6 + [1.0] * 6 + [1.9] * 4
    n = len(price)
    sell, load, surplus, room = [0.3] * n, [1.0] * n, [0.0] * n, [11.0] * n
    bp = _bp(min_grid_gain=50, hold_sleeps=True)
    plan = optimize(price, sell, load, surplus, room, 8.0, bp, 1.0, run_grid=[True] * n, awake_now=True)
    assert plan.hours[0].grid_charge + plan.hours[1].grid_charge > 0.5
    assert sum(h.grid_charge for h in plan.hours[2:]) == 0


def _check_alternative(price, bp, gain_range):
    from custom_components.battery_planner.optimizer import best_price_pair, default_terminal_value, grid_alternative
    n = len(price)
    sell, load, surplus, room = [0.3] * n, [1.5] * n, [0.0] * n, [11.0] * n
    tv = default_terminal_value(price, bp)
    plan = optimize(price, sell, load, surplus, room, bp.lo, bp, tv)
    assert sum(h.grid_charge for h in plan.hours) == 0
    alt = grid_alternative(price, sell, load, surplus, room, bp.lo, bp, tv, plan)
    if gain_range is None:
        assert alt is None
    else:
        assert sum(h.grid_charge for h in alt["hours"]) >= 0.5
        assert gain_range[0] < alt["gain"] < gain_range[1]
    return plan, alt, best_price_pair(price, load, surplus, room, bp)


def test_the_charge_left_out_is_shown_with_its_real_loss():
    # The price difference covers losses and wear, but not the battery's own consumption
    _plan, _alt, pair = _check_alternative([1.7] * 6 + [2.05] * 18, _bp(), (-6, 0))
    assert pair["buy"] == 0 and pair["use"] == 6
    assert abs(pair["cost"] - (1.7 / 0.97 ** 2 + 0.15)) < 1e-9


def test_the_charge_left_out_by_the_wake_cost_is_a_small_gain():
    _check_alternative([1.0] * 6 + [1.45] * 18, _bp(wake_cost=20), (0, 20))


def test_the_charge_left_out_by_the_limit_is_the_plan_that_was_dropped():
    plan, alt, _pair = _check_alternative([1.0] * 6 + [1.6] * 18, _bp(min_grid_gain=50), (0, 50))
    assert plan.grid_skipped and alt["gain"] == plan.grid_gain and alt["hours"] is plan.grid_alt


def test_flat_prices_have_no_charge_to_show():
    _check_alternative([2.0] * 24, _bp(), None)


def test_no_alternative_when_the_plan_charges():
    from custom_components.battery_planner.optimizer import grid_alternative
    price, sell, load, surplus, room = _day(1.5)
    plan = optimize(price, sell, load, surplus, room, 3.0, _bp(), 1.0)
    assert plan.grid_alt is None and grid_alternative(price, sell, load, surplus, room, 3.0, _bp(), 1.0, plan) is None
