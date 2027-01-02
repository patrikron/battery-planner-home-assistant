"""Constants for Battery Planner."""

DOMAIN = "battery_planner"
NAME = "Batteriplanerare"
VERSION = "0.32.1"

CONF_PRICE_ENTITY = "price_entity"
CONF_SELL_ENTITY = "sell_entity"
CONF_IMPORT_ENTITY = "grid_import_entity"
CONF_EXPORT_ENTITY = "grid_export_entity"
CONF_SOC_ENTITY = "soc_entity"
CONF_BATT_IN_ENTITY = "battery_energy_in_entity"
CONF_BATT_OUT_ENTITY = "battery_energy_out_entity"
CONF_CAPACITY = "capacity_kwh"
CONF_MIN_SOC = "min_soc_pct"
CONF_MAX_CHARGE = "max_charge_kw"
CONF_MAX_DISCHARGE = "max_discharge_kw"
CONF_EFFICIENCY = "roundtrip_efficiency_pct"
CONF_FUSE_A = "main_fuse_a"
CONF_ALLOW_EXPORT = "allow_export"
CONF_WEAR_COST = "wear_cost"
CONF_SELL_MARGIN = "sell_margin"
CONF_SELL_BUFFER = "sell_buffer_pct"
CONF_MODE = "mode"
CONF_HEATING_ENTITIES = "heating_energy_entities"
CONF_OUTDOOR_ENTITY = "outdoor_temp_entity"
CONF_WEATHER_ENTITY = "weather_entity"
CONF_FIRE_ENTITY = "fire_temp_entity"
CONF_FIRE_THRESHOLD = "fire_threshold"
CONF_VVB_PLAN_ENTITY = "vvb_plan_entity"
CONF_VVB_ENERGY_ENTITY = "vvb_energy_entity"
CONF_CAR_ENERGY_ENTITY = "car_energy_entity"
CONF_CAR_SOC_ENTITY = "car_soc_entity"
CONF_CAR_TARGET_ENTITY = "car_target_entity"
CONF_CAR_TARGET_PCT = "car_target_pct"     # 0 = the target entity (another app, e.g. Tibber, may charge to less)
CONF_CAR_PLUG_ENTITY = "car_plug_entity"
CONF_CAR_CAPACITY = "car_capacity_kwh"
CONF_CAR_POWER = "car_power_kw"
CONF_CAR_READY_BY = "car_ready_by"
CONF_CAR_SCHEDULE_ENTITY = "car_schedule_entity"  # another app's planned charging: attribute `perioder` [{start, end, kwh}]
CONF_GRID_REWARD_ENTITY = "grid_reward_entity"  # on while a grid service (e.g. Tibber Grid Rewards) runs the car
CONF_GRID_REWARD_REASON = "grid_reward_reason_entity"  # why: "excess" (charge the car) or "shortage" (pause it)
CONF_PV_ENTITY = "pv_energy_entity"
CONF_USE_SOLAR_FORECAST = "use_solar_forecast"
CONF_MAX_SOC = "max_soc_pct"
CONF_BATTERY_PRICE = "battery_price"
CONF_LIFETIME_MWH = "lifetime_mwh"
CONF_SPARE_HEAT_KW = "spare_heat_kw"
CONF_SPARE_BUFFER = "spare_buffer_pct"
CONF_PHASE_ENTITIES = "phase_current_entities"
CONF_PHASE_MARGIN = "phase_margin_a"
CONF_IDLE_W = "idle_consumption_w"
CONF_CONTROL_MODE = "control_mode"
CONF_CONTROL_SLOT = "control_slot"
CONF_INVERTER_PREFIX = "inverter_prefix"
CONF_CHARGE_FULL_KW = "charge_full_kw"
CONF_BATT_POWER_ENTITY = "battery_power_entity"
CONF_SLEEP_HOLD = "sleep_hold"
CONF_MIN_GRID_GAIN = "min_grid_gain_kr"
CONF_WAKE_COST = "wake_gain_kr"
CONF_AHEAD_KR = "charge_ahead_kr"
CONF_SAVE_CHEAP = "save_cheap"
CONF_REAL_WEAR = "real_saving_wear"  # take wear off the real battery's saving
CONF_FUSE_GUARD = "fuse_guard"                       # who limits the charge rate for the fuse
CONF_BALANCER_LIMIT_ENTITY = "balancer_limit_entity"  # Fasbalanserare's "Tilldelad" sensor for the battery
GUARD_OWN = "eget"              # this planner's PhaseGuard (needs three phase sensors)
GUARD_BALANCER = "fasbalanserare"   # the phase balancer's allocation for the battery
GUARD_OFF = "av"                # no fuse protection of the charge rate
GUARD_MODES = [GUARD_OWN, GUARD_BALANCER, GUARD_OFF]

