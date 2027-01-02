"""Coordinator: gathers prices and history, forecasts, optimises and simulates (shadow mode)."""

from __future__ import annotations

import logging
from functools import partial
import math
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later, async_track_state_change_event, async_track_time_change, async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AHEAD_KR, CONF_ALLOW_EXPORT, CONF_CAPACITY, CONF_EFFICIENCY, CONF_EXPORT_ENTITY, CONF_FIRE_ENTITY, CONF_IDLE_W, CONF_MIN_GRID_GAIN, CONF_WAKE_COST,
    CONF_FIRE_THRESHOLD, CONF_FUSE_A, CONF_HEATING_ENTITIES, CONF_OUTDOOR_ENTITY, CONF_WEATHER_ENTITY,
    CONF_IMPORT_ENTITY, CONF_MAX_CHARGE, CONF_MAX_DISCHARGE, CONF_MIN_SOC, CONF_PRICE_ENTITY,
    CONF_SELL_ENTITY, CONF_SELL_BUFFER, CONF_SELL_MARGIN, CONF_WEAR_COST, DEFAULTS, DOMAIN, FORECAST_WEEKS, HISTORY_DAYS,
    SOLAR_WEEKS, STEP_KWH, STORAGE_VERSION,
    CONF_CAR_CAPACITY, CONF_CAR_ENERGY_ENTITY, CONF_CAR_PLUG_ENTITY, CONF_CAR_POWER, CONF_CAR_READY_BY, CONF_CAR_SCHEDULE_ENTITY,
    CONF_CAR_SOC_ENTITY, CONF_CAR_TARGET_ENTITY, CONF_CAR_TARGET_PCT, CONF_VVB_ENERGY_ENTITY, CONF_VVB_PLAN_ENTITY,
    CONF_PV_ENTITY, CONF_USE_SOLAR_FORECAST, CONF_MAX_SOC, CONF_BATTERY_PRICE, CONF_LIFETIME_MWH,
    HIGH_SOC, HOLD_COST, CONF_SPARE_HEAT_KW, CONF_SPARE_BUFFER, SPARE_OFF_HOURS,
    CONF_SOC_ENTITY, CONF_BATT_IN_ENTITY, CONF_BATT_OUT_ENTITY,
    CONF_PHASE_ENTITIES, CONF_PHASE_MARGIN, GUARD_HOLD_S, GUARD_MIN_RAISE_PCT, GUARD_RECOVER_S, GUARD_STEP_PCT, PHASE_CHECK_S, PHASE_STALE_S, RATE_RETRY_S, RATE_WARN_S, STALE_IMBALANCE,
    WAKE_CHECK_S, WAKE_MAX_S, SOC_KEEP_H, SOC_ZERO_S, WAKE_STALE_S, WAKE_VOLTAGE_V, CAR_MIN_KWH, CAR_REPLAN_S, CAR_SILENT_S, CAR_WINDOW_S,
    CONF_GRID_REWARD_ENTITY,
    CONF_GRID_REWARD_REASON,
    FILL_CHECK_S, FILL_MARGIN_KW, FILL_MIN_KW,
    CONF_CONTROL_MODE, CONF_CONTROL_SLOT, CONF_INVERTER_PREFIX, CONF_CHARGE_FULL_KW, CONF_BATT_POWER_ENTITY,
    CONF_SLEEP_HOLD, CONF_SAVE_CHEAP, CONF_REAL_WEAR,
    CONF_FUSE_GUARD, CONF_BALANCER_LIMIT_ENTITY, GUARD_BALANCER, GUARD_OFF, GUARD_OWN, BALANCER_STALE_S,
)
from .control import (
    BATTERY_FIRST, CONTROL_GRID_CHARGE, CONTROL_MODES, CONTROL_OFF, GRID_FIRST, LOAD_FIRST, MIN_GRID_KWH, SLEEP_HOLD_MIN_H, Command, InverterControl, plan_command,
)
from .loads import (
    car_need_kwh, follow_schedule, next_ready_by, read_schedule, schedule_car, spans, vvb_schedule,
)
from .forecast import (
    DEFAULT_FIRE_FACTORS, build_profile, fit_heating, forecast, heating_forecast, heating_model,
    hours_since_fire, learn_fire_factors, typical_fire_hours, update_correction,
)
from .optimizer import (
    BatteryParams, HourPlan, PlanResult, apply_hour, best_price_pair, default_terminal_value, expected_saving, grid_alternative, saved_value, hour_idle, manual_hour, optimize, sell_hour, spare_energy,
    idle_cost, real_stock_step, stock_step, without_battery,
)
from .phase_guard import PhaseGuard, imbalance_factors, kw_to_phase_a, phase_a_to_kw, room_kwh

_LOGGER = logging.getLogger(__name__)
FILL_REASON = "laddar medan bilen pausar"
EARLY_REASON = "börjar ladda tidigare, faserna har plats"
LATE_REASON = "laddar vidare, batteriet blev inte fullt"
EARLY_H = 3              # start at most this long before the plan's charge when now is dearer
EARLY_MIN_KWH = 1.0      # less than this left to charge is not worth starting for
EARLY_MIN_KW = 1.0       # nor less room than this
GOAL_KEEP_H = 12         # keep charging towards the plan's level this long after it was set
REWARD_START_S = 180   # time for the car to start after the grid service turned on
REWARD_REASON = "vilar medan Grid Rewards laddar bilen"
WAIT_REASON = "väntar med nätladdningen, Grid Rewards laddar bilen"
WAIT_CAR_S = 600         # an "excess" session where the car has stood still this long: charge the battery


def _hour(t: datetime) -> datetime:
    return dt_util.as_local(t).replace(minute=0, second=0, microsecond=0)


SUN_W = 5.0          # mean solar power that counts as an hour with solar production
MIN_SESSION_KWH = 0.3  # an hour that charges less is not part of a charging session
HOURS_KEEP = 24 * 8  # hours of booked history shown in the card


