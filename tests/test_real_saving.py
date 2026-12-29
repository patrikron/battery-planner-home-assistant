"""Riktig besparing: elen i batteriet räknas till vad den kostade."""
from datetime import timedelta
from types import SimpleNamespace

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.battery_planner.const import DOMAIN
from custom_components.battery_planner.coordinator import BatteryPlannerCoordinator
from custom_components.battery_planner.optimizer import BatteryParams, HourPlan, real_stock_step, without_battery


def _coord(hass, **data):
    entry = MockConfigEntry(domain=DOMAIN, data={"capacity_kwh": 10, "min_soc_pct": 10, "roundtrip_efficiency_pct": 100,
                                                 "wear_cost": 0.0, "soc_entity": "sensor.soc", **data})
    entry.add_to_hass(hass)
    return BatteryPlannerCoordinator(hass, entry)


def _row(imp, b_in=0.0, b_out=0.0):
    load, surplus = without_battery(imp, 0.0, 0.0, b_in, b_out)
    return {"imp": load, "exp": surplus, "heat": 0.0, "out": None, "fire": None, "pv": 0.0,
            "imp_raw": imp, "exp_raw": 0.0, "b_in": b_in, "b_out": b_out}


async def _load(c, state):
    async def load():
        return state

    c._store.async_load = load
    await c.async_load()


def test_hour_that_charges_and_discharges():
    bp = BatteryParams(capacity_kwh=10, eff_charge=1.0, eff_discharge=1.0)
    # 4 kWh for 4 kr, 2 more for 8 kr and 3 out: half of the 12 kr leaves
    assert real_stock_step(4.0, 4.0, 2.0, 3.0, 8.0, bp) == (3.0, 6.0, 2.0)


async def test_charging_day_is_zero_and_use_earns_the_margin(hass, freezer):
    freezer.move_to(dt_util.start_of_local_day() + timedelta(hours=12, minutes=1))
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    yesterday, today = now_h - timedelta(days=1), now_h - timedelta(hours=1)
    c = _coord(hass)
    await _load(c, {"last_hour": (yesterday - timedelta(hours=1)).isoformat()})
    hist = {yesterday: _row(5.0, b_in=4.0), today: _row(0.0, b_out=2.0)}
    prices = {yesterday: 2.0, today: 3.5}
    hass.states.async_set("sensor.soc", "30")          # 2 kWh left above the reserve
    c._book_finished_hours(hist, prices, {}, c.params)
    c.async_shutdown_listeners()
    days = c.state["days"]
    assert abs(days[yesterday.date().isoformat()]["real"]) < 1e-6
    assert abs(days[today.date().isoformat()]["real"] - 3.0) < 1e-6      # 7 kr avoided - 4 kr paid
    assert abs(c.state["real_stock"]["value"] - 4.0) < 1e-6


async def test_what_is_left_of_the_cost_is_booked_at_the_reserve(hass):
    c = _coord(hass)
    await _load(c, {"real_stock": {"kwh": 1.0, "value": 2.0}})
    t = dt_util.now()
    for unknown in ("unknown", "0"):                   # asleep or restarting: nothing is booked
        hass.states.async_set("sensor.soc", unknown)
        c._sync_real_stock(t, c.params)
        assert c.state["real_stock"]["value"] == 2.0
    hass.states.async_set("sensor.soc", "10")
    c._sync_real_stock(t, c.params)
    c.async_shutdown_listeners()
    assert c.state["real_stock"] == {"kwh": 0.0, "value": 0.0}
    assert c.state["days"][t.date().isoformat()]["real"] == -2.0


