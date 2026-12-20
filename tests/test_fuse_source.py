"""Who limits the charge rate for the fuse: the own guard, the phase balancer or nobody."""

from datetime import timedelta
from unittest.mock import patch

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.battery_planner.const import DOMAIN
from custom_components.battery_planner.control import BATTERY_FIRST, CONTROL_GRID_CHARGE, Command

from .test_control import P, _inverter, _raw, _services

LIMIT = "sensor.batteri_tilldelad"
RATE = f"number.{P}_battery_first_charge_rate"


async def _setup(hass, **extra):
    prices = [1.0] * 24
    hass.states.async_set("sensor.price", "1.0", {"raw_today": _raw(0, prices), "raw_tomorrow": _raw(1, prices)})
    now_h = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hist = {now_h - timedelta(hours=i): {"imp": 1.0, "exp": 0.0, "heat": 0.0, "out": None, "fire": None}
            for i in range(1, 24 * 28)}
    entry = MockConfigEntry(domain=DOMAIN, data={
        "price_entity": "sensor.price", "grid_import_entity": "sensor.imp", "grid_export_entity": "sensor.exp",
        "capacity_kwh": 30, "min_soc_pct": 10, "max_charge_kw": 5, "max_discharge_kw": 5,
        "roundtrip_efficiency_pct": 90, "main_fuse_a": 16, "wear_cost": 0.0, "allow_export": False,
        "control_mode": CONTROL_GRID_CHARGE, "inverter_prefix": P, "control_slot": 1, **extra,
    })
    entry.add_to_hass(hass)
    _inverter(hass)
    svc = _services(hass)
    with patch("custom_components.battery_planner.coordinator.BatteryPlannerCoordinator._history", return_value=hist), \
            patch("homeassistant.helpers.storage.Store.async_load", return_value=None):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id], svc


def _charging(c):
    """Pretend the control mode charges 6 kW from the grid right now."""
    cmd = Command(BATTERY_FIRST, "02:00", "03:00", charge_pct=100, stop_pct=80, charge_kw=6.0, reason="laddar 6 kWh")
    c._command = cmd
    c.control.last = cmd
    return cmd


def _rates(svc):
    return [x.data["value"] for x in svc["number"] if x.data["entity_id"] == RATE]


async def test_balancer_sets_the_charge_rate(hass):
    hass.states.async_set(LIMIT, "2.0", {"unit_of_measurement": "kW"})
    c, svc = await _setup(hass, fuse_guard="fasbalanserare", balancer_limit_entity=LIMIT)
    cmd = _charging(c)
    assert c.charge_limit() == ("fasbalanserare", 2.0)
    assert c._charge_pct(cmd) == 40            # 2 of 5 kW

    # The request the balancer reads
    c.async_update_listeners()
    await hass.async_block_till_done()
    req = hass.states.get("sensor.batteriplanerare_laddbegaran")
    assert float(req.state) == 6.0
    assert req.attributes["klass"] == "planerad" and req.attributes["foljer_tilldelning"] is True
    assert req.attributes["giltig_till"]

    # The balancer gives more room: the rate is written at once
    svc["number"].clear()
    hass.states.async_set(LIMIT, "3.0", {"unit_of_measurement": "kW"})
    await hass.async_block_till_done()
    assert _rates(svc) == [60]
    g = hass.states.get("sensor.batteriplanerare_plan").attributes["sakring"]
    assert g["skydd"] == "fasbalanserare" and g["skydd_grans_kw"] == 3.0 and g["begransar"] is True
    assert hass.states.get("binary_sensor.batteriplanerare_sakringsskyddet_begransar_laddningen").state == "on"

    # Watts are converted
    hass.states.async_set(LIMIT, "4000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert c.charge_limit() == ("fasbalanserare", 4.0)

    # The balancer in failsafe (unavailable), without an own guard: no limit
    svc["number"].clear()
    hass.states.async_set(LIMIT, "unavailable")
    await hass.async_block_till_done()
    assert c.charge_limit() == ("ingen", None)
    assert _rates(svc) == [100]


async def test_stale_balancer_falls_back_to_the_own_guard(hass):
    for i, a in enumerate((3.0, 5.0, 3.0), 1):
        hass.states.async_set(f"sensor.fas{i}", str(a))
    hass.states.async_set(LIMIT, "1.0", {"unit_of_measurement": "kW"})
    c, _svc = await _setup(hass, fuse_guard="fasbalanserare", balancer_limit_entity=LIMIT,
                           phase_current_entities=["sensor.fas1", "sensor.fas2", "sensor.fas3"], phase_margin_a=1.0)
    assert c.guard is not None
    assert c.charge_limit()[0] == "fasbalanserare"
    later = dt_util.utcnow() + timedelta(seconds=120)
    with patch("custom_components.battery_planner.coordinator.dt_util.utcnow", return_value=later):
        src, kw = c.charge_limit()
    assert src == "eget_reserv" and kw == c.guard.limit_kw


async def test_guard_off_and_own_guard(hass):
    for i, a in enumerate((3.0, 15.0, 3.0), 1):
        hass.states.async_set(f"sensor.fas{i}", str(a))
    c, _svc = await _setup(hass, fuse_guard="av",
                           phase_current_entities=["sensor.fas1", "sensor.fas2", "sensor.fas3"], phase_margin_a=1.0)
    cmd = _charging(c)
    c.guard.limit_pct = 20
    assert c.charge_limit() == ("av", None)
    assert c._charge_pct(cmd) == 100
    # Not following the balancer: the request says so
    assert c.charge_request()["foljer_tilldelning"] is False
    with patch.object(c, "_opt", side_effect=lambda k: "eget" if k == "fuse_guard" else c.entry.data.get(k)):
        assert c.charge_limit() == ("eget", 1.0)
        assert c._charge_pct(cmd) == 20


async def test_request_is_zero_in_shadow_mode_and_when_full(hass):
    c, _svc = await _setup(hass)
    cmd = _charging(c)
    assert c.fuse_guard == "eget"
    assert c.charge_request()["kw"] == 6.0
    with patch.object(type(c), "real_soc_pct", return_value=80.0):
        assert c.charge_request()["kw"] == 0.0      # at its stop level
    with patch.object(type(c), "controlling", new=property(lambda self: False)):
        assert c.charge_request()["kw"] == 0.0
    assert cmd.charge_kw == 6.0


async def test_balancer_without_its_sensor_is_rejected(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {
        "price_entity": "sensor.price", "grid_import_entity": "sensor.imp", "grid_export_entity": "sensor.exp",
        "fuse_guard": "fasbalanserare",
    })
    assert result["type"] == "form" and result["errors"] == {"balancer_limit_entity": "balancer_entity"}
