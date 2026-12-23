"""Senaste laddningen: vad den kostade."""
from datetime import timedelta

from homeassistant.util import dt as dt_util

from .test_real_saving import _coord, _load, _row


def _hour(t, price, grid=0.0, sun=0.0):
    return {"start": t.isoformat(), "price": price, "sell": 1.0, "grid_charge": grid, "solar_charge": sun,
            "to_load": 0.0, "to_grid": 0.0, "soc_end": 5.0, "saving": 0.0}


async def test_real_session_costs_price_and_loss(hass):
    mid = dt_util.start_of_local_day()
    at = lambda h: mid + timedelta(hours=h)  # noqa: E731
    c = _coord(hass, battery_energy_in_entity="sensor.bin")
    await _load(c, {"hours": [_hour(at(h), p, grid=9.0) for h, p in ((0, 9.0), (1, 9.0), (3, 2.0), (4, 3.0), (5, 9.0))]})
    hist = {at(0): _row(5.0, b_in=4.0),                                   # an older session
            at(3): {**_row(2.0, b_in=1.0), "own_kwh": 0.5, "sun": False},
            at(4): {**_row(5.0, b_in=3.0), "own_kwh": 0.5, "sun": True},   # the sun covers the loss
            at(5): _row(1.0, b_in=0.1)}                                    # trickle
    c._charged = c._last_charge(hist)
    s = c._charge_status()
    assert (s["fran"], s["till"]) == (at(3).isoformat(), at(5).isoformat())
    assert (s["kwh"], s["nat_kwh"], s["sol_kwh"], s["forlust_kwh"]) == (4.0, 4.0, 0.0, 0.5)
    assert s["kostnad_kr"] == 12.0 and s["kr_per_kwh"] == 3.0 and s["pagar"] is False
    c.state["plan"] = [{"start": at(5).isoformat(), "grid_charge": 2.0, "solar_charge": 0.0}]
    assert c._charge_status()["pagar"] is True
    c.async_shutdown_listeners()


async def test_solar_charge_is_free_and_split(hass):
    t = dt_util.start_of_local_day()
    c = _coord(hass, battery_energy_in_entity="sensor.bin")
    await _load(c, {"hours": [_hour(t, 2.0)]})
    # 3 kWh in, 1 of them bought
    c._charged = c._last_charge({t: {"imp_raw": 1.0, "exp_raw": 0.0, "b_in": 3.0, "b_out": 0.0, "sun": True}})
    s = c._charge_status()
    assert (s["nat_kwh"], s["sol_kwh"], s["kostnad_kr"]) == (1.0, 2.0, 2.0)
    c.async_shutdown_listeners()


async def test_virtual_battery_and_nothing_charged(hass):
    t = dt_util.start_of_local_day()
    c = _coord(hass)
    await _load(c, {"hours": [_hour(t, 2.0, grid=2.0, sun=2.0)]})
    c._charged = c._last_charge({})
    assert c._charge_status()["kostnad_kr"] == 4.0 and c._charge_status()["kr_per_kwh"] == 1.0
    c.state["hours"] = []
    c._charged = c._last_charge({})
    assert c._charge_status() is None
    c.async_shutdown_listeners()


async def test_hour_before_midnight_waits_for_its_statistics(hass, freezer):
    """The first run after midnight has no statistics for 23-24 and replaces the plan."""
    mid = dt_util.start_of_local_day()
    last = mid - timedelta(hours=1)

    def raw(day, value):
        return [{"start": (mid + timedelta(days=day, hours=h)).isoformat(), "value": value} for h in range(24)]

    hist = {mid + timedelta(hours=h): _row(1.0) for h in range(-24 * 27, -1)}

    async def history():
        return hist

    c = _coord(hass, price_entity="sensor.price", grid_import_entity="sensor.imp", grid_export_entity="sensor.exp",
               soc_entity="", battery_energy_in_entity="sensor.bin")
    c._history = history
    await _load(c, {"last_hour": (last - timedelta(hours=1)).isoformat()})
    hass.states.async_set("sensor.price", "2", {"raw_today": raw(-1, 2.0), "raw_tomorrow": raw(0, 4.0)})
    freezer.move_to(last + timedelta(minutes=45))
    await c._async_update_data()
    hass.states.async_set("sensor.price", "4", {"raw_today": raw(0, 4.0)})
    freezer.move_to(mid + timedelta(seconds=5))
    await c._async_update_data()
    hist[last] = _row(4.0, b_in=3.0)
    freezer.move_to(mid + timedelta(minutes=1))
    data = await c._async_update_data()
    c.async_shutdown_listeners()
    assert c.state["hours"][-1]["start"] == last.isoformat() and c.state["hours"][-1]["price"] == 2.0
    assert data["last_charge"]["kostnad_kr"] == 6.0
    assert c.state["unbooked"] == []