async def test_upgrade_moves_the_charge_cost_to_the_day_it_is_used(hass, freezer):
    freezer.move_to(dt_util.start_of_local_day() + timedelta(hours=12, minutes=1))
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    mid = dt_util.start_of_local_day()
    t22, t23, t11 = mid - timedelta(hours=2), mid - timedelta(hours=1), now_h - timedelta(hours=1)
    day1, day2 = t22.date().isoformat(), t11.date().isoformat()
    hour = {"grid_charge": 0.0, "solar_charge": 0.0, "to_load": 0.0, "to_grid": 0.0, "soc_end": 1.0, "saving": 0.0, "sell": 1.0}
    c = _coord(hass)
    # Booked as cash before: 4 kr paid at 22; 23 was never booked; 12 kr avoided the day after
    await _load(c, {"last_hour": t11.isoformat(), "stock": {"kwh": 0.0, "value": 0.0},
                    "hours": [{**hour, "start": t22.isoformat(), "price": 2.0},
                              {**hour, "start": t11.isoformat(), "price": 3.0}],
                    "days": {day1: {"real": -4.0}, day2: {"real": 12.0}}})
    hist = {t22: _row(3.0, b_in=2.0), t23: _row(3.0, b_in=2.0), t11: _row(0.0, b_out=4.0)}
    hass.states.async_set("sensor.soc", "10")
    c._book_finished_hours(hist, {}, {}, c.params)
    assert abs(c.state["days"][day1]["real"]) < 1e-6
    assert abs(c.state["days"][day2]["real"] - 4.0) < 1e-6     # 12 kr avoided - 8 kr paid
    c._book_finished_hours(hist, {}, {}, c.params)              # only once
    c.async_shutdown_listeners()
    assert abs(c.state["days"][day2]["real"] - 4.0) < 1e-6


async def test_hour_before_midnight_is_booked_at_the_plans_price(hass, freezer):
    mid = dt_util.start_of_local_day() + timedelta(days=1)
    freezer.move_to(mid + timedelta(minutes=1))
    t = mid - timedelta(hours=1)
    c = _coord(hass)
    row = {"start": t.isoformat(), "price": 2.0, "sell": 1.0, "load": 1.0, "grid_charge": 0.0, "solar_charge": 0.0,
           "to_load": 0.0, "to_grid": 0.0}
    await _load(c, {"last_hour": (t - timedelta(hours=1)).isoformat(), "plan": [row],
                    "real_stock": {"kwh": 0.0, "value": 0.0}})
    hass.states.async_set("sensor.soc", "40")
    c._book_finished_hours({t: _row(4.0, b_in=3.0)}, {mid: 9.0}, {}, c.params)   # yesterday is gone from the prices
    c.async_shutdown_listeners()
    assert c.state["last_hour"] == t.isoformat()
    assert abs(c.state["real_stock"]["value"] - 6.0) < 1e-6


async def test_a_started_day_is_remembered_until_midnight_or_a_higher_limit(hass):
    c = _coord(hass)
    await _load(c, {})
    today = dt_util.now().date()
    idle = SimpleNamespace(hours=[HourPlan(0, 5.0, 5.0)])
    using = SimpleNamespace(hours=[HourPlan(0, 5.0, 4.0, to_load=1.0)])
    bp = BatteryParams(capacity_kwh=10, min_grid_gain=8)
    c._note_use_day(today, idle, bp)
    assert c._run_days(today, bp) == set()
    c._note_use_day(today, using, bp)
    assert c._run_days(today, bp) == {today}
    assert c._run_days(today + timedelta(days=1), bp) == set()
    assert c._run_days(today, BatteryParams(capacity_kwh=10, min_grid_gain=9)) == set()
    assert c._run_days(today, BatteryParams(capacity_kwh=10, min_grid_gain=5)) == {today}
    c.async_shutdown_listeners()


