#  -*- coding: utf-8 -*-
#
#  MIT License
#
#  Copyright (c) 2024-2025 Christian Kvasny chris(at)ckvsoft.at
#
#  Permission is hereby granted, free of charge, to any person obtaining a copy
#  of this software and associated documentation files (the "Software"), to deal
#  in the Software without restriction, including without limitation the rights
#  to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
#  copies of the Software, and to permit persons to whom the Software is
#  furnished to do so, subject to the following conditions:
#
#  The above copyright notice and this permission notice shall be included in
#  all copies or substantial portions of the Software.
#
#  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
#  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
#  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
#  AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
#  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
#  OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
#  THE SOFTWARE.
#
#  Project: [SEUSS -> Smart Ess Unit Spotmarket Switcher
#

import os
import sys
import json

from design_patterns.singleton import Singleton
from design_patterns.observer.config_observer import ConfigObserver


class Info:
    def __init__(self, required_fields, **kwargs):
        if not required_fields.issubset(kwargs):
            raise ValueError(f"Missing required fields. Required: {required_fields}")

        self.name = kwargs["name"]
        self.enabled = kwargs["enabled"]

        for key, value in kwargs.items():
            setattr(self, key, value)


class Config(Singleton):
    DEFAULT_CONFIG_TEMPLATE = {
        # ------------------------------------------------------------------
        # Web / Logging
        # ------------------------------------------------------------------
        "time_zone": "Europe/Vienna",
        "log_file_path": "/tmp/seuss.log",
        "log_level": "INFO",
        # ------------------------------------------------------------------
        # Tariff / price-feed resolution
        # ------------------------------------------------------------------
        "tariff_resolution": "hourly",
        # VAT (Umsatzsteuer) in percent, applied as a single multiplier on
        # the FINAL net total (spot + all fees + grid fee). 0 (default) =
        # off -> prices exclude tax (historical behaviour). 20 = Austrian
        # standard rate -> every displayed/compared price is gross.
        "vat_percent": 0.0,
        # ------------------------------------------------------------------
        # Charging-strategy constants (both modes). The strategy switch
        # and the cap/limit knobs live in the prices block below; these
        # two tune the economic rule globally.
        # ------------------------------------------------------------------
        # Absolute price ceiling (Cent/kWh) for the "economic" strategy.
        # Pure data-error protection (bogus feed prices); NOT an
        # economic decision. Ignored in "cap" mode (hard cap rules there).
        "economic_price_ceiling": 60,
        # Round-trip efficiency (charge+discharge+inverter). The economic
        # strategy divides the charge price by this before comparing it
        # against the displaced price. Victron's SystemEfficiency default
        # is 0.90.
        "round_trip_efficiency": 0.90,
        # Where the economic rule gets its round-trip efficiency:
        # "config" (default) uses the scalar above; "measured" derives
        # it from the last 14 complete days of battery charge/discharge
        # energies in the statistics (discharge/charge Wh, clamped
        # [0.5, 1.0], needs >= 50 kWh charged in the window), falling
        # back to the config value until enough history exists. The
        # same value is used on both sides (charging cost and
        # delivered supply), so the loss accounting stays symmetric.
        "round_trip_efficiency_source": "config",
        # Battery wear cost (ct/kWh discharged) for the economic
        # rule's loss accounting: the effective cost of a charged
        # kWh is buy_price / round_trip_efficiency + wear. 0 (default)
        # = wear ignored -- at typical household cycling (~150-350
        # equivalent full cycles/year against a multi-thousand-cycle
        # rating) the effect is negligible; set it only if you want
        # marginal arbitrage trades to clear a wear hurdle.
        "battery_wear_cost_ct_per_kwh": 0.0,
        # Simulation shadow comparison (economic strategy): when ON,
        # each charging evaluation also reads the chronological
        # projection's verdict for the CURRENT quarter and logs a
        # line whenever it disagrees with the live marginal rule.
        # Pure observation -- the projection never controls anything
        # while this is enabled; it gathers the evidence needed
        # before the live decision may switch to the simulation.
        "economic_simulation_shadow": False,
        # ------------------------------------------------------------------
        # Charging skips -- cap-strategy helper group. In the economic
        # strategy several of these are subsumed by the marginal-price
        # rule and dormant; the editor hides cap-only flags there.
        # ------------------------------------------------------------------
        # Abort charge when the battery covers the entire upcoming
        # expensive phase until the next charge cluster (any price).
        "skip_charge_when_battery_covers_expensive_phase": False,
        # New: skip the current charge attempt when a STRICTLY cheaper
        # future charge cluster exists AND the pack can bridge the gap
        # to it AND the pack + that cheaper cluster's recharge can
        # cover the following expensive phase without emptying.
        # Meant for the case: SEUSS is inside a cheap cluster (e.g.
        # 23 ct) but a much cheaper cluster is coming in a few hours
        # (e.g. 19 ct), with plenty of PV/SOC available right now.
        # Runs a full forward simulation across the shelter chain so
        # it only skips when the horizon plan is actually safe.
        "skip_charge_when_cheaper_cluster_coming": False,
        "cheaper_cluster_min_reserve_hours": 2.0,
        # Resume gap for the SOC-target abort hysteresis: once the
        # abort trips at (target - 1%), charging only resumes when the
        # SOC fell below (target - 1% - gap). Kills the one-cycle
        # resume/trip oscillation at the boundary (5-min grid-charge
        # bursts). 0 restores the old zero-width band.
        "soc_target_resume_gap_percent": 2.0,
        # Trip tolerance below the SOC target: the abort trips at
        # (target - tolerance), e.g. 84 % for an 85 % target at the
        # default 1.0. Set 0 to charge right up to the target; the
        # resume gap above still prevents trip/resume oscillation.
        "soc_target_tolerance_percent": 1.0,
        # New: skip charging the current quarter when at least one
        # upcoming quarter is priced below zero AND the battery will
        # have enough headroom to absorb it (current free Wh +
        # consumption until then >= chargeable Wh during the negative
        # window). Lets you avoid paying for charge now when you can
        # be paid for it shortly.
        "skip_charge_for_upcoming_negative_prices": False,
        # ------------------------------------------------------------------
        # Gates / control
        # ------------------------------------------------------------------
        "delay_grid_charging_below_active_soc_limit": False,
        # Discharge fall-through for vetoed charge windows ("olive
        # hours"): when a charge window matches (block rule true) but a
        # charging abort vetoes it (economic marginal rule, SOC target,
        # outlier leash), the discharge gate normally idles the battery
        # for that window ("Abort discharge while charging is allowed").
        # With this flag ON, such vetoed windows fall through to the
        # DEFAULT discharge rules instead (surplus/phase-required planner
        # math unchanged). SOC protection stays fully active -- this only
        # removes the blind pause, it never adds discharge entitlement.
        # Default OFF = the historical behaviour.
        "discharge_fallthrough_on_charge_veto": False,
        # New: when battery is too small to cover the full expensive
        # phase, prioritise discharge to the most expensive blocks only;
        # cheaper expensive-phase hours fall back to grid.
        "smart_discharge_priority_to_expensive_hours": False,
        # Peak-shaving only (opt-in): NO price-based discharge at all.
        # The expensive-hour discharge blocks AND the surplus rule are
        # both suppressed, so the battery is never granted to serve the
        # house load for price reasons. The only remaining discharge
        # is the grid demand limiter below (grid_demand_peak_shaving):
        # in HOLD/CHARGE the keeper clamps the grid setpoint to the
        # peak limit and the pack covers the excess above it. Grid
        # charging (reserve refill) is unchanged. Default OFF = the
        # historical behaviour (discharge in expensive hours).
        "peak_shaving_only": False,
        # Setpoint-Keeper refresh cadence (seconds). On hub4 firmware
        # (Venus 3.5x+) charging is driven through the RAM grid-
        # setpoint override (/hub4/0/Overrides/Setpoint): SEUSS
        # re-publishes the target every N seconds while a charge
        # window is active. The override decays ~180 s after the last
        # write; 30 s (conservative default) refreshes it 6x inside
        # that TTL. It is a REGULATING setpoint, so sub-minute values
        # down to 1 s (~real-time, Venus publishes ~1/s) are allowed;
        # clamped to [1, 120] (live site uses 1).
        "setpoint_refresh_seconds": 30,
        # Manual grid feed-in (UI slider, "send W into the grid"):
        # the slider ceiling (W) -- a plain UI range, NOT a device
        # query: commanding more than the system can deliver simply
        # self-regulates at the physical cap. feedin_min_soc_percent
        # is the SOC floor at which an active feed-in auto-stops
        # (the pack keeps its reserve). The price guard is fixed,
        # not configurable: feeding at price <= 0 means PAYING to
        # export. Guards are re-checked every evaluation cycle.
        "feedin_max_w": 5000.0,
        "feedin_min_soc_percent": 25.0,
        # PV headroom discharge (2026-12-28, owner request): start
        # threshold (%), 0 = off. Once the SOC touches this value on
        # a day, every active discharge block may drain the pack down
        # to the effective reserve boundary (the same line the
        # reserve-hold keeps) -- selling the PV surplus above the
        # boundary in the evening instead of letting the next sunny
        # day find a full pack that can only export. Without this
        # rule the whole-phase bridge formula never grants a
        # discharge on flat tariffs (worst-day bridge + reserve >
        # pack capacity). Day-latched, persisted across restarts,
        # reset at midnight; the boundary stays the hard stop, so
        # the peak-shaving reserve is never touched.
        "pv_headroom_discharge_start_soc": 0,
        # ------------------------------------------------------------------
        # Grid tariff (Austria, from ~2027)
        # ------------------------------------------------------------------
        # Master switch: the demand-charge limiter (monthly 15-minute
        # peak) and the time-of-day grid-fee windows (SNAP/WiNAP) are
        # OPT-IN. Everything below stays configurable because the
        # regulation is still a draft and the grid operators keep moving
        # the thresholds.
        "grid_tariff_enabled": False,
        # Hard ceiling for grid import (W). SEUSS keeps the grid setpoint
        # at or below this in every mode (charge/HOLD). With peak-shaving
        # on, the battery discharges the excess of an uncontrollable house
        # load. The monthly maximum 15-minute average can therefore never
        # exceed this -- that is the "never exceed" guarantee.
        "grid_demand_peak_limit_w": 10000.0,
        # Soft target (W): the "bonus under 5 kW" tier. While the
        # bonus is still reachable this month (closed-block peak
        # below this), the CHARGE path aims for it (grid-charging
        # throttled so charge + house stays at/below this) and the
        # battery shaves house peaks down to it when the soft tier
        # below is enabled. Once a closed block has reached this
        # target the bonus is gone: the charge cap falls away and
        # charging may use up to the hard limit. 0 disables the
        # soft tier entirely (the hard limit still applies).
        "grid_demand_peak_target_w": 5000.0,
        # Let the battery shave house peaks: when the load alone would
        # exceed the limit, discharge the difference. SOC cascade
        # (Venus 60 / hard 65 / soft 70 example): soft shaving drains
        # down to the hard floor below, hard shaving drains down to
        # the Venus minimum. Off = charge is still capped, but the
        # battery is never forced to discharge for peak-shaving.
        "grid_demand_peak_shaving": False,
        # Hard-floor boundary (%): where SOFT shaving stops (below
        # it only the hard tier defends, down to the Venus minimum)
        # and where the NORMAL discharge stops once the soft bonus
        # is lost. It does NOT stop hard shaving -- that drains to
        # the Venus minimum read live from the ESS unit.
        "grid_demand_peak_shaving_min_soc_percent": 30.0,
        # Soft (bonus) tier of the peak shaving (opt-in): two-tier
        # demand charge -- staying under grid_demand_peak_target_w
        # (e.g. 5 kW) all month earns the lower network fee, while
        # exceeding grid_demand_peak_limit_w (e.g. 10 kW) even once
        # triggers the penalty tariff for the whole month. The soft
        # tier therefore shaves house peaks down to the TARGET as
        # well, but ONLY while the bonus is still reachable (closed-
        # block month peak below the target), and it drains down
        # to the HARD floor below -- not to the soft floor. A
        # single block over the target closes the bonus for the
        # month; from then on only the hard limit is defended
        # (down to the Venus minimum).
        "grid_demand_peak_soft_shaving": False,
        # Soft-floor boundary (%): where the NORMAL discharge
        # stops while the soft bonus is still reachable (the
        # reserve the soft tier then spends down to the hard
        # floor). It does NOT stop soft shaving -- that drains to
        # the hard floor. Set it above the hard floor for the
        # descending cascade (soft 70 > hard 65 > Venus 60).
        "grid_demand_peak_soft_shaving_min_soc_percent": 50.0,
        # Always refill to the reserve boundary (opt-in): while on,
        # whenever the SOC sits below the normal-discharge reserve
        # (soft floor while the bonus is reachable, else hard
        # floor), SEUSS charges immediately -- regardless of time
        # and price -- until the boundary is reached again. The
        # demand caps in the keeper still apply. Default off: the
        # reserve then only stops the discharge, refill happens via
        # the normal price windows / PV.
        "grid_demand_reserve_hold": False,
        # Grid work price (ct/kWh): the per-kWh energy component of the
        # network fee, plus the zone discount (%) and the two Austrian
        # low-price windows SNAP (Apr-Sep, 10-16h) and WiNAP (Oct-Mar,
        # 23-05h; only from the 2027/28 winter season). When set (and
        # the tariff is enabled) it is added to
        # every price automatically; a market may instead place it via
        # the {grid_fee} token in its fee expression (no double count).
        "grid_work_price_ct": 0.0,
        "grid_zone_discount_percent": 20.0,
        "grid_zone_snap_enabled": True,
        "grid_zone_winap_enabled": True,
        # ------------------------------------------------------------------
        # Solar forecast adjustment
        # ------------------------------------------------------------------
        "use_solar_forecast_to_abort": False,
        "solar_adj_ewma_alpha": 0.3,
        "solar_adj_min_theoretical_wh": 1000.0,
        "solar_adj_min_sun_hours": 4.0,
        "solar_adj_max_daily_change": 0.20,
        # ------------------------------------------------------------------
        # Stats / history
        # ------------------------------------------------------------------
        "stats_history_retention_days": 400,
        "prices": [
            {
                "charging_strategy": "cap",
                # Charging strategy:
                #   "cap"      -- classic behaviour: charge the N cheapest
                #                 clusters unless the per-quarter price
                #                 exceeds charging_price_hard_cap.
                #   "economic" -- charge unless the quarter price divided
                #                 by round_trip_efficiency exceeds the
                #                 MARGINAL displaced price (merit-order
                #                 stack of the upcoming expensive phase).
                #                 The hard cap is NOT applied in this
                #                 mode; economic_price_ceiling acts as
                #                 the outlier leash instead.
                "use_second_day": False,
                "number_of_lowest_prices_for_charging": 0,
                "number_of_highest_prices_for_discharging": 0,
                "number_of_lowest_prices_for_switching": 0,
                "charging_block_minutes": 60,
                "discharging_block_minutes": 60,
                "switching_block_minutes": 60,
                "fill_gaps_with_short_clusters": True,
                "charging_price_limit": -999,
                "charging_price_hard_cap": 999
            }
        ],
        "pv_panels": [
            {
                "name": "Panels 1",
                "locLat": "-78.26509",
                "locLong": "158.32421",
                "angle": 0,
                "direction": -90,
                "totPower": 1.6,
                "total_area": 8,
                "damping_morning": 0,
                "damping_evening": 0,
                # Horizon profile [[azimuth_deg, elevation_deg], ...] --
                # obstructions (trees, hills) blocking low sun. Empty =
                # open sky. Blocked hours keep 'horizon_residual' % of
                # the forecast (diffuse light).
                "horizon": [],
                "horizon_residual": 15,
                "enabled": False
            },
            {
                "name": "Panels 2",
                "locLat": "-78.26509",
                "locLong": "158.32421",
                "angle": 0,
                "direction": 0,
                "totPower": 1.6,
                "total_area": 8,
                "damping_morning": 0,
                "damping_evening": 0,
                # Horizon profile [[azimuth_deg, elevation_deg], ...] --
                # obstructions (trees, hills) blocking low sun. Empty =
                # open sky. Blocked hours keep 'horizon_residual' % of
                # the forecast (diffuse light).
                "horizon": [],
                "horizon_residual": 15,
                "enabled": False
            },
            {
                "name": "Panels 3",
                "locLat": "-78.26509",
                "locLong": "158.32421",
                "angle": 0,
                "direction": 90,
                "totPower": 1.6,
                "total_area": 8,
                "damping_morning": 0,
                "damping_evening": 0,
                # Horizon profile [[azimuth_deg, elevation_deg], ...] --
                # obstructions (trees, hills) blocking low sun. Empty =
                # open sky. Blocked hours keep 'horizon_residual' % of
                # the forecast (diffuse light).
                "horizon": [],
                "horizon_residual": 15,
                "enabled": False
            }
        ],
        "ess_unit": [
            {
                "name": "Victron",
                "device_type": "vebus",
                "use_vrm": False,
                "unit_id": "",
                "ip_address": "venus.local",
                "user": "",
                "password": "",
                "max_discharge_power": -1,
                "only_observation": False,
                "enabled": False
            }
        ],
        # Shadow tariff for comparison only (empty = off): name of a
        # markets[] entry loaded in parallel purely for DISPLAY --
        # e.g. a spot-market provider next to an active zone tariff,
        # drawn as offset ghost bars behind the chart bars so a
        # cheaper spot hour is visible at a glance. Never steers
        # charging/discharging; a dead feed just hides the shadow.
        "shadow_market": "",
        "markets": [
            {
                "name": "Awattar",
                "country": "AT",
                "fee": "3% + 1.5",
                "primary": True,
                "enabled": True
            },
            {
                "name": "Entsoe",
                "api_token": "enter_your_entsoe_apikey_here",
                "in_domain": "10YAT-APG------L",
                "out_domain": "10YAT-APG------L",
                "fee": "",
                "primary": False,
                "enabled": False
            },
            {
                "name": "Tibber",
                "api_token": "enter_your_tibber_apikey_here",
                "price_unit": "energy",
                "fee": "",
                "primary": False,
                "enabled": False
            },
            {
                # Local, network-free provider for a fixed time-of-use
                # tariff (HT/NT, night tariff, ...). Prices are NET
                # ct/kWh; the usual fee/vat/grid-fee chain applies.
                # Example values -- edit before enabling.
                "name": "Zonetariff",
                "zones_summer": "00:00-06:00=22.0; 06:00-22:00=31.0; 22:00-24:00=24.0",
                "zones_winter": "00:00-06:00=25.0; 06:00-22:00=34.0; 22:00-24:00=27.0",
                "summer_months": "4-9",
                "fee": "",
                "primary": False,
                "enabled": False
            }
        ],
        "smart_switches": [
            {
                "name": "Shelly",
                "ips": "10.1.1.20 | 10.1.1.21",
                "lowest_prices_per_ip": "",
                "block_minutes_per_ip": "",
                "user": "",
                "password": "",
                "enabled": False
            },
            {
                "name": "Tasmota",
                "ips": "10.1.1.30",
                "lowest_prices_per_ip": "",
                "block_minutes_per_ip": "",
                "user": "admin",
                "password": "YWRtaW4",
                "enabled": False
            },
            {
                "name": "Fritz",
                "ips": "192.168.178.1 | 10.1.1.23",
                "ains": "1234,3443,2333 | 1234,4456,7866,3421",
                "lowest_prices_per_ip": "",
                "block_minutes_per_ip": "",
                "user": "admin",
                "password": "YWRtaW4",
                "enabled": False
            },
            {
                "name": "RemoteGPIO",
                "ips": "192.168.1.10 | 192.168.1.11 | !192.168.1.12",
                "pins": "17,18 | 21 | 20",
                "lowest_prices_per_ip": "",
                "block_minutes_per_ip": "",
                "user": "",
                "password": "",
                "enabled": False
            }

        ],
        "solar_forecast_providers": [
            {
                "name": "OpenMeteo",
                "primary": True,
                "enabled": True
            },
            {
                "name": "Solcast",
                "primary": False,
                "enabled": False,
                "api_key": "",
                "resource_ids": "",
                "min_interval_minutes": 90
            }
        ]
    }

    def _init(self):
        if not self._initialized:
            main_script_path = os.path.abspath(sys.argv[0])
            main_script_directory = os.path.dirname(main_script_path)
            self.config_file = os.path.join(main_script_directory, 'config.json')
            self.observer = ConfigObserver()

            self.log_file_path = ""
            self.log_level = "INFO"
            self.failback_market = ""
            self.shadow_market = ""
            self.config_data = {}
            self.markets = []
            self.pv_panels = []
            self.solar_forecast_providers = []
            self.ess_units = []
            self.essunit = None
            self.number_of_lowest_prices_for_charging = 0
            self.number_of_highest_prices_for_discharging = 0
            self.number_of_lowest_prices_for_switching = 0
            self.charging_block_minutes = 60
            self.discharging_block_minutes = 60
            self.switching_block_minutes = 60
            self.fill_gaps_with_short_clusters = True
            self.charging_price_limit = -999
            self.charging_price_hard_cap = float('inf')
            self.converter_efficiency = 1.0
            self.time_zone = "Europe/Vienna"
            self.use_second_day = False
            self.tariff_resolution = "hourly"
            # VAT multiplier (0 = off). Real value read by load_config.
            self.vat_percent = 0.0
            # Top-level boolean flags. Defaults are duplicated in
            # DEFAULT_CONFIG_TEMPLATE; the load_config loop reads them
            # from the actual config.json on startup.
            self.use_solar_forecast_to_abort = False
            self.skip_charge_when_battery_covers_expensive_phase = False
            self.skip_charge_when_cheaper_cluster_coming = False
            self.skip_charge_for_upcoming_negative_prices = False
            self.smart_discharge_priority_to_expensive_hours = False
            self.peak_shaving_only = False
            self.delay_grid_charging_below_active_soc_limit = False
            self.discharge_fallthrough_on_charge_veto = False
            # Charging strategy / economic-rule defaults (mirrored in
            # DEFAULT_CONFIG_TEMPLATE; load_config reads the real values).
            self.charging_strategy = "cap"
            self.economic_price_ceiling = 60
            self.round_trip_efficiency = 0.90
            self.round_trip_efficiency_source = "config"
            self.battery_wear_cost_ct_per_kwh = 0.0
            self.economic_simulation_shadow = False
            # Days of per-day history to retain (energy_costs_by_day,
            # consumption_wh_by_day, etc.). 400 covers a full year-over-
            # year comparison plus a month buffer. Set to 0 to disable
            # cleanup entirely. The actual cleanup runs in save_day()
            # right after the rotation, so old entries fall off one
            # midnight at a time without a noticeable spike.
            self.stats_history_retention_days = 400
            # Solar forecast adjustment-factor tunables. See README and
            # solar/openmeteo.py for what each does. These fields exist
            # so getattr() in openmeteo gets a value even if config.json
            # is older than this build (migration adds them on next save).
            self.solar_adj_ewma_alpha = 0.3
            self.cheaper_cluster_min_reserve_hours = 2.0
            self.soc_target_resume_gap_percent = 2.0
            self.soc_target_tolerance_percent = 1.0
            self.feedin_max_w = 5000.0
            self.feedin_min_soc_percent = 25.0
            self.pv_headroom_discharge_start_soc = 0.0
            self.solar_adj_min_theoretical_wh = 1000.0
            self.solar_adj_min_sun_hours = 4.0
            self.solar_adj_max_daily_change = 0.20
            # Grid tariff (demand charge + SNAP/WiNAP). Defaults mirror
            # DEFAULT_CONFIG_TEMPLATE; load_config reads the real values.
            self.grid_tariff_enabled = False
            self.grid_demand_peak_limit_w = 10000.0
            self.grid_demand_peak_target_w = 5000.0
            self.grid_demand_peak_shaving = False
            self.grid_demand_peak_shaving_min_soc_percent = 30.0
            self.grid_demand_peak_soft_shaving = False
            self.grid_demand_peak_soft_shaving_min_soc_percent = 50.0
            self.grid_demand_reserve_hold = False
            self.grid_work_price_ct = 0.0
            self.grid_zone_discount_percent = 20.0
            self.grid_zone_snap_enabled = True
            self.grid_zone_winap_enabled = True
            self.load_config()
            self.update_config_with_template()

            self._initialized = True

    def find_failback_market(self):
        for market in self.markets:
            if not market["primary"] and market["enabled"]:
                return market
        return None

    def find_ess_unit(self):
        for ess_unit in self.ess_units:
            if ess_unit["enabled"]:
                return ess_unit
        return None

    def load_config(self):
        if os.path.exists(self.config_file):
            with open(self.config_file, 'r') as file:
                config_data = json.load(file)
        else:
            config_data = self.DEFAULT_CONFIG_TEMPLATE
            self.save_config(config_data)

        self.config_data = config_data
        self.log_file_path = config_data.get("log_file_path", "")
        self.log_level = config_data.get("log_level", "INFO")
        try:
            import pytz
            pytz.timezone(config_data.get("time_zone", ""))
            self.time_zone = config_data["time_zone"]
        except Exception:
            pass

        # tariff_resolution lives at top level (it's a market-level
        # property, not a price-strategy one). Read it directly. For
        # backward compatibility with fix13/13b configs that wrote it
        # into the `prices` block, the per-price loop below will pick
        # it up too -- the last value wins, which means a top-level
        # value gets overridden by a stale prices-block value if both
        # exist. To avoid that, we re-apply the top-level value AFTER
        # the prices loop further down.
        top_level_tariff_resolution = config_data.get("tariff_resolution")

        if not os.path.exists(self.log_file_path):
            # touch
            with open(self.log_file_path, 'w'):
                pass

        for item in config_data.get("prices", []):
            for key, value in item.items():
                setattr(self, key, value)

        # Top-level tariff_resolution wins over any stale value still
        # sitting inside the prices block (from older configs).
        if top_level_tariff_resolution is not None:
            self.tariff_resolution = top_level_tariff_resolution

        # Top-level boolean flags -- read explicitly so getattr() in
        # downstream code returns the real value, not just the default
        # baked into _init. These are not part of the `prices` block.
        for attr, default in (
            ("use_solar_forecast_to_abort", False),
            ("skip_charge_when_battery_covers_expensive_phase", False),
            ("skip_charge_when_cheaper_cluster_coming", False),
            ("skip_charge_for_upcoming_negative_prices", False),
            ("smart_discharge_priority_to_expensive_hours", False),
            ("peak_shaving_only", False),
            ("delay_grid_charging_below_active_soc_limit", False),
            ("discharge_fallthrough_on_charge_veto", False),
            ("economic_simulation_shadow", False),
            ("grid_tariff_enabled", False),
            ("grid_demand_peak_shaving", False),
            ("grid_demand_peak_soft_shaving", False),
            ("grid_demand_reserve_hold", False),
            ("grid_zone_snap_enabled", True),
            ("grid_zone_winap_enabled", True),
        ):
            raw = config_data.get(attr, default)
            # Accept both real bools and the string "off"/"on" that the
            # editor's hidden checkbox-pair scheme produces.
            if isinstance(raw, str):
                setattr(self, attr, raw.strip().lower() in ("on", "true", "1", "yes"))
            else:
                setattr(self, attr, bool(raw))

        # Charging strategy: lives in the prices block (next to the
        # other price rules); read explicitly for type/enum safety.
        # Order: last prices entry wins > legacy top-level key > "cap".
        strategy = None
        for item in config_data.get("prices", []):
            if isinstance(item, dict) and "charging_strategy" in item:
                strategy = item.get("charging_strategy")
        if strategy is None:
            strategy = config_data.get("charging_strategy", "cap")
        if isinstance(strategy, str):
            strategy = strategy.strip().lower()
        self.charging_strategy = strategy if strategy in ("cap", "economic") else "cap"

        # Numeric strategy tunables -- type-safe like the solar_adj block.
        for attr, default in (
            ("economic_price_ceiling", 60),
            ("round_trip_efficiency", 0.90),
            ("battery_wear_cost_ct_per_kwh", 0.0),
        ):
            raw = config_data.get(attr, default)
            try:
                setattr(self, attr, float(raw))
            except (TypeError, ValueError):
                setattr(self, attr, default)
        # Clamp the efficiency to a sane band. Below 0.5 no battery is
        # that bad; above 1.0 would mean creating energy.
        self.round_trip_efficiency = max(0.5, min(1.0, self.round_trip_efficiency))
        _rte_source = config_data.get("round_trip_efficiency_source", "config")
        self.round_trip_efficiency_source = (
            _rte_source.strip().lower()
            if isinstance(_rte_source, str)
            and _rte_source.strip().lower() in ("config", "measured")
            else "config")
        # Wear cost clamp: negative would pay you to cycle (nonsense
        # here); above 100 ct/kWh no trade would ever clear.
        self.battery_wear_cost_ct_per_kwh = max(
            0.0, min(100.0, self.battery_wear_cost_ct_per_kwh))

        # VAT percent: type-safe, clamped to [0, 100]. 0 = off.
        try:
            self.vat_percent = float(config_data.get("vat_percent", 0.0))
        except (TypeError, ValueError):
            self.vat_percent = 0.0
        self.vat_percent = max(0.0, min(100.0, self.vat_percent))

        # Solar adjustment-factor tunables -- top-level, with type-safe
        # fallback to the in-memory default if the config value is bogus.
        for attr, default in (
            ("solar_adj_ewma_alpha", 0.3),
            ("solar_adj_min_theoretical_wh", 1000.0),
            ("solar_adj_min_sun_hours", 4.0),
            ("solar_adj_max_daily_change", 0.20),
            ("stats_history_retention_days", 400),
            # Safety reserve for the cheaper-cluster-coming simulation:
            # the simulated SOC must stay ABOVE this many hours of
            # average consumption (on top of the min-SOC, which is
            # already subtracted before the simulation starts) at
            # every point of the chain -- otherwise skipping is
            # considered unsafe and charging proceeds now.
            ("cheaper_cluster_min_reserve_hours", 2.0),
            # SOC-target hysteresis gap (see template comment). Kept
            # float-typed like the other strategy tunables.
            ("soc_target_resume_gap_percent", 2.0),
            ("soc_target_tolerance_percent", 1.0),
            # Setpoint-Keeper refresh cadence (seconds), clamped to
            # [1, 120] below.
            ("setpoint_refresh_seconds", 30),
            # Manual grid feed-in slider ceiling (W) and the SOC
            # floor (%) where an active feed-in auto-stops. Clamped
            # below (max >= 0, floor in [0, 100]).
            ("feedin_max_w", 5000.0),
            ("feedin_min_soc_percent", 25.0),
            ("pv_headroom_discharge_start_soc", 0.0),
        ):
            raw = config_data.get(attr, default)
            try:
                setattr(self, attr, float(raw))
            except (TypeError, ValueError):
                setattr(self, attr, default)
        # Clamp alpha to [0, 1] -- alpha=1 reproduces old behaviour,
        # alpha=0 freezes the factor entirely. Negative or >1 would
        # destabilise the EWMA so we silently snap them.
        self.solar_adj_ewma_alpha = max(0.0, min(1.0, self.solar_adj_ewma_alpha))

        # Setpoint-Keeper cadence: clamp to [1, 120] seconds.
        # This is a regulating RAM setpoint, not a decay timer: 1 s is
        # effectively real-time (Venus publishes consumption ~1/s) and
        # lets the target track house-load changes; below 1 s would
        # hammer the broker, above 120 s risks outliving the ~180 s
        # decay of the RAM override. The 5 s floor from 2026-10 was
        # too coarse (observed 2026-12-28: ±80-250 W trickle swings).
        try:
            self.setpoint_refresh_seconds = float(
                self.setpoint_refresh_seconds)
        except (AttributeError, TypeError, ValueError):
            self.setpoint_refresh_seconds = 30.0
        self.setpoint_refresh_seconds = max(
            1.0, min(120.0, self.setpoint_refresh_seconds))

        # Manual grid feed-in: ceiling >= 0, SOC floor in [0, 100].
        try:
            self.feedin_max_w = float(self.feedin_max_w)
        except (AttributeError, TypeError, ValueError):
            self.feedin_max_w = 5000.0
        self.feedin_max_w = max(0.0, self.feedin_max_w)
        try:
            self.feedin_min_soc_percent = float(self.feedin_min_soc_percent)
        except (AttributeError, TypeError, ValueError):
            self.feedin_min_soc_percent = 25.0
        self.feedin_min_soc_percent = max(
            0.0, min(100.0, self.feedin_min_soc_percent))

        # PV headroom discharge: start threshold in [0, 100];
        # 0 = feature off (also the migration default for configs
        # that predate the setting).
        try:
            self.pv_headroom_discharge_start_soc = float(
                self.pv_headroom_discharge_start_soc)
        except (AttributeError, TypeError, ValueError):
            self.pv_headroom_discharge_start_soc = 0.0
        self.pv_headroom_discharge_start_soc = max(
            0.0, min(100.0, self.pv_headroom_discharge_start_soc))

        # Grid tariff tunables -- type-safe like the solar_adj block, then
        # clamped to sane bands. The regulation is a draft, so nothing is
        # hardcoded: the user edits these when the grid operator moves the
        # goalposts.
        for attr, default in (
            ("grid_demand_peak_limit_w", 10000.0),
            ("grid_demand_peak_target_w", 5000.0),
            ("grid_demand_peak_shaving_min_soc_percent", 30.0),
            ("grid_demand_peak_soft_shaving_min_soc_percent", 50.0),
            ("grid_work_price_ct", 0.0),
            ("grid_zone_discount_percent", 20.0),
        ):
            raw = config_data.get(attr, default)
            try:
                setattr(self, attr, float(raw))
            except (TypeError, ValueError):
                setattr(self, attr, default)
        # Power limits in W: never negative; the hard limit may be 0
        # (= no limit / feature inert).
        self.grid_demand_peak_limit_w = max(0.0, self.grid_demand_peak_limit_w)
        self.grid_demand_peak_target_w = max(0.0, self.grid_demand_peak_target_w)
        # SOC floor and discount in [0, 100].
        self.grid_demand_peak_shaving_min_soc_percent = max(
            0.0, min(100.0, self.grid_demand_peak_shaving_min_soc_percent))
        self.grid_demand_peak_soft_shaving_min_soc_percent = max(
            0.0, min(100.0, self.grid_demand_peak_soft_shaving_min_soc_percent))
        self.grid_zone_discount_percent = max(
            0.0, min(100.0, self.grid_zone_discount_percent))
        self.grid_work_price_ct = max(0.0, self.grid_work_price_ct)

        self.markets = config_data.get("markets", [])
        self.failback_market = config_data.get("failback_market", "")
        self.shadow_market = str(
            config_data.get("shadow_market", "") or "").strip()

        self.ess_units = config_data.get("ess_unit", [])
        # Device family per ESS unit: "vebus" (MultiPlus/Quattro,
        # hub4 keeper control) or "multi_rs" (Multi RS Solar / RS,
        # com.victronenergy.acsystem registers). Unknown values
        # normalize to "vebus". RS control paths are not implemented
        # yet -- the selection is stored/validated so configs can
        # declare the hardware ahead of RS support.
        for _unit in self.ess_units:
            if isinstance(_unit, dict):
                _dt = str(_unit.get("device_type", "vebus")).strip().lower()
                _unit["device_type"] = _dt if _dt in ("vebus", "multi_rs") else "vebus"
        self.pv_panels = config_data.get("pv_panels", [])
        # New: list of forecast providers (OpenMeteo, Solcast, ...).
        # Empty/missing -> SolarForecastManager falls back to OpenMeteo
        # only (legacy behaviour).
        self.solar_forecast_providers = config_data.get("solar_forecast_providers", [])

        self.essunit = self.find_ess_unit()

        if not self.failback_market:
            self.failback_market = self.find_failback_market()

        # Normalize block-minute settings: snap to multiples of 15min,
        # minimum 15. We allow arbitrarily long blocks (no upper cap) --
        # if the user wants to charge for 10 hours straight, that's their
        # call.
        for attr in ("charging_block_minutes",
                     "discharging_block_minutes",
                     "switching_block_minutes"):
            value = getattr(self, attr, 60)
            try:
                value = int(value)
            except (TypeError, ValueError):
                value = 60
            # Round to nearest 15min, minimum 15
            if value < 15:
                value = 15
            else:
                value = max(15, ((value + 7) // 15) * 15)
            setattr(self, attr, value)

        # Normalize tariff_resolution: only "hourly" or "quarterly" are
        # valid. Anything else falls back to "hourly" -- which matches
        # the typical Austrian retail contract (Awattar, Tibber default
        # tariff) where billing is per-hour even when the spot data is
        # quarter-hour. "quarterly" is for the rare 15-minute tariffs.
        tr = getattr(self, "tariff_resolution", "hourly")
        if isinstance(tr, str):
            tr = tr.strip().lower()
        if tr not in ("hourly", "quarterly"):
            tr = "hourly"
        self.tariff_resolution = tr

        # Sanity warnings: if charge + discharge counts together leave
        # a big chunk of the day unassigned, the price chart will show
        # grey hours and there is a good chance the user just typo'd
        # the config (e.g. 4 instead of 8 for charging). Log it once
        # at startup so it's findable -- not an error, just a hint.
        try:
            from core.log import CustomLogger
            log = CustomLogger().log
            charge_count = int(getattr(self, "number_of_lowest_prices_for_charging", 0) or 0)
            discharge_count = int(getattr(self, "number_of_highest_prices_for_discharging", 0) or 0)
            assigned = charge_count + discharge_count
            if assigned > 0 and assigned < 24:
                log.warning(
                    f"Config: number_of_lowest_prices_for_charging "
                    f"({charge_count}) + number_of_highest_prices_for_discharging "
                    f"({discharge_count}) = {assigned} hours. "
                    f"{24 - assigned} hour(s) per day stay unassigned and will "
                    f"appear grey in the price chart. If you wanted full "
                    f"coverage, increase one of the two counts."
                )
            elif assigned > 24:
                log.warning(
                    f"Config: number_of_lowest_prices_for_charging "
                    f"({charge_count}) + number_of_highest_prices_for_discharging "
                    f"({discharge_count}) = {assigned} hours, exceeding the "
                    f"24-hour day. Charging takes precedence over discharging "
                    f"on overlap, but you may not see all expected discharge "
                    f"hours."
                )
        except Exception:
            # Defensive: never let validation break startup.
            pass

        self._set_os_timezone()

    def get_market_info(self, market_name):
        for market in self.markets:
            if market["name"] == market_name:
                return market
        return {}

    def get_essunit_info(self, unit_name):
        for essunit in self.ess_units:
            if essunit["name"] == unit_name:
                return essunit
        return {}

    @staticmethod
    def get_unit_id(config):
        for unit in config['ess_unit']:
            if unit.get('enabled', False) and 'unit_id' in unit:
                return unit['unit_id']
        return 0

    def get_pv_panels(self):
        return [panel for panel in self.pv_panels if panel["enabled"]]

    def update_config_with_template(self):
        # Migration: remove the informational demand-price keys (they
        # only documented the DRAFT tariff rates and added editor
        # clutter). They were introduced by an early build of the grid
        # tariff feature; instances that picked them up in between get
        # them dropped cleanly.
        for stale in ("grid_demand_threshold_w",
                      "grid_demand_price_below_eur_kw_year",
                      "grid_demand_price_above_eur_kw_year"):
            if stale in self.config_data:
                try:
                    from core.log import CustomLogger
                    CustomLogger().log.info(
                        f"Config: removing obsolete grid-tariff key {stale}.")
                except Exception:
                    pass
                del self.config_data[stale]

        # Migration: charging_strategy moved from top level into the
        # prices block (it belongs next to charging_price_limit /
        # charging_price_hard_cap, and the editor renders it there).
        # Copy a legacy top-level value into every prices entry that
        # lacks the key, then drop the top-level key. Mirrors the
        # tariff_resolution migration below.
        if "charging_strategy" in self.config_data:
            legacy_strategy = self.config_data.pop("charging_strategy")
            for price_item in self.config_data.get("prices", []):
                if isinstance(price_item, dict) and \
                        "charging_strategy" not in price_item:
                    price_item["charging_strategy"] = legacy_strategy

        # Migration: tariff_resolution moved from prices block to top
        # level in fix14. If an old config has it inside prices, copy
        # the value up (if top level is missing) and drop it from prices.
        prices_block = self.config_data.get("prices", [])
        if isinstance(prices_block, list):
            for price_item in prices_block:
                if isinstance(price_item, dict) and "tariff_resolution" in price_item:
                    legacy_value = price_item.pop("tariff_resolution")
                    if "tariff_resolution" not in self.config_data:
                        self.config_data["tariff_resolution"] = legacy_value

        # Check and add missing keys and sections from the template
        for key, value in self.DEFAULT_CONFIG_TEMPLATE.items():
            if key not in self.config_data:
                self.config_data[key] = value
            elif isinstance(value, list) and isinstance(self.config_data[key], list):
                for item_template in value:
                    if "name" in item_template:
                        template_name = item_template["name"]
                        for sub_item in self.config_data[key]:
                            if "name" in sub_item and sub_item["name"] == template_name:
                                for item_key, item_value in item_template.items():
                                    if item_key != "name" and item_key not in sub_item:
                                        sub_item[item_key] = item_value
                        if not any(sub_item.get("name") == template_name for sub_item in self.config_data[key]):
                            self.config_data[key].append(item_template)
                    else:
                        for sub_item in self.config_data[key]:
                            for item_key, item_value in item_template.items():
                                if item_key not in sub_item:
                                    sub_item[item_key] = item_value

        self.move_key_to_end(self.config_data['markets'], 'primary')

        self.move_key_to_end(self.config_data['pv_panels'], 'enabled')
        self.move_key_to_end(self.config_data['ess_unit'], 'enabled')
        self.move_key_to_end(self.config_data['markets'], 'enabled')

        # Per-IP smart-switch overrides are pipe-separated strings per
        # README. Older configs / a buggy web-save path could store a
        # bare integer ("8" -> 8), which crashed every .strip() caller.
        # Normalize such stray values back to their string form so they
        # keep working (and get persisted the next time config is saved).
        for sub_item in self.config_data.get("smart_switches", []):
            if isinstance(sub_item, dict):
                for field_name in ("lowest_prices_per_ip", "block_minutes_per_ip"):
                    if field_name in sub_item and not isinstance(sub_item[field_name], str):
                        sub_item[field_name] = str(sub_item[field_name])

        # Migration: reorder the top-level keys into the template's
        # domain-grouped order. Every earlier version appended its new
        # keys at the END of the dict (missing-key merge is an insert),
        # so long-lived configs interleaved domains (solar_adj between
        # the skip flags, economic_price_ceiling at the very bottom).
        # Rebuild the dict in template order; unknown/legacy keys
        # (e.g. charge_power_watts, web_socket_url) are appended at the
        # END unchanged so nothing is lost. Idempotent: runs every
        # start and keeps the canonical order stable even when a web
        # save appends something new.
        reordered = {}
        for template_key in self.DEFAULT_CONFIG_TEMPLATE:
            if template_key in self.config_data:
                reordered[template_key] = self.config_data[template_key]
        for existing_key in list(self.config_data.keys()):
            if existing_key not in reordered:
                reordered[existing_key] = self.config_data[existing_key]
        self.config_data = reordered

        self.save_config(self.config_data)

    def move_key_to_end(self, data, key):
        if isinstance(data, list):
            for item in data:
                if key in item:
                    value = item.pop(key)
                    item[key] = value

    def save_config(self, config_data):
        with open(self.config_file, 'w') as file:
            json.dump(config_data, file, indent=4)

        self.observer.notify_observers(config_data=config_data)

    def _set_os_timezone(self):
        uid = os.getuid()
        if uid > 0:
            return
        timezone = self.time_zone
        target = f'/usr/share/zoneinfo/{timezone}'
        link = f'/etc/localtime'
        if os.path.islink(link) and os.path.isfile(target):
            current_target = os.readlink(link)
            current_timezone = os.path.relpath(current_target, '/usr/share/zoneinfo')
            if current_timezone != timezone:
                try:
                    os.remove(link)
                    os.symlink(target, link)
                except OSError as e:
                    print(f"localtime NOT set to: {timezone}, error {e}")

    @staticmethod
    def find_venus_unique_id():
        try:
            with open('/data/conf/settings.xml', 'r') as file:
                for line in file:
                    if 'unique-id="' in line:
                        start_index = line.find('unique-id="') + len('unique-id="')
                        end_index = line.find('"', start_index)
                        unique_id = line[start_index:end_index]
                        return unique_id
        except FileNotFoundError:
            return None