def _parse_time(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v
    if isinstance(v, (int, float)):
        return dt_util.utc_from_timestamp(v)
    if isinstance(v, str):
        return dt_util.parse_datetime(v)
    return None


def hourly_prices(hass: HomeAssistant, entity_id: str | None) -> dict[datetime, float]:
    """Read a Nordpool-style sensor (raw_today / raw_tomorrow, 15 or 60 min) as hourly means."""
    out: dict[datetime, list[float]] = {}
    if not entity_id:
        return {}
    st = hass.states.get(entity_id)
    if st is None:
        return {}
    for key in ("raw_today", "raw_tomorrow"):
        for item in st.attributes.get(key) or []:
            t = _parse_time(item.get("start"))
            v = item.get("value")
            if t is None or v is None:
                continue
            out.setdefault(_hour(t), []).append(float(v))
    return {k: sum(v) / len(v) for k, v in out.items()}


class BatteryPlannerCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Plans every 15 minutes and books the simulated result of every finished hour."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(minutes=15))
        self.entry = entry
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.state: dict[str, Any] = {}
        self._unsub = async_track_time_change(hass, self._on_new_hour, minute=1, second=30)
        self._spare_on = False
        self._unsub_phase = None
        self._unsub_stale = None
        self._phase_source = "fas"   # "fas" (phase sensors), "nat" (inverter's grid power) or "ingen"
        self._unsub_back = None
        self._imbalance: dict[int, float] = {}
        self._guard_pushed: datetime | None = None
        self._pushed_pct: int | None = None      # charge rate last sent to the inverter
        self._pushed_at: datetime | None = None  # when, None once the inverter has shown it
        self._rate_over_since: datetime | None = None   # the inverter shows a higher rate than asked for
        self._rate_warning: dict[str, Any] | None = None
        self._unsub_resend = None                # timer for a command that failed part of the way
        self._unsub_limit = None
        self._limit_source: str | None = None
        self.guard: PhaseGuard | None = None
        self.control: InverterControl | None = None
        self._command: Command | None = None
        self._active_reason = ""                 # reason of the command last sent to the inverter
        self._unsub_reward = None
        self._resting = False                    # the battery rests for a grid service session
        self.waiting_for_car = False             # its grid charge waits for the same session
        self._rest_ended: datetime | None = None
        if len(self._phase_ids) == 3:
            self.guard = PhaseGuard(float(self._opt(CONF_FUSE_A)), self._phase_margin, float(self._opt(CONF_MAX_CHARGE)),
                                    GUARD_STEP_PCT, GUARD_HOLD_S, GUARD_RECOVER_S, GUARD_MIN_RAISE_PCT)

    # ---------- config ----------
    def _opt(self, key: str):
        return self.entry.options.get(key, self.entry.data.get(key, DEFAULTS.get(key)))

    @property
    def params(self) -> BatteryParams:
        eff = float(self._opt(CONF_EFFICIENCY)) / 100
        return BatteryParams(
            capacity_kwh=float(self._opt(CONF_CAPACITY)),
            min_soc=float(self._opt(CONF_MIN_SOC)) / 100,
            max_soc=float(self._opt(CONF_MAX_SOC)) / 100,
            high_soc=HIGH_SOC, hold_cost=HOLD_COST,
            max_charge_kw=float(self._opt(CONF_MAX_CHARGE)),
            max_discharge_kw=float(self._opt(CONF_MAX_DISCHARGE)),
            eff_charge=eff ** 0.5,
            eff_discharge=eff ** 0.5,
            wear_cost=float(self._opt(CONF_WEAR_COST)),
            idle_kw=float(self._opt(CONF_IDLE_W) or 0) / 1000,
            min_grid_gain=float(self._opt(CONF_MIN_GRID_GAIN) or 0),
            wake_cost=float(self._opt(CONF_WAKE_COST) or 0),
            hold_sleeps=bool(self._opt(CONF_SAVE_CHEAP)),
            allow_export=bool(self._opt(CONF_ALLOW_EXPORT)),
            sell_margin=float(self._opt(CONF_SELL_MARGIN)),
            sell_buffer=float(self._opt(CONF_SELL_BUFFER)) / 100,
            export_limit_kwh=self.fuse_kwh,
            step_kwh=STEP_KWH,
        )

    @property
    def control_mode(self) -> str:
        mode = self._opt(CONF_CONTROL_MODE) or CONTROL_OFF
        return mode if mode in CONTROL_MODES else CONTROL_OFF

    @property
    def controlling(self) -> bool:
        return self.control_mode != CONTROL_OFF

    @property
    def charge_full_kw(self) -> float:
        """Charge power at a charge rate of 100 % (0 in the form = max charge power)."""
        return float(self._opt(CONF_CHARGE_FULL_KW) or 0) or float(self._opt(CONF_MAX_CHARGE))

    def real_soc_pct(self) -> float | None:
        """The real battery's state of charge in %.

        In deep sleep the battery reports nothing (unknown) but its charge does not change, so
        the last known value is used for up to SOC_KEEP_H hours. Without it the card and the
        plan fell back to the virtual battery while the real one slept.

        The same goes for 0 % during the first SOC_ZERO_S seconds: the inverter reports 0 for up
        to about 40 s when it restarts. A plan made in that moment took the battery for empty and
        let go of a hold until the next plan, 15 min later.
        """
        if not self._opt(CONF_SOC_ENTITY):
            return None
        pct = self._float_state(self._opt(CONF_SOC_ENTITY))
        now = dt_util.now()
        if pct is not None and pct <= 0:
            st = self.hass.states.get(self._opt(CONF_SOC_ENTITY))
            if (dt_util.utcnow() - st.last_changed).total_seconds() < SOC_ZERO_S:
                pct = None
        if pct is not None:
            self.state["last_soc"] = {"pct": pct, "t": now.isoformat()}
            return pct
        last = self.state.get("last_soc") or {}
        t = _parse_time(last.get("t"))
        if t is None or now - t > timedelta(hours=SOC_KEEP_H):
            return None
        return float(last["pct"])

    def real_soc_since(self) -> str | None:
        """When the state of charge was last reported, if the value in use is an old one."""
        if not self._opt(CONF_SOC_ENTITY) or self._float_state(self._opt(CONF_SOC_ENTITY)) is not None:
            return None
        return (self.state.get("last_soc") or {}).get("t") if self.real_soc_pct() is not None else None

    def real_soc_kwh(self) -> float | None:
        pct = self.real_soc_pct()
        if pct is None:
            return None
        return max(0.0, min(1.0, pct / 100)) * self.params.capacity_kwh

    @property
    def fuse_kwh(self) -> float:
        return float(self._opt(CONF_FUSE_A)) * 230 * 3 / 1000

    @property
    def _phase_ids(self) -> list[str]:
        return list(self._opt(CONF_PHASE_ENTITIES) or [])

    @property
    def _phase_margin(self) -> float:
        return float(self._opt(CONF_PHASE_MARGIN))

    def grid_room(self, t: datetime, load: float) -> float:
        """Grid energy the battery may draw in hour ``t``.

        Without phase sensors the fuse is treated as one total. With them, the inverter is
        assumed to charge equally on all phases, so the worst phase decides: its share is the
        learned imbalance factor for that hour times the average phase.
        """
        if not self._imbalance and len(self._phase_ids) != 3:
            return max(0.0, self.fuse_kwh - load)
        return room_kwh(load, self.fuse_kwh, self._imbalance.get(t.hour, 1.0), phase_a_to_kw(self._phase_margin))

    # ---------- persistence ----------
    async def async_load(self) -> None:
        self.state = await self._store.async_load() or {}
        today = dt_util.now().date().isoformat()
        if self.guard is not None and (saved := self.state.get("guard_days", {}).get(today)):
            self.guard.restore_day(today, saved)
        self.state.setdefault("soc", self.params.lo)
        self.state.setdefault("savings", {})          # "YYYY-MM-DD" -> kr
        self.state.setdefault("correction", {})       # "hour" -> factor
        self.state.setdefault("errors", [])           # [ [iso, forecast, actual], ... ]
        self.state.setdefault("plan", [])             # stored plan rows
        self.state.setdefault("unbooked", [])         # rows of past hours that still wait for statistics
        self.state.setdefault("last_hour", None)      # iso of last booked hour
        self.state.setdefault("days", {})             # "YYYY-MM-DD" -> scenario costs, forecast vs actual
        self.state.setdefault("pv_pairs", [])         # [ [iso, raw forecast, actual], ... ]
        self.state.setdefault("throughput", 0.0)      # kWh delivered from the battery in total
        self.state.setdefault("hours", [])            # booked hours (last HOURS_KEEP) for the card's history tab
        self.state.setdefault("sell_now", None)       # {"hour": iso, "share": part of the hour left} while "Sälj nu" is on
        if "stock" not in self.state:
            self._migrate_stock()
        self.state.setdefault("control", {})          # {"owned": bool, "log": [...]} for the inverter control
        self.control = InverterControl(
            self.hass, str(self._opt(CONF_INVERTER_PREFIX) or ""), int(self._opt(CONF_CONTROL_SLOT) or 1),
            self.control_mode, int(round(float(self._opt(CONF_MIN_SOC)))), self.state["control"],
        )

    def _migrate_stock(self) -> None:
        """Value the energy in the battery when upgrading from a version that did not.

        Earlier versions booked the whole cost of a charge in the hour it happened. Replay the
        stored hours so the days they cover are counted the new way, and start following
        what the energy in the battery cost.
        """
        lo = self.params.lo
        kwh, value = 0.0, 0.0
        hours = self.state["hours"]
        if hours:
            # Energy already there before the first stored hour was paid for in hours that are
            # no longer stored (and already counted in their day), so it starts at no value.
            h0, bp = hours[0], self.params
            before = (float(h0["soc_end"]) - (h0["grid_charge"] + h0["solar_charge"]) * bp.eff_charge
                      + (h0["to_load"] + h0["to_grid"]) / bp.eff_discharge)
            kwh = max(0.0, before - lo)
        for h in hours:
            cash = float(h["saving"])
            kwh, value, d_value = stock_step(kwh, value, float(h["soc_end"]) - lo, -cash)
            h["saving"] = round(cash + d_value, 2)
            day = _parse_time(h["start"]).date().isoformat()
            if day in self.state["savings"]:
                self.state["savings"][day] = round(self.state["savings"][day] + d_value, 3)
            if "batt" in self.state["days"].get(day, {}):
                self.state["days"][day]["batt"] = round(self.state["days"][day]["batt"] - d_value, 3)
        if not hours:
            kwh = max(0.0, float(self.state["soc"]) - lo)
        self.state["stock"] = {"kwh": kwh, "value": value}

    def _sync_virtual(self, price: float = 0.0, sell: float = 0.0, surplus: float = 0.0) -> None:
        """In control mode the virtual battery follows the real one.

        The plan already starts from the real state of charge; the booking, the estimated
        saving and the card's "virtuellt" kept a battery of their own that drifted away (it
        did not know about stops, sleep or a car pausing). The stored energy keeps its average
        price, so the booking does not jump when the level is corrected.

        With the real battery's energy measured, that price is what the real energy cost
        (``real_stock``). The virtual battery only knows the charges it booked itself, so energy
        charged outside its plan was free there, and using it looked like pure profit.
        ``price``, ``sell`` and ``surplus`` are this hour's: energy that is not booked yet was
        charged now, from the surplus if there is one.
        """
        if not self.controlling or (real := self.real_soc_kwh()) is None:
            return
        bp = self.params
        real = min(max(real, bp.lo), bp.hi)
        self.state["soc"] = real
        stock = self.state["stock"]
        kwh = max(0.0, real - bp.lo)
        paid = self.state.get("real_stock")
        if paid and self._opt(CONF_BATT_IN_ENTITY) and self._opt(CONF_BATT_OUT_ENTITY):
            new = max(0.0, kwh - paid["kwh"])
            left = min(1.0, kwh / paid["kwh"]) if paid["kwh"] > 1e-9 else 0.0
            cost = max(0.0, sell if surplus > 0.05 else price) / bp.eff_charge
            stock["kwh"], stock["value"] = kwh, paid["value"] * left + new * cost
            return
        avg = stock["value"] / stock["kwh"] if stock["kwh"] > 1e-9 else 0.0
        stock["kwh"], stock["value"] = kwh, avg * kwh

    async def _save(self) -> None:
        await self._store.async_save(self.state)

    async def async_save_on_stop(self, _event: Event | None = None) -> None:
        """Save what has changed since the last plan, before Home Assistant stops or the entry unloads."""
        await self._save()

    @callback
    def async_shutdown_listeners(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._unsub_phase:
            self._unsub_phase()
            self._unsub_phase = None
        if self._unsub_stale:
            self._unsub_stale()
            self._unsub_stale = None
        while getattr(self, "_unsub_limit", None):
            self._unsub_limit.pop()()
        if getattr(self, "_unsub_car", None):
            self._unsub_car()
            self._unsub_car = None
        if getattr(self, "_unsub_schedule", None):
            self._unsub_schedule()
            self._unsub_schedule = None
        if self._unsub_reward:
            self._unsub_reward()
            self._unsub_reward = None
        if getattr(self, "_unsub_fill", None):
            self._unsub_fill()
            self._unsub_fill = None
        if getattr(self, "_wake_unsub", None):
            self._wake_unsub()
            self._wake_unsub = None
        if self._unsub_back:
            self._unsub_back()
            self._unsub_back = None
        if self._unsub_resend:
            self._unsub_resend()
            self._unsub_resend = None
        if self.control is not None:
            self.control.cancel()

    # ---------- entities that come back ----------
    @callback
    def async_start_watching_sources(self) -> None:
        """Plan again as soon as the real battery or an inverter entity comes back after being
        unavailable (e.g. while MQTT starts after a restart), instead of waiting up to 15 min
        with no real state of charge and a write error in the card."""
        ids = [e for e in [self._opt(CONF_SOC_ENTITY)] if e]
        if self.control is not None and self.controlling:
            ids += [self.control.discharge_rate_id, *self.control.stop_discharge_ids, self.control.grid_charge_id]
        if not ids or self._unsub_back:
            return
        self._unsub_back = async_track_state_change_event(self.hass, ids, self._on_source_change)

    # ---------- the car charging outside the plan ----------
    @callback
    def async_start_watching_car(self) -> None:
        """Another app (e.g. Tibber smart charging) may choose the car's hours. When the charger
        starts in an hour this plan did not give the car, plan again with the car as load."""
        if not getattr(self, "_unsub_fill", None):
            self._unsub_fill = async_track_time_interval(self.hass, self._check_fill, timedelta(seconds=FILL_CHECK_S))
        ent = self._opt(CONF_CAR_ENERGY_ENTITY)
        schedule = self._opt(CONF_CAR_SCHEDULE_ENTITY)
        if schedule and not getattr(self, "_unsub_schedule", None):
            self._unsub_schedule = async_track_state_change_event(self.hass, [schedule], self._on_car_schedule)
        if not ent or getattr(self, "_unsub_car", None):
            return
        self._unsub_car = async_track_state_change_event(self.hass, [ent], self._on_car_energy)
        kwh = self._float_state(ent)
        self._car_samples = [(dt_util.utcnow(), kwh)] if kwh is not None else []

    def _car_schedule(self) -> list[dict] | None:
        """The car's charging planned by another app, None without the field or while its sensor is
        unavailable (then the planner picks the cheapest hours itself)."""
        st = self.hass.states.get(self._opt(CONF_CAR_SCHEDULE_ENTITY) or "")
        if st is None or st.state == "unavailable":
            return None
        return read_schedule(st.attributes.get("perioder"))

    @callback
    def _on_car_schedule(self, event) -> None:
        """The other app moved the car's charging: plan the battery again now."""
        def key(st):
            periods = read_schedule(st.attributes.get("perioder")) if st and st.state != "unavailable" else None
            now = dt_util.now()
            return None if periods is None else [
                (max(p["start"], now), p["end"], round(p["kwh"])) for p in periods if p["end"] > now]
        old, new = key(event.data.get("old_state")), key(event.data.get("new_state"))
        if (old is None) != (new is None) or (new is not None and self._schedule_moved(old, new)):
            self.hass.async_create_task(self.async_request_refresh())

    @staticmethod
    def _schedule_moved(old: list, new: list) -> bool:
        """Other periods, or one moved at least 5 minutes or changed at least 1 kWh."""
        return len(old) != len(new) or any(
            abs((a[0] - b[0]).total_seconds()) >= 300 or abs((a[1] - b[1]).total_seconds()) >= 300 or a[2] != b[2]
            for a, b in zip(old, new))

    async def _check_fill(self, _now=None) -> None:
        """While the plan gives the car this hour, look every minute whether it charges, so the
        battery can take the room when the car pauses (e.g. Tibber Grid Rewards) and give it
        back when the car starts again. Also look whether to start before or go on after the
        plan's charge."""
        await self._check_reward()
        if not self.controlling or self.control is None or self.waiting_for_car:
            return
        reason = self._active_reason
        filling = reason == FILL_REASON
        change = self._car_planned_now() >= 0.05 and filling != (
            self._fill_while_car_pauses(Command(), probe=True).reason == FILL_REASON)
        if not change and not filling and not self._resting:
            extra = self._charge_around_plan(self._make_command(True))
            change = (reason in (EARLY_REASON, LATE_REASON)) != (extra.reason in (EARLY_REASON, LATE_REASON))
        if change:
            await self._async_control()
            if self.data is not None:
                self.data["control"] = self._control_summary()
                self.async_update_listeners()

    # ---------- resting while a grid service charges the car ----------
    @callback
    def async_start_watching_reward(self) -> None:
        ents = [e for e in (self._opt(CONF_GRID_REWARD_ENTITY), self._opt(CONF_GRID_REWARD_REASON)) if e]
        if self._opt(CONF_GRID_REWARD_ENTITY) and not self._unsub_reward:
            self._unsub_reward = async_track_state_change_event(self.hass, ents, self._on_reward)

    async def _on_reward(self, _event) -> None:
        await self._check_reward()

    def _reward_charging(self) -> bool:
        """A grid service (e.g. Tibber Grid Rewards) charges the car now, so the battery should
        rest. The service is also active while it pauses the car (shortage in the grid); then
        the battery is used as planned. Without a charger meter the entity alone decides."""
        ent = self._opt(CONF_GRID_REWARD_ENTITY)
        st = self.hass.states.get(ent) if ent and self.controlling and self.control is not None else None
        if st is None or st.state != "on":
            return False
        if not self._opt(CONF_CAR_ENERGY_ENTITY):
            return self._reward_reason() != "shortage"
        if self._car_charging_kw() <= 0:
            return False
        # _car_charging_kw() remembers 10 min; a session can turn from charging to pausing, so
        # look at how long the meter has been silent compared with how often it reports
        samples = self._car_samples
        t0, t1 = samples[0][0], samples[-1][0]
        usual = (t1 - t0).total_seconds() / (len(samples) - 1)
        return (dt_util.utcnow() - t1).total_seconds() <= max(CAR_SILENT_S, 3 * usual)

    def _reward_reason(self) -> str:
        ent = self._opt(CONF_GRID_REWARD_REASON)
        st = self.hass.states.get(ent) if ent else None
        return st.state.strip().lower() if st is not None else ""

    def _reward_wants_car(self) -> bool:
        """A grid service wants to charge the car now, so the battery's grid charge waits: together
        they overload the phases and the service stops the car. Also before the car has started:
        up to WAIT_CAR_S when the reason says "excess", else only REWARD_START_S, as the service may
        have turned on to pause the car. After that a car that stands still does not block the
        battery."""
        ent = self._opt(CONF_GRID_REWARD_ENTITY)
        st = self.hass.states.get(ent) if ent and self.controlling and self.control is not None else None
        if st is None or st.state != "on" or (reason := self._reward_reason()) == "shortage":
            return False
        if self._reward_charging():
            return True
        plug = self._opt(CONF_CAR_PLUG_ENTITY)
        if plug and (p := self.hass.states.get(plug)) is not None and p.state == "off":
            return False
        since, limit = st.last_changed, REWARD_START_S
        if reason == "excess":
            limit = WAIT_CAR_S
            samples = getattr(self, "_car_samples", [])
            moved = [b[0] for a, b in zip(samples, samples[1:]) if b[1] > a[1]]
            since = max([since, self.hass.states.get(self._opt(CONF_GRID_REWARD_REASON)).last_changed, *moved[-1:]])
        return (dt_util.utcnow() - since).total_seconds() < limit

    async def _check_reward(self) -> None:
        """Start or end the rest or the wait at once, then plan again from the energy that is left."""
        if self._reward_charging() == self._resting and self._reward_wants_car() == self.waiting_for_car:
            return
        await self._async_control()
        await self._save()   # the 0 % must be remembered if Home Assistant restarts now
        if self.data is not None:
            self.data["control"] = self._control_summary()
            self.async_update_listeners()
        await self.async_request_refresh()

    def _rest(self, cmd: Command) -> Command | None:
        """The command that keeps the battery still during the session, None when ``cmd`` (the
        plan's) already does or the stop button is on. Discharge rate 0 % in Load first stops the
        battery at once and lets go at once, unlike the stop level, which can put it to sleep.
        Goes before "Använd batteriet", which continues after the session. A grid charge waits
        while the service wants to charge the car, also before the car has started."""
        if self.waiting_for_car and cmd.priority == BATTERY_FIRST:
            return Command(discharge_pct=0, reason=WAIT_REASON)
        if not self._resting or self.manual == "stop" or cmd.priority == BATTERY_FIRST:
            return None
        if cmd.hold_stop_pct is not None:
            self.state["control"]["held"] = True   # so the battery is woken when the hold ends
            soc = self.real_soc_pct()
            # Already held; the rate is only needed until the battery is down at the stop level
            return replace(cmd, discharge_pct=0) if soc is not None and soc > cmd.hold_stop_pct else cmd
        if cmd.priority == GRID_FIRST and cmd.discharge_pct == 0:
            return cmd
        return Command(discharge_pct=0, reason=REWARD_REASON)

    def _fill_while_car_pauses(self, cmd: Command, probe: bool = False) -> Command:
        """The plan gave the car this hour but the charger stands still (another app paused it, or
        chose other hours): charge the battery in the room under the fuse, as much as the plan
        wanted to buy later at the same price or dearer. Only when the battery is awake."""
        if (cmd.priority != LOAD_FIRST or self.manual not in (None, "charge")
                or self.guard is None or self.guard.room_kw is None or not self._opt(CONF_CAR_ENERGY_ENTITY)):
            return cmd
        filling = self._active_reason == FILL_REASON
        if self._car_planned_now() < 0.05 or self._car_charging_kw() > 0:
            return cmd
        if not filling and self._battery_asleep():
            return cmd
        soc = self.real_soc_pct()
        if soc is None:
            return cmd
        now = dt_util.now()
        rows = [(t, r) for r in self.state.get("plan") or [] if (t := _parse_time(r.get("start"))) is not None]
        cur = next((r for t, r in rows if t <= now < t + timedelta(hours=1)), None)
        if cur is None:
            return cmd
        price = float(cur.get("price", 0) or 0)
        later = sum(float(r.get("grid_charge", 0) or 0) for t, r in rows
                    if t > now and float(r.get("grid_charge", 0) or 0) >= MIN_GRID_KWH
                    and float(r.get("price", 0) or 0) >= price - 1e-6)
        bp = self.params
        stop = min(100 * bp.max_soc, soc + 100 * later / max(1.0, bp.capacity_kwh))
        # The battery's own current is already taken out of the room while it charges
        kw = min(self.guard.room_kw - FILL_MARGIN_KW, bp.max_charge_kw, self.charge_full_kw)
        if later < MIN_GRID_KWH or stop < soc + 1 or kw < (0.3 if filling else FILL_MIN_KW):
            return cmd
        if probe:
            return Command(reason=FILL_REASON)
        start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        end = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return Command(
            BATTERY_FIRST, start.strftime("%H:%M"), "23:59" if end.date() != start.date() else end.strftime("%H:%M"),
            charge_pct=int(max(1, min(100, math.ceil(100 * kw / max(0.1, self.charge_full_kw))))),
            stop_pct=int(math.ceil(stop)), charge_kw=round(kw, 2), reason=FILL_REASON,
        )

    @callback
    def _on_car_energy(self, event) -> None:
        new = event.data.get("new_state")
        try:
            kwh = float(new.state)
        except (AttributeError, TypeError, ValueError):
            return
        now = dt_util.utcnow()
        samples = [s for s in getattr(self, "_car_samples", []) if (now - s[0]).total_seconds() <= CAR_WINDOW_S]
        samples.append((now, kwh))
        self._car_samples = samples
        if self._reward_charging() != self._resting or self._reward_wants_car() != self.waiting_for_car:
            self.hass.async_create_task(self._check_reward())
        if self._car_charging_kw() <= 0:
            return
        if self._command is not None and self._command.reason == FILL_REASON:
            self.hass.async_create_task(self._check_fill())   # the car is back: give it the room
        planned = self._car_planned_now()
        last = getattr(self, "_car_replan", None)
        if planned < 0.05 and (last is None or (now - last).total_seconds() > CAR_REPLAN_S):
            self._car_replan = now
            _LOGGER.debug("Car charging outside the plan, planning again")
            self.hass.async_create_task(self.async_request_refresh())

    def _car_charging_kw(self) -> float:
        """The car's charging power from its energy meter over the last minutes, 0 when idle."""
        samples = getattr(self, "_car_samples", [])
        if len(samples) < 2:
            return 0.0
        now = dt_util.utcnow()
        (t0, e0), (t1, e1) = samples[0], samples[-1]
        if (now - t1).total_seconds() > CAR_WINDOW_S or e1 - e0 < CAR_MIN_KWH:
            return 0.0
        hours = max((t1 - t0).total_seconds(), 60.0) / 3600
        return max(0.0, (e1 - e0) / hours)

    def _car_planned_now(self) -> float:
        now = dt_util.now()
        for p in (getattr(self, "_car_info", {}) or {}).get("perioder", []):
            s, e = dt_util.parse_datetime(p["start"]), dt_util.parse_datetime(p["end"])
            if s is not None and e is not None and s <= now < e:
                return float(p.get("kwh", 0))
        return 0.0

    @callback
    def _on_source_change(self, event) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        bad = (None, "unknown", "unavailable")
        if (old.state if old else None) in bad and (new.state if new else None) not in bad:
            self.hass.async_create_task(self.async_request_refresh())

    # ---------- fuse protection ----------
    @callback
    def async_start_phase_guard(self) -> None:
        """Follow the phase currents, and the phase balancer's allocation when it limits the
        charge rate. Shadow mode only computes the limit, it writes nothing."""
        eid = self._opt(CONF_BALANCER_LIMIT_ENTITY)
        if self.fuse_guard == GUARD_BALANCER and eid and not self._unsub_limit:
            self._unsub_limit = [
                async_track_state_change_event(self.hass, [eid], self._on_limit_change),
                async_track_time_interval(self.hass, self._on_limit_change, timedelta(seconds=PHASE_CHECK_S)),
            ]
        if self.guard is None or self._unsub_phase:
            return
        self._unsub_phase = async_track_state_change_event(self.hass, self._phase_ids, self._on_phase_change)
        self._unsub_stale = async_track_time_interval(self.hass, self._check_phases, timedelta(seconds=PHASE_CHECK_S))

    # ---------- whose fuse protection ----------
    @property
    def fuse_guard(self) -> str:
        """eget (this planner's PhaseGuard), fasbalanserare (the phase balancer's allocation for
        the battery) or av. Fasbalanserare without its sensor counts as eget."""
        mode = self._opt(CONF_FUSE_GUARD) or GUARD_OWN
        if mode == GUARD_BALANCER and not self._opt(CONF_BALANCER_LIMIT_ENTITY):
            return GUARD_OWN
        return mode if mode in (GUARD_OWN, GUARD_BALANCER, GUARD_OFF) else GUARD_OWN

    def _balancer_limit_kw(self) -> float | None:
        """The phase balancer's allocation for the battery in kW, or None when it is missing,
        not a number or has not reported for BALANCER_STALE_S (the balancer writes it every 5 s
        and makes it unavailable in its failsafe)."""
        eid = self._opt(CONF_BALANCER_LIMIT_ENTITY)
        st = self.hass.states.get(eid) if eid else None
        if st is None or st.state in ("unknown", "unavailable", ""):
            return None
        try:
            kw = float(st.state)
        except (TypeError, ValueError):
            return None
        if (st.attributes.get("unit_of_measurement") or "").strip() == "W":
            kw /= 1000
        seen = getattr(st, "last_reported", None) or st.last_updated
        if (dt_util.utcnow() - seen).total_seconds() > BALANCER_STALE_S:
            return None
        return max(0.0, kw)

    def charge_limit(self) -> tuple[str, float | None]:
        """Who limits the charge power for the fuse right now, and to how many kW (None = no
        limit). When the phase balancer stops answering, the own guard takes over if there is one."""
        mode = self.fuse_guard
        if mode == GUARD_OFF:
            return "av", None
        if mode == GUARD_BALANCER:
            kw = self._balancer_limit_kw()
            if kw is not None:
                return "fasbalanserare", kw
            if self.guard is not None:
                return "eget_reserv", self.guard.limit_kw
            return "ingen", None
        if self.guard is not None:
            return "eget", self.guard.limit_kw
        return "av", None

    @callback
    def _push_rate(self) -> None:
        """Write the charge rate again when the fuse limit moves it (control mode, Battery first).

        What counts is the rate the inverter shows, not what was sent: a write that failed or never
        took effect is sent again every RATE_RETRY_S."""
        cmd = self._command
        if not (self.controlling and self.control is not None and cmd is not None and cmd.priority == BATTERY_FIRST):
            self._note_rate(None, None)
            return
        pct = self._charge_pct(cmd)
        shown = self.control.charge_rate()
        self._note_rate(pct, shown)
        if shown is not None and abs(shown - pct) < 0.5:
            self._pushed_pct, self._pushed_at = pct, None
            return
        now = dt_util.utcnow()
        if (pct == self._pushed_pct and self._pushed_at is not None
                and (now - self._pushed_at).total_seconds() < RATE_RETRY_S):
            return   # just sent, the inverter needs some seconds to show it
        self._pushed_pct, self._pushed_at = pct, now
        self.hass.async_create_task(self.control.async_set_rate(pct))

    @callback
    def _note_rate(self, pct: int | None, shown: float | None) -> None:
        """Warn (log and card) when the inverter has not shown a lowered rate for RATE_WARN_S."""
        now = dt_util.utcnow()
        if pct is None or (shown is not None and shown < pct + 0.5):
            self._rate_over_since, warning = None, None
        else:
            self._rate_over_since = self._rate_over_since or now
            late = (now - self._rate_over_since).total_seconds() >= RATE_WARN_S
            warning = {"begard_pct": pct, "visar_pct": shown} if late else None
        if warning == self._rate_warning:
            return
        if warning is not None and self._rate_warning is None:
            _LOGGER.warning("Växelriktaren har inte bekräftat den sänkta laddtakten %s %% (visar %s). Försöker igen.",
                            pct, shown)
        self._rate_warning = warning
        if self.data is not None:
            self.data["control"] = self._control_summary()
            self.async_update_listeners()

    @callback
    def _on_limit_change(self, event=None) -> None:
        """The balancer's allocation changed (an event), or the periodic check (a time)."""
        self._push_rate()
        src = self.charge_limit()[0]
        moved = src != self._limit_source
        if moved and self._limit_source is not None:
            _LOGGER.info("Säkringsskyddet för laddningen: %s", src)
        self._limit_source = src
        if self.data is not None:
            self.data["guard"] = self._guard_summary()
            if moved or not isinstance(event, datetime):
                self.async_update_listeners()

    def charge_request(self) -> dict[str, Any]:
        """What the battery asks the phase balancer for: the planned charge power while the
        control mode charges from the grid (Battery first) and the battery is under its stop
        level, else 0. The balancer reads it as a request sensor (klass, min_kw, giltig_till)."""
        cmd = self._command
        kw = 0.0
        if self.controlling and cmd is not None and cmd.priority == BATTERY_FIRST and cmd.charge_kw > 0.05:
            soc = self.real_soc_pct()
            if soc is None or cmd.stop_pct is None or soc < cmd.stop_pct:
                kw = cmd.charge_kw if cmd.plan_kw is None else cmd.plan_kw
        end = dt_util.now().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return {
            "kw": round(kw, 2),
            "klass": "planerad",
            "min_kw": 0.0,
            "giltig_till": end.isoformat(),
            "skal": cmd.reason if kw and cmd is not None else "",
            # the balancer shows the battery as controlled: this planner follows its allocation
            "foljer_tilldelning": self.controlling and self.fuse_guard == GUARD_BALANCER,
        }

    def _phase_currents(self, now: datetime | None = None) -> list[float] | None:
        """The phase currents, or None when a sensor is missing, not a number or (with ``now``)
        has not reported for PHASE_STALE_S seconds."""
        vals = []
        for eid in self._phase_ids:
            st = self.hass.states.get(eid)
            try:
                vals.append(abs(float(st.state)))
            except (AttributeError, TypeError, ValueError):
                return None
            seen = getattr(st, "last_reported", None) or st.last_updated
            if now is not None and (now - seen).total_seconds() > PHASE_STALE_S:
                return None
        return vals if len(vals) == 3 else None

    def _grid_estimate(self, now: datetime) -> list[float] | None:
        """Phase currents estimated from the inverter's total grid power when the phase sensors
        stop: an even split times the hour's learned imbalance (heaviest / average phase). None
        when that value is old too: the inverter's connection can stop at the same time."""
        prefix = str(self._opt(CONF_INVERTER_PREFIX) or "")
        grid_w = self._fresh_state(f"sensor.{prefix}_grid_power", now) if prefix else None
        if grid_w is None:
            return None
        a = kw_to_phase_a(max(0.0, grid_w) / 1000) * self._worst_factor(now)
        return [a, a, a]

    def _fresh_state(self, entity_id: str | None, now: datetime) -> float | None:
        """A number reported within PHASE_STALE_S, else None. MQTT sensors do not report a value
        that stays exactly the same, so this only suits power values that move all the time."""
        st = self.hass.states.get(entity_id or "")
        seen = None if st is None else getattr(st, "last_reported", None) or st.last_updated
        if seen is None or (now - seen).total_seconds() > PHASE_STALE_S:
            return None
        return self._float_state(entity_id)

    def _worst_factor(self, now: datetime) -> float:
        return max(STALE_IMBALANCE, self._imbalance.get(now.hour, STALE_IMBALANCE))

    @callback
    def _check_phases(self, _now=None) -> None:
        """Every PHASE_CHECK_S, and before the first command after a start: feed the guard, also
        when no value has changed (a steady overload gives no state change events).

        When the phase sensors have stopped (e.g. a Tibber Pulse that loses its connection),
        protect the fuse with the inverter's grid power instead. With no fresh measurement at all,
        assume the phases are full so the charge rate steps down."""
        if self.guard is None:
            return
        now = dt_util.now()
        if (currents := self._phase_currents(now)) is not None:
            self._phase_source = "fas"
            self._guard_step(now, currents)
            return
        currents = self._grid_estimate(now)
        if currents is None:
            self._phase_source = "ingen"
            currents = [self.guard.fuse_a] * 3
        else:
            self._phase_source = "nat"
        self._guard_step(now, currents, self._worst_factor(now) if self._phase_source == "nat" else 0.0)

    def _planned_grid_kw(self, now: datetime) -> float:
        """Grid charging the plan wants this hour, as average power."""
        if self.waiting_for_car:
            return 0.0   # not held back by the fuse
        for row in self.state.get("plan") or []:
            start = _parse_time(row.get("start"))
            if start is not None and start <= now < start + timedelta(hours=1):
                return float(row.get("grid_charge", 0.0))
        return 0.0

    @callback
    def _on_phase_change(self, _event) -> None:
        now = dt_util.now()
        currents = self._phase_currents(now)
        if currents is None or self.guard is None:
            return
        self._phase_source = "fas"
        self._guard_step(now, currents)

    @callback
    def _guard_step(self, now: datetime, currents: list[float], batt_scale: float = 1.0) -> None:
        """Feed the guard and write a new charge rate when its limit changes. ``batt_scale``: the
        grid power estimate scales the battery's own current by the imbalance too, so the same
        factor takes it out again."""
        # An old battery power is left out: taking out a charge that has ended would show too much room
        batt_w = self._fresh_state(self._opt(CONF_BATT_POWER_ENTITY), now)
        batt_kw = max(0.0, (batt_w or 0.0) / 1000) * batt_scale
        changed = self.guard.update(now, currents, self._planned_grid_kw(now), batt_kw, self._wanted_kw())
        if self.fuse_guard != GUARD_OFF:
            self._push_rate()
        info = self.guard.info()
        days = self.state.setdefault("guard_days", {})
        days[now.date().isoformat()] = info["idag"]
        if len(days) > 31:
            for k in sorted(days)[:-31]:
                days.pop(k)
        if self.data is not None:
            self.data["guard"] = self._guard_summary()
        # Refresh the entities when the limit changes, otherwise at most every 30 s
        if changed or self._guard_pushed is None or (now - self._guard_pushed).total_seconds() >= 30:
            self._guard_pushed = now
            self.async_update_listeners()

    def _guard_summary(self) -> dict[str, Any]:
        src, kw = self.charge_limit()
        if self.guard is None and self.fuse_guard != GUARD_BALANCER:
            return {}
        if self.guard is not None:
            info = self.guard.info()
            days = self.state.get("guard_days", {})
            info["dagar"] = {k: days[k] for k in sorted(days)[-14:]}
            info["obalans"] = {str(h): f for h, f in sorted(self._imbalance.items())}
            info["matning"] = self._phase_source
            planned = self.guard.planned_kw
        else:
            planned = self._planned_grid_kw(dt_util.now())
            info = {"planerad_laddning_kw": round(planned, 2)}
        cmd = self._command
        if self.controlling and cmd is not None and cmd.priority == BATTERY_FIRST:
            # What the control mode charges now (also while the car pauses), without the extra ahead
            planned = cmd.charge_kw if cmd.plan_kw is None else cmd.plan_kw
        info["lage"] = "styr" if self.controlling else "skugga"
        # Who limits the charge rate (eget, fasbalanserare, eget_reserv, av, ingen) and to what
        info["skydd"] = src
        info["skydd_grans_kw"] = None if kw is None else round(kw, 2)
        info["begransar"] = kw is not None and planned > 0.05 and kw + 1e-6 < planned
        return info

    # ---------- control mode ----------
    def _charge_pct(self, cmd: Command) -> int:
        """The plan's charge rate, lowered by the fuse guard when it limits."""
        pct = int(cmd.charge_pct or 0)
        wanted = cmd.charge_kw
        if cmd.plan_kw is not None and self._keep_to_plan():
            wanted = cmd.plan_kw
            pct = min(pct, max(1, math.ceil(100 * wanted / max(0.1, self.charge_full_kw))))
        limit = self.charge_limit()[1]
        if limit is not None:
            kw = min(wanted, limit)
            pct = min(pct, max(1, int(100 * kw / max(0.1, self.charge_full_kw))))
        return pct

    # ---------- charging ahead while the phases have room ----------
    def _charge_ahead(self, cmd: Command) -> Command:
        """The plan charges from the grid this hour: take all the room under the fuse instead of
        the hour's planned power, and store what the plan would buy in later hours that are at
        most "charge ahead" kr cheaper. A car or water heater often takes the room later on.

        Only with the own fuse guard, which holds the power inside the room. A phase balancer
        would take the extra power for a planned load and cut heaters for it."""
        tol = float(self._opt(CONF_AHEAD_KR) or 0)
        if (tol <= 0 or cmd.priority != BATTERY_FIRST or cmd.charge_kw <= 0.05 or cmd.stop_pct is None
                or cmd.reason == FILL_REASON or cmd.plan_kw is not None or self.guard is None or self.guard.room_kw is None
                or self.charge_limit()[0] != "eget"):
            return cmd
        now = dt_util.now()
        price, later = None, 0.0
        for r in self.state.get("plan") or []:
            t = _parse_time(r.get("start"))
            if t is None or t + timedelta(hours=1) <= now:
                continue
            if t <= now:
                price = float(r.get("price", 0) or 0)
                continue
            if price is None or float(r.get("to_load", 0) or 0) + float(r.get("to_grid", 0) or 0) > 0.05:
                break   # what is bought after the battery has been used needs the room made by that
            if float(r.get("price", 0) or 0) >= price - tol - 1e-6:
                later += float(r.get("grid_charge", 0) or 0)
        if price is None:
            return cmd
        bp = self.params
        kw = max(cmd.charge_kw, min(bp.max_charge_kw, self.charge_full_kw))
        stop = min(100 * bp.max_soc, cmd.stop_pct + 100 * later * bp.eff_charge / max(1.0, bp.capacity_kwh))
        return replace(
            cmd, charge_kw=round(kw, 2), plan_kw=cmd.charge_kw, stop_pct=max(cmd.stop_pct, math.ceil(stop - 1e-9)),
            charge_pct=int(max(1, min(100, math.ceil(100 * kw / max(0.1, self.charge_full_kw))))),
            reason=f"{cmd.reason}, mer när faserna har plats",
        )

    def _note_goal(self) -> None:
        """Remember how full the plan's grid charge was meant to make the battery and what it was
        willing to pay on average, so a charge the fuse held back can go on after the plan's hours."""
        now = dt_util.now()
        kwh = cost = top = 0.0
        for t, r in self._rows_left(now):
            if self._uses_battery(r):
                break
            grid = float(r.get("grid_charge", 0) or 0)
            if grid >= MIN_GRID_KWH:
                kwh += grid
                cost += grid * float(r.get("price", 0) or 0)
                top = max(top, float(r.get("soc_end", 0) or 0))
        if not kwh:
            return
        bp = self.params
        pct, price = round(100 * top / max(1.0, bp.capacity_kwh), 1), round(cost / kwh, 4)
        goal = self._goal(now)
        if goal is None:
            self.state["charge_goal"] = {"pct": pct, "price": price, "t": now.isoformat()}
        elif pct > goal["pct"]:
            # More than before: the cheaper price stays, so a dear charge later never raises the limit
            goal.update(pct=pct, price=min(price, goal["price"]))

    def _goal(self, now: datetime) -> dict | None:
        goal = self.state.get("charge_goal")
        t = _parse_time((goal or {}).get("t"))
        if t is None or not timedelta(0) <= now - t <= timedelta(hours=GOAL_KEEP_H):
            self.state.pop("charge_goal", None)
            return None
        return goal

    def _rows_left(self, now: datetime) -> list[tuple[datetime, dict]]:
        """The plan's rows from the current hour on."""
        rows = [(t, r) for r in self.state.get("plan") or [] if (t := _parse_time(r.get("start"))) is not None]
        return [(t, r) for t, r in rows if t + timedelta(hours=1) > now]

    @staticmethod
    def _uses_battery(r: dict) -> bool:
        return float(r.get("to_load", 0) or 0) + float(r.get("to_grid", 0) or 0) > 0.05

    def _charge_around_plan(self, cmd: Command) -> Command:
        """The plan lets the battery stand still this hour. Charge anyway in the room under the fuse
        - before the plan's charge, when this hour is at most "charge ahead" kr dearer and the
          charge begins within EARLY_H hours (any time ahead when this hour is not dearer), or
        - after it, when the battery did not get as full as planned, this hour is at most that much
          dearer than the plan paid, and the energy can still be used in a dearer hour later (with
          "Spara billig el" also on a dearer day after the known prices)."""
        tol = float(self._opt(CONF_AHEAD_KR) or 0)
        still = cmd.priority == LOAD_FIRST or (cmd.priority == GRID_FIRST and cmd.discharge_pct == 0)
        if (tol <= 0 or not still or self.manual not in (None, "charge") or self.guard is None
                or self.guard.room_kw is None or self.charge_limit()[0] != "eget" or self._keep_to_plan()):
            return cmd
        now = dt_util.now()
        rows, soc, bp = self._rows_left(now), self.real_soc_pct(), self.params
        if soc is None or not rows or rows[0][0] > now:
            return cmd
        cur = rows[0][1]
        if self._uses_battery(cur):
            self.state.pop("charge_goal", None)   # the energy is being used: that charge is over
            return cmd
        if float(cur.get("solar_charge", 0) or 0) > 0.05:
            return cmd
        running = self._active_reason in (EARLY_REASON, LATE_REASON)
        if not running and self.guard.room_kw < EARLY_MIN_KW:
            return cmd   # once running it stays on and the guard sets the rate, so it does not flap
        price = float(cur.get("price", 0) or 0)
        least = 0.0 if running else EARLY_MIN_KWH

        later, top, first = 0.0, 0.0, None
        for t, r in rows[1:]:
            if self._uses_battery(r):
                break
            grid, p = float(r.get("grid_charge", 0) or 0), float(r.get("price", 0) or 0)
            if grid < MIN_GRID_KWH:
                continue
            first = first or t
            if p >= price - 1e-6 or (p >= price - tol - 1e-6 and first - now <= timedelta(hours=EARLY_H)):
                later += grid
                top = max(top, 100 * float(r.get("soc_end", 0) or 0) / max(1.0, bp.capacity_kwh))
        if later > least:
            reason, stop = EARLY_REASON, min(top, soc + 100 * later * bp.eff_charge / max(1.0, bp.capacity_kwh))
        elif first is not None:
            return cmd   # the plan charges later, cheaper or too far away: wait for that
        else:
            goal = self._goal(now)
            best = max((float(r.get("price", 0) or 0) for _t, r in rows[1:]), default=0.0)
            worth = best * bp.eff_charge * bp.eff_discharge - bp.wear_cost
            if self._opt(CONF_SAVE_CHEAP) and (typ := self._typical_price()) is not None:
                worth = max(worth, saved_value(typ, bp) * bp.eff_charge)   # kept for a dearer day
            if goal is None or price > goal["price"] + tol + 1e-6 or worth <= price:
                return cmd
            reason, stop = LATE_REASON, goal["pct"]
        stop = min(100 * bp.max_soc, stop)
        if stop < soc + (0.5 if running else 100 * EARLY_MIN_KWH / max(1.0, bp.capacity_kwh)):
            return cmd
        kw = min(bp.max_charge_kw, self.charge_full_kw)
        start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        end = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return Command(
            BATTERY_FIRST, start.strftime("%H:%M"), "23:59" if end.date() != start.date() else end.strftime("%H:%M"),
            charge_pct=int(max(1, min(100, math.ceil(100 * kw / max(0.1, self.charge_full_kw))))),
            stop_pct=int(math.ceil(stop - 1e-9)), charge_kw=round(kw, 2), plan_kw=0.0, reason=reason,
        )

    def _keep_to_plan(self) -> bool:
        """No extra power ahead of the plan: when a phase balancer in the same Home Assistant holds
        back another device (off or lowered) for lack of room, so the device gets its turn, and
        just after a grid service turned on, so the car can start. Once it charges it is part of
        the measured current like any other load."""
        ent = self._opt(CONF_GRID_REWARD_ENTITY)
        st = self.hass.states.get(ent) if ent else None
        if st is not None and st.state == "on" and (dt_util.utcnow() - st.last_changed).total_seconds() < REWARD_START_S:
            return True
        reg = er.async_get(self.hass)
        for entry in self.hass.config_entries.async_entries("phase_balancer"):
            for e in er.async_entries_for_config_entry(reg, entry.entry_id):
                st = self.hass.states.get(e.entity_id) if e.domain == "binary_sensor" else None
                if st is not None and st.state == "on" and st.attributes.get("lastbalanserad"):
                    return True
        return False

    def _wanted_kw(self) -> float | None:
        """Charge power the inverter is told to use, before the fuse limit. None in shadow mode,
        where only the plan's power counts."""
        if not self.controlling:
            return None
        cmd = self._command
        if cmd is None or cmd.priority != BATTERY_FIRST:
            return 0.0
        return cmd.plan_kw if cmd.plan_kw is not None and self._keep_to_plan() else cmd.charge_kw

    def _make_command(self, plan_ok: bool) -> Command:
        bp = self.params
        if not plan_ok:
            return Command(reason="planen saknas")
        return plan_command(
            self.state.get("plan") or [], dt_util.now(), bp.capacity_kwh, bp.lo, 100 * bp.max_soc,
            self.control_mode if self.controlling else "hela_dygnet", self.charge_full_kw, bp.max_discharge_kw,
        )

    async def _async_control(self, plan_ok: bool = True) -> None:
        """Compute what the inverter should do. In control mode also write it."""
        cmd = self._make_command(plan_ok)
        planned = cmd.priority == BATTERY_FIRST
        if self.control_mode == "hela_dygnet":
            cmd = self._sleep_hold(cmd)
        cmd = self._save_hold(cmd)
        self._command = cmd
        if self.control is None:
            return
        if not self.controlling:
            # Shadow mode writes nothing, except handing back a slot this planner set itself
            if self.control.store.get("owned"):
                await self.control.async_release()
            return
        was_resting, self._resting = self._resting, self._reward_charging()
        was_waiting, self.waiting_for_car = self.waiting_for_car, self._reward_wants_car()
        if was_resting and not self._resting or was_waiting and not self.waiting_for_car:
            self._rest_ended = dt_util.utcnow()
        if planned and self.waiting_for_car:
            self._note_goal()   # the charge goes on after the session, also past the plan's hours
        if (rest := self._rest(cmd)) is not None:
            cmd = rest
        else:
            cmd = self._manual(cmd)
            cmd = self._wake_after_hold(cmd)
            if not self.waiting_for_car:
                cmd = self._fill_while_car_pauses(cmd)
                cmd = self._charge_around_plan(cmd)
            if planned or cmd.reason == EARLY_REASON:
                self._note_goal()
            cmd = self._charge_ahead(cmd)
        self._command = cmd
        self._active_reason = cmd.reason
        if self.guard is not None:
            if self.guard.room_kw is None:
                self._check_phases()   # just started: never charge before the phases are known
            self.guard.ease_in(self._wanted_kw() or 0.0)
        if cmd.priority == BATTERY_FIRST:
            # The battery may charge here during a block the plan holds (the car's room): the next
            # hold starts from the new state of charge, not from the level before the charge
            self.state.pop("save_hold", None)
            self.state.pop("sleep_hold", None)
            cmd = replace(cmd, charge_pct=self._charge_pct(cmd))  # self._command keeps the plan's rate
            self._pushed_pct, self._pushed_at = cmd.charge_pct, dt_util.utcnow()
        await self.control.async_apply(cmd)
        self._schedule_resend()

    @callback
    def _schedule_resend(self) -> None:
        if self.control.unfinished and self._unsub_resend is None:
            self._unsub_resend = async_call_later(self.hass, RATE_RETRY_S, self._resend)

    async def _resend(self, _now=None) -> None:
        """The command failed part of the way (an entity was away, a write timed out): send all of
        it again until it is through. Always the newest command, and never a slot that has ended."""
        self._unsub_resend = None
        cmd = self._command
        if not (self.controlling and self.control is not None and self.control.unfinished and cmd is not None):
            return
        if not (cmd.start and cmd.end and cmd.start < cmd.end <= dt_util.now().strftime("%H:%M")):
            if cmd.priority == BATTERY_FIRST:
                cmd = replace(cmd, charge_pct=self._charge_pct(cmd))
                self._pushed_pct, self._pushed_at = cmd.charge_pct, dt_util.utcnow()
            await self.control.async_apply(cmd, retry=True)
            if self.data is not None:
                self.data["control"] = self._control_summary()
                self.async_update_listeners()
        self._schedule_resend()

    # ---------- "Stoppa batteriet" / "Använd batteriet" ----------
    @property
    def manual(self) -> str | None:
        """'stop' or 'use' while a button in the card overrides the plan, else None."""
        return self.state.get("control", {}).get("manual") if self.controlling else None

    def _manual(self, cmd: Command) -> Command:
        """Stop: Load first with the on-grid stop level 1 % under the state of charge when the
        button was pressed, so the battery stops there and the inverter can fall asleep (with
        discharge rate 0 % it stood still but stayed awake). Without a real state of charge it
        falls back to 0 %. Use: Load first with 100 % (the battery covers the house). A planned
        grid charge ends the override, so the new energy is used as the plan says."""
        m = self.manual
        if m is None or m == "charge":
            return cmd   # "Ladda billigt" is part of the plan
        if cmd.priority == BATTERY_FIRST:
            self.state["control"]["manual"] = None
            self.state["control"].pop("manual_pct", None)
            return cmd
        if m == "use" and (wake := self._wake_command()) is not None:
            return wake
        if m == "stop":
            pct = self.state["control"].get("manual_pct")
            if pct is None:
                return Command(discharge_pct=0, reason="batteriet stoppat för hand")
            return Command(hold_stop_pct=pct, reason=f"batteriet stoppat för hand (stopp {pct} %)")
        return Command(discharge_pct=100, reason="batteriet används för hand")

    def _saving_breakdown(self, booked_today: float) -> dict:
        """The estimated saving today and tomorrow split up, for the card's details box."""
        parts = getattr(self, "_saving_parts", None) or [{}, {}]
        bp = self.params

        def rounded(p: dict) -> dict:
            return {k: round(v, 2) for k, v in p.items()}

        out = {"idag": {**rounded(parts[0]), "bokfort_kr": round(booked_today, 2)},
               "imorgon": rounded(parts[1]) if getattr(self, "_saving_tomorrow", None) is not None else None,
               "imorgon_om_anvant": getattr(self, "_saving_alt", None),
               "om_natladdat": getattr(self, "_charge_alt", None),
               "egenforbrukning_w": round(bp.idle_kw * 1000), "slitage_kr_kwh": bp.wear_cost,
               "verkningsgrad_pct": round(100 * bp.eff_charge * bp.eff_discharge)}
        return out

    # ---------- waking a sleeping battery ----------
    def _battery_asleep(self) -> bool:
        """Is the battery in standby? A Growatt APX in deep standby reports about 23 V
        (74 V when connected), and in standby its power stops reporting."""
        prefix = str(self._opt(CONF_INVERTER_PREFIX) or "")
        volt = self._float_state(f"sensor.{prefix}_battery_voltage") if prefix else None
        if volt is not None and volt < WAKE_VOLTAGE_V:
            return True
        ent = self._opt(CONF_BATT_POWER_ENTITY) or (f"sensor.{prefix}_battery_power" if prefix else "")
        st = self.hass.states.get(ent) if ent else None
        if st is None:
            return False   # nothing to tell from
        if st.state in ("unknown", "unavailable"):
            return True
        seen = getattr(st, "last_reported", None) or st.last_updated
        if self._rest_ended is not None:
            seen = max(seen, self._rest_ended)   # it stood still because we stopped it; give it time to start
        return (dt_util.utcnow() - seen).total_seconds() > WAKE_STALE_S

    def _awake_now(self, now_h: datetime) -> bool:
        """Is the battery awake when a new plan starts, so that using it this hour wakes nothing?

        An hour the plan has already started to use counts as awake, so a charge that has begun is
        not dropped. Otherwise the real battery's sensors tell, and without them (or in shadow
        mode) what the plan did the hour before."""
        made = _parse_time(self.state.get("plan_time"))
        started = made is not None and _hour(made) == _hour(now_h)

        def active(t: datetime) -> bool:
            return any(_parse_time(r.get("start")) == t and r.get("action") != "idle"
                       for r in self.state.get("plan") or [])

        if started and active(now_h):
            return True
        prefix = str(self._opt(CONF_INVERTER_PREFIX) or "")
        ids = [self._opt(CONF_BATT_POWER_ENTITY)]
        if prefix:
            ids += [f"sensor.{prefix}_battery_voltage", f"sensor.{prefix}_battery_power"]
        if self.controlling and any(i and self.hass.states.get(i) for i in ids):
            return not self._battery_asleep()
        return active(now_h - timedelta(hours=1))

    def _wake_command(self) -> Command | None:
        """"Använd batteriet" on a sleeping battery: Load first does not wake it (verified 18 dec,
        7 min), but Battery first with grid charge does, in under a minute, before it charges
        anything. Hold that for at most WAKE_MAX_S, then go back to Load first."""
        ctl = self.state["control"]
        now = dt_util.now()
        until = _parse_time(ctl.get("wake_until"))
        soc = self.real_soc_pct()
        above = soc is None or soc > float(self._opt(CONF_MIN_SOC)) + 1
        if not above or not self._battery_asleep():
            if until is not None:
                ctl.pop("wake_until", None)
            return None
        if until is None:
            if ctl.get("wake_done"):
                return None   # tried once for this press
            until = now + timedelta(seconds=WAKE_MAX_S)
            ctl["wake_until"] = until.isoformat()
            self._schedule_wake_check()
        elif now >= until:
            ctl.pop("wake_until", None)
            ctl["wake_done"] = True
            return None
        else:
            self._schedule_wake_check()
        start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        return Command(
            BATTERY_FIRST, start.strftime("%H:%M"), "23:59" if end.date() != start.date() else end.strftime("%H:%M"),
            charge_pct=1, stop_pct=int(min(100, (soc or 0) + 1)), charge_kw=0.0,
            reason="väcker batteriet (kort Battery first)",
        )

    def _wake_after_hold(self, cmd: Command) -> Command:
        """When a hold ends (stop button, "Spara billig el", sleep hold) the stop level goes back
        to the reserve, but a battery in standby does not wake from that. If the plan wants the
        battery to cover the house now, wake it the same way as "Använd batteriet"."""
        ctl = self.state["control"]
        held = cmd.hold_stop_pct is not None
        if ctl.get("held") and not held and cmd.priority != BATTERY_FIRST:
            ctl["wake_after_hold"] = True
            ctl.pop("wake_done", None)
            ctl.pop("wake_until", None)
        ctl["held"] = held
        if held or cmd.priority == BATTERY_FIRST or not ctl.get("wake_after_hold"):
            ctl.pop("wake_after_hold", None)
            return cmd
        if self.manual is None and not self._plan_uses_battery_now():
            ctl.pop("wake_after_hold", None)
            return cmd
        wake = self._wake_command()
        if wake is not None:
            return wake
        if "wake_until" not in ctl:
            ctl.pop("wake_after_hold", None)   # awake, at the reserve, or tried
        return cmd

    def _plan_uses_battery_now(self) -> bool:
        now = dt_util.now()
        for r in self.state.get("plan") or []:
            t = dt_util.parse_datetime(str(r.get("start")))
            if t is not None and t <= now < t + timedelta(hours=1):
                return float(r.get("to_load", 0) or 0) + float(r.get("to_grid", 0) or 0) > 0.05
        return False

    def _schedule_wake_check(self) -> None:
        if getattr(self, "_wake_unsub", None):
            return

        async def _check(_now) -> None:
            self._wake_unsub = None
            await self._async_control()
            if self.data is not None:
                self.data["control"] = self._control_summary()
                self.async_update_listeners()

        self._wake_unsub = async_call_later(self.hass, WAKE_CHECK_S, _check)

    async def async_set_manual(self, value: str | None) -> None:
        if not self.controlling:
            return   # shadow mode never touches the inverter
        self.state["control"]["manual"] = value
        self.state["control"].pop("manual_pct", None)
        self.state["control"].pop("wake_until", None)
        self.state["control"].pop("wake_done", None)
        if value == "stop":
            soc = self.real_soc_pct()
            if soc is not None:
                # Fixed for the whole stop, otherwise it would follow the state of charge down
                self.state["control"]["manual_pct"] = max(int(round(float(self._opt(CONF_MIN_SOC)))), int(soc) - 1)
        self.state.pop("sleep_hold", None)
        await self._save()
        await self.async_refresh()   # plans the current hour as the button says, then writes it
        if not self.last_update_success:
            await self._async_control()

    @staticmethod
    def _hold_level(soc: float, held: dict[str, Any] | None) -> int:
        """Stop level when a hold starts, or goes on (also with a new end after a replan).

        A new hold stops 1 % under the state of charge. One that goes on keeps its level: taking
        1 % off again at every replan let the battery cover the house a step at a time. Never above
        the state of charge, since Growatt then charges from the grid even in Load first."""
        pct = int(soc) - 1
        return max(pct, min(int(held["pct"]), int(soc))) if held else pct

    def _sleep_hold(self, cmd: Command) -> Command:
        """Hold the battery with Load first and the on-grid stop level just under the state of
        charge, so the inverter can fall asleep, instead of Grid first 0 % (which idles at ~170 W).

        The level is fixed for the whole block, otherwise it would follow the state of charge down.
        """
        if not (self._opt(CONF_SLEEP_HOLD) and cmd.priority == GRID_FIRST and cmd.discharge_pct == 0
                and cmd.start and cmd.end):
            self.state.pop("sleep_hold", None)
            return cmd
        # The block keeps its end while the slot start moves with the hour, so the end names it
        key = f"{dt_util.now().date().isoformat()} {cmd.end}"
        held = self.state.get("sleep_hold")
        h0, h1 = int(cmd.start[:2]), 24 if cmd.end == "23:59" else int(cmd.end[:2])
        if held and held.get("key") == key:
            pct = held["pct"]
        elif h1 - h0 < SLEEP_HOLD_MIN_H:
            self.state.pop("sleep_hold", None)
            return cmd
        else:
            soc = self.real_soc_pct()
            reserve = float(self._opt(CONF_MIN_SOC))
            if soc is None or soc - 1 <= reserve:
                return cmd   # no real state of charge, or nothing to hold above the reserve
            pct = self._hold_level(soc, held)
            self.state["sleep_hold"] = {"key": key, "pct": pct}
        return Command(hold_stop_pct=pct, reason=f"sparar batteriet i viloläge (stopp {pct} %)")

    # ---------- "Spara billig el till senare" ----------
    def _typical_price(self) -> float | None:
        """Median buy price in the daytime (06–22) over the last two weeks of booked hours."""
        vals = []
        for h in self.state.get("hours", [])[-14 * 24:]:
            t = dt_util.parse_datetime(str(h.get("start")))
            if t is not None and 6 <= dt_util.as_local(t).hour < 22 and h.get("price") is not None:
                vals.append(float(h["price"]))
        if len(vals) < 24:
            return None
        vals.sort()
        return vals[len(vals) // 2]

    def _terminal_value(self, price: list[float], bp: BatteryParams, fill: bool = False) -> float:
        """What energy left when the known prices end is worth (kr/kWh stored).

        Normally a cautious low price, so the plan never keeps energy on a guess. With "Spara
        billig el" it is the typical daytime price of the last two weeks, so cheap hours are
        used to fill the battery and the energy is kept for a dearer day. "Ladda billigt" values
        it above every known price, so the plan fills the battery in the cheapest hours."""
        tv = default_terminal_value(price, bp)
        if fill and price:
            return max(price) * 2 + 1
        if self._opt(CONF_SAVE_CHEAP) and (typ := self._typical_price()) is not None:
            tv = max(tv, saved_value(typ, bp))
        return tv

    def _save_hold(self, cmd: Command) -> Command:
        """With "Spara billig el", hold the energy the plan keeps for later with Load first and the
        on-grid stop level just under the state of charge, so the battery does not cover the house
        and the inverter can sleep. Applies in every control mode, for blocks of at least 2 h."""
        plain = cmd.priority == LOAD_FIRST and cmd.hold_stop_pct is None and cmd.discharge_pct is None
        hold_0 = cmd.priority == GRID_FIRST and cmd.discharge_pct == 0   # "hela dygnet" holds with 0 %
        if not ((self._opt(CONF_SAVE_CHEAP) or self.manual == "charge") and (plain or hold_0)):
            self.state.pop("save_hold", None)
            return cmd
        bp = self.params
        now = dt_util.now()
        rows = []
        for r in self.state.get("plan") or []:
            t = dt_util.parse_datetime(str(r.get("start")))
            if t is not None and t + timedelta(hours=1) > now:
                rows.append((t, r))

        def still(r) -> bool:
            if r.get("reward_rest"):
                return False   # stands still only for the grid service session, not to save energy
            # Battery above the reserve, standing still. A grid charge too small to write (under
            # MIN_GRID_KWH) stands still too: in Load first the battery would cover the house
            # instead. So does an hour that only charges from the sun: the stop level does not
            # stop that.
            return float(r.get("soc_end", 0)) > bp.lo + 0.2 and (r.get("action") == "idle" or (
                r.get("action") == "charge" and float(r.get("grid_charge", 0) or 0) < MIN_GRID_KWH
                and float(r.get("to_load", 0) or 0) + float(r.get("to_grid", 0) or 0) <= 0.05))

        def grid_charges(i: int) -> bool:
            return i < len(rows) and float(rows[i][1].get("grid_charge", 0) or 0) >= MIN_GRID_KWH

        # Hours where the house buys power hold the battery. Hours the sun is expected to cover
        # belong to the block only when the saving goes on after them: if the sun gives less than
        # expected the battery would cover the house. Before a planned discharge it may do that.
        n = end = 0
        while end < len(rows) and still(rows[end][1]):
            end += 1
            if float(rows[end - 1][1].get("load", 0)) > 0.05:
                n = end
        # Right before a grid charge the battery is held however short the block is: using it
        # now only to buy the energy back an hour later loses the round trip
        if before_charge := grid_charges(end):
            n = end
        if n == 0:
            self.state.pop("save_hold", None)
            return cmd
        key = (rows[0][0] + timedelta(hours=n)).isoformat()
        held = self.state.get("save_hold")
        same = bool(held) and held.get("key") == key
        if not same and n < SLEEP_HOLD_MIN_H and not before_charge:
            self.state.pop("save_hold", None)
            return cmd
        soc = self.real_soc_pct()
        if soc is None and same:
            pct = held["pct"]
        elif soc is None or soc - 1 <= float(self._opt(CONF_MIN_SOC)):
            return cmd
        else:
            # Also inside a block: up when the sun has charged, never above the state of charge
            pct = self._hold_level(soc, held)
            self.state["save_hold"] = {"key": key, "pct": pct}
        rows[0][1]["held"] = True   # booked as standing still, also when the sun gave too little
        return Command(hold_stop_pct=pct, reason=f"sparar billig el till senare (stopp {pct} %)")

    def _control_summary(self) -> dict[str, Any]:
        cmd = self._command
        out = {"lage": self.control_mode, "skriver": self.controlling,
               "nu": cmd.as_dict() if cmd else None}
        if self.control is not None:
            out.update(self.control.info())
            out["takt_ej_bekraftad"] = self._rate_warning
        # Live sensors the card reads to show whether the inverter sleeps or draws power while waiting
        prefix = str(self._opt(CONF_INVERTER_PREFIX) or "")
        if prefix:
            out["sensorer"] = {
                "batteri": self._opt(CONF_BATT_POWER_ENTITY) or f"sensor.{prefix}_battery_power",
                "ac": f"sensor.{prefix}_ac_output_power",
                "sol": f"sensor.{prefix}_pv_power",
                "urladdning": f"number.{prefix}_grid_first_discharge_rate",
            }
        return out

    # ---------- "Sälj nu" ----------
    @property
    def sell_now_active(self) -> bool:
        s = self.state.get("sell_now")
        return bool(s) and s.get("hour") == _hour(dt_util.now()).isoformat()

    async def async_set_sell_now(self, on: bool) -> None:
        """Sell from the virtual battery for the rest of this hour (it switches off at the next hour)."""
        if on:
            now = dt_util.now()
            left = 1.0 - (now.minute * 60 + now.second) / 3600
            self.state["sell_now"] = {"hour": _hour(now).isoformat(), "share": round(left, 3)}
        else:
            self.state["sell_now"] = None
        await self._save()
        await self.async_refresh()

    async def _on_new_hour(self, _now) -> None:
        await self.async_refresh()
        if not self.last_update_success:
            # No new plan: keep the plan only while it is fresh, otherwise fall back to Load first
            t = _parse_time(self.state.get("plan_time"))
            fresh = t is not None and dt_util.now() - t < timedelta(hours=3)
            await self._async_control(plan_ok=fresh)

    # ---------- history ----------
    async def _history(self) -> dict[datetime, dict[str, float | None]]:
        """Hourly history: import, export, heating energy, outdoor temp and fire temp."""
        imp, exp = self._opt(CONF_IMPORT_ENTITY), self._opt(CONF_EXPORT_ENTITY)
        heating = list(self._opt(CONF_HEATING_ENTITIES) or [])
        outdoor, fire = self._opt(CONF_OUTDOOR_ENTITY), self._opt(CONF_FIRE_ENTITY)
        vvb_e, car_e = self._opt(CONF_VVB_ENERGY_ENTITY), self._opt(CONF_CAR_ENERGY_ENTITY)
        pv_e = self._opt(CONF_PV_ENTITY)
        b_in_e, b_out_e = self._opt(CONF_BATT_IN_ENTITY), self._opt(CONF_BATT_OUT_ENTITY)
        phases = self._phase_ids if len(self._phase_ids) == 3 else []
        ids = {imp, exp, *heating, *phases} | {e for e in (outdoor, fire, vvb_e, car_e, pv_e, b_in_e, b_out_e) if e}
        # Tells when a real battery's inverter was awake, and when the sun kept it awake anyway
        prefix = str(self._opt(CONF_INVERTER_PREFIX) or "") if b_in_e or b_out_e else ""
        volt_e = f"sensor.{prefix}_battery_voltage" if prefix else None
        pv_w_e = f"sensor.{prefix}_pv_power" if prefix else None
        # What goes in from sun and battery but not out to the house is the inverter's own use
        batt_w_e = (self._opt(CONF_BATT_POWER_ENTITY) or f"sensor.{prefix}_battery_power") if prefix else None
        ac_w_e = f"sensor.{prefix}_ac_output_power" if prefix else None
        ids |= {e for e in (volt_e, pv_w_e, batt_w_e, ac_w_e) if e}
        start = dt_util.utcnow() - timedelta(days=HISTORY_DAYS)
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, None, ids, "hour", {"power": "W"}, {"change", "mean"}
        )

        def rows(eid, key):
            res = {}
            for r in stats.get(eid, []) if eid else []:
                t = _parse_time(r.get("start"))
                v = r.get(key)
                if t is None or v is None:
                    continue
                if key == "change" and (v < 0 or v > 50):
                    continue
                res[_hour(t)] = float(v)
            return res

        ri, re_ = rows(imp, "change"), rows(exp, "change")
        heat = [rows(h, "change") for h in heating]
        ro, rf = rows(outdoor, "mean"), rows(fire, "mean")
        rv, rc = rows(vvb_e, "change"), rows(car_e, "change")
        rp = rows(pv_e, "change")
        rbi, rbo = rows(b_in_e, "change"), rows(b_out_e, "change")
        rvolt, rpw = rows(volt_e, "mean"), rows(pv_w_e, "mean")
        rbw, rac = rows(batt_w_e, "mean"), rows(ac_w_e, "mean")
        if phases:
            self._imbalance = imbalance_factors([{t: abs(v) for t, v in rows(p, "mean").items()} for p in phases])
        out = {}
        for t, raw_imp in ri.items():
            raw_exp = re_.get(t, 0.0)
            pv = rp.get(t, 0.0) if pv_e else None
            # A real battery makes the grid meter show less than the house used. Plan and
            # simulate against the house without it, and keep the meter for the real saving.
            v, e = without_battery(raw_imp, raw_exp, pv, rbi.get(t, 0.0), rbo.get(t, 0.0))
            h = sum(x.get(t, 0.0) for x in heat) if heat else 0.0
            out[t] = {"imp": v, "exp": e, "heat": min(h, v + e + 20),
                      "out": ro.get(t), "fire": rf.get(t), "vvb": rv.get(t, 0.0), "car": rc.get(t, 0.0),
                      "pv": pv, "imp_raw": raw_imp, "exp_raw": raw_exp,
                      "b_in": rbi.get(t, 0.0), "b_out": rbo.get(t, 0.0),
                      "awake": rbi.get(t, 0.0) + rbo.get(t, 0.0) > 0 or rvolt.get(t, 0.0) >= WAKE_VOLTAGE_V,
                      "sun": (pv or 0.0) > 0 or rpw.get(t, 0.0) > SUN_W,
                      "own_kwh": max(0.0, rpw.get(t, 0.0) - rbw[t] - rac[t]) / 1000 if t in rbw and t in rac else None}
        return out

    async def _outdoor_forecast(self, horizon: list[datetime], fallback: float | None) -> list[float]:
        """Hourly outdoor temperature from a weather entity, else the current outdoor temperature."""
        temps: dict[datetime, float] = {}
        weather = self._opt(CONF_WEATHER_ENTITY)
        if weather:
            try:
                resp = await self.hass.services.async_call(
                    "weather", "get_forecasts", {"entity_id": weather, "type": "hourly"},
                    blocking=True, return_response=True,
                )
                for item in (resp or {}).get(weather, {}).get("forecast", []):
                    t = _parse_time(item.get("datetime"))
                    if t is not None and item.get("temperature") is not None:
                        temps[_hour(t)] = float(item["temperature"])
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Ingen väderprognos: %s", err)
        cur = fallback
        st = self.hass.states.get(self._opt(CONF_OUTDOOR_ENTITY) or "")
        if st is not None:
            try:
                cur = float(st.state)
            except ValueError:
                pass
        res, last = [], cur if cur is not None else 5.0
        for t in horizon:
            last = temps.get(t, last)
            res.append(last)
        return res

    async def _solar_forecast(self) -> dict[datetime, float]:
        """Hourly PV forecast (kWh) from the solar forecasts configured in the Energy dashboard."""
        if not self._opt(CONF_USE_SOLAR_FORECAST) or not self._opt(CONF_PV_ENTITY):
            return {}
        try:
            from homeassistant.components.energy.data import async_get_manager
            from homeassistant.components.energy.websocket_api import async_get_energy_platforms

            manager = await async_get_manager(self.hass)
            ids: list[str] = []
            for src in (manager.data or {}).get("energy_sources", []):
                if src.get("type") == "solar":
                    ids += src.get("config_entry_solar_forecast") or []
            if not ids:
                return {}
            platforms = await async_get_energy_platforms(self.hass)
            out: dict[datetime, float] = {}
            for entry_id in dict.fromkeys(ids):
                entry = self.hass.config_entries.async_get_entry(entry_id)
                if entry is None or entry.domain not in platforms:
                    continue
                fc = await platforms[entry.domain](self.hass, entry_id)
                for k, wh in ((fc or {}).get("wh_hours") or {}).items():
                    t = _parse_time(k)
                    if t is not None and wh is not None:
                        out[_hour(t)] = out.get(_hour(t), 0.0) + float(wh) / 1000
            return out
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Ingen solprognos: %s", err)
            return {}

    def _pv_ratio(self) -> float:
        """How much the solar forecast over- or underestimates, learned from the last days."""
        pairs = self.state.get("pv_pairs", [])
        fc, act = sum(p[1] for p in pairs), sum(p[2] for p in pairs)
        if fc < 15:
            return 1.0
        return min(1.6, max(0.4, act / fc))

    @staticmethod
    def _cons(row: dict) -> float:
        """Total consumption of a history hour (needs PV production), else grid import."""
        if row.get("pv") is None:
            return row["imp"]
        return max(0.0, row["imp"] + row["pv"] - row["exp"])

    def _flex_hist(self, row: dict) -> float:
        """Energy in a history hour that comes from loads the planner schedules itself."""
        f = 0.0
        if self._opt(CONF_VVB_PLAN_ENTITY) and self._opt(CONF_VVB_ENERGY_ENTITY):
            f += row.get("vvb", 0.0)
        if self._opt(CONF_CAR_SOC_ENTITY) and self._opt(CONF_CAR_ENERGY_ENTITY):
            f += row.get("car", 0.0)
        return f

    def _float_state(self, entity_id: str | None) -> float | None:
        st = self.hass.states.get(entity_id or "")
        if st is None:
            return None
        try:
            return float(st.state)
        except (TypeError, ValueError):
            return None

    # ---------- main loop ----------
    async def _async_update_data(self) -> dict[str, Any]:
        try:
            hist = await self._history()
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(f"Kunde inte läsa statistik: {err}") from err
        prices = hourly_prices(self.hass, self._opt(CONF_PRICE_ENTITY))
        sells = hourly_prices(self.hass, self._opt(CONF_SELL_ENTITY))
        if not prices:
            raise UpdateFailed("Inga priser i prissensorn")

        bp = self.params
        self._book_finished_hours(hist, prices, sells, bp)
        self._charged = self._last_charge(hist)

        now_h = _hour(dt_util.now())
        horizon = sorted(t for t in prices if t >= now_h)[:36]
        times = sorted(hist)
        heat = [hist[t]["heat"] for t in times]
        has_heat = bool(self._opt(CONF_HEATING_ENTITIES))
        pv_fc_raw = await self._solar_forecast()
        gross = bool(pv_fc_raw) and any(t in pv_fc_raw for t in horizon)
        src = (lambda r: self._cons(r)) if gross else (lambda r: r["imp"])
        base_hist = [(t, max(0.0, src(hist[t]) - self._flex_hist(hist[t]) - (hist[t]["heat"] if has_heat else 0.0)))
                     for t in times]
        hist_sur = [(t, hist[t]["exp"]) for t in times]
        corr = {int(k): v for k, v in self.state["correction"].items()}
        base = forecast(horizon, build_profile(base_hist, FORECAST_WEEKS, dt_util.now()), corr)
        surplus = forecast(horizon, build_profile(hist_sur, SOLAR_WEEKS, dt_util.now()))

        heat_fc = [0.0] * len(horizon)
        self._heat_info = {}
        if has_heat:
            thr = float(self._opt(CONF_FIRE_THRESHOLD))
            flags = [(hist[t]["fire"] or 0) >= thr for t in times]
            since = hours_since_fire(flags)
            outdoor = [hist[t]["out"] for t in times]
            fit = fit_heating(heat, outdoor, since)
            if fit is None:
                # not enough clean data: flat average heating per hour of day
                prof = build_profile(list(zip(times, heat)), FORECAST_WEEKS, dt_util.now())
                heat_fc = forecast(horizon, prof)
            else:
                a, b = fit
                model = lambda o: heating_model(a, b, o)  # noqa: E731
                factors = learn_fire_factors(heat, outdoor, since, model)
                typical = typical_fire_hours(flags)
                fire_now = False
                st = self.hass.states.get(self._opt(CONF_FIRE_ENTITY) or "")
                if st is not None:
                    try:
                        fire_now = float(st.state) >= thr
                    except ValueError:
                        fire_now = False
                burning_for = 0
                if fire_now:
                    for f in reversed(flags):
                        if not f:
                            break
                        burning_for += 1
                since_now = 0 if fire_now else (since[-1] + 1 if since else 99)
                outdoor_fc = await self._outdoor_forecast(horizon, next((o for o in reversed(outdoor) if o is not None), None))
                # Heating per hour of day from hours without fire influence, scaled for cold/warm
                # spells (> 3 degrees from the profile's mean) and for the fire and its afterglow.
                clean = [(t, h) for t, h, s in zip(times, heat, since) if s > len(DEFAULT_FIRE_FACTORS)]
                clean_out = [o for o, s in zip(outdoor, since) if s > len(DEFAULT_FIRE_FACTORS) and o is not None]
                mean_out = sum(clean_out) / len(clean_out) if clean_out else 5.0
                hprof = forecast(horizon, build_profile(clean, FORECAST_WEEKS, dt_util.now()), recent_weight=0.0)
                fire_f = heating_forecast([0.0] * len(horizon), lambda _o: 1.0, factors, since_now, burning_for, typical)
                ref = max(1e-6, model(mean_out))
                ratio = [model(o) / ref if abs(o - mean_out) > 3 else 1.0 for o in outdoor_fc]
                heat_fc = [h * r * f for h, r, f in zip(hprof, ratio, fire_f)]
                self._heat_info = {
                    "eldar": fire_now, "timmar_sedan_eld": since_now if since_now < 99 else None,
                    "typisk_eldning_h": round(typical, 1),
                    "eldfaktorer": [round(f, 2) for f in factors],
                    "uppvarmning_a": round(a, 3), "uppvarmning_b_per_grad": round(b, 4),
                    "uppvarmning_prognos_24h": round(sum(heat_fc[:24]), 1),
                }
        price = [prices[t] for t in horizon]

        # Water heater: read the plan from Varmvattenplaneraren (it stays in charge of the heater)
        vvb_fc = [0.0] * len(horizon)
        vvb_ent = self._opt(CONF_VVB_PLAN_ENTITY)
        if vvb_ent and (st := self.hass.states.get(vvb_ent)) is not None:
            vvb_fc = vvb_schedule(st.attributes.get("periods"), horizon)

        # Electric car: plan the cheapest hours before the ready-by time, within the fuse
        car_fc = [0.0] * len(horizon)
        self._car_info = {}
        schedule = self._car_schedule()
        if self._opt(CONF_CAR_SOC_ENTITY) or self._opt(CONF_CAR_SCHEDULE_ENTITY):
            plug = self.hass.states.get(self._opt(CONF_CAR_PLUG_ENTITY) or "")
            charging_kw = min(self._car_charging_kw(), float(self._opt(CONF_CAR_POWER)))
            plugged = plug is None or plug.state == "on" or charging_kw > 0
            soc_car = self._float_state(self._opt(CONF_CAR_SOC_ENTITY))
            fixed = float(self._opt(CONF_CAR_TARGET_PCT) or 0)
            target = fixed if fixed > 0 else (self._float_state(self._opt(CONF_CAR_TARGET_ENTITY)) or 80.0)
            need = car_need_kwh(soc_car, target, float(self._opt(CONF_CAR_CAPACITY))) if plugged else 0.0
            ready = next_ready_by(dt_util.now(), self._opt(CONF_CAR_READY_BY))
            other = [b_ + h_ + v_ for b_, h_, v_ in zip(base, heat_fc, vvb_fc)]
            now_kwh = 0.0
            if charging_kw > 0 and horizon:
                # Charging now, maybe in an hour this plan did not pick (another app such as Tibber
                # decides, or a grid service session): the rest of this hour is the car's
                left_h = max(0.0, (horizon[0] + timedelta(hours=1) - dt_util.now()).total_seconds() / 3600)
                now_kwh = min(charging_kw * left_h, max(0.0, self.fuse_kwh - other[0]))
            if schedule is not None:
                # Another app (e.g. Tibber) runs the car and says when: no guessing
                car_fc = follow_schedule(schedule if plugged else [], horizon, other, self.fuse_kwh)
            else:
                car_fc = schedule_car(horizon, price, other, max(0.0, need - now_kwh),
                                      float(self._opt(CONF_CAR_POWER)), self.fuse_kwh, ready)
            if car_fc and now_kwh > car_fc[0]:
                car_fc[0] = now_kwh
            self._car_info = {
                "inkopplad": plugged, "laddniva": soc_car, "mal": target, "behov_kwh": round(need, 1),
                "laddar_nu_kw": round(charging_kw, 1),
                "klar_senast": ready.isoformat(), "planerat_kwh": round(sum(car_fc), 1),
                "ladda_nu": bool(car_fc and car_fc[0] > 0.05), "perioder": spans(car_fc, horizon),
                "kalla": "schema" if schedule is not None else "planeraren",
            }
            if schedule is not None and plugged:
                self._car_info["schema"] = [
                    {"start": p["start"].isoformat(), "end": p["end"].isoformat(), "kwh": round(p["kwh"], 1)}
                    for p in schedule if p["end"] > dt_util.now()]
        self._vvb_info = {"perioder": spans(vvb_fc, horizon), "planerat_kwh": round(sum(vvb_fc), 1)} if vvb_ent else {}

        load = [b_ + h_ + v_ + c_ for b_, h_, v_, c_ in zip(base, heat_fc, vvb_fc, car_fc)]
        sell = [sells.get(t, 0.0) for t in horizon]
        # With a solar forecast the load is total consumption and PV is subtracted here;
        # without one the load is grid import and the surplus comes from last week's export.
        ratio_pv = self._pv_ratio()
        pv_raw = [pv_fc_raw.get(t, 0.0) if gross else None for t in horizon]
        pv_fc = [None if v is None else v * ratio_pv for v in pv_raw]
        cons_fc = list(load)
        if gross:
            net = [l - v for l, v in zip(load, pv_fc)]
            load = [max(0.0, n) for n in net]
            surplus = [max(0.0, -n) for n in net]
        room = [self.grid_room(t, l) for t, l in zip(horizon, load)]
        # Hours when the sun is expected to keep the inverter awake anyway: the battery's own
        # consumption does not count in them, as in _book_real_costs()
        sun = [v > SUN_W / 1000 for v in pv_fc] if gross else [v > 0.05 for v in surplus]
        self._solar_info = {
            "kalla": "solprognos" if gross else "export senaste veckan",
            "korrigering": round(ratio_pv, 2) if gross else None,
            "prognos_24h": round(sum(v or 0.0 for v in pv_fc[:24]), 1) if gross else None,
            "overskott_24h": round(sum(surplus[:24]), 1),
        }

        self._sync_virtual(price[0], sell[0], surplus[0]) if horizon else self._sync_virtual()
        soc_now = soc_virtual = float(self.state["soc"])  # the booking follows the virtual battery
        if self.controlling and (real := self.real_soc_kwh()) is not None:
            soc_now = real  # control mode plans from the real battery
        manual = self.manual if horizon else None
        if manual == "charge" and soc_now >= bp.hi - 2 * bp.step_kwh:
            self.state["control"]["manual"] = None   # "Ladda billigt" is done when the battery is full
            manual = None
        if manual == "charge":
            bp = replace(bp, min_grid_gain=0.0)   # the user asked for the charge: "Minsta vinst" does not stop it
        tv = self._terminal_value(price, bp, manual == "charge")
        # "Minsta vinst" also per day of use, but only when a kept battery can be held still and
        # asleep ("Spara billig el" or "Ladda billigt"); otherwise Load first uses it anyway.
        days = ([dt_util.as_local(t).date() for t in horizon]
                if self._opt(CONF_SAVE_CHEAP) or manual == "charge" else None)
        run_days = self._run_days(now_h.date(), bp)
        awake_now = self._awake_now(now_h)
        by_hand = bool(manual) or self.sell_now_active
        if manual in ("stop", "use") or self.sell_now_active:
            self.state.pop("grid_run", None)   # the user ended the charge
        run_grid = self._run_grid(horizon, price, bp)
        # Small charges may be joined to one when the battery can stand still between them
        can_hold = days is not None or self.control_mode != CONTROL_GRID_CHARGE
        held = (self.state.get("grid_run") or {}).get("joined") or []
        joined = [k for k, t in enumerate(horizon) if t.isoformat() in held]
        result = None
        if manual == "charge":
            # The plan fills the battery in the cheapest known hours and keeps the energy
            result = await self.hass.async_add_executor_job(
                partial(optimize, price, sell, load, surplus, room, soc_now, bp, tv, days=days, run_days=run_days,
                        awake_now=awake_now, run_grid=run_grid, sun=sun, can_hold=can_hold, joined=joined)
            )
        if manual and manual != "charge":
            # A planned grid charge ends "Stoppa"/"Använd batteriet", so the new energy is used as planned
            result = await self.hass.async_add_executor_job(
                partial(optimize, price, sell, load, surplus, room, soc_now, bp, tv, days=days, run_days=run_days,
                        awake_now=awake_now, run_grid=run_grid, sun=sun, can_hold=can_hold, joined=joined)
            )
            if result.hours and result.hours[0].grid_charge >= MIN_GRID_KWH:
                self.state["control"]["manual"] = None
                manual = None
            else:
                result = None
        if manual == "charge":
            manual = None   # planned above; not an hour decided by hand
        if result is None and (manual or (self.sell_now_active and horizon)):
            # "Sälj nu" sells this hour, and "Stoppa"/"Använd batteriet" decide it by hand;
            # the rest of the horizon is planned from what is left
            if manual:
                first = manual_hour(soc_now, price[0], sell[0], load[0], surplus[0], bp, manual == "use", sun[0])
            else:
                share = float(self.state["sell_now"].get("share", 1.0))
                first = sell_hour(soc_now, price[0], sell[0], load[0], surplus[0], bp, share, sun[0])
            rest = await self.hass.async_add_executor_job(
                partial(optimize, price[1:], sell[1:], load[1:], surplus[1:], room[1:], first.soc_end, bp, tv,
                        days=days[1:] if days else None, run_days=run_days,
                        awake_now=first.action != "idle",
                        run_grid=run_grid[1:] if run_grid else None, sun=sun[1:], can_hold=can_hold,
                        joined=[k - 1 for k in joined if k])
            )
            for k, hp in enumerate(rest.hours, start=1):
                hp.index = k
            result = PlanResult([first, *rest.hours], first.cost + rest.total_cost,
                                first.cost_without + rest.total_cost_without)
            if not manual:
                bp = replace(bp, allow_export=True)  # so the expected saving counts the sale
        elif result is None:
            result = await self.hass.async_add_executor_job(
                partial(optimize, price, sell, load, surplus, room, soc_now, bp, tv, days=days, run_days=run_days,
                        awake_now=awake_now, run_grid=run_grid, sun=sun, can_hold=can_hold, joined=joined)
            )
        resting = (self._reward_charging() and self.manual != "stop" and bool(result.hours)
                   and result.hours[0].to_load + result.hours[0].to_grid > 0.05)
        if resting:
            # The battery rests this hour; plan the rest of the horizon with what it keeps
            first = manual_hour(soc_now, price[0], sell[0], load[0], surplus[0], bp, False, sun[0])
            rest = await self.hass.async_add_executor_job(
                partial(optimize, price[1:], sell[1:], load[1:], surplus[1:], room[1:], first.soc_end, bp, tv,
                        days=days[1:] if days else None, run_days=run_days,
                        awake_now=first.action != "idle",
                        run_grid=run_grid[1:] if run_grid else None, sun=sun[1:], can_hold=can_hold,
                        joined=[k - 1 for k in joined if k])
            )
            for k, hp in enumerate(rest.hours, start=1):
                hp.index = k
            result = replace(rest, hours=[first, *rest.hours], total_cost=first.cost + rest.total_cost,
                             grid_dropped=[{**d, "from": d["from"] + 1, "to": d["to"] + 1} for d in rest.grid_dropped],
                             grid_joined=[k + 1 for k in rest.grid_joined],
                             total_cost_without=first.cost_without + rest.total_cost_without)
        if not by_hand:
            self._note_grid_run(horizon, price, result, bp)
        self._charges_dropped = [
            {"start": horizon[d["from"]].isoformat(), "end": (horizon[d["to"] - 1] + timedelta(hours=1)).isoformat(),
             "kwh": round(d["kwh"], 2), "vinst": round(d["gain"], 2)} for d in result.grid_dropped]
        if days and not by_hand:
            self._note_use_day(now_h.date(), result, bp)
        # Hours of the old plan that are not booked yet (at midnight the statistics for the hour
        # from 23 are not there on the first run) keep their row, with the price
        rows = {r["start"]: r for r in self.state["unbooked"] + self.state["plan"]}
        booked = _parse_time(self.state["last_hour"])
        self.state["unbooked"] = [
            r for r in rows.values()
            if (t := _parse_time(r["start"])) < now_h and (booked is None or t > booked)
        ][-48:]
        self.state["plan"] = [
            {
                "start": t.isoformat(), "price": round(p, 3), "sell": round(se, 3), "load": round(l, 2), "base": round(bs, 2),
                "heat": round(hf, 2), "vvb": round(vv, 2), "car": round(cc, 2), "surplus": round(s, 2),
                "action": hp.action, "grid_charge": round(hp.grid_charge, 2), "solar_charge": round(hp.solar_charge, 2),
                "to_load": round(hp.to_load, 2), "to_grid": round(hp.to_grid, 2),
                "soc_end": round(hp.soc_end, 2),
                "cons": round(cf, 2), "pv": None if pv is None else round(pv, 2),
                "pv_raw": None if pr is None else round(pr, 2),
            }
            for t, p, se, l, bs, hf, vv, cc, s, hp, cf, pv, pr in zip(
                horizon, price, sell, load, base, heat_fc, vvb_fc, car_fc, surplus, result.hours, cons_fc, pv_fc, pv_raw)
        ]
        if self.sell_now_active and self.state["plan"]:
            self.state["plan"][0]["sell_now"] = True
        if resting:
            self.state["plan"][0]["reward_rest"] = True
        self.state["plan_time"] = dt_util.now().isoformat()
        await self._async_control()
        self._spare_info = self._spare(result.hours, horizon, bp)
        # The rest of today as the plan expects it, booked the same way as finished hours
        n = sum(1 for t in horizon if t.date() == now_h.date())
        stock = self.state["stock"]
        tomorrow = now_h.date() + timedelta(days=1)
        m = sum(1 for t in horizon if t.date() == tomorrow)
        whole = m >= 23   # 23 or 25 hours on daylight saving days
        self._saving_parts = [{}, {}]
        self._saving_rest_today = expected_saving(
            result.hours[:n], soc_virtual, stock["kwh"], stock["value"],
            price[:n], sell[:n], load[:n], surplus[:n], room[:n], bp,
            parts=self._saving_parts, part_of=lambda k: 0, sun=sun,
        )
        # Tomorrow as the plan expects it, once the whole day is in the horizon. The saving is
        # cumulative, so tomorrow is the first n + m hours minus the rest of today.
        self._saving_tomorrow = None
        if whole:
            k = n + m
            self._saving_parts[1] = {}
            self._saving_tomorrow = expected_saving(
                result.hours[:k], soc_virtual, stock["kwh"], stock["value"],
                price[:k], sell[:k], load[:k], surplus[:k], room[:k], bp,
                parts=self._saving_parts, part_of=lambda i: 1 if i >= n else None, sun=sun,
            ) - self._saving_rest_today
        # The whole horizon, counted the same way: energy left in the battery when the known
        # prices end keeps what it cost, so charging for later is not shown as a loss
        self._saving_ahead = expected_saving(
            result.hours, soc_virtual, stock["kwh"], stock["value"], price, sell, load, surplus, room, bp, sun=sun,
        )
        # A day the battery is kept because using it gained too little ("Minsta vinst"): what
        # using it would have looked like, for the card's details box
        self._saving_alt = None
        alt = result.use_alt.get(str(tomorrow)) if whole else None
        if alt is not None and len(alt) == len(result.hours):
            k = n + m
            alt_parts = [{}]
            expected_saving(
                alt[:k], soc_virtual, stock["kwh"], stock["value"],
                price[:k], sell[:k], load[:k], surplus[:k], room[:k], bp,
                parts=alt_parts, part_of=lambda i: 0 if i >= n else None, sun=sun,
            )
            gain = next((d["vinst"] for d in result.use_skipped if d["dag"] == str(tomorrow)), None)
            self._saving_alt = {**{key: round(v, 2) for key, v in alt_parts[0].items()},
                                "vinst_mot_att_spara": gain, "grans": bp.min_grid_gain}
        # No grid charging in the plan: what the best charge would have given, for the same box
        self._charge_alt = None
        if result.hours and not by_hand and not resting and not any(hp.grid_charge > 0.05 for hp in result.hours):
            alt = await self.hass.async_add_executor_job(
                partial(grid_alternative, price, sell, load, surplus, room, soc_now, bp, tv, result, awake_now, sun)
            )
            info = {"grans": bp.min_grid_gain, "vacka": bp.wake_cost}
            if (pair := best_price_pair(price, load, surplus, room, bp)) is not None:
                info["pris"] = {
                    "kop": horizon[pair["buy"]].isoformat(), "kop_kr": round(price[pair["buy"]], 2),
                    "kostar_kr": round(pair["cost"], 2),
                    "anvand": horizon[pair["use"]].isoformat(), "anvand_kr": round(price[pair["use"]], 2),
                }
            if alt is not None:
                alt_parts = [{}]
                expected_saving(
                    alt["hours"], soc_virtual, stock["kwh"], stock["value"], price, sell, load, surplus, room, bp,
                    parts=alt_parts, part_of=lambda i: 0, sun=sun,
                )
                info.update({key: round(v, 2) for key, v in alt_parts[0].items()})
                info["laddar"] = spans([hp.grid_charge for hp in alt["hours"]], horizon)
                info["anvands"] = spans([hp.to_load + hp.to_grid for hp in alt["hours"]], horizon)
                info["vinst"] = round(alt["gain"], 2)
                info["utan_kr"] = round(self._saving_ahead, 2)
            self._charge_alt = info
        # Snapshot of the day's forecast, taken at the first plan after midnight
        today = now_h.date().isoformat()
        day = self.state["days"].setdefault(today, {})
        if now_h.hour == 0 and "load_fc" not in day:
            rows_today = [r for r in self.state["plan"] if r["start"][:10] == today]
            day["load_fc"] = round(sum(r["cons"] for r in rows_today), 1)
            if gross:
                day["pv_fc"] = round(sum(r["pv"] or 0.0 for r in rows_today), 1)
            day["saving_fc"] = round(result.saving, 1)
        await self._save()
        return self._summary(result)

    def _run_days(self, today, bp: BatteryParams) -> set:
        """Today, if it passed "Minsta vinst" and has started to use the battery.

        A limit raised since then applies at once.
        """
        use = self.state.get("use_day") or {}
        if use.get("day") == today.isoformat() and bp.min_grid_gain <= float(use.get("limit", 0.0)) + 1e-9:
            return {today}
        return set()

    def _note_use_day(self, today, result, bp: BatteryParams) -> None:
        """Remember that today passed the limit once the plan uses the battery in the current hour."""
        if bp.min_grid_gain <= 0 or not result.hours or self._run_days(today, bp):
            return
        if result.hours[0].to_load + result.hours[0].to_grid > 0.05:
            self.state["use_day"] = {"day": today.isoformat(), "limit": bp.min_grid_gain}

    def _run_grid(self, horizon, price, bp: BatteryParams) -> list[bool] | None:
        """The hours in which a grid charge that passed "Minsta vinst" and has begun may go on:
        within GOAL_KEEP_H and at most "charge ahead" kr dearer than the dearest hour of the plan
        that passed. None when no charge has begun. A limit raised since then applies at once."""
        run = self.state.get("grid_run")
        t0 = _parse_time((run or {}).get("t"))
        if t0 is None or bp.min_grid_gain > float(run["limit"]) + 1e-9:
            return None
        end = t0 + timedelta(hours=GOAL_KEEP_H)
        top = float(run["price"]) + float(self._opt(CONF_AHEAD_KR) or 0) + 1e-6
        ok = [t < end and p <= top for t, p in zip(horizon, price)]
        return ok if any(ok) else None

    def _note_grid_run(self, horizon, price, result, bp: BatteryParams) -> None:
        """Remember that a grid charge has begun, and forget it when the plan has nothing left of
        it: the battery is full, being used, or the prices no longer make it worth buying."""
        if bp.min_grid_gain <= 0:
            self.state.pop("grid_run", None)
            return
        left = []
        for hp in result.hours:
            if hp.to_load + hp.to_grid > 0.05:
                break
            if hp.grid_charge > 0.05:
                left.append(hp)
        if not left:
            self.state.pop("grid_run", None)
            return
        charging = (left[0] is result.hours[0] and left[0].grid_charge >= MIN_GRID_KWH
                    or self.controlling and self._active_reason in (EARLY_REASON, FILL_REASON))
        if charging and not result.grid_run:
            # The plan passed the limit by itself: this is what it was willing to pay
            self.state["grid_run"] = {"t": dt_util.now().isoformat(), "limit": bp.min_grid_gain,
                                      "price": round(max(price[hp.index] for hp in left), 4),
                                      "joined": [horizon[k].isoformat() for k in result.grid_joined]}

    def _spare(self, hours, horizon, bp: BatteryParams) -> dict[str, Any]:
        """Battery energy left over before the next charge, and whether extra load may run on it."""
        buffer = float(self._opt(CONF_SPARE_BUFFER)) / 100
        spare, n = spare_energy(hours, float(self.state["soc"]), bp, buffer)
        kw = float(self._opt(CONF_SPARE_HEAT_KW) or 0.0)
        # On when the spare covers a full hour at that power; stays on down to half an hour.
        need = kw * (SPARE_OFF_HOURS if self._spare_on else 1.0)
        self._spare_on = kw > 0 and spare > 0 and spare >= need
        return {
            "kwh": round(spare, 2),
            "racker_till": horizon[n].isoformat() if n < len(horizon) else None,
            "timmar_till_laddning": n,
            "effekt_kw": kw,
            "timmar_med_effekt": round(spare / kw, 1) if kw > 0 else None,
            "buffert_pct": round(buffer * 100),
            "far_kora": self._spare_on,
        }

    def _book_real_hour(self, t: datetime, row: dict, price: float, sell: float, bp: BatteryParams,
                        cash_booked: bool = False) -> None:
        """Book what the real battery saved in an hour: the meter against the house without it.

        The energy in the battery is counted at what it cost, like the virtual battery's, so a
        day pays for the energy it uses and not for the energy it stores.
        """
        load, surplus = row["imp"], row["exp"]
        raw_imp, raw_exp = row.get("imp_raw", load), row.get("exp_raw", surplus)
        b_in, b_out = max(0.0, row.get("b_in", 0.0)), max(0.0, row.get("b_out", 0.0))
        if b_in == 0 and b_out == 0:
            return
        cash = (load - raw_imp) * price - (surplus - raw_exp) * sell
        sold = min(b_out, raw_exp)
        gave = (b_out - sold) * price + sold * sell
        stock = self.state["real_stock"]
        stock["kwh"], stock["value"], d_value = real_stock_step(
            stock["kwh"], stock["value"], b_in, b_out, gave - cash, bp)
        d = self.state["days"].setdefault(t.date().isoformat(), {})
        d["real"] = round(d.get("real", 0.0) + (0.0 if cash_booked else cash) + d_value, 3)

    def _book_real_costs(self, t: datetime, row: dict, price: float, bp: BatteryParams) -> None:
        """Book wear and the inverter's own consumption for the real battery, beside the saving.

        They are kept apart so that wear can be switched on and off for all days. The own
        consumption only counts in hours without sun: the sun keeps the inverter awake anyway.
        It is the measured loss (conversion included), or the setting when it was not measured.
        """
        wear = max(0.0, row.get("b_out", 0.0)) * bp.wear_cost
        idle = 0.0
        if row.get("awake") and not row.get("sun"):
            own = row.get("own_kwh")
            idle = idle_cost(price, bp) if own is None else own * price
        if wear == 0 and idle == 0:
            return
        d = self.state["days"].setdefault(t.date().isoformat(), {})
        d.setdefault("real", 0.0)
        d["real_wear"] = round(d.get("real_wear", 0.0) + wear, 3)
        d["real_idle"] = round(d.get("real_idle", 0.0) + idle, 3)

    def _migrate_real_costs(self, hist, bp: BatteryParams) -> None:
        """Book wear and own consumption for the stored hours when upgrading from <= 0.20.0."""
        if self.state.get("real_costs"):
            return
        self.state["real_costs"] = True
        for t, h in self._stored_hours(hist):
            self._book_real_costs(t, hist[t], float(h["price"]), bp)

    def _stored_hours(self, hist):
        """The hours in the history that the booked hours span, each with its booked row.

        An hour from 23 was never booked before 0.20.0: it gets the row of the hour before.
        """
        rows = {_parse_time(h["start"]): h for h in self.state["hours"]}
        near = None
        for t in sorted(t for t in hist if rows and min(rows) <= t <= max(rows)):
            near = rows.get(t) or near
            if near is not None:
                yield t, near

    def _real_saving(self, day: dict) -> float | None:
        """A day's saving with the real battery, after its own consumption and (if chosen) wear."""
        if "real" not in day:
            return None
        wear = day.get("real_wear", 0.0) if self._opt(CONF_REAL_WEAR) else 0.0
        return round(day["real"] - day.get("real_idle", 0.0) - wear, 3)

    def _real_from(self) -> str | None:
        """The first day with a measured real battery; the days before it only had the virtual one."""
        if not self._opt(CONF_BATT_IN_ENTITY):
            return None
        return min((k for k, v in self.state["days"].items() if "real" in v), default=None)

    def _migrate_real_stock(self, hist, bp: BatteryParams) -> bool:
        """Value the energy in the real battery when upgrading from <= 0.19.1.

        The days already hold the cash saving, so replaying the stored hours only adds the
        change in what the stored energy cost.
        """
        if "real_stock" in self.state:
            return False
        self.state["real_stock"] = {"kwh": 0.0, "value": 0.0}
        for t, h in self._stored_hours(hist):
            self._book_real_hour(t, hist[t], float(h["price"]), float(h["sell"]), bp,
                                 cash_booked=_parse_time(h["start"]) == t)
        return True

    def _sync_real_stock(self, t: datetime, bp: BatteryParams) -> None:
        """Follow the real state of charge, so measurement errors and losses do not add up.

        What the energy cost is kept: a loss makes the rest dearer. At the reserve nothing is
        left to use, so what remains of the cost is booked on the day of hour ``t``.
        """
        real = self.real_soc_kwh()
        if not real:   # unknown, or 0 while the battery restarts
            return
        stock = self.state["real_stock"]
        stock["kwh"] = max(0.0, real - bp.lo)
        if stock["kwh"] <= 0.01 * bp.capacity_kwh and stock["value"]:
            d = self.state["days"].setdefault(t.date().isoformat(), {})
            d["real"] = round(d.get("real", 0.0) - stock["value"], 3)
            stock["value"] = 0.0

    def _book_finished_hours(self, hist, prices, sells, bp: BatteryParams) -> None:
        """Apply the stored plan to every finished hour that has real measurements."""
        last = _parse_time(self.state["last_hour"]) if self.state["last_hour"] else None
        now_h = _hour(dt_util.now())
        plan = {r["start"]: r for r in self.state["unbooked"] + self.state["plan"]}
        todo = sorted(t for t in hist if t < now_h and (last is None or t > last) and t >= now_h - timedelta(hours=48))
        if last is None:  # first run: start booking from now on
            self.state["last_hour"] = (now_h - timedelta(hours=1)).isoformat()
            return
        soc = float(self.state["soc"])
        sync_real = self._migrate_real_stock(hist, bp)
        self._migrate_real_costs(hist, bp)
        for t in todo:
            row = plan.get(t.isoformat())
            # The price sensor drops yesterday at midnight, before the hour from 23 is booked:
            # the last plan still knows what that hour cost
            if t in prices:
                price, sell = prices[t], sells.get(t, 0.0)
            elif row:
                price, sell = row["price"], row["sell"]
            else:
                continue
            load, surplus = hist[t]["imp"], hist[t]["exp"]
            row_gross = bool(row) and row.get("pv") is not None and hist[t].get("pv") is not None
            nonflex = max(0.0, (self._cons(hist[t]) if row_gross else load) - self._flex_hist(hist[t]))
            actual_base = max(0.0, nonflex - (hist[t]["heat"] if self._opt(CONF_HEATING_ENTITIES) else 0.0))
            hp = HourPlan(0, soc, soc)
            if row:
                hp.grid_charge, hp.solar_charge = row["grid_charge"], row["solar_charge"]
                hp.to_load, hp.to_grid = row["to_load"], row["to_grid"]
                hp.load_first = row["load"] <= 0.05 and not row.get("held")
                update_correction_dict = {int(k): v for k, v in self.state["correction"].items()}
                update_correction(update_correction_dict, t.hour, row.get("base", row["load"]), actual_base)
                self.state["correction"] = {str(k): v for k, v in update_correction_dict.items()}
                fc_nonflex = row.get("base", row["load"]) + row.get("heat", 0.0)
                self.state["errors"] = (self.state["errors"] + [[t.isoformat(), fc_nonflex, nonflex]])[-24 * 14:]
                if row_gross and row.get("pv_raw") is not None:
                    self.state["pv_pairs"] = (self.state["pv_pairs"] + [[t.isoformat(), row["pv_raw"], hist[t]["pv"]]])[-24 * 10:]
            soc_before = soc
            # An hour sold with "Sälj nu" may export even when export is switched off
            bp_t = replace(bp, allow_export=True) if row and row.get("sell_now") else bp
            soc, cost_with, cost_without = apply_hour(
                hp, soc, price, sell, load, surplus, self.grid_room(t, load), bp_t
            )
            delivered = max(0.0, soc_before - soc) * bp.eff_discharge
            # Count the energy left in the battery at what it cost, so charging at night
            # does not make the day look bad and using it later does not look free.
            stock = self.state["stock"]
            stock["kwh"], stock["value"], d_value = stock_step(
                stock["kwh"], stock["value"], soc - bp.lo, cost_with - cost_without
            )
            cost_with -= d_value
            # The battery's own consumption, drawn every hour it is awake (asleep at the reserve).
            # The sun keeps the inverter awake anyway, so hours with sun do not count
            idle = hour_idle(price, bp, soc_before, soc, 0.0 if hist.get(t, {}).get("sun") else 1.0)
            cost_with += idle
            # What the battery actually did this hour, split the same way as apply_hour()
            drawn = max(0.0, soc - soc_before) / bp.eff_charge
            solar_in = min(surplus, drawn)
            to_load = min(load, delivered)
            self.state["hours"] = (self.state["hours"] + [{
                "start": t.isoformat(), "price": round(price, 3), "sell": round(sell, 3),
                "grid_charge": round(drawn - solar_in, 2), "solar_charge": round(solar_in, 2),
                "to_load": round(to_load, 2), "to_grid": round(delivered - to_load, 2),
                "soc_end": round(soc, 2), "saving": round(cost_without - cost_with, 2),
                "cons": round(self._cons(hist[t]), 2),
                "pv": None if hist[t].get("pv") is None else round(hist[t]["pv"], 2),
            }])[-HOURS_KEEP:]
            self.state["throughput"] = round(float(self.state["throughput"]) + delivered, 3)
            day = t.date().isoformat()
            self.state["savings"][day] = round(self.state["savings"].get(day, 0.0) + cost_without - cost_with, 3)
            d = self.state["days"].setdefault(day, {})
            self._book_real_hour(t, hist[t], price, sell, bp)
            self._book_real_costs(t, hist[t], price, bp)
            sync_real = True
            pv_act = hist[t].get("pv")
            for key, val in (("solar", cost_without), ("batt", cost_with), ("load_act", self._cons(hist[t])),
                             ("imp", load), ("exp", surplus),
                             ("dis", delivered), ("wear", delivered * bp.wear_cost), ("idle", idle)):
                d[key] = round(d.get(key, 0.0) + val, 3)
            if pv_act is not None:
                d["grid"] = round(d.get("grid", 0.0) + self._cons(hist[t]) * price, 3)
                d["pv_act"] = round(d.get("pv_act", 0.0) + pv_act, 3)
            self.state["last_hour"] = t.isoformat()
        self.state["soc"] = soc
        last = _parse_time(self.state["last_hour"])
        if sync_real and last == now_h - timedelta(hours=1):
            self._sync_real_stock(last, bp)
        # keep a year of daily savings
        keep = sorted(self.state["savings"])[-400:]
        self.state["savings"] = {k: self.state["savings"][k] for k in keep}
        self.state["days"] = {k: self.state["days"][k] for k in sorted(self.state["days"])[-400:]}

    def _last_charge(self, hist) -> dict[str, Any] | None:
        """The latest charging session among the booked hours, and what it cost.

        With a real battery it is the measured energy, otherwise the virtual battery's. Energy
        from the grid costs the hour's price, solar energy nothing. Without sun the measured
        conversion loss is bought too, so it belongs to the cost of the charge.
        """
        real = bool(self._opt(CONF_BATT_IN_ENTITY))
        session: dict[str, Any] | None = None
        for h in reversed(self.state["hours"]):
            t = _parse_time(h["start"])
            if session and t != session["from"] - timedelta(hours=1):
                break
            loss = 0.0
            if real:
                row = hist.get(t) or {}
                kwh = max(0.0, row.get("b_in", 0.0))
                # Charged from what the sun gave beyond the house, as in without_battery()
                over = (row.get("exp_raw", 0.0) + kwh - row.get("imp_raw", 0.0) - row.get("b_out", 0.0)) if kwh else 0.0
                sun = min(kwh, max(0.0, over))
                if not row.get("sun"):
                    loss = row.get("own_kwh") or 0.0
            else:
                kwh, sun = h["grid_charge"] + h["solar_charge"], h["solar_charge"]
            if kwh < MIN_SESSION_KWH:   # a trickle that keeps the level is no charging session
                if session:
                    break
                continue
            if session is None:
                session = {"from": t, "to": t + timedelta(hours=1), "kwh": 0.0, "grid": 0.0, "sun": 0.0,
                           "loss": 0.0, "cost": 0.0}
            session["from"] = t
            for key, val in (("kwh", kwh), ("grid", kwh - sun), ("sun", sun), ("loss", loss),
                             ("cost", (kwh - sun + loss) * h["price"])):
                session[key] += val
        return session

    def _charge_status(self) -> dict[str, Any] | None:
        """The latest charging session for the card. It goes on if the plan charges this hour too."""
        s = getattr(self, "_charged", None)
        if not s:
            return None
        cur = self.state["plan"][0] if self.state["plan"] else None
        return {
            "fran": s["from"].isoformat(), "till": s["to"].isoformat(), "kwh": round(s["kwh"], 2),
            "nat_kwh": round(s["grid"], 2), "sol_kwh": round(s["sun"], 2), "forlust_kwh": round(s["loss"], 2),
            "kostnad_kr": round(s["cost"], 2), "kr_per_kwh": round(s["cost"] / s["kwh"], 2),
            "pagar": bool(cur) and _parse_time(cur["start"]) == s["to"]
            and cur["grid_charge"] + cur["solar_charge"] >= MIN_SESSION_KWH,
        }

    def _health(self, days: dict) -> dict[str, Any]:
        """Battery wear so far: throughput, equivalent full cycles and share of the warranty used."""
        bp = self.params
        usable = max(0.1, bp.hi - bp.lo)
        thr = float(self.state.get("throughput", 0.0))
        recent = [days[k] for k in sorted(days)[-30:] if "dis" in days[k]]
        per_day = sum(d["dis"] for d in recent) / len(recent) if recent else None
        life = float(self._opt(CONF_LIFETIME_MWH) or 0)
        price = float(self._opt(CONF_BATTERY_PRICE) or 0)
        info: dict[str, Any] = {
            "genomstromning_kwh": round(thr, 1),
            "cykler": round(thr / usable, 1),
            "cykler_per_ar": round(365 * per_day / usable) if per_day is not None else None,
            "slitagekostnad": bp.wear_cost,
            "slitage_kr": round(sum(d.get("wear", 0.0) for d in days.values()), 1),
            "egenforbrukning_w": round(bp.idle_kw * 1000),
            "egenforbrukning_kr": round(sum(d.get("idle", 0.0) for d in days.values()), 1),
            "max_laddniva": round(100 * bp.max_soc),
        }
        if life > 0:
            info["garanti_forbrukad_pct"] = round(100 * thr / (life * 1000), 2)
            if per_day:
                info["garanti_racker_ar"] = round(life * 1000 / (per_day * 365), 1)
            if price > 0:
                info["pris_per_garanterad_kwh"] = round(price / (life * 1000), 2)
        return info

    def _summary(self, result) -> dict[str, Any]:
        today = dt_util.now().date()
        sav = self.state["savings"]
        month = sum(v for k, v in sav.items() if k.startswith(today.strftime("%Y-%m")))
        errs = self.state["errors"][-24 * 7:]
        err_pct = None
        tot_act = sum(e[2] for e in errs)
        if errs and tot_act > 0:
            err_pct = round(100 * sum(abs(e[1] - e[2]) for e in errs) / tot_act, 1)
        cur = self.state["plan"][0] if self.state["plan"] else None
        days = self.state["days"]
        ym = today.strftime("%Y-%m")

        real_from = self._real_from()
        # From the first real day on, a day when the battery stood still saved nothing
        real_net = {k: self._real_saving(v) or 0.0 for k, v in days.items() if real_from and k >= real_from}

        def scen(keys):
            keys = [k for k in keys if "solar" in days[k]]
            sel = [days[k] for k in keys]
            if not sel:
                return {}
            has_grid = all("grid" in d for d in sel)
            solar = sum(d["solar"] for d in sel)
            info = {
                "bara_nat": round(sum(d["grid"] for d in sel), 1) if has_grid else None,
                "sol": round(solar, 1),
                "sol_batteri": round(sum(d["batt"] for d in sel), 1),
                "dagar": len(sel),
            }
            real = [k for k in keys if k in real_net]
            if real:
                # What the real battery saved. The virtual battery's days before it are kept apart
                shadow = [days[k] for k in keys if k not in real_net]
                saved = sum(real_net[k] for k in real)
                info.update({
                    "sol_batteri": round(solar - saved, 1),
                    "batteri_kr": round(saved, 2), "batteri_dagar": len(real), "batteri_fran": real_from,
                    "skugga_kr": round(sum(d["solar"] - d["batt"] for d in shadow), 2), "skugga_dagar": len(shadow),
                })
            return info

        # What today has booked so far: the same figure as the card's "Sparat idag"
        real_today = self._real_saving(days.get(today.isoformat(), {})) if self.controlling else None
        booked = sav.get(today.isoformat(), 0.0) if real_today is None else real_today
        return {
            "scenarios": {
                "idag": scen([k for k in days if k == today.isoformat()]),
                "manad": scen([k for k in days if k.startswith(ym)]),
                "totalt": scen(list(days)),
            },
            "days": {k: {**days[k], "real_net": real_net[k]} if k in real_net else days[k] for k in sorted(days)[-31:]},
            "solar": getattr(self, "_solar_info", {}),
            "health": self._health(days),
            "guard": self._guard_summary(),
            "control": self._control_summary(),
            "plan": self.state["plan"],
            "history": self.state["hours"],
            "last_charge": self._charge_status(),
            "current_action": cur["action"] if cur else None,
            "real_soc_pct": self.real_soc_pct(),
            "real_saving_today": self._real_saving(days.get(today.isoformat(), {})),
            "real_soc_since": self.real_soc_since(),
            "real_soc_kwh": None if (rk := self.real_soc_kwh()) is None else round(rk, 2),
            "real_saving_month": (round(sum(self._real_saving(v) for k, v in days.items() if k.startswith(ym) and "real" in v), 2)
                                  if any("real" in v for k, v in days.items() if k.startswith(ym)) else None),
            "soc_kwh": round(float(self.state["soc"]), 2),
            "soc_pct": round(100 * float(self.state["soc"]) / self.params.capacity_kwh, 1),
            "saving_today": round(sav.get(today.isoformat(), 0.0), 2),
            "saving_month": round(month, 2),
            "saving_total": round(sum(sav.values()), 2),
            "saving_daily": sav,
            "planned_saving": round(self._saving_ahead, 2),
            "grid_gain": None if result.grid_gain is None and not result.use_skipped else {
                "vinst": None if result.grid_gain is None else round(result.grid_gain, 2),
                "grans": self.params.min_grid_gain, "hoppad": result.grid_skipped,
                "sparade_dagar": result.use_skipped,
                # separate charges left out of a plan that charges at other times
                "hoppade_laddningar": getattr(self, "_charges_dropped", []),
                # under the limit, but the charge had begun and may finish
                "laddar_klart": result.grid_run,
                # today passed the limit and is allowed to finish
                "kors_klart": bool(self._run_days(today, self.params)),
            },
            "saving_tomorrow_fc": None if getattr(self, "_saving_tomorrow", None) is None
            else round(self._saving_tomorrow, 2),
            "sell_now": self.sell_now_active,
            "saving_today_fc": round(booked + getattr(self, "_saving_rest_today", 0.0), 2),
            "saving_parts": self._saving_breakdown(booked),
            "forecast_error_pct": err_pct,
            "correction": self.state["correction"],
            "heating": getattr(self, "_heat_info", {}),
            "car": getattr(self, "_car_info", {}),
            "vvb": getattr(self, "_vvb_info", {}),
            "spare": getattr(self, "_spare_info", {}),
        }