async def test_the_evening_is_finished_when_little_is_left(hass, freezer):
    """The whole flow: the day passes the limit at 18, and is not stopped at 22."""
    mid = dt_util.start_of_local_day()

    def raw(day, values):
        return [{"start": (mid + timedelta(days=day, hours=h)).isoformat(),
                 "end": (mid + timedelta(days=day, hours=h + 1)).isoformat(), "value": v} for h, v in enumerate(values)]

    flat = raw(0, [1.0] * 24), raw(1, [1.0] * 24)
    hass.states.async_set("sensor.price", "3", {"raw_today": raw(0, [2.0] * 18 + [4.0] * 6), "raw_tomorrow": raw(1, [2.0] * 24)})
    hass.states.async_set("sensor.sell", "1", {"raw_today": flat[0], "raw_tomorrow": flat[1]})
    c = _coord(hass, price_entity="sensor.price", sell_entity="sensor.sell", grid_import_entity="sensor.imp",
               grid_export_entity="sensor.exp", soc_entity="", save_cheap=True, min_grid_gain_kr=5, capacity_kwh=20)
    hist = {mid + timedelta(hours=h): _row(1.0) for h in range(-24 * 27, 18)}

    async def history():
        return hist

    c._history = history
    await _load(c, {"soc": 15.0})

    async def used_now(hour):
        freezer.move_to(mid + timedelta(hours=hour, minutes=2))
        data = await c._async_update_data()
        return data["plan"][0]["to_load"], data

    assert (await used_now(18))[0] > 0.5
    c.state["soc"] = 10.0
    kwh, data = await used_now(22)
    assert kwh > 0.5
    use_day = c.state.pop("use_day")                    # without the memory the battery stops here
    assert (await used_now(22))[0] == 0
    assert use_day == {"day": mid.date().isoformat(), "limit": 5.0}
    c.async_shutdown_listeners()


def _kr(c, day):
    return c._real_saving(c.state["days"][day])


async def test_wear_can_be_left_out_and_own_consumption_only_counts_without_sun(hass):
    t = dt_util.now()
    day = t.date().isoformat()
    for wear, expect in ((True, 5.7 - 0.6), (False, 6.0 - 0.6)):
        c = _coord(hass, wear_cost=0.15, idle_consumption_w=200, real_saving_wear=wear)
        await _load(c, {})
        assert c._real_saving({}) is None                                   # no real battery that day
        c.state["days"][day] = {"real": 6.0}
        dark, sun, asleep = ({"awake": a, "sun": s} for a, s in ((True, False), (True, True), (False, False)))
        c._book_real_costs(t, {**dark, "b_out": 2.0}, 3.0, c.params)        # 0.3 kr wear, 0.6 kr own consumption
        c._book_real_costs(t, sun, 3.0, c.params)
        c._book_real_costs(t, asleep, 3.0, c.params)
        c.async_shutdown_listeners()
        assert abs(_kr(c, day) - expect) < 1e-6


async def test_measured_own_consumption_goes_before_the_setting(hass):
    t = dt_util.now()
    c = _coord(hass, idle_consumption_w=160)
    await _load(c, {})
    for own, expect in ((0.07, 0.21), (0.0, 0.21), (None, 0.21 + 0.48)):
        c._book_real_costs(t, {"awake": True, "sun": False, "own_kwh": own}, 3.0, c.params)
        assert abs(c.state["days"].get(t.date().isoformat(), {})["real_idle"] - expect) < 1e-6
    c.async_shutdown_listeners()


async def test_upgrade_books_the_costs_once_from_either_version(hass, freezer):
    freezer.move_to(dt_util.start_of_local_day() + timedelta(hours=12, minutes=1))
    t = dt_util.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    day = t.date().isoformat()
    hour = {"start": t.isoformat(), "price": 3.0, "sell": 1.0, "grid_charge": 0.0, "solar_charge": 0.0, "to_load": 0.0,
            "to_grid": 0.0, "soc_end": 1.0, "saving": 0.0}
    for extra in ({}, {"real_stock": {"kwh": 0.0, "value": 0.0}}):          # 0.19.1 and 0.20.0
        c = _coord(hass, wear_cost=0.15, idle_consumption_w=200)
        await _load(c, {"last_hour": t.isoformat(), "stock": {"kwh": 0.0, "value": 0.0}, "hours": [dict(hour)],
                        "days": {day: {"real": 6.0}}, **extra})
        for _ in range(2):
            c._book_finished_hours({t: {**_row(0.0, b_out=2.0), "awake": True, "sun": False}}, {}, {}, c.params)
        c.async_shutdown_listeners()
        assert abs(_kr(c, day) - 5.1) < 1e-6


