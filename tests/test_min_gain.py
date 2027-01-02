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


# ---------- each charge for itself ----------
def _bought(plan, a=0, z=None):
    return sum(h.grid_charge for h in plan.hours[a:z])


def _two(limit, room=(3, 0, 9, 0), **kw):
    bp = BatteryParams(capacity_kwh=30, min_soc=0.1, eff_charge=0.97, eff_discharge=0.97, wear_cost=0.15,
                       idle_kw=0.16, wake_cost=1.0, min_grid_gain=limit)
    return optimize([1, 2, 1, 3], [0] * 4, [0, 3, 0, 9], [0] * 4, list(room), bp.lo, bp, 0.0, **kw)


def test_a_small_charge_is_left_out_beside_a_large_one():
    assert _bought(_two(0), 0, 1) > 2.5
    plan = _two(8)
    assert _bought(plan, 0, 2) == 0 and _bought(plan, 2) > 8
    assert not plan.grid_skipped and 14 < plan.grid_gain < 14.2
    (d,) = plan.grid_dropped
    assert (d["from"], d["to"]) == (0, 1) and 2.3 < d["gain"] < 2.4 and d["kwh"] > 2.5
    both = _two(2)
    assert _bought(both, 0, 1) > 2.5 and not both.grid_dropped     # the small one gains 2.35


def test_charges_that_pass_only_together_are_both_left_out():
    plan = _two(15)                                                # 16.44 together, 14.10 and 2.35 alone
    assert _bought(plan) == 0 and plan.grid_skipped
    assert 14 < plan.grid_gain < 14.2 and _bought(plan, 2) == 0    # reported like a plan under the limit
    assert len(plan.grid_dropped) == 1 and sum(h.grid_charge for h in plan.grid_alt) > 8


def test_charges_that_can_replace_each_other_are_not_both_left_out():
    # Either charge can serve the last hours, so each gains little beside the other, but one is needed
    price = [1.0, 1.0, 1.4, 1.0, 1.0, 3.0, 3.0, 3.0]
    n = len(price)
    bp = _bp(min_grid_gain=8)
    plan = optimize(price, [0.0] * n, [0, 0, 1, 0, 0, 3, 3, 3], [0.0] * n, [11.0] * n, bp.lo, bp, 0.0)
    assert _bought(plan) > 8 and plan.grid_gain > 8 and not plan.grid_skipped


def test_a_pause_does_not_split_a_charge():
    # A car takes the room in the middle of the night: one charge, although each half gains less
    price, n = [1.0] * 5 + [2.6] * 5, 10
    bp = _bp(min_grid_gain=8)
    plan = optimize(price, [0.0] * n, [0] * 5 + [2.0] * 5, [0.0] * n, [5, 0, 0, 0, 5] + [0] * 5, bp.lo, bp, 0.0)
    assert plan.hours[0].grid_charge > 1 and plan.hours[4].grid_charge > 1 and not plan.grid_dropped


def test_a_small_charge_that_began_goes_on_beside_a_large_one():
    plan = _two(8, run_grid=[True, True, True, True])
    assert _bought(plan, 0, 1) > 2.5 and _bought(plan, 2) > 8
    assert plan.grid_run and not plan.grid_dropped and not plan.grid_skipped
    # Not in the hours it may no longer go on, and a later small charge is no part of it
    assert _bought(_two(8, run_grid=[False] * 4), 0, 2) == 0
    bp = _bp(min_grid_gain=8)
    later = optimize([1, 3, 1, 2], [0] * 4, [0, 9, 0, 3], [0] * 4, [9, 0, 3, 0], bp.lo, bp, 0.0, run_grid=[True] * 4)
    assert _bought(later, 0, 1) > 4 and _bought(later, 2) == 0 and len(later.grid_dropped) == 1


def test_many_charges_over_two_days_are_planned_fast():
    import time
    price = ([1.0] * 4 + [2.2] * 4) * 6
    n = len(price)
    t = time.monotonic()
    plan = optimize(price, [0.3] * n, [1.5] * n, [0.0] * n, [8.0] * n, 3.0, _bp(min_grid_gain=8), 1.0)
    assert time.monotonic() - t < 20
    assert all(d["gain"] < 8 for d in plan.grid_dropped)


# ---------- small charges that pass as one when the battery stands still between them ----------
def _pause(k=0, soc=3.0, limit=8, **kw):
    """Two cheap hours of 3 kWh room with a dear hour of 1 kWh load between them, from hour k."""
    bp = BatteryParams(capacity_kwh=30, eff_charge=0.97, eff_discharge=0.97, wear_cost=0.15, idle_kw=0.16,
                       wake_cost=1, min_grid_gain=limit)
    return optimize([1, 3.2, 1, 3][k:], [0] * (4 - k), [0, 1, 0, 6][k:], [0] * (4 - k), [3, 0, 3, 0][k:], soc, bp, **kw)


def test_small_charges_are_joined_when_the_battery_can_be_held():
    plan = _pause(can_hold=True)
    assert _bought(plan, 0, 1) > 2.8 and _bought(plan, 2, 3) > 2.8 and plan.hours[1].to_load == 0
    assert 8.22 < plan.grid_gain < 8.23 and not plan.grid_skipped and not plan.grid_dropped
    assert plan.grid_joined == [1]
    # The joined charge must pass too, and without a way to hold the battery nothing is joined
    for other in (_pause(), _pause(limit=8.3, can_hold=True)):
        assert other.grid_skipped and _bought(other) == 0 and not other.grid_joined


def test_a_joined_charge_goes_on_when_it_is_planned_again():
    plan = _pause(can_hold=True)
    soc = plan.hours[0].soc_end
    begun = dict(can_hold=True, run_grid=[False, True, False], awake_now=True)
    rest = _pause(1, soc, joined=[0], **begun)
    assert rest.hours[0].to_load == 0 and _bought(rest, 1, 2) > 2.8 and rest.grid_run and rest.grid_joined == [0]
    # Also inside the first hour, when part of it is done
    first = _pause(0, soc - 1, joined=[1], can_hold=True, run_grid=[True, False, True, False], awake_now=True)
    assert first.hours[1].to_load == 0 and _bought(first, 2, 3) > 2.8 and first.grid_run
    # A charge that was not joined from the start does not take the next one with it
    alone = _pause(1, soc, joined=[], **begun)
    assert alone.hours[0].to_load > 0.9 and _bought(alone) == 0


def test_energy_already_there_is_not_held_for_free():
    # Holding the battery's own 5 kWh through a dear hour costs more than the joined charge gives
    bp = _bp(min_grid_gain=8)
    args = ([1, 6, 1, 3], [0] * 4, [0, 4, 0, 6], [0] * 4, [3, 0, 3, 0], 8.0)
    plan = optimize(*args, bp, can_hold=True)
    assert plan.hours[1].to_load > 3 and not plan.grid_joined