MODE_SHADOW = "shadow"          # plans and simulates, controls nothing
MODES = [MODE_SHADOW]

DEFAULTS = {
    CONF_CAPACITY: 23.04,
    CONF_MIN_SOC: 10,
    CONF_MAX_CHARGE: 10.0,
    CONF_MAX_DISCHARGE: 10.0,
    CONF_EFFICIENCY: 90,
    CONF_FUSE_A: 16,
    CONF_ALLOW_EXPORT: False,
    CONF_WEAR_COST: 0.05,
    CONF_SELL_MARGIN: 0.10,
    CONF_SELL_BUFFER: 20,
    CONF_FIRE_THRESHOLD: 40,
    CONF_CAR_CAPACITY: 77.4,
    CONF_CAR_POWER: 11.0,
    CONF_CAR_TARGET_PCT: 0,
    CONF_CAR_READY_BY: "07:00:00",
    CONF_USE_SOLAR_FORECAST: True,
    CONF_MAX_SOC: 100,
    CONF_BATTERY_PRICE: 0,
    CONF_LIFETIME_MWH: 0,
    CONF_SPARE_HEAT_KW: 0.0,
    CONF_SPARE_BUFFER: 20,
    CONF_PHASE_MARGIN: 1.0,
    CONF_IDLE_W: 0,
    CONF_CONTROL_MODE: "av",
    CONF_CONTROL_SLOT: 1,
    CONF_INVERTER_PREFIX: "growatt_tl_x_xh_tl3_xh",
    CONF_CHARGE_FULL_KW: 0.0,
    CONF_SLEEP_HOLD: False,
    CONF_MIN_GRID_GAIN: 0.0,
    CONF_WAKE_COST: 1.0,
    CONF_AHEAD_KR: 0.2,
    CONF_SAVE_CHEAP: False,
    CONF_REAL_WEAR: True,
    CONF_FUSE_GUARD: GUARD_OWN,
}

HISTORY_DAYS = 29
FORECAST_WEEKS = 4
SOLAR_WEEKS = 1
STEP_KWH = 0.25
HIGH_SOC = 0.8           # above this the planner prefers to charge late
HOLD_COST = 0.002        # kr per kWh and hour kept above HIGH_SOC (tie-breaker only)
SPARE_OFF_HOURS = 0.5    # "Element får köra" stays on until the spare covers less than this many hours
GUARD_HOLD_S = 45        # a phase must be over the target this long before the limit goes down
GUARD_RECOVER_S = 60     # and have room this long before it goes up again
GUARD_STEP_PCT = 2       # charge limit steps
GUARD_MIN_RAISE_PCT = 6  # smaller raises are not worth a write to the inverter
PHASE_STALE_S = 90       # phase sensors silent this long count as stopped
PHASE_CHECK_S = 5        # how often the fuse guard looks at the phases, also when no value has changed
RATE_RETRY_S = 20        # write the charge rate again when the inverter does not show it after this long
RATE_WARN_S = 60         # and warn when a lower rate is still not shown after this long
BALANCER_STALE_S = 60    # the balancer's allocation silent this long: fall back to the own guard
STALE_IMBALANCE = 1.3    # least heaviest/average phase assumed when estimating from total grid power
WAKE_VOLTAGE_V = 50.0    # battery voltage under this = disconnected in standby (APX: 23 V asleep, 74 V awake)
WAKE_STALE_S = 180       # or its power has not reported for this long
WAKE_MAX_S = 120         # "Använd batteriet" wakes it with Battery first for at most this long
SOC_KEEP_H = 24          # the last known real state of charge is used this long while the battery sleeps (unknown)
SOC_ZERO_S = 600         # a state of charge of 0 % is taken for a restart of the inverter until it has lasted this long
CAR_WINDOW_S = 600       # the car charges when its meter rose CAR_MIN_KWH within this window
CAR_MIN_KWH = 0.1
CAR_SILENT_S = 90        # during a grid service: the car stopped when its meter is silent this long (or 3 x its usual interval)
FILL_MIN_KW = 1.0        # charge the battery while the car pauses only with at least this much room
FILL_MARGIN_KW = 0.5
FILL_CHECK_S = 60
CAR_REPLAN_S = 600       # plan again for unplanned car charging at most this often
WAKE_CHECK_S = 20        # and looks again this often
STORAGE_VERSION = 1