async def test_history_tells_awake_sun_and_own_consumption(hass):
    from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_import_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=6)
    hours = [start + timedelta(hours=i) for i in range(4)]
    for eid in ("sensor.imp", "sensor.exp", "sensor.bin", "sensor.bout"):
        async_import_statistics(hass, StatisticMetaData(
            has_mean=False, has_sum=True, name=None, source="recorder", statistic_id=eid,
            unit_of_measurement="kWh", mean_type=0, unit_class="energy"),
            [StatisticData(start=t, state=float(i), sum=float(i) if eid == "sensor.imp" else 0.0) for i, t in enumerate(hours)])
    for eid, unit, cls, means in (("sensor.inv_battery_voltage", "V", "voltage", (74.0, 73.0, 23.0, None)),
                                  ("sensor.inv_pv_power", "W", "power", (0.0, 60.0, 0.0, 0.0)),
                                  ("sensor.inv_battery_power", "W", "power", (-1232.0, 0.0, 0.0, None)),
                                  ("sensor.inv_ac_output_power", "kW", "power", (1.062, 0.1, 0.0, None))):
        async_import_statistics(hass, StatisticMetaData(
            has_mean=True, has_sum=False, name=None, source="recorder", statistic_id=eid,
            unit_of_measurement=unit, mean_type=1, unit_class=cls),
            [StatisticData(start=t, mean=m, min=m, max=m) for t, m in zip(hours, means) if m is not None])
    await async_wait_recording_done(hass)
    c = _coord(hass, grid_import_entity="sensor.imp", grid_export_entity="sensor.exp", battery_energy_in_entity="sensor.bin",
               battery_energy_out_entity="sensor.bout", inverter_prefix="inv")
    hist = await c._history()
    c.async_shutdown_listeners()
    got = [(hist[dt_util.as_local(t)]["awake"], hist[dt_util.as_local(t)]["sun"]) for t in hours]
    assert got == [(True, False), (True, True), (False, False), (False, False)]   # deep sleep reports nothing
    own = [hist[dt_util.as_local(t)]["own_kwh"] for t in hours]
    assert abs(own[0] - 0.17) < 1e-6 and own[1:] == [0.0, 0.0, None]


async def test_planned_saving_keeps_the_cost_of_energy_left_in_the_battery(hass, freezer):
    """Charging for days without known prices is not a loss, and stored energy is no free gain."""
    mid = dt_util.start_of_local_day()

    def raw(day, values):
        return [{"start": (mid + timedelta(days=day, hours=h)).isoformat(),
                 "end": (mid + timedelta(days=day, hours=h + 1)).isoformat(), "value": v} for h, v in enumerate(values)]

    hass.states.async_set("sensor.sell", "1", {"raw_today": raw(0, [0.1] * 24), "raw_tomorrow": raw(1, [0.1] * 24)})
    hist = {mid + timedelta(hours=h): _row(1.0) for h in range(-24 * 27, 21)}
    freezer.move_to(mid + timedelta(hours=21, minutes=2))

    async def history():
        return hist

    async def plan(tomorrow, terminal, state):
        hass.states.async_set("sensor.price", "4", {"raw_today": raw(0, [4.0] * 24), "raw_tomorrow": raw(1, tomorrow)})
        c = _coord(hass, price_entity="sensor.price", sell_entity="sensor.sell", grid_import_entity="sensor.imp",
                   grid_export_entity="sensor.exp", soc_entity="", capacity_kwh=20)
        c._history = history
        c._terminal_value = lambda *_: terminal
        await _load(c, state)
        data = await c._async_update_data()
        c.async_shutdown_listeners()
        return data

    # An empty battery is filled at the end of tomorrow, and nothing is used before the prices end
    data = await plan([4.0] * 20 + [2.0] * 4, 5.0, {"soc": 2.0})
    assert sum(r["grid_charge"] * r["price"] for r in data["plan"]) > 20
    assert abs(data["planned_saving"]) < 0.01
    # Energy that cost 3 kr is used at 4 kr: 1 kr per kWh, not 4
    data = await plan([4.0] * 24, 0.0, {"soc": 12.0, "stock": {"kwh": 10.0, "value": 30.0}})
    assert abs(sum(r["to_load"] for r in data["plan"]) - 10) < 0.3
    assert abs(data["planned_saving"] - 10.0) < 0.3


