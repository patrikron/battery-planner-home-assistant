"""Sensors for Batteriplanerare."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME, VERSION
from .coordinator import BatteryPlannerCoordinator

ACTIONS = {"charge": "Laddar", "discharge": "Levererar", "idle": "Väntar"}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    c: BatteryPlannerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        PlanSensor(c), SocSensor(c), SocKwhSensor(c),
        SavingSensor(c, "saving_today", "Besparing idag"),
        SavingSensor(c, "saving_month", "Besparing denna månad"),
        SavingSensor(c, "saving_total", "Besparing totalt", total=True),
        ForecastErrorSensor(c), CarPlanSensor(c), SolarForecastSensor(c), CyclesSensor(c), SpareSensor(c),
        FuseRoomSensor(c), ChargeLimitSensor(c), InverterModeSensor(c), ChargeRequestSensor(c),
    ])


class _Entity(CoordinatorEntity[BatteryPlannerCoordinator]):
    """Shared by all platforms. Binary sensors and switches must not inherit SensorEntity,
    whose ``state`` would hide theirs (they showed "unknown")."""

    _attr_has_entity_name = True

    def __init__(self, c: BatteryPlannerCoordinator, key: str, name: str) -> None:
        super().__init__(c)
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"{c.entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, c.entry.entry_id)}, name=NAME, manufacturer="patrikron",
            model="Skuggläge", sw_version=VERSION,
        )

    @property
    def data(self) -> dict[str, Any]:
        return self.coordinator.data or {}


class _Base(_Entity, SensorEntity):
    pass


class PlanSensor(_Base):
    _attr_icon = "mdi:battery-clock"
    # The hour history is large and only meant for the card, so keep it out of the recorder
    _unrecorded_attributes = frozenset({"historik"})

    def __init__(self, c):
        super().__init__(c, "plan", "Plan")

    @property
    def native_value(self):
        return ACTIONS.get(self.data.get("current_action"), None)

    @property
    def extra_state_attributes(self):
        return {
            "plan": self.data.get("plan", []),
            "planerad_besparing": self.data.get("planned_saving"),
            "beraknad_besparing_idag": self.data.get("saving_today_fc"),
            "beraknad_besparing_imorgon": self.data.get("saving_tomorrow_fc"),
            "berakning": self.data.get("saving_parts"),
            "natladdning_vinst": self.data.get("grid_gain"),
            "pafyllning": self.data.get("refill"),
            "senaste_laddning": self.data.get("last_charge"),
            "salj_nu": self.data.get("sell_now", False),
            "riktig_laddniva": self.data.get("real_soc_pct"),
            "riktig_laddniva_senast": self.data.get("real_soc_since"),
            "riktig_besparing_idag": self.data.get("real_saving_today"),
            "riktig_energi_kwh": self.data.get("real_soc_kwh"),
            "riktig_besparing_manad": self.data.get("real_saving_month"),
            "korrigering": self.data.get("correction"),
            "lage": "styr" if self.coordinator.controlling else "skugga",
            "styrning": self.data.get("control", {}),
            "uppvarmning": self.data.get("heating", {}),
            "elbil": self.data.get("car", {}),
            "varmvatten": self.data.get("vvb", {}),
            "sol": self.data.get("solar", {}),
            "scenarier": self.data.get("scenarios", {}),
            "dagar": self.data.get("days", {}),
            "halsa": self.data.get("health", {}),
            "sakring": self.data.get("guard", {}),
            "historik": self.data.get("history", []),
        }


class SocSensor(_Base):
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, c):
        super().__init__(c, "soc", "Virtuell laddnivå")

    @property
    def native_value(self):
        return self.data.get("soc_pct")


class SocKwhSensor(_Base):
    _attr_device_class = SensorDeviceClass.ENERGY_STORAGE
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, c):
        super().__init__(c, "soc_kwh", "Virtuell energi i batteriet")

    @property
    def native_value(self):
        return self.data.get("soc_kwh")


class SavingSensor(_Base):
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "SEK"
    _attr_icon = "mdi:piggy-bank-outline"

    def __init__(self, c, key, name, total: bool = False):
        super().__init__(c, key, name)
        if total:
            self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self):
        return self.data.get(self._key)

    @property
    def extra_state_attributes(self):
        if self._key == "saving_total":
            return {"per_dag": self.data.get("saving_daily", {})}
        if self._key == "saving_today":
            return {"beraknat_hela_dagen": self.data.get("saving_today_fc")}
        return None


class ForecastErrorSensor(_Base):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:chart-bell-curve"

    def __init__(self, c):
        super().__init__(c, "forecast_error", "Prognosfel senaste veckan")

    @property
    def native_value(self):
        return self.data.get("forecast_error_pct")


class CarPlanSensor(_Base):
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_icon = "mdi:car-electric"

    def __init__(self, c):
        super().__init__(c, "car_plan", "Elbil planerad laddning")

    @property
    def native_value(self):
        return (self.data.get("car") or {}).get("planerat_kwh")

    @property
    def extra_state_attributes(self):
        return self.data.get("car") or {}


class SolarForecastSensor(_Base):
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_icon = "mdi:solar-power-variant"

    def __init__(self, c):
        super().__init__(c, "solar_forecast", "Solprognos kommande dygn")

    @property
    def native_value(self):
        return (self.data.get("solar") or {}).get("prognos_24h")

    @property
    def extra_state_attributes(self):
        return self.data.get("solar") or {}


class CyclesSensor(_Base):
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_icon = "mdi:battery-sync"

    def __init__(self, c):
        super().__init__(c, "cycles", "Laddcykler")

    @property
    def native_value(self):
        return (self.data.get("health") or {}).get("cykler")

    @property
    def extra_state_attributes(self):
        return self.data.get("health") or {}


class SpareSensor(_Base):
    _attr_device_class = SensorDeviceClass.ENERGY_STORAGE
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-plus-outline"

    def __init__(self, c):
        super().__init__(c, "spare", "Batteriöverskott")

    @property
    def native_value(self):
        return (self.data.get("spare") or {}).get("kwh")

    @property
    def extra_state_attributes(self):
        return self.data.get("spare") or {}


class FuseRoomSensor(_Base):
    """Charge power that fits under the fuse right now, given the most loaded phase."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:fuse"

    def __init__(self, c):
        super().__init__(c, "fuse_room", "Säkringsutrymme för laddning")

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.guard is not None

    @property
    def native_value(self):
        return (self.data.get("guard") or {}).get("utrymme_kw")

    @property
    def extra_state_attributes(self):
        g = self.data.get("guard") or {}
        return {k: g.get(k) for k in ("faser_a", "tyngsta_fas", "mal_a", "obalans")}


