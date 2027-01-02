"""Control mode: turns the plan into Growatt work mode slot settings.

The planner owns one work mode slot (1–4). For the current hour it works out what the
inverter should do, and the slot is set to cover the block of hours from now on that
want the same thing (never past midnight). The slot therefore ends by itself, so if Home
Assistant or the planner stops, the inverter falls back to Load first at the end of the
block.

Modes per hour:
- charge from the grid: Battery first, grid charge Enabled, charge rate and stop level
- hold the battery:     Grid first with discharge rate 0 % (only "hela dygnet")
- sell:                 Grid first with discharge rate > 0 (only "hela dygnet")
- everything else:      the slot is off, which is Load first

Rules learned on the real inverter:
- Grid charge, the charge rate and the stop levels are global, not per slot.
- A Grid first stop level above the state of charge makes the inverter charge from the
  grid up to that level. The planner therefore never raises those levels, it only lowers
  them to the reserve.
- The Grid first discharge rate also limits discharge in Load first, so it goes back to
  100 % when a hold or a sale ends ("hela dygnet").
- With the charge rate left at 1 % (from waking the battery) the inverter seems to take its own
  ~60 W from the battery in Load first and never fall asleep. It has slept with 6 % and more, so
  the rate is raised to MIN_SLEEP_CHARGE_PCT in Load first, where grid charge is off.
- Only values that differ from the inverter's current state are written.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

LOAD_FIRST = "Load first"
BATTERY_FIRST = "Battery first"
GRID_FIRST = "Grid first"

CONTROL_OFF = "av"
CONTROL_GRID_CHARGE = "natladdning"   # only the hours the plan charges from the grid
CONTROL_FULL = "hela_dygnet"          # charge, hold and sell
CONTROL_MODES = [CONTROL_OFF, CONTROL_GRID_CHARGE, CONTROL_FULL]

MIN_GRID_KWH = 0.3      # smaller planned grid charges are rounding noise (0.25 kWh steps), not worth a slot
HOLD_MIN_KWH = 0.25     # hold only when there is at least this much above the reserve
LOG_KEEP = 30
SENT_S = 20             # a written value counts as the entity's for this long: the inverter shows it some seconds later
SLEEP_HOLD_MIN_H = 2   # a sleep hold only pays off when the battery is held this long (it falls asleep after ~45 min)
MIN_SLEEP_CHARGE_PCT = 10   # lowest battery_first_charge_rate to leave behind in Load first, see above
LOAD_FIRST_DISCHARGE_PCT = 100   # grid_first_discharge_rate also caps discharge in Load first


@dataclass
class Command:
    priority: str = LOAD_FIRST          # Load first = the planner's slot is off
    start: str | None = None            # "HH:MM"
    end: str | None = None              # "HH:MM", "23:59" for midnight
    charge_pct: int | None = None       # battery first charge rate
    stop_pct: int | None = None         # battery first stop charge
    discharge_pct: int | None = None    # grid first discharge rate
    charge_kw: float = 0.0              # charge power (before the fuse guard)
    plan_kw: float | None = None        # the plan's power, when charge_kw is raised to charge ahead
    hold_stop_pct: int | None = None    # sleep hold: Load first with the on-grid stop level here
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pct(kw: float, full_kw: float) -> int:
    return int(max(1, min(100, math.ceil(100 * kw / max(0.1, full_kw) - 1e-9))))


def hour_mode(row: dict, capacity: float, reserve_kwh: float, max_soc_pct: float, mode: str,
              charge_full_kw: float, discharge_full_kw: float) -> Command:
    """What the inverter should do in the hour of plan row ``row``."""
    grid = float(row.get("grid_charge", 0.0))
    solar = float(row.get("solar_charge", 0.0))
    soc_end = float(row.get("soc_end", 0.0))
    if grid >= MIN_GRID_KWH:
        kw = grid + solar
        stop = math.ceil(100 * soc_end / capacity - 1e-9) if capacity > 0 else 100
        return Command(BATTERY_FIRST, charge_pct=_pct(kw, charge_full_kw), stop_pct=int(min(max_soc_pct, max(1, stop))),
                       charge_kw=round(kw, 2), reason=f"laddar {grid:.1f} kWh från nätet".replace(".", ","))
    if mode != CONTROL_FULL:
        return Command(reason="ingen nätladdning")
    to_grid = float(row.get("to_grid", 0.0))
    to_load = float(row.get("to_load", 0.0))
    if to_grid > 0.05:
        return Command(GRID_FIRST, discharge_pct=_pct(to_grid + to_load, discharge_full_kw),
                       reason=f"säljer {to_grid:.1f} kWh".replace(".", ","))
    load = float(row.get("load", 0.0))
    if load > 0.05 and to_load <= 0.05 and solar <= 0.05 and soc_end > reserve_kwh + HOLD_MIN_KWH:
        return Command(GRID_FIRST, discharge_pct=0, reason="sparar batteriet till senare")
    return Command(reason="vanlig drift")


def _same(a: Command, b: Command) -> bool:
    """Hours that can share the slot. Holding (0 %) and selling are different blocks."""
    return a.priority == b.priority and bool(a.discharge_pct) == bool(b.discharge_pct)


def _hhmm(t: datetime) -> str:
    return t.strftime("%H:%M")


def plan_command(rows: list[dict], now: datetime, capacity: float, reserve_kwh: float, max_soc_pct: float,
                 mode: str, charge_full_kw: float, discharge_full_kw: float) -> Command:
    """The command for the current hour, with the slot covering the block of equal hours."""
    parsed = []
    for r in rows or []:
        t = dt_util.parse_datetime(str(r.get("start")))
        if t is not None:
            parsed.append((dt_util.as_local(t), r))
    idx = next((i for i, (t, _r) in enumerate(parsed) if t <= now < t + timedelta(hours=1)), None)
    if idx is None:
        return Command(reason="planen saknas")

    def m(r):
        return hour_mode(r, capacity, reserve_kwh, max_soc_pct, mode, charge_full_kw, discharge_full_kw)

    start_t, row = parsed[idx]
    cmd = m(row)
    if cmd.priority == LOAD_FIRST:
        return cmd
    end_t = start_t + timedelta(hours=1)
    for t, r in parsed[idx + 1:]:
        if t != end_t or t.date() != start_t.date() or not _same(m(r), cmd):
            break
        end_t = t + timedelta(hours=1)
    cmd.start = _hhmm(start_t)
    cmd.end = "23:59" if end_t.date() != start_t.date() else _hhmm(end_t)
    return cmd


class InverterControl:
    """Writes commands to the inverter's entities, only what differs from their state."""

    def __init__(self, hass: HomeAssistant, prefix: str, slot: int, mode: str, reserve_pct: int,
                 store: dict[str, Any]) -> None:
        self.hass = hass
        self.prefix = prefix.strip().strip(".").removeprefix("select.")
        self.slot = int(slot)
        self.mode = mode
        self.reserve_pct = int(reserve_pct)
        self.store = store              # persisted: {"owned": bool, "log": [...]}
        self.store.setdefault("owned", False)
        self.store.setdefault("log", [])
        self.error: str | None = None
        self.last: Command | None = None
        self.unfinished = False         # the last command failed part of the way: send all of it again
        self._lock = asyncio.Lock()     # one sequence of writes at a time
        self._seq = 0                   # number of the newest command; an older one stops where it is
        self._rate: int | None = None   # the newest charge rate asked for
        self._sent: dict[str, tuple[Any, datetime]] = {}

    # ---------- entity ids ----------
    def _e(self, domain: str, name: str) -> str:
        return f"{domain}.{self.prefix}_{name}"

    def slot_ids(self, n: int) -> dict[str, str]:
        return {
            "enabled": self._e("switch", f"work_mode_slot_{n}_enabled"),
            "start": self._e("select", f"work_mode_slot_{n}_start"),
            "end": self._e("select", f"work_mode_slot_{n}_end"),
            "priority": self._e("select", f"work_mode_slot_{n}_priority"),
        }

    @property
    def grid_charge_id(self) -> str:
        return self._e("select", "battery_first_grid_charge")

    @property
    def charge_rate_id(self) -> str:
        return self._e("number", "battery_first_charge_rate")

    @property
    def stop_charge_id(self) -> str:
        return self._e("number", "battery_first_stop_charge")

    @property
    def discharge_rate_id(self) -> str:
        return self._e("number", "grid_first_discharge_rate")

    @property
    def stop_discharge_ids(self) -> list[str]:
        return [self._e("number", "grid_first_stop_discharge"), self._e("number", "grid_first_stop_discharge_on_grid")]

    # ---------- steps ----------
    def steps(self, cmd: Command) -> list[tuple[str, Any]]:
        """Ordered (entity, value) pairs. Leaving a mode turns the slot off first, entering one
        sets the global values first and turns the slot on last."""
        out: list[tuple[str, Any]] = []
        # Never leave a Grid first stop level above the reserve (it would charge from the grid),
        # except the on-grid level of a sleep hold, which is set below only after grid charge is off
        for eid in self.stop_discharge_ids:
            if cmd.hold_stop_pct is not None and eid == self.stop_discharge_ids[1]:
                continue
            out.append((eid, ("max", self.reserve_pct)))
        own = self.slot_ids(self.slot)
        if self.mode == CONTROL_FULL:
            for n in range(1, 5):
                if n != self.slot:
                    out.append((self.slot_ids(n)["enabled"], "off"))
        if cmd.priority == LOAD_FIRST:
            out.append((own["enabled"], "off"))
            out.append((self.grid_charge_id, "Disabled"))
            if cmd.discharge_pct is not None:
                # Manual stop (0 %) or use (100 %) from the card
                out.append((self.discharge_rate_id, cmd.discharge_pct))
            elif self.mode == CONTROL_FULL or self.store.get("paused"):
                # The discharge rate also limits Load first: 0 % (from holding) would stop the
                # battery from covering the house
                out.append((self.discharge_rate_id, LOAD_FIRST_DISCHARGE_PCT))
            if cmd.hold_stop_pct is not None:
                # Sleep hold: the battery covers the house down to this level, then the inverter
                # goes to sleep (no idle draw). Safe only with grid charge off, set just above.
                out.append((self.stop_discharge_ids[1], cmd.hold_stop_pct))
            out.append((self.charge_rate_id, ("min", MIN_SLEEP_CHARGE_PCT)))
            return out
        if cmd.priority == BATTERY_FIRST:
            out.append((self.stop_charge_id, cmd.stop_pct))
            out.append((self.charge_rate_id, cmd.charge_pct))
            out.append((self.grid_charge_id, "Enabled"))
        else:
            out.append((self.discharge_rate_id, cmd.discharge_pct))
            out.append((self.grid_charge_id, "Disabled"))
        out.append((own["start"], cmd.start))
        out.append((own["end"], cmd.end))
        out.append((own["priority"], cmd.priority))
        out.append((own["enabled"], "on"))
        return out

    def release_steps(self) -> list[tuple[str, Any]]:
        """Hand the inverter back: the planner's slot off and grid charge off (and the
        discharge rate back to 100 % if a manual stop set it to 0, and the charge rate up to a
        level where the battery can fall asleep)."""
        out = [(self.slot_ids(self.slot)["enabled"], "off"), (self.grid_charge_id, "Disabled")]
        if self.store.get("paused"):
            out.append((self.discharge_rate_id, LOAD_FIRST_DISCHARGE_PCT))
        out.append((self.charge_rate_id, ("min", MIN_SLEEP_CHARGE_PCT)))
        return out

    # ---------- writing ----------
    def cancel(self) -> None:
        """Write nothing more of the commands on their way (the entry unloads)."""
        self._seq += 1
        self.last, self.unfinished = None, False

    async def async_apply(self, cmd: Command, retry: bool = False) -> list[str]:
        """Write a command. A newer one takes over at once: the older stops before its next value."""
        self._seq += 1
        seq = self._seq
        self.last, self._rate = cmd, cmd.charge_pct
        async with self._lock:
            if seq != self._seq:
                return []
            if cmd.priority != LOAD_FIRST:
                self.store["owned"] = True
            written = await self._run(self.steps(cmd), retry=retry, seq=seq)
            if seq != self._seq:
                return written
            self.unfinished = self.error is not None
            if cmd.priority == LOAD_FIRST and self.error is None:
                # A manual stop leaves 0 % behind; remember it so it is set back when the stop ends
                self.store["paused"] = cmd.discharge_pct == 0
            return written

    def charge_rate(self) -> float | None:
        """The charge rate (%) the inverter shows, None while it is unavailable."""
        st = self.hass.states.get(self.charge_rate_id)
        try:
            return float(st.state)
        except (AttributeError, TypeError, ValueError):
            return None

    async def async_set_rate(self, pct: int) -> list[str]:
        if self.last is None or self.last.priority != BATTERY_FIRST:
            return []
        self._rate = pct
        async with self._lock:
            if self.last is None or self.last.priority != BATTERY_FIRST or self._rate is None:
                return []   # a newer command took over while this waited
            failed = self.error if self.unfinished else None
            written = await self._run([(self.charge_rate_id, self._rate)], retry=True, seq=self._seq)
            # The rate alone does not finish a command that failed: keep its error until all is sent
            self.error = failed or self.error
            return written

    async def async_release(self) -> list[str]:
        self._seq += 1
        seq = self._seq
        self.last = None
        async with self._lock:
            written = await self._run(self.release_steps(), seq=seq)
            self.unfinished = False     # asked for again with every plan while "owned"
            if self.error is None and seq == self._seq:
                self.store["owned"] = False
                self.store["paused"] = False
            return written

    def _values(self, eid: str, st: State) -> list[str]:
        """What the entity shows, and also the value just written to it that it does not show yet.
        A write is only left out when all of them are right."""
        sent = self._sent.get(eid)
        if (sent is None or st.last_reported > sent[1]
                or not 0 <= (dt_util.utcnow() - sent[1]).total_seconds() < SENT_S):
            return [st.state]
        return [st.state, str(sent[0])]

    async def _run(self, steps: list[tuple[str, Any]], retry: bool = False, seq: int | None = None) -> list[str]:
        """``retry``: sent again and again until it works, so the same error is logged only once.
        ``seq``: the command's number, writing stops when a newer one has come."""
        self.error = None
        written: list[str] = []
        for eid, value in steps:
            if seq is not None and seq != self._seq:
                break
            st = self.hass.states.get(eid)
            if st is None or st.state in ("unknown", "unavailable"):
                if isinstance(value, tuple) and value[0] == "min":
                    continue   # only helps the battery to sleep; tried again with the next command
                self.error = f"{eid} saknas eller är otillgänglig"
                break
            domain = eid.split(".", 1)[0]
            values = self._values(eid, st)
            try:
                if isinstance(value, tuple):          # ("max", limit): lower only, ("min", limit): raise only
                    now = [float(v) for v in values]
                    if max(now) <= value[1] if value[0] == "max" else min(now) >= value[1]:
                        continue
                    value = value[1]
                if domain == "number":
                    if all(abs(float(v) - float(value)) < 0.5 for v in values):
                        continue
                    await self.hass.services.async_call("number", "set_value", {"entity_id": eid, "value": value},
                                                        blocking=True)
                elif domain == "select":
                    if all(v == value for v in values):
                        continue
                    if value not in (st.attributes.get("options") or [value]):
                        self.error = f"{eid} har inget val {value}"
                        break
                    await self.hass.services.async_call("select", "select_option", {"entity_id": eid, "option": value},
                                                        blocking=True)
                elif domain == "switch":
                    if all(v == value for v in values):
                        continue
                    await self.hass.services.async_call("switch", f"turn_{value}", {"entity_id": eid}, blocking=True)
            except Exception as err:  # noqa: BLE001
                self.error = f"{eid}: {err}"
                break
            self._sent[eid] = (value, dt_util.utcnow())
            written.append(f"{eid}={value}")
        last = self.store["log"][-1] if self.store["log"] else {}
        if retry and self.error and not written and last.get("fel") == self.error:
            return written
        if written or self.error:
            entry = {"tid": dt_util.now().isoformat(timespec="seconds"), "skrev": written}
            if self.error:
                entry["fel"] = self.error
                _LOGGER.warning("Styrläget kunde inte skriva till växelriktaren: %s", self.error)
            log = self.store["log"]
            log.append(entry)
            del log[:-LOG_KEEP]
        return written

    def info(self) -> dict[str, Any]:
        others = []
        for n in range(1, 5):
            if n == self.slot:
                continue
            st = self.hass.states.get(self.slot_ids(n)["enabled"])
            if st is not None and st.state == "on":
                others.append(n)
        rate = self.hass.states.get(self.discharge_rate_id)
        try:
            rate_pct = float(rate.state) if rate is not None else None
        except ValueError:
            rate_pct = None
        return {
            "slot": self.slot,
            "for_hand": self.store.get("manual"),
            "urladdning_pct": rate_pct,
            "fel": self.error,
            "andra_aktiva_slottar": others,
            "logg": self.store["log"][-10:],
        }