async def test_estimate_pays_for_energy_charged_outside_the_plan(hass, freezer):
    """The virtual battery never booked this charge, so its own stock says the energy was free."""
    freezer.move_to(dt_util.start_of_local_day() + timedelta(hours=12, minutes=1))
    day = dt_util.now().date().isoformat()
    state = {"soc": 9.0, "stock": {"kwh": 8.0, "value": 0.0}, "real_stock": {"kwh": 8.0, "value": 8.0},
             "savings": {day: 5.0}, "days": {day: {"real": 2.0}}}
    c = _coord(hass, control_mode="natladdning", battery_energy_in_entity="sensor.bin",
               battery_energy_out_entity="sensor.bout")
    await _load(c, state)
    stock = c.state["stock"]
    hass.states.async_set("sensor.soc", "90")
    c._sync_virtual(3.0, 1.0)
    assert stock == {"kwh": 8.0, "value": 8.0}
    hass.states.async_set("sensor.soc", "50")                    # half is used: half the cost is left
    c._sync_virtual(3.0, 1.0)
    assert abs(stock["kwh"] - 4.0) < 1e-9 and abs(stock["value"] - 4.0) < 1e-9
    hass.states.async_set("sensor.soc", "100")                   # 1 kWh more, not booked yet
    c._sync_virtual(3.0, 1.0)
    assert abs(stock["value"] - 11.0) < 1e-9
    c._sync_virtual(3.0, 1.0, 2.0)                                # the same from solar surplus
    assert abs(stock["value"] - 9.0) < 1e-9
    c.state["real_stock"] = {"kwh": 0.0, "value": 0.0}            # started from the reserve this hour
    hass.states.async_set("sensor.soc", "30")
    c._sync_virtual(3.0, 1.0)
    assert abs(stock["value"] - 6.0) < 1e-9
    # "Beräknat" goes on from the same figure as "Sparat idag"
    c._saving_rest_today, c._saving_ahead = 1.0, 0.0
    c.state["plan"] = []
    out = c._summary(SimpleNamespace(grid_gain=None, use_skipped=[]))
    c.async_shutdown_listeners()
    assert out["real_saving_today"] == 2.0 and out["saving_today_fc"] == 3.0
    assert out["saving_parts"]["idag"]["bokfort_kr"] == 2.0


