from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.battery_planner.const import DOMAIN
from custom_components.battery_planner.loads import follow_schedule, read_schedule


def test_schedule_is_read_and_spread_within_the_fuse():
    h0 = datetime(2026, 11, 12, 20, 0, tzinfo=timezone.utc)
    horizon = [h0 + timedelta(hours=i) for i in range(5)]
    raw = [{"start": (h0 + timedelta(minutes=15)).isoformat(), "end": (h0 + timedelta(hours=4)).isoformat(), "kwh": 15.0},
           {"start": "trasig", "end": None, "kwh": 1}, {"start": h0.isoformat(), "end": h0.isoformat(), "kwh": 2}]
    periods = read_schedule(raw)
    assert len(periods) == 1
    out = follow_schedule(periods, horizon, [0.5, 0.5, 9.0, 0.5, 0.5], 11.0)
    assert [round(v, 2) for v in out] == [3.0, 4.0, 2.0, 4.0, 0.0]
    assert read_schedule(None) is None and read_schedule([]) == []


def _raw(day_offset, values):
    base = dt_util.start_of_local_day() + timedelta(days=day_offset)
    return [{"start": (base + timedelta(hours=h)).isoformat(), "value": v} for h, v in enumerate(values)]


def _periods(start, hours, kwh):
    return {"perioder": [{"start": start.isoformat(), "end": (start + timedelta(hours=hours)).isoformat(), "kwh": kwh}]}


async def test_the_plan_follows_the_schedule(hass, freezer):
    freezer.move_to("2026-11-12T11:20:00+00:00")
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.price", "3", {"raw_today": _raw(0, [1.0] * 24), "raw_tomorrow": _raw(1, [1.0] * 24)})
    hass.states.async_set("sensor.car_soc", "50")
    hass.states.async_set("binary_sensor.plug", "on")
    start = now_h + timedelta(hours=6, minutes=30)
    hass.states.async_set("sensor.schedule", start.isoformat(), _periods(start, 2, 10.0))
    hist = {now_h - timedelta(hours=i): {"imp": 1.0, "exp": 0.0, "heat": 0.0, "out": None, "fire": None}
            for i in range(1, 24 * 28)}
    entry = MockConfigEntry(domain=DOMAIN, data={
        "price_entity": "sensor.price", "grid_import_entity": "sensor.imp", "grid_export_entity": "sensor.exp",
        "car_soc_entity": "sensor.car_soc", "car_plug_entity": "binary_sensor.plug", "car_target_pct": 100,
        "car_schedule_entity": "sensor.schedule"})
    entry.add_to_hass(hass)
    with patch("custom_components.battery_planner.coordinator.BatteryPlannerCoordinator._history", return_value=hist):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        c = hass.data[DOMAIN][entry.entry_id]
        rows = lambda: {dt_util.parse_datetime(r["start"]): r["car"] for r in c.data["plan"] if r["car"] > 0}  # noqa: E731
        assert rows() == {now_h + timedelta(hours=6): 2.5, now_h + timedelta(hours=7): 5.0, now_h + timedelta(hours=8): 2.5}
        car = c.data["car"]
        assert car["kalla"] == "schema" and car["planerat_kwh"] == 10.0
        assert dt_util.parse_datetime(car["schema"][0]["start"]) == start

        # Only a real change plans again
        with patch.object(c, "async_request_refresh") as refresh:
            hass.states.async_set("sensor.schedule", start.isoformat(), {**_periods(start, 2, 10.2), "laddstatus": "x"})
            await hass.async_block_till_done()
            assert not refresh.called
            later = start + timedelta(hours=3)
            hass.states.async_set("sensor.schedule", later.isoformat(), _periods(later, 2, 10.0))
            await hass.async_block_till_done()
            assert refresh.called
        await c.async_refresh()
        assert min(rows()) == now_h + timedelta(hours=9)

        # Nothing planned: no car. Unplugged: no car. Sensor gone: the planner picks the hours itself.
        hass.states.async_set("sensor.schedule", "unknown", {"perioder": []})
        await c.async_refresh()
        assert rows() == {} and c.data["car"]["kalla"] == "schema"
        hass.states.async_set("sensor.schedule", later.isoformat(), _periods(later, 2, 10.0))
        hass.states.async_set("binary_sensor.plug", "off")
        await c.async_refresh()
        assert rows() == {}
        hass.states.async_set("binary_sensor.plug", "on")
        hass.states.async_set("sensor.schedule", "unavailable")
        await c.async_refresh()
        assert rows() and c.data["car"]["kalla"] == "planeraren" and "schema" not in c.data["car"]
        assert await hass.config_entries.async_unload(entry.entry_id)
