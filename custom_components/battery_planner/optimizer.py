"""Battery dispatch optimizer (pure Python, no external dependencies).

Dynamic programming over a discretised state of charge. For every hour in the
horizon it chooses the next state of charge so that the total electricity cost
(buying minus selling) is minimised, given:

- price[h]        buy price incl. surcharges (kr/kWh)
- sell[h]         price received for exported energy (kr/kWh)
- load[h]         energy the house must import if there were no battery (kWh)
- surplus[h]      solar energy that would be exported if there were no battery (kWh)
- grid_room[h]    how much extra energy may be taken from the grid this hour (fuse)
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

INF_CAP = float("inf")


@dataclass
class BatteryParams:
    capacity_kwh: float = 23.04
    min_soc: float = 0.10          # fraction of capacity never used (reserve)
    max_soc: float = 1.0
    max_charge_kw: float = 10.0
    max_discharge_kw: float = 10.0
    eff_charge: float = 0.95
    eff_discharge: float = 0.95
    wear_cost: float = 0.05        # kr per kWh delivered from the battery
    allow_export: bool = False     # may the battery sell to the grid
    sell_margin: float = 0.0       # extra kr/kWh a sale must beat (planning only, not part of reported cost)
    export_limit_kwh: float | None = None  # max kWh exported per hour (main fuse); None = no limit
    sell_buffer: float = 0.0       # sell only what is left if the load were this much higher (0.2 = +20 %)
    step_kwh: float = 0.25         # state of charge resolution
    high_soc: float = 0.8          # fraction above which standing charge is discouraged
    hold_cost: float = 0.0         # kr per kWh and hour kept above high_soc (not part of reported cost)
    idle_kw: float = 0.0           # the battery system's own consumption, drawn every hour it is awake
    hold_sleeps: bool = False      # a battery held above the reserve sleeps (stop level), so holding costs no idle
    wake_cost: float = 0.0         # kr a plan must gain for each time it wakes a sleeping battery (planning only)
    min_grid_gain: float = 0.0     # kr the grid charging in a plan must gain, otherwise the plan charges only from the sun

    @property
    def lo(self) -> float:
        return self.capacity_kwh * self.min_soc

    @property
    def hi(self) -> float:
        return self.capacity_kwh * self.max_soc


@dataclass
class HourPlan:
    index: int
    soc_start: float
    soc_end: float
    grid_charge: float = 0.0       # kWh drawn from grid into battery
    solar_charge: float = 0.0      # kWh of solar surplus put into battery
    to_load: float = 0.0           # kWh delivered to the house
    to_grid: float = 0.0           # kWh sold from battery
    cost: float = 0.0              # cost this hour with battery
    cost_without: float = 0.0      # cost this hour without battery
    load_first: bool = False       # no import was forecast: the battery covers any shortfall (Load first)

    @property
    def action(self) -> str:
        if self.grid_charge + self.solar_charge > 0.05:
            return "charge"
        if self.to_load + self.to_grid > 0.05:
            return "discharge"
        return "idle"


@dataclass
class PlanResult:
    hours: list[HourPlan] = field(default_factory=list)
    total_cost: float = 0.0
    total_cost_without: float = 0.0
    grid_gain: float | None = None  # kr the plan's grid charging gains over charging only from the sun
    grid_skipped: bool = False      # grid charging was left out because it gained less than bp.min_grid_gain
    grid_run: bool = False          # under the limit, but a charge that has begun may finish
    grid_dropped: list = field(default_factory=list)  # separate charges left out: {"from", "to" (hour), "kwh", "gain"}
    grid_joined: list = field(default_factory=list)   # hours the battery is held to make two charges one
    use_skipped: list = field(default_factory=list)   # days the battery is kept: using it gained too little
    use_alt: dict = field(default_factory=dict)        # day -> the plan's hours had the battery been used that day
    grid_alt: list | None = None    # the hours of the plan with grid charging, when it was left out (grid_skipped)

    @property
    def saving(self) -> float:
        return self.total_cost_without - self.total_cost


def without_battery(imp: float, exp: float, pv: float | None, b_in: float, b_out: float) -> tuple[float, float]:
    """Grid import and export of an hour as they would have been without the real battery.

    The house's own consumption is imp + pv + out - in - exp. Charging is taken from the solar
    energy left over after the house (that energy would have been exported), the rest from the
    grid. Discharging is first taken as the hour's export (the battery sold it), the rest went
    to the house and replaced a purchase. imp - exp changes by exactly out - in.
    """
    b_in, b_out = max(0.0, b_in), max(0.0, b_out)
    if b_in == 0 and b_out == 0:
        return imp, exp
    house = max(0.0, imp + (pv or 0.0) + b_out - b_in - exp)
    pv_charge = min(b_in, max(0.0, (pv or 0.0) - house))
    grid_charge = b_in - pv_charge
    sold = min(b_out, exp)
    return max(0.0, imp - grid_charge + b_out - sold), max(0.0, exp - sold + pv_charge)


def awake(soc_start: float, soc_end: float, bp: BatteryParams) -> bool:
    """Is the battery system awake this hour: charging, discharging or holding above the reserve?

    An inverter left in Load first with the battery empty at the reserve goes to sleep and
    draws nothing (a Growatt MID-XH after about 45 minutes), so such an hour has no idle cost.
    """
    if abs(soc_end - soc_start) > 1e-6:
        return True
    # Held above the reserve with the on-grid stop level ("Spara billig el"), the inverter sleeps too
    return soc_start > bp.lo + 1e-6 and not bp.hold_sleeps


def idle_cost(price: float, bp: BatteryParams, share: float = 1.0) -> float:
    """What the battery system's own consumption (inverter, BMS, heating) costs in an awake hour.

    It is counted at the hour's buy price: energy taken from the battery for it would otherwise
    have replaced a purchase. Use ``hour_idle()`` for an hour where the battery may sleep.
    """
    return bp.idle_kw * share * price


def hour_idle(price: float, bp: BatteryParams, soc_start: float, soc_end: float, share: float = 1.0) -> float:
    """Idle cost of an hour that goes from ``soc_start`` to ``soc_end``: 0 when the battery sleeps.

    Because it depends on the state, the plan avoids keeping the battery awake for little gain:
    it discharges in blocks and then lets the battery sleep at the reserve, and charges from the
    grid only when the price difference also pays for the hours spent waiting.

    ``share`` is 0 in an hour with sun (``idle_share()``).
    """
    return idle_cost(price, bp, share) if awake(soc_start, soc_end, bp) else 0.0


def idle_share(sun, h: int) -> float:
    """The part of hour ``h``'s own consumption that the battery causes: none when the sun shines,
    since the sun keeps the inverter awake anyway. ``sun`` is a bool per hour, or None."""
    return 0.0 if sun is not None and sun[h] else 1.0


def _transition(a: float, b: float, h: int, price, sell, load, surplus, grid_room, bp: BatteryParams,
                export_cap=None, no_discharge=None, sun=None):
    """Cost of moving from soc a to soc b during hour h. Returns (cost, detail) or None if infeasible."""
    p, s, L, S = price[h], sell[h], load[h], surplus[h]
    base = L * p - S * s
    delta = b - a
    share = idle_share(sun, h)
    if delta > 1e-9:
        drawn = delta / bp.eff_charge
        if drawn > bp.max_charge_kw + 1e-9:
            return None
        solar = min(S, drawn)
        grid = drawn - solar
        if grid > grid_room[h] + 1e-9:
            return None
        cost = base + grid * p + solar * s + idle_cost(p, bp, share)  # charging: awake
        return cost, (grid, solar, 0.0, 0.0)
    if delta < -1e-9:
        if no_discharge is not None and no_discharge[h]:
            return None   # the battery is kept this day: using it gains too little
        delivered = -delta * bp.eff_discharge
        if delivered > bp.max_discharge_kw + 1e-9:
            return None
        to_load = min(L, delivered)
        to_grid = delivered - to_load
        if to_grid > 1e-6 and not bp.allow_export:
            return None
        if export_cap is not None and to_grid > export_cap[h] + 1e-9:
            return None
        if bp.export_limit_kwh is not None and to_grid > 1e-6 and to_grid + S > bp.export_limit_kwh + 1e-9:
            return None
        cost = base - to_load * p - to_grid * s + delivered * bp.wear_cost + idle_cost(p, bp, share)  # discharging: awake
        return cost, (0.0, 0.0, to_load, to_grid)
    return base + hour_idle(p, bp, a, b, share), (0.0, 0.0, 0.0, 0.0)


def default_terminal_value(price, bp: BatteryParams) -> float:
    """Cautious value (kr/kWh) of energy left when the known prices end: the lower quartile."""
    sp = sorted(price)
    return sp[len(sp) // 4] * bp.eff_discharge * 0.9 if sp else 0.0


def saved_value(typical_price: float, bp: BatteryParams) -> float:
    """Value (kr/kWh stored) of energy kept for later ("Spara billig el"): it will replace a purchase
    at the typical price, minus the discharge loss and the wear."""
    return max(0.0, (typical_price - bp.wear_cost) * bp.eff_discharge)


def optimize(price, sell, load, surplus, grid_room, soc0: float, bp: BatteryParams,
             terminal_value: float | None = None, export_cap=None, days=None, no_discharge=None,
             run_days=(), awake_now: bool = False, run_grid=None, sun=None, can_hold: bool = False,
             joined=()) -> PlanResult:
    """Return the cost-minimising plan for the horizon.

    terminal_value: kr per kWh left in the battery at the end of the horizon.
    Defaults to a conservative estimate (lower quartile of buy prices) so the
    planner does not empty the battery just because the horizon ends.

    With bp.sell_buffer > 0 the plan is first made for a load that much higher;
    what that plan sells each hour caps what the real plan may sell, so a sale
    never relies on the load forecast being right.

    With bp.wake_cost > 0 every time the plan wakes a sleeping battery must gain that much, so a
    small charge is moved next to other use instead of waking the battery on its own. Charging
    only from solar surplus is free, since the sun has already woken the inverter.
    ``awake_now``: the battery is awake when the horizon starts, so the first hour wakes nothing.
    ``run_grid``: the hours in which a grid charge that has begun may go on, see ``_with_min_gain()``.
    ``can_hold``: the battery can be held still, so small charges may be joined. ``joined``: hours held
    for that by the plan that began the charge.
    ``sun``: a bool per hour, True when the sun keeps the inverter awake anyway: no idle cost then.
    """
    n = len(price)
    if n == 0:
        return PlanResult()
    step = bp.step_kwh
    lo, hi = bp.lo, bp.hi
    levels = [lo + i * step for i in range(int((hi - lo) / step + 1e-9) + 1)]
    if levels[-1] < hi - 1e-9:
        levels.append(hi)
    soc0 = min(max(soc0, lo), hi)
    if terminal_value is None:
        terminal_value = default_terminal_value(price, bp)
    if bp.min_grid_gain > 0:
        return _with_min_gain(price, sell, load, surplus, grid_room, soc0, bp, terminal_value, export_cap,
                              days, no_discharge, run_days, awake_now, run_grid, sun, can_hold, joined)
    if export_cap is None and bp.allow_export and bp.sell_buffer > 0:
        hi_load = [l * (1 + bp.sell_buffer) for l in load]
        hi_room = [max(0.0, r - (hl - l)) for r, l, hl in zip(grid_room, load, hi_load)]
        cautious = optimize(price, sell, hi_load, surplus, hi_room, soc0, bp, terminal_value, export_cap=[INF_CAP] * n,
                            no_discharge=no_discharge, awake_now=awake_now, sun=sun)
        # One state of charge step of slack: rounding to steps can force a little export.
        export_cap = [hp.to_grid + step for hp in cautious.hours]

    # Precompute the allowed range of next states for speed.
    max_up = bp.max_charge_kw * bp.eff_charge
    max_down = bp.max_discharge_kw / bp.eff_discharge

    # value[w][j] = min cost from hour h to end starting at levels[j], with the battery awake
    # (w = 1) or asleep (w = 0) in the hour before
    INF = float("inf")
    hold, hold_from = bp.hold_cost, bp.capacity_kwh * bp.high_soc
    margin = bp.sell_margin
    wake = bp.wake_cost
    value = [[-(lv - lo) * terminal_value for lv in levels] for _ in range(2)]
    choice = [[[0] * len(levels) for _ in range(2)] for _ in range(n)]
    for h in range(n - 1, -1, -1):
        new_value = [[INF] * len(levels) for _ in range(2)]
        for i, a in enumerate(levels):
            best, best_j = [INF, INF], [i, i]
            for j, b in enumerate(levels):
                if b - a > max_up + 1e-9 or a - b > max_down + 1e-9:
                    continue
                t = _transition(a, b, h, price, sell, load, surplus, grid_room, bp, export_cap, no_discharge, sun)
                if t is None:
                    continue
                up = awake(a, b, bp)
                c = t[0] + value[up][j]
                if margin and t[1][3] > 0:
                    c += t[1][3] * margin
                if hold and b > hold_from:
                    c += (b - hold_from) * hold
                if c < best[1] - 1e-12:
                    best[1], best_j[1] = c, j
                if wake and up and not (b > a and t[1][0] <= 1e-9):
                    c += wake
                if c < best[0] - 1e-12:
                    best[0], best_j[0] = c, j
            for w in range(2):
                new_value[w][i] = best[w]
                choice[h][w][i] = best_j[w]
        value = new_value

    # Start from the level closest to soc0 (soc0 is rounded to the grid).
    i = min(range(len(levels)), key=lambda k: abs(levels[k] - soc0))
    result = PlanResult()
    up = awake_now
    for h in range(n):
        j = choice[h][up][i]
        a, b = levels[i], levels[j]
        t = _transition(a, b, h, price, sell, load, surplus, grid_room, bp, export_cap, no_discharge, sun)
        cost, (grid, solar, to_load, to_grid) = t if t else (0.0, (0, 0, 0, 0))
        base = load[h] * price[h] - surplus[h] * sell[h]
        hp = HourPlan(h, a, b, grid, solar, to_load, to_grid, cost, base)
        result.hours.append(hp)
        result.total_cost += cost
        result.total_cost_without += base
        i, up = j, awake(a, b, bp)
    return result


def _charges(hours: list[HourPlan]) -> list[tuple[int, int]]:
    """The separate grid charges of a plan, as spans (first, end) of hours.

    Two charges are separate when the battery is used between them. A span is the whole time
    between two uses, so a pause inside a charge (a car takes the room) does not split it."""
    out, first = [], 0
    for k in range(len(hours) + 1):
        if k < len(hours) and hours[k].to_load + hours[k].to_grid <= 0.05:
            continue
        if any(hp.grid_charge > 0.05 for hp in hours[first:k]):
            out.append((first, k))
        first = k + 1
    return out


def _with_min_gain(price, sell, load, surplus, grid_room, soc0, bp, terminal_value, export_cap,
                   days=None, no_discharge=None, run_days=(), awake_now=False, run_grid=None,
                   sun=None, can_hold=False, joined=()) -> PlanResult:
    """Keep each of the plan's grid charges only when it gains at least ``bp.min_grid_gain`` kr, and
    with ``days`` (a day key per hour) use the battery on a day only when that gains as much.

    A gain is the plan's cost (with the energy left at the end valued at ``terminal_value``)
    compared with the best plan without it: charging only from the sun, or keeping the battery
    that day. Losses, the battery's own consumption and wear are part of both costs.

    A separate charge (see ``_charges()``) gains what the plan loses without it, when only the
    other charges may buy more instead. The one that gains least is left out first and the rest
    are checked again, since they are worth more without it. With ``can_hold`` (the battery can be
    held still) charges left out may be joined to one instead, see ``_join_charges()``.

    ``run_days`` are days that already passed the limit and have started to use the battery.
    They are not checked again: only what is left of the day would be compared with a limit
    meant for the whole day, so the battery would stop in the middle of the evening.

    ``run_grid`` (a bool per hour, None = no charge has begun) does the same for a grid charge:
    what is left to charge gains less and less as the battery fills, so the limit only decides
    whether a charge starts. The hours marked may be used until the battery is discharged next;
    a later charge must pass the limit by itself.
    """
    bp0 = replace(bp, min_grid_gain=0.0)

    def run(room, nd):
        return optimize(price, sell, load, surplus, room, soc0, bp0, terminal_value, export_cap, no_discharge=nd,
                        awake_now=awake_now, sun=sun)

    def total(r: PlanResult) -> float:
        end = r.hours[-1].soc_end if r.hours else soc0
        return r.total_cost - (end - bp.lo) * terminal_value

    nd = list(no_discharge) if no_discharge is not None else [False] * len(price)
    room = grid_room
    plan = run(room, nd)
    gain, finishing, full, dropped, held = None, False, None, [], []
    if any(hp.grid_charge > 0.05 for hp in plan.hours):
        solar_only = run([0.0] * len(price), nd)
        gain = total(solar_only) - total(plan)
        if gain < bp.min_grid_gain:
            room, full, plan = [0.0] * len(price), plan, solar_only
            if run_grid is not None:
                used = next((k for k, hp in enumerate(full.hours) if hp.to_load + hp.to_grid > 0.05), len(price))
                room = [r if ok and k < used else 0.0 for k, (r, ok) in enumerate(zip(grid_room, run_grid))]
                plan = run(room, nd)
                finishing = any(hp.grid_charge > 0.05 for hp in plan.hours)
                if can_hold and joined:
                    # The rest of a joined charge: the battery is still held for it
                    best = _join_charges(plan, (plan, room, [], finishing), solar_only, grid_room, nd, run_grid,
                                         bp.min_grid_gain, run, total, joined)
                    plan, room, _none, finishing, nd, held = best
                    gain = total(solar_only) - total(plan) if held else gain
        else:
            whole = plan
            best = _drop_small_charges(plan, solar_only, grid_room, nd, run_grid, bp.min_grid_gain, run, total)
            if can_hold and (best[2] or best[3]):
                best = _join_charges(whole, best, solar_only, grid_room, nd, run_grid, bp.min_grid_gain, run, total, joined)
                nd, held = best[4:]
            plan, room, dropped, finishing = best[:4]
            gain = total(solar_only) - total(plan)
            if dropped and not any(hp.grid_charge > 0.05 for hp in plan.hours):
                # Together they passed but none does alone: report the last one like a plan under the limit
                last = dropped.pop()
                gain, full = last["gain"], last["plan"]
    skipped_use, alt = [], {}
    if days is not None:
        # Keeping one day can move the use to another day, also to one already checked (energy
        # that is no longer needed tomorrow is used tonight), so the days are checked again
        # until none changes.
        order = list(dict.fromkeys(days))
        changed = True
        while changed:
            changed = False
            for d in order:
                if str(d) in alt or d in run_days:
                    continue
                hrs = [k for k, dk in enumerate(days) if dk == d]
                if sum(plan.hours[k].to_load + plan.hours[k].to_grid for k in hrs) <= 0.05:
                    continue
                trial = list(nd)
                for k in hrs:
                    trial[k] = True
                keep = run(room, trial)
                use_gain = total(keep) - total(plan)
                if use_gain < bp.min_grid_gain:
                    alt[str(d)] = plan.hours
                    plan, nd = keep, trial
                    skipped_use.append({"dag": str(d), "vinst": round(use_gain, 2)})
                    changed = True
        keys = [str(d) for d in order]
        skipped_use.sort(key=lambda s: keys.index(s["dag"]))
    plan.grid_gain = gain
    plan.grid_run = finishing
    plan.grid_skipped = gain is not None and gain < bp.min_grid_gain and not finishing
    plan.grid_joined = held
    plan.grid_dropped = [{k: v for k, v in d.items() if k != "plan"} for d in dropped]
    plan.grid_alt = full.hours if plan.grid_skipped else None
    plan.use_skipped = skipped_use
    plan.use_alt = alt
    return plan


def _drop_small_charges(plan, solar_only, grid_room, nd, run_grid, limit, run, total, free=None):
    """Leave out the separate charges that gain less than ``limit``. Returns the plan, the room it
    was made with, what was left out (least first) and whether a charge that has begun goes on
    under the limit (in the hours of ``run_grid``, see ``_with_min_gain()``).

    ``nd``: the hours without discharge in ``plan``, ``free``: the same without the hours held only
    to join charges. Without a charge nothing is held for it, so that is what it is compared with."""
    free = free or nd
    room, dropped, finishing = grid_room, [], False
    while spans := _charges(plan.hours):
        if len(spans) == 1 and not dropped and not finishing and total(solar_only) - total(plan) >= limit:
            break   # the only charge: compared with charging from the sun
        tries = []
        for n, (a, z) in enumerate(spans):
            if finishing and a == 0:
                continue   # has begun and may finish
            others = [span for m, span in enumerate(spans) if m != n]
            only = [r if any(b <= k < y for b, y in others) else 0.0 for k, r in enumerate(room)]
            trial = run(only, free) if others else solar_only
            tries.append((total(trial) - total(plan), a, z, only, trial))
        if not tries:
            break
        gain, a, z, only, trial = min(tries, key=lambda t: t[0])
        if gain >= limit:
            break
        if a == 0 and run_grid is not None:
            go_on = [r if k < z and run_grid[k] else o for k, (r, o) in enumerate(zip(room, only))]
            rest = run(go_on, nd)
            if any(hp.grid_charge > 0.05 for hp in rest.hours[:z]):
                plan, room, finishing = rest, go_on, True
                continue
        hrs = [k for k in range(a, z) if plan.hours[k].grid_charge > 0.05]
        dropped.append({"from": hrs[0], "to": hrs[-1] + 1, "gain": gain, "plan": plan,
                        "kwh": sum(plan.hours[k].grid_charge for k in hrs)})
        plan, room = trial, only
    return plan, room, dropped, finishing


def _join_charges(plan, best, solar_only, grid_room, nd, run_grid, limit, run, total, joined):
    """Small charges that are left out may pass as one, when the battery stands still between them
    instead of covering the house. Try that for charges next to each other and for all of them,
    and with ``joined``: the hours an earlier plan chose to hold for a charge that has begun.
    Returns like ``_drop_small_charges()``, plus the hours without discharge and the hours held."""
    spans = _charges(plan.hours)
    gaps = [range(z, b) for (_a, z), (b, _z) in zip(spans, spans[1:])]
    # A charge that has begun does not take a new one past the limit
    first = 1 if run_grid is not None and spans and spans[0][0] == 0 else 0
    tries = [list(g) for g in gaps[first:]]
    if len(tries) > 1:
        tries.append([k for g in tries for k in g])
    if joined and run_grid is not None:
        tries.append(list(joined))
    best = (*best, nd, [])
    plans = []
    for hold in tries:
        still = [x or k in hold for k, x in enumerate(nd)]
        plans.append((run(grid_room, still), still, hold))
    # Checking every charge of a plan takes many runs: only two, the one that has begun and then
    # those that lose least by holding
    for whole, still, hold in sorted(plans, key=lambda p: (p[2] != list(joined), total(p[0])))[:2]:
        if total(whole) >= total(best[0]) - 1e-6:
            continue
        trial = _drop_small_charges(whole, solar_only, grid_room, still, run_grid, limit, run, total, nd)
        if not trial[2] and total(trial[0]) < total(best[0]) - 1e-6:
            best = (*trial, still, hold)
    return best


# Bonuses (kr per kWh delivered) tried by grid_alternative()
ALT_BONUS = (0.0, 0.05, 0.1, 0.2, 0.4)


def grid_alternative(price, sell, load, surplus, grid_room, soc0: float, bp: BatteryParams,
                     terminal_value: float, result: PlanResult, awake_now: bool = False,
                     sun=None) -> dict | None:
    """The best grid charge that ``result`` left out, to show why it does not pay.

    Returns {"hours": the plan with the charge, "gain": what it would have gained in kr (often
    negative)}, or None when ``result`` charges from the grid or every charge is far from paying.

    A charge under "Minsta vinst" is already known. Otherwise the plan is made again without the
    cost of waking the battery and with a small bonus per delivered kWh, raised until the plan
    charges: that is the charge closest to paying. It is then priced with the real costs.
    """
    if not result.hours or any(hp.grid_charge > 0.05 for hp in result.hours):
        return None
    if result.grid_alt:
        return {"hours": result.grid_alt, "gain": result.grid_gain}
    bp0 = replace(bp, min_grid_gain=0.0)

    def total(hours) -> float:
        cost = sum(_transition(hp.soc_start, hp.soc_end, k, price, sell, load, surplus, grid_room, bp0,
                               sun=sun)[0]
                   for k, hp in enumerate(hours))
        return cost - (hours[-1].soc_end - bp.lo) * terminal_value

    hours = None
    for bonus in ALT_BONUS:
        easy = replace(bp0, wear_cost=bp.wear_cost - bonus, wake_cost=0.0)
        trial = optimize(price, sell, load, surplus, grid_room, soc0, easy, terminal_value, awake_now=awake_now,
                         sun=sun).hours
        if sum(hp.grid_charge for hp in trial) >= 0.5:
            hours = trial
            break
    if hours is None:
        return None
    # Days kept by "Minsta vinst" are not the charge's doing: compare with the plan without them
    ref = (optimize(price, sell, load, surplus, [0.0] * len(price), soc0, bp0, terminal_value, awake_now=awake_now,
                    sun=sun)
           if result.use_skipped else result)
    return {"hours": hours, "gain": total(ref.hours) - total(hours)}


def best_price_pair(price, load, surplus, grid_room, bp: BatteryParams) -> dict | None:
    """The hour to buy and the later hour to use the energy with the largest difference per kWh.

    ``cost`` is what a kWh to the house costs when it is bought in hour ``buy``: the price with
    the losses, plus wear. Only hours when the house needs electricity count as ``use``.
    """
    best = None
    eff = bp.eff_charge * bp.eff_discharge
    for b in range(len(price)):
        if grid_room[b] <= 0.05:
            continue
        cost = price[b] / eff + bp.wear_cost
        for u in range(b + 1, len(price)):
            if load[u] - surplus[u] > 0.05 and (best is None or price[u] - cost > best["diff"]):
                best = {"buy": b, "use": u, "cost": cost, "diff": price[u] - cost}
    return best


def sell_hour(soc: float, price: float, sell: float, load: float, surplus: float, bp: BatteryParams,
              share: float = 1.0, sun: bool = False) -> HourPlan:
    """An hour where the battery is told to sell ("Sälj nu"): cover the house and export the rest.

    ``share`` is the part of the hour that is left when selling starts. The battery goes no
    lower than the reserve, and the export stays within the main fuse.
    """
    avail = max(0.0, (soc - bp.lo) * bp.eff_discharge)
    out = min(avail, bp.max_discharge_kw * max(0.0, min(1.0, share)))
    to_load = min(load, out)
    to_grid = out - to_load
    if bp.export_limit_kwh is not None:
        to_grid = max(0.0, min(to_grid, bp.export_limit_kwh - surplus))
    delivered = to_load + to_grid
    base = load * price - surplus * sell
    end = soc - delivered / bp.eff_discharge
    cost = base - to_load * price - to_grid * sell + delivered * bp.wear_cost + hour_idle(price, bp, soc, end, 0.0 if sun else 1.0)
    return HourPlan(0, soc, end, 0.0, 0.0, to_load, to_grid, cost, base)


def manual_hour(soc: float, price: float, sell: float, load: float, surplus: float, bp: BatteryParams,
                use: bool, sun: bool = False) -> HourPlan:
    """The current hour while a button in the card overrides the plan.

    Stop (``use`` False): the battery delivers nothing, solar surplus may still charge it.
    Use: Load first, the battery covers the house down to the reserve, surplus charges it.
    """
    base = load * price - surplus * sell
    if use:
        to_load = min(load, bp.max_discharge_kw, max(0.0, (soc - bp.lo) * bp.eff_discharge))
        end = soc - to_load / bp.eff_discharge
    else:
        to_load, end = 0.0, soc
    solar = min(surplus, bp.max_charge_kw, max(0.0, (bp.hi - end) / bp.eff_charge))
    end += solar * bp.eff_charge
    cost = base - to_load * price + solar * sell + to_load * bp.wear_cost + hour_idle(price, bp, soc, end, 0.0 if sun else 1.0)
    return HourPlan(0, soc, end, 0.0, solar, to_load, 0.0, cost, base, load_first=True)


def apply_hour(planned: HourPlan, soc: float, price: float, sell: float, load: float, surplus: float,
               grid_room: float, bp: BatteryParams, detail: dict | None = None):
    """Simulate one real hour: follow the planned action as far as reality allows.

    Returns (new_soc, cost_with_battery, cost_without_battery). With ``detail`` the energy is
    also written there: ``grid``/``solar`` (charged) and ``to_load``/``to_grid`` (delivered).
    """
    if detail is not None:
        detail.update(grid=0.0, solar=0.0, to_load=0.0, to_grid=0.0)
    base = load * price - surplus * sell
    lo, hi = bp.lo, bp.hi
    if planned.action == "charge":
        want = planned.grid_charge + planned.solar_charge
        room = (hi - soc) / bp.eff_charge
        drawn = max(0.0, min(want, bp.max_charge_kw, room))
        solar = min(surplus, drawn)
        grid = min(drawn - solar, max(0.0, planned.grid_charge), grid_room)
        drawn = solar + grid
        soc += drawn * bp.eff_charge
        cost = base + grid * price + solar * sell
        if detail is not None:
            detail.update(grid=grid, solar=solar)
        if planned.load_first and planned.grid_charge <= 0.05:
            soc, cost = _cover_shortfall(soc, cost, price, load, bp, detail)
        return soc, cost, base
    if planned.action == "discharge":
        avail = (soc - lo) * bp.eff_discharge
        want = planned.to_load + planned.to_grid
        to_load = max(0.0, min(load, avail, bp.max_discharge_kw))
        to_grid = 0.0
        if bp.allow_export and planned.to_grid > 0:
            to_grid = max(0.0, min(planned.to_grid, avail - to_load, bp.max_discharge_kw - to_load))
            if bp.export_limit_kwh is not None:
                to_grid = max(0.0, min(to_grid, bp.export_limit_kwh - surplus))
        # Do not discharge more than planned unless load is higher than forecast
        delivered = min(to_load + to_grid, max(want, to_load))
        to_load = min(to_load, delivered)
        to_grid = delivered - to_load
        soc -= delivered / bp.eff_discharge
        if detail is not None:
            detail.update(to_load=to_load, to_grid=to_grid)
        return soc, base - to_load * price - to_grid * sell + delivered * bp.wear_cost, base
    # idle: in an hour the plan expected the sun to cover, the inverter runs Load first,
    # so the battery covers whatever the sun does not (clouds, higher load)
    if planned.load_first:
        soc, cost = _cover_shortfall(soc, base, price, load, bp, detail)
        return soc, cost, base
    return soc, base, base


def _cover_shortfall(soc: float, cost: float, price: float, load: float, bp: BatteryParams, detail=None):
    """Let the battery supply the house's import, as Load first would, down to the reserve."""
    avail = max(0.0, (soc - bp.lo) * bp.eff_discharge)
    delivered = max(0.0, min(load, avail, bp.max_discharge_kw))
    if delivered <= 0:
        return soc, cost
    if detail is not None:
        detail["to_load"] = detail.get("to_load", 0.0) + delivered
    return soc - delivered / bp.eff_discharge, cost - delivered * price + delivered * bp.wear_cost