async def test_tomorrows_saving_is_after_the_charge_cost(hass, freezer):
    """Full plan: a battery charged at 1 kr/kWh and used tomorrow at 4 kr saves 3 kr per kWh."""
    mid = dt_util.start_of_local_day()
    freezer.move_to(mid + timedelta(hours=21, minutes=2))

    def raw(d, values):
        return [{"start": (mid + timedelta(days=d, hours=h)).isoformat(),
                 "end": (mid + timedelta(days=d, hours=h + 1)).isoformat(), "value": v} for h, v in enumerate(values)]

    hass.states.async_set("sensor.price", "2", {"raw_today": raw(0, [2.0] * 24), "raw_tomorrow": raw(1, [2.0] * 12 + [4.0] * 12)})
    hass.states.async_set("sensor.sell", "0", {"raw_today": raw(0, [0.0] * 24), "raw_tomorrow": raw(1, [0.0] * 24)})
    hass.states.async_set("sensor.soc", "90")
    hist = {mid + timedelta(hours=h): _row(1.0) for h in range(-24 * 27, 21)}
    c = _coord(hass, price_entity="sensor.price", sell_entity="sensor.sell", grid_import_entity="sensor.imp",
               grid_export_entity="sensor.exp", control_mode="natladdning", save_cheap=True,
               battery_energy_in_entity="sensor.bin", battery_energy_out_entity="sensor.bout")

    async def history():
        return hist

    c._history = history
    c._terminal_value = lambda *_: 0.0
    await _load(c, {"soc": 9.0, "stock": {"kwh": 8.0, "value": 0.0}, "real_stock": {"kwh": 8.0, "value": 8.0},
                    "last_hour": (mid + timedelta(hours=20)).isoformat()})
    data = await c._async_update_data()
    c.async_shutdown_listeners()
    p = data["saving_parts"]["imorgon"]
    assert p["till_huset_kwh"] > 5
    # 1 kr for every kWh taken out, on top of what charging tomorrow itself puts in
    assert p["lager_kr"] < -4.9
    assert abs(data["saving_tomorrow_fc"] - (p["till_huset_kr"] - p["natladdning_kr"] + p["lager_kr"]
                                             - p["slitage_kr"] - p["egenforbrukning_kr"])) < 0.05


async def test_insights_show_the_real_battery_and_keep_shadow_days_apart(hass, freezer):
    freezer.move_to(dt_util.start_of_local_day().replace(year=2026, month=12, day=19) + timedelta(hours=12))
    days = {"2026-12-16": {"grid": 110.0, "solar": 100.0, "batt": 70.0},
            "2026-12-17": {"grid": 110.0, "solar": 100.0, "batt": 80.0, "real": 9.0, "real_wear": 1.0, "real_idle": 2.0},
            "2026-12-18": {"grid": 110.0, "solar": 100.0, "batt": 95.0},      # the real battery stood still
            "2026-12-19": {"grid": 50.0, "solar": 40.0, "batt": 40.0, "real": -1.0},
            "2026-12-20": {"load_fc": 40.0}}
    result = SimpleNamespace(hours=[], grid_gain=None, use_skipped=[], grid_skipped=False, grid_run=False)

    async def summary(**data):
        c = _coord(hass, **data)
        await _load(c, {"days": {k: dict(v) for k, v in days.items()}})
        c._saving_ahead = 0.0
        c.async_shutdown_listeners()
        return c._summary(result)

    out = await summary(battery_energy_in_entity="sensor.b_in", battery_energy_out_entity="sensor.b_out")
    tot = out["scenarios"]["totalt"]
    assert (tot["bara_nat"], tot["sol"], tot["sol_batteri"], tot["dagar"]) == (380.0, 340.0, 335.0, 4)
    assert (tot["batteri_kr"], tot["batteri_dagar"], tot["batteri_fran"]) == (5.0, 3, "2026-12-17")
    assert (tot["skugga_kr"], tot["skugga_dagar"]) == (30.0, 1)
    assert tot["batteri_kr"] == out["real_saving_month"]
    assert out["scenarios"]["idag"]["batteri_kr"] == out["real_saving_today"] == -1.0
    assert out["scenarios"]["idag"]["skugga_dagar"] == 0
    assert [out["days"][k].get("real_net") for k in sorted(days)[:4]] == [None, 6.0, 0.0, -1.0]

    # Only a virtual battery: as before
    for d in days.values():
        for k in ("real", "real_wear", "real_idle"):
            d.pop(k, None)
    out = await summary()
    assert out["scenarios"]["totalt"] == {"bara_nat": 380.0, "sol": 340.0, "sol_batteri": 285.0, "dagar": 4}
    assert out["days"] == days
