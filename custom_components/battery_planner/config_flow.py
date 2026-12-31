"""Config flow for Batteriplanerare."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_AHEAD_KR, CONF_ALLOW_EXPORT, CONF_CAPACITY, CONF_EFFICIENCY, CONF_EXPORT_ENTITY, CONF_FIRE_ENTITY, CONF_IDLE_W, CONF_MIN_GRID_GAIN, CONF_WAKE_COST, CONF_SAVE_CHEAP, CONF_REAL_WEAR,
    CONF_FIRE_THRESHOLD, CONF_FUSE_A, CONF_HEATING_ENTITIES, CONF_OUTDOOR_ENTITY, CONF_WEATHER_ENTITY,
    CONF_CAR_CAPACITY, CONF_CAR_ENERGY_ENTITY, CONF_CAR_PLUG_ENTITY, CONF_CAR_POWER, CONF_CAR_READY_BY, CONF_CAR_SCHEDULE_ENTITY,
    CONF_CAR_SOC_ENTITY, CONF_CAR_TARGET_ENTITY, CONF_CAR_TARGET_PCT, CONF_VVB_ENERGY_ENTITY, CONF_VVB_PLAN_ENTITY,
    CONF_IMPORT_ENTITY, CONF_MAX_CHARGE, CONF_MAX_DISCHARGE, CONF_MIN_SOC, CONF_PRICE_ENTITY,
    CONF_SELL_ENTITY, CONF_WEAR_COST, DEFAULTS, DOMAIN, NAME, CONF_PV_ENTITY, CONF_USE_SOLAR_FORECAST,
    CONF_MAX_SOC, CONF_BATTERY_PRICE, CONF_LIFETIME_MWH, CONF_SELL_MARGIN, CONF_SELL_BUFFER,
    CONF_SPARE_HEAT_KW, CONF_SPARE_BUFFER,
    CONF_PHASE_ENTITIES, CONF_PHASE_MARGIN, CONF_SOC_ENTITY, CONF_BATT_IN_ENTITY, CONF_BATT_OUT_ENTITY,
    CONF_CONTROL_MODE, CONF_CONTROL_SLOT, CONF_INVERTER_PREFIX, CONF_CHARGE_FULL_KW, CONF_BATT_POWER_ENTITY,
    CONF_GRID_REWARD_ENTITY, CONF_GRID_REWARD_REASON, CONF_SLEEP_HOLD, CONF_FUSE_GUARD, CONF_BALANCER_LIMIT_ENTITY, GUARD_BALANCER, GUARD_OFF, GUARD_OWN,
)
from .control import CONTROL_FULL, CONTROL_GRID_CHARGE, CONTROL_OFF

CONTROL_LABELS = [
    selector.SelectOptionDict(value=CONTROL_OFF, label="Av (skuggläge, skriver ingenting)"),
    selector.SelectOptionDict(value=CONTROL_GRID_CHARGE, label="Styr bara nätladdningen"),
    selector.SelectOptionDict(value=CONTROL_FULL, label="Styr hela dygnet (ladda, spara, sälja)"),
]


GUARD_LABELS = [
    selector.SelectOptionDict(value=GUARD_OWN, label="Eget (strömsensorerna per fas)"),
    selector.SelectOptionDict(value=GUARD_BALANCER, label="Fasbalanseraren (dess tilldelning för batteriet)"),
    selector.SelectOptionDict(value=GUARD_OFF, label="Av"),
]


def _num(lo, hi, step, unit=None):
    unit_kw = {"unit_of_measurement": unit} if unit else {}
    return selector.NumberSelector(selector.NumberSelectorConfig(
        min=lo, max=hi, step=step, mode=selector.NumberSelectorMode.BOX, **unit_kw))


def _schema(d: dict[str, Any]) -> vol.Schema:
    sensor = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
    g = lambda k: d.get(k, DEFAULTS.get(k))  # noqa: E731
    fields = {
        vol.Required(CONF_PRICE_ENTITY, default=d.get(CONF_PRICE_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_SELL_ENTITY, default=d.get(CONF_SELL_ENTITY, vol.UNDEFINED)): sensor,
        vol.Required(CONF_IMPORT_ENTITY, default=d.get(CONF_IMPORT_ENTITY, vol.UNDEFINED)): sensor,
        vol.Required(CONF_EXPORT_ENTITY, default=d.get(CONF_EXPORT_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_PV_ENTITY, default=d.get(CONF_PV_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_SOC_ENTITY, default=d.get(CONF_SOC_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_BATT_IN_ENTITY, default=d.get(CONF_BATT_IN_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_BATT_OUT_ENTITY, default=d.get(CONF_BATT_OUT_ENTITY, vol.UNDEFINED)): sensor,
        vol.Required(CONF_USE_SOLAR_FORECAST, default=g(CONF_USE_SOLAR_FORECAST)): selector.BooleanSelector(),
        vol.Required(CONF_CAPACITY, default=g(CONF_CAPACITY)): _num(1, 100, 0.01, "kWh"),
        vol.Required(CONF_MIN_SOC, default=g(CONF_MIN_SOC)): _num(0, 50, 1, "%"),
        vol.Required(CONF_MAX_SOC, default=g(CONF_MAX_SOC)): _num(50, 100, 1, "%"),
        vol.Required(CONF_MAX_CHARGE, default=g(CONF_MAX_CHARGE)): _num(0.5, 30, 0.1, "kW"),
        vol.Required(CONF_MAX_DISCHARGE, default=g(CONF_MAX_DISCHARGE)): _num(0.5, 30, 0.1, "kW"),
        vol.Required(CONF_EFFICIENCY, default=g(CONF_EFFICIENCY)): _num(70, 100, 1, "%"),
        vol.Required(CONF_IDLE_W, default=g(CONF_IDLE_W)): _num(0, 2000, 10, "W"),
        vol.Required(CONF_FUSE_A, default=g(CONF_FUSE_A)): _num(10, 63, 1, "A"),
        vol.Optional(CONF_PHASE_ENTITIES, default=d.get(CONF_PHASE_ENTITIES, [])): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", multiple=True)),
        vol.Required(CONF_PHASE_MARGIN, default=g(CONF_PHASE_MARGIN)): _num(0, 5, 0.5, "A"),
        vol.Required(CONF_FUSE_GUARD, default=g(CONF_FUSE_GUARD)): selector.SelectSelector(
            selector.SelectSelectorConfig(options=GUARD_LABELS, mode=selector.SelectSelectorMode.LIST)),
        vol.Optional(CONF_BALANCER_LIMIT_ENTITY, default=d.get(CONF_BALANCER_LIMIT_ENTITY, vol.UNDEFINED)): sensor,
        vol.Required(CONF_WEAR_COST, default=g(CONF_WEAR_COST)): _num(0, 1, 0.01, "kr/kWh"),
        vol.Required(CONF_MIN_GRID_GAIN, default=g(CONF_MIN_GRID_GAIN)): _num(0, 100, 0.5, "kr"),
        vol.Required(CONF_WAKE_COST, default=g(CONF_WAKE_COST)): _num(0, 20, 0.1, "kr"),
        vol.Required(CONF_AHEAD_KR, default=g(CONF_AHEAD_KR)): _num(0, 2, 0.01, "kr/kWh"),
        vol.Required(CONF_SAVE_CHEAP, default=g(CONF_SAVE_CHEAP)): selector.BooleanSelector(),
        vol.Required(CONF_REAL_WEAR, default=g(CONF_REAL_WEAR)): selector.BooleanSelector(),
        vol.Required(CONF_BATTERY_PRICE, default=g(CONF_BATTERY_PRICE)): _num(0, 500000, 100, "kr"),
        vol.Required(CONF_LIFETIME_MWH, default=g(CONF_LIFETIME_MWH)): _num(0, 1000, 0.1, "MWh"),
        vol.Required(CONF_ALLOW_EXPORT, default=g(CONF_ALLOW_EXPORT)): selector.BooleanSelector(),
        vol.Required(CONF_SELL_MARGIN, default=g(CONF_SELL_MARGIN)): _num(0, 5, 0.01, "kr/kWh"),
        vol.Required(CONF_SELL_BUFFER, default=g(CONF_SELL_BUFFER)): _num(0, 100, 1, "%"),
        vol.Optional(CONF_HEATING_ENTITIES, default=d.get(CONF_HEATING_ENTITIES, [])): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", multiple=True)),
        vol.Optional(CONF_OUTDOOR_ENTITY, default=d.get(CONF_OUTDOOR_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_WEATHER_ENTITY, default=d.get(CONF_WEATHER_ENTITY, vol.UNDEFINED)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="weather")),
        vol.Optional(CONF_FIRE_ENTITY, default=d.get(CONF_FIRE_ENTITY, vol.UNDEFINED)): sensor,
        vol.Required(CONF_FIRE_THRESHOLD, default=g(CONF_FIRE_THRESHOLD)): _num(20, 200, 1, "°C"),
        vol.Optional(CONF_VVB_PLAN_ENTITY, default=d.get(CONF_VVB_PLAN_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_VVB_ENERGY_ENTITY, default=d.get(CONF_VVB_ENERGY_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_CAR_SOC_ENTITY, default=d.get(CONF_CAR_SOC_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_CAR_TARGET_ENTITY, default=d.get(CONF_CAR_TARGET_ENTITY, vol.UNDEFINED)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["sensor", "number", "input_number"])),
        vol.Required(CONF_CAR_TARGET_PCT, default=g(CONF_CAR_TARGET_PCT)): _num(0, 100, 1, "%"),
        vol.Optional(CONF_CAR_PLUG_ENTITY, default=d.get(CONF_CAR_PLUG_ENTITY, vol.UNDEFINED)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="binary_sensor")),
        vol.Optional(CONF_CAR_ENERGY_ENTITY, default=d.get(CONF_CAR_ENERGY_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_CAR_SCHEDULE_ENTITY, default=d.get(CONF_CAR_SCHEDULE_ENTITY, vol.UNDEFINED)): sensor,
        vol.Optional(CONF_GRID_REWARD_ENTITY, default=d.get(CONF_GRID_REWARD_ENTITY, vol.UNDEFINED)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean"])),
        vol.Optional(CONF_GRID_REWARD_REASON, default=d.get(CONF_GRID_REWARD_REASON, vol.UNDEFINED)): sensor,
        vol.Required(CONF_CAR_CAPACITY, default=g(CONF_CAR_CAPACITY)): _num(10, 200, 0.1, "kWh"),
        vol.Required(CONF_CAR_POWER, default=g(CONF_CAR_POWER)): _num(1, 22, 0.1, "kW"),
        vol.Required(CONF_CAR_READY_BY, default=g(CONF_CAR_READY_BY)): selector.TimeSelector(),
        vol.Required(CONF_SPARE_HEAT_KW, default=g(CONF_SPARE_HEAT_KW)): _num(0, 20, 0.1, "kW"),
        vol.Required(CONF_SPARE_BUFFER, default=g(CONF_SPARE_BUFFER)): _num(0, 100, 1, "%"),
        vol.Required(CONF_CONTROL_MODE, default=g(CONF_CONTROL_MODE)): selector.SelectSelector(
            selector.SelectSelectorConfig(options=CONTROL_LABELS, mode=selector.SelectSelectorMode.LIST)),
        vol.Required(CONF_INVERTER_PREFIX, default=g(CONF_INVERTER_PREFIX)): selector.TextSelector(),
        vol.Required(CONF_CONTROL_SLOT, default=g(CONF_CONTROL_SLOT)): _num(1, 4, 1),
        vol.Required(CONF_CHARGE_FULL_KW, default=g(CONF_CHARGE_FULL_KW)): _num(0, 30, 0.1, "kW"),
        vol.Required(CONF_SLEEP_HOLD, default=g(CONF_SLEEP_HOLD)): selector.BooleanSelector(),
        vol.Optional(CONF_BATT_POWER_ENTITY, default=d.get(CONF_BATT_POWER_ENTITY, vol.UNDEFINED)): sensor,
    }
    return vol.Schema(fields)


def _validate(data: dict[str, Any]) -> dict[str, str]:
    """Phase current sensors are optional, but then all three are needed."""
    if len(data.get(CONF_PHASE_ENTITIES) or []) not in (0, 3):
        return {CONF_PHASE_ENTITIES: "three_phases"}
    if data.get(CONF_FUSE_GUARD) == GUARD_BALANCER and not data.get(CONF_BALANCER_LIMIT_ENTITY):
        return {CONF_BALANCER_LIMIT_ENTITY: "balancer_entity"}
    return {}


class BatteryPlannerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        errors = _validate(user_input) if user_input is not None else {}
        if user_input is not None and not errors:
            return self.async_create_entry(title=NAME, data=user_input)
        return self.async_show_form(step_id="user", data_schema=_schema(user_input or {}), errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(entry):
        return OptionsFlow()


class OptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        errors = _validate(user_input) if user_input is not None else {}
        if user_input is not None and not errors:
            return self.async_create_entry(title="", data=user_input)
        current = user_input or {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=_schema(current), errors=errors)