def spare_energy(hours: list[HourPlan], soc0: float, bp: BatteryParams, buffer: float = 0.2):
    """Energy the battery can give away now without missing anything the plan needs.

    Looks at the hours up to the next time the plan charges the battery (from the
    grid or from solar). Until then the state of charge only goes down, so whatever
    is left above the reserve at that point is spare. The planned discharge to the
    house is counted with the load buffer (0.2 = the load turns out 20 % higher).

    Returns (spare kWh delivered to the house, number of hours until the next charge).
    The spare is 0 while the battery is charging.
    """
    needed = 0.0
    end = len(hours)
    for k, hp in enumerate(hours):
        if hp.grid_charge + hp.solar_charge > 0.05:
            end = k
            break
        needed += (hp.to_load * (1 + buffer) + hp.to_grid) / bp.eff_discharge
    if end == 0:
        return 0.0, 0
    spare = (min(soc0, bp.hi) - bp.lo - needed) * bp.eff_discharge
    return max(0.0, spare), end


def stock_step(kwh: float, value: float, new_kwh: float, charge_cost: float) -> tuple[float, float, float]:
    """Follow what the energy above the reserve cost to put there.

    ``kwh``/``value`` is the stored energy and what it cost (kr). ``charge_cost`` is what
    charging cost this hour (grid price, or the export income given up for solar). Energy
    that leaves takes its share of the value at the average cost.

    Returns (new kwh, new value, change in value). Adding the change in value to the hour's
    cash saving makes a charging hour cost nothing and a discharging hour earn only the
    margin over what the energy cost, so a day is not judged by when the battery is full.
    """
    new_kwh = max(0.0, new_kwh)
    if new_kwh > kwh + 1e-9:
        new_value = value + max(0.0, charge_cost)
    elif kwh > 1e-9:
        new_value = value * new_kwh / kwh
    else:
        new_value = 0.0
    return new_kwh, new_value, new_value - value


