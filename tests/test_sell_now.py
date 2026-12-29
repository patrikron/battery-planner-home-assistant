from datetime import timedelta
from unittest.mock import patch

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.battery_planner.const import DOMAIN
from custom_components.battery_planner.optimizer import BatteryParams, sell_hour


def _raw(day_offset, values):
    base = dt_util.start_of_local_day() + timedelta(days=day_offset)
    return [{"start": (base + timedelta(hours=h)).isoformat(),
             "end": (base + timedelta(hours=h + 1)).isoformat(), "value": v} for h, v in enumerate(values)]


def test_sell_hour_covers_house_then_exports_down_to_reserve():
    bp = BatteryParams(capacity_kwh=30, min_soc=0.1, eff_charge=1.0, eff_discharge=1.0,
                       max_discharge_kw=10, export_limit_kwh=11.04)
    hp = sell_hour(10.0, 3.0, 2.0, 1.5, 0.0, bp)
    assert hp.to_load == 1.5
    assert abs(hp.to_grid - 5.5) < 1e-9      # 10 - 3 reserve = 7 kWh, 1.5 to the house
    assert abs(hp.soc_end - 3.0) < 1e-9
    half = sell_hour(30.0, 3.0, 2.0, 1.0, 0.0, bp, share=0.5)
    assert abs(half.to_load + half.to_grid - 5.0) < 1e-9  # 10 kW for half an hour
    capped = sell_hour(30.0, 3.0, 2.0, 0.0, 8.0, bp)
    assert abs(capped.to_grid - 3.04) < 1e-9  # fuse: 11.04 minus 8 kWh solar export


async def _setup(hass):
    prices = [2.0] * 6 + [4.5] * 3 + [3.0] * 7 + [6.0] * 5 + [3.0] * 3
    hass.states.async_set("sensor.price", "3.0", {"raw_today": _raw(0, prices), "raw_tomorrow": _raw(1, prices)})
    hass.states.async_set("sensor.sell", "1.0", {"raw_today": _raw(0, [1.0] * 24), "raw_tomorrow": _raw(1, [1.0] * 24)})
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hist = {now_h - timedelta(hours=i): {"imp": 1.0, "exp": 0.0, "heat": 0.0, "out": None, "fire": None}
            for i in range(1, 24 * 28)}
    entry = MockConfigEntry(domain=DOMAIN, data={
        "price_entity": "sensor.price", "sell_entity": "sensor.sell",
        "grid_import_entity": "sensor.imp", "grid_export_entity": "sensor.exp",
        "capacity_kwh": 15.36, "min_soc_pct": 10, "max_charge_kw": 5, "max_discharge_kw": 5,
        "roundtrip_efficiency_pct": 90, "main_fuse_a": 16, "wear_cost": 0.0, "allow_export": False,
    })
    entry.add_to_hass(hass)
    return entry, hist


async def test_switches_and_tomorrow_saving(hass):
    entry, hist = await _setup(hass)
    with patch("custom_components.battery_planner.coordinator.BatteryPlannerCoordinator._history", return_value=hist):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        plan = hass.states.get("sensor.batteriplanerare_plan")
        assert plan.attributes["beraknad_besparing_imorgon"] is not None
        assert plan.attributes["beraknad_besparing_imorgon"] > 0

        # "Sälj nu": this hour sells to the grid although export is off
        coord = hass.data[DOMAIN][entry.entry_id]
        coord.state["soc"] = 15.0
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.batteriplanerare_salj_nu"}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get("switch.batteriplanerare_salj_nu").state == "on"
        row = coord.data["plan"][0]
        assert row["sell_now"] is True and row["to_grid"] > 0
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.batteriplanerare_salj_nu"}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get("switch.batteriplanerare_salj_nu").state == "off"
        assert "sell_now" not in coord.data["plan"][0]

        # "Tillåt export" writes the option and reloads
        assert hass.states.get("switch.batteriplanerare_tillat_export").state == "off"
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.batteriplanerare_tillat_export"}, blocking=True)
        await hass.async_block_till_done()
        assert entry.options["allow_export"] is True
        assert entry.options["capacity_kwh"] == 15.36
        assert hass.states.get("switch.batteriplanerare_tillat_export").state == "on"


async def test_save_cheap_switch_and_options_agree(hass):
    entry, hist = await _setup(hass)
    sw = "switch.batteriplanerare_spara_billig_el"
    with patch("custom_components.battery_planner.coordinator.BatteryPlannerCoordinator._history", return_value=hist):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get(sw).state == "off"

        # The switch writes the option, keeps the others, and the new plan uses it
        await hass.services.async_call("switch", "turn_on", {"entity_id": sw}, blocking=True)
        await hass.async_block_till_done()
        assert entry.options["save_cheap"] is True
        assert entry.options["capacity_kwh"] == 15.36 and entry.options["allow_export"] is False
        assert hass.states.get(sw).state == "on"
        coord = hass.data[DOMAIN][entry.entry_id]
        assert coord.params.hold_sleeps is True

        # Already on: no reload
        await hass.services.async_call("switch", "turn_on", {"entity_id": sw}, blocking=True)
        await hass.async_block_till_done()
        assert hass.data[DOMAIN][entry.entry_id] is coord

        # Changed in the options form: the switch follows
        hass.config_entries.async_update_entry(entry, options={**entry.options, "save_cheap": False})
        await hass.async_block_till_done()
        assert hass.states.get(sw).state == "off"
