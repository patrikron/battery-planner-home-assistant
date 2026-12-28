"""Lagrad el är inte värd mer än vad det kostar att fylla på batteriet igen."""
from datetime import datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.battery_planner.coordinator import BatteryPlannerCoordinator
from custom_components.battery_planner.optimizer import BatteryParams, optimize_refill, refill_price

from .test_real_saving import _coord, _load, _row


def _bp(**kw):
    return BatteryParams(capacity_kwh=30, min_soc=0.1, max_charge_kw=6, max_discharge_kw=10, eff_charge=0.97,
                         eff_discharge=0.97, wear_cost=0.15, idle_kw=0.16, hold_sleeps=True, min_grid_gain=8, **kw)


def _plan(soc, refill, price=None):
    price = price or [1.1] * 6 + [2.0] * 18
    n = len(price)
    return optimize_refill(price, [0.1] * n, [2.0] * n, [0.0] * n, [6.0] * n, soc, _bp(), 2.6, refill,
                           days=[0] * n)


def _used(plan):
    return sum(h.to_load for h in plan.hours)


def test_price_is_the_cheapest_hours_of_the_last_whole_night():
    t0 = datetime(2026, 1, 10)
    prices = {t0 + timedelta(hours=h): 3.0 for h in range(24)}
    prices |= {t0 + timedelta(days=1, hours=h): p for h, p in enumerate([1.5, 1.0, 1.2, 1.1, 1.3, 1.4, 9.0, 9.0])}
    price, day, hours = refill_price(prices, 20.0, 6.0)
    assert (day.day, hours) == (11, 4) and abs(price - 1.15) < 1e-9
    # Only a part of the night of the 11th is known: the night before counts
    part = {t: p for t, p in prices.items() if t < t0 + timedelta(hours=27)}
    assert refill_price(part, 20.0, 6.0)[:2] == (3.0, t0.date())
    # No room at all: every hour of the night, never more than there are
    assert refill_price(prices, 20.0, 0.0)[2] == 7
    assert refill_price({t: p for t, p in prices.items() if t.hour > 3}, 20.0, 6.0) is None


def test_stored_energy_is_used_when_the_refill_is_cheap():
    kept = _plan(28.5, None)
    assert _used(kept) == 0 and not kept.refill_used
    used = _plan(28.5, 1.1 / 0.97)
    assert _used(used) > 20 and used.refill_used


def test_too_small_a_gain_over_the_refill_keeps_the_energy():
    plan = _plan(28.5, 1.55)
    assert _used(plan) == 0
    assert 0 < plan.use_skipped[0]["vinst"] < 8


def test_the_guess_never_holds_back_a_charge():
    without, with_guess = _plan(3.0, None), _plan(3.0, 1.1 / 0.97)
    assert without.hours[-1].soc_end > 25
    assert [h.soc_end for h in with_guess.hours] == [h.soc_end for h in without.hours]
    assert not with_guess.refill_used


@pytest.mark.parametrize(("save_cheap", "manual"), [(True, None), (False, None), (True, "charge")])
async def test_coordinator_uses_the_guess_only_with_save_cheap(hass, freezer, monkeypatch, save_cheap, manual):
    monkeypatch.setattr(BatteryPlannerCoordinator, "manual", manual)
    mid = dt_util.start_of_local_day()
    freezer.move_to(mid + timedelta(hours=8, minutes=2))
    values = [1.1] * 6 + [2.0] * 18
    raw = [{"start": (mid + timedelta(hours=h)).isoformat(), "end": (mid + timedelta(hours=h + 1)).isoformat(),
            "value": v} for h, v in enumerate(values)]
    hass.states.async_set("sensor.price", "2", {"raw_today": raw, "raw_tomorrow": []})
    hist = {mid + timedelta(hours=h): _row(1.5) for h in range(-24 * 27, 8)}
    c = _coord(hass, price_entity="sensor.price", grid_import_entity="sensor.imp", grid_export_entity="sensor.exp",
               soc_entity="", capacity_kwh=20, save_cheap=save_cheap, min_grid_gain_kr=5)

    async def history():
        return hist

    c._history = history
    c._typical_price = lambda: 2.1
    await _load(c, {"soc": 12.0, "last_hour": (mid + timedelta(hours=7)).isoformat(),
                    "control": {}})
    data = await c._async_update_data()
    c.async_shutdown_listeners()
    used = sum(r["to_load"] for r in data["plan"])
    if save_cheap and not manual:
        assert used > 8
        assert data["refill"]["anvands"] and data["refill"]["pris"] == 1.1
        assert data["refill"]["natt"] == mid.date().isoformat()
    else:
        assert data["refill"] is None
        if manual:
            assert data["plan"][-1]["soc_end"] > 19.5        # "Ladda billigt" still fills the battery