class ChargeLimitSensor(_Base):
    """The charge limit the fuse protection would set (shadow mode: computed, never written)."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-charging-medium"

    def __init__(self, c):
        super().__init__(c, "charge_limit", "Laddgräns säkringsskydd")

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.guard is not None

    @property
    def native_value(self):
        return (self.data.get("guard") or {}).get("laddgrans_pct")

    @property
    def extra_state_attributes(self):
        g = self.data.get("guard") or {}
        return {k: g.get(k) for k in ("laddgrans_kw", "planerad_laddning_kw", "begransar", "idag", "dagar", "andringar", "lage",
                                      "skydd", "skydd_grans_kw")}


class ChargeRequestSensor(_Base):
    """The battery's request to a phase balancer (Fasbalanserare): grid charge power it wants now.

    Set it as the battery's request sensor in the balancer. State = kW, attributes klass,
    min_kw, giltig_till and skal as the balancer reads them."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-arrow-up"

    def __init__(self, c):
        super().__init__(c, "charge_request", "Laddbegäran")

    @property
    def native_value(self):
        return self.coordinator.charge_request()["kw"]

    @property
    def extra_state_attributes(self):
        r = self.coordinator.charge_request()
        return {k: v for k, v in r.items() if k != "kw"}


class InverterModeSensor(_Base):
    """What the control mode wants from the inverter right now (also shown in shadow mode)."""

    _attr_icon = "mdi:solar-power-variant"

    def __init__(self, c):
        super().__init__(c, "inverter_mode", "Växelriktarläge")

    @property
    def native_value(self):
        cmd = (self.data.get("control") or {}).get("nu") or {}
        return cmd.get("priority")

    @property
    def extra_state_attributes(self):
        return self.data.get("control", {})