def real_stock_step(kwh: float, value: float, b_in: float, b_out: float, charge_cost: float,
                    bp: BatteryParams) -> tuple[float, float, float]:
    """``stock_step()`` for the real battery, from its measured energy in and out during an hour.

    An hour can both charge and discharge, so the charge is added first and what leaves then
    takes its share. Returns (new kwh, new value, change in value).
    """
    full = kwh + b_in * bp.eff_charge
    cost = value + (max(0.0, charge_cost) if b_in > 0 else 0.0)
    left = max(0.0, full - b_out / bp.eff_discharge)
    new_value = cost * left / full if full > 1e-9 else 0.0
    return left, new_value, new_value - value


def expected_saving(hours: list[HourPlan], soc0: float, stock_kwh: float, stock_value: float,
                    price, sell, load, surplus, grid_room, bp: BatteryParams,
                    parts: list[dict] | None = None, part_of=None, sun=None) -> float:
    """Saving the plan is expected to book over ``hours``, counted like the real booking.

    Each hour is run through ``apply_hour()`` with the forecast load and surplus, and the
    energy in the battery is valued with ``stock_step()``, so the figure is comparable with
    the day's booked saving. The battery's own consumption is taken off every hour it is awake
    without sun (``hour_idle()``, ``sun`` a bool per hour or None). ``price``/``sell``/``load``/``surplus``/``grid_room`` are lists with one
    value per hour in ``hours``.

    With ``parts`` (a list of dicts) and ``part_of`` (hour index -> index in ``parts``) the
    saving is also split up per part: what the battery gave the house and sold, what charging
    cost, wear, the battery's own consumption, the change in the stored energy's value and the
    energy lost to the efficiency. The items add up to the part's saving.
    """
    soc, total = soc0, 0.0
    kwh, value = stock_kwh, stock_value
    for k, hp in enumerate(hours):
        before = soc
        det = {} if parts is not None else None
        soc, cost_with, cost_without = apply_hour(
            hp, soc, price[k], sell[k], load[k], surplus[k], grid_room[k], bp, det
        )
        kwh, value, d_value = stock_step(kwh, value, soc - bp.lo, cost_with - cost_without)
        idle = hour_idle(price[k], bp, before, soc, idle_share(sun, k))
        saving = cost_without - cost_with + d_value - idle
        total += saving
        if det is not None and (j := part_of(k)) is not None:
            p = parts[j]
            out = det["to_load"] + det["to_grid"]
            add = {
                "till_huset_kwh": det["to_load"], "till_huset_kr": det["to_load"] * price[k],
                "salt_kwh": det["to_grid"], "salt_kr": det["to_grid"] * sell[k],
                "natladdning_kwh": det["grid"], "natladdning_kr": det["grid"] * price[k],
                "sol_kwh": det["solar"], "sol_kr": det["solar"] * sell[k],
                "slitage_kr": out * bp.wear_cost,
                "vaken_h": 1.0 if idle > 0 else 0.0,
                "vaken_sol_h": 1.0 if bp.idle_kw and awake(before, soc, bp) and not idle_share(sun, k) else 0.0, "egenforbrukning_kr": idle,
                "lager_kr": d_value,
                "forlust_kwh": (det["grid"] + det["solar"]) * (1 - bp.eff_charge)
                + out * (1 / bp.eff_discharge - 1),
                "besparing_kr": saving,
            }
            for key, v in add.items():
                p[key] = p.get(key, 0.0) + v
    return total
