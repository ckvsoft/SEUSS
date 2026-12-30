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
# -*- coding: utf-8 -*-

import os
import signal
import sys
import threading
import time
import random
import json
from datetime import datetime, timedelta

import core.version as version
from core.statsmanager import StatsManager
from core.websocketserver import WebSocketServer
from solar.openmeteo import OpenMeteo  # noqa: F401  (kept for backward compat)
from solar.solarforecastmanager import SolarForecastManager
from solar.solardata import Solardata
from core.conditions import Conditions, ConditionResult
from core.config import Config
from core.log import CustomLogger
from design_patterns.factory.generic_loader_factory import GenericLoaderFactory
from spotmarket.abstract_classes.itemlist import Itemlist
from core.seussweb import SEUSSWeb
from core.timeutilities import TimeUtilities
from powerconsumption.powerconsumptionmanager import PowerConsumptionManager
from smartswitches.smartswitchesmanager import SmartSwitchesManager

class SEUSS:
    def __init__(self):
        self.config = Config()
        self.logger = CustomLogger()
        self.svs_thread = None
        self.ws_server = WebSocketServer()
        self.seuss_web = SEUSSWeb()
        # Manual grid feed-in (UI slider): the latest cycle's essunit
        # bridges to the process-wide SetpointKeeper singleton -- the
        # essunit instances die per cycle, the keeper does not.
        self._latest_essunit = None
        # Config changes from the web editor are QUEUED here and
        # applied inside the run_svs evaluation thread -- never
        # processed in the config-save Timer thread, which raced
        # the loop on items/essunits without any lock (audit
        # 2026-12-30).
        self._config_update_pending = None
        try:
            self.seuss_web.set_feedin_control(self._set_manual_feedin)
        except Exception as e:
            self.logger.log.debug(f"feed-in control wiring failed: {e}")
        # Live demand-tracker status for /api/battery (see
        # SEUSSWeb.set_grid_demand_status_provider): resolves the
        # current power-consumption instance per call because it is
        # recreated per essunit.
        try:
            self.seuss_web.set_grid_demand_status_provider(
                self._live_grid_demand_status)
        except Exception as e:
            self.logger.log.debug(
                f"grid-demand live-status wiring failed: {e}")
        # LIVE battery flow/SOC for /api/battery (see
        # SEUSSWeb.set_battery_live_provider): same pattern as the
        # grid-demand overlay -- per-request freshness instead of the
        # 5-minute cycle snapshot.
        try:
            self.seuss_web.set_battery_live_provider(
                self._live_battery_status)
        except Exception as e:
            self.logger.log.debug(
                f"battery live-status wiring failed: {e}")
        self.power_consumption_manager = PowerConsumptionManager()
        self.statsmanager = StatsManager()
        self.statsmanager.remove_unused_datagroups()

        self.no_data = [0]
        self.interval_minutes = 5
        self.svs_thread_stop_flag = threading.Event()
        self.solardata = Solardata()
        self.items = Itemlist.create_item_list([])
        # Persistent shadow-tariff Itemlist (display comparison only,
        # see _load_shadow_items); created lazily on first use.
        self._shadow_itemlist = None
        self._shadow_backfill_done = False
        self.smartswitches = SmartSwitchesManager()
        self.smartswitches.turn_off_all()
        self.current_time = datetime.now()

    def handle_config_update(self, config_data):
        """Observer callback (config-save Timer thread): only QUEUE the
        update. The actual reload runs inside run_svs -- the old inline
        load_configuration + run_markets raced the evaluation loop on
        items / essunits / smartswitches without any lock (audit
        2026-12-30)."""
        self._config_update_pending = config_data
        self.logger.log.info(
            "Configuration change queued -- applied on the next "
            "evaluation tick.")

    def _process_config_update(self, config_data):
        """Runs in the run_svs thread only (see handle_config_update)."""
        self.logger.log.info("Run checks while configuration was changed")
        self.load_configuration()
        # Shadow provider may have changed -- allow a fresh backfill
        # pass with the new shadow market's history.
        self._shadow_backfill_done = False
        self.items.remove_all_items()
        self.smartswitches = SmartSwitchesManager()
        # A device_type change in the editor registers the new keeper
        # under a new key -- retire the old one instead of letting it
        # publish to the old write topic until process restart
        # (audit 2026-12-30).
        try:
            from essunit.setpointkeeper import retire_keepers
            active_keys = set()
            for unit in (self.config.config_data.get("ess_unit") or []):
                if unit.get("enabled", True):
                    from essunit.setpointkeeper import _normalize_device_type
                    active_keys.add(
                        f"{unit.get('unit_id')}:"
                        f"{_normalize_device_type(unit.get('device_type'))}")
            retire_keepers(active_keys)
        except Exception as e:
            self.logger.log.debug(f"keeper retirement check failed: {e}")
        self.run_markets()

    def run_markets(self):
        self.items = self.update_items()
        self.seuss_web.set_item_list(self.items)
        # Shadow tariff (comparison only, e.g. spot next to an active
        # zone tariff): load the configured shadow market in parallel
        # and hand it to the web layer for the chart ghost bars. Never
        # touches the control item list above; a failed load keeps
        # the previous shadow data (or none).
        shadow_items = self._load_shadow_items()
        if shadow_items is not None:
            self.seuss_web.set_shadow_item_list(shadow_items)
        self._backfill_shadow_costs()
        self.run_essunit()

    def _backfill_shadow_costs(self):
        """One-time backfill of missing past shadow-cost days.

        The shadow cost accounting only runs while the shadow feed
        is active, so statistics for earlier days have no shadow
        counterpart. For an Awattar shadow (history API returns a
        year of hourly prices in one request) compute each missing
        day as grid_wh_day * daily-average shadow price (full fee
        chain, like live Items) and WRITE it into
        energy_costs_shadow_by_day -- from then on month/year
        comparisons cover the full range. Daily-average based: an
        honest estimate from daily totals (per-hour grid imports of
        past days are not stored), labelled as such in the UI
        titles. Runs once per process/config change; failures retry
        at the next market run."""
        if getattr(self, "_shadow_backfill_done", False):
            return
        name = str(getattr(self.config, "shadow_market", "") or "").strip()
        if not name:
            return
        if name.lower() != "awattar":
            # Only Awattar ships a usable history endpoint here;
            # other shadows simply start accruing from activation.
            self._shadow_backfill_done = True
            return
        try:
            pc = self.power_consumption_manager.get_instance()
            if pc is None:
                return  # instance appears with the first essunit run
            from datetime import date as _date
            today_iso = _date.today().isoformat()
            shadow_by_day = pc.energy_costs_shadow_by_day
            grid_by_day = pc.grid_wh_by_day or {}
            missing = sorted(
                iso for iso in grid_by_day
                if isinstance(iso, str) and iso < today_iso
                and iso not in shadow_by_day)
            if not missing:
                self._shadow_backfill_done = True
                return
            info = self.config.get_market_info(name)
            if not info:
                self._shadow_backfill_done = True
                return
            loader = GenericLoaderFactory.create_loader("spotmarket", info)
            if loader is None or not hasattr(
                    loader, "load_history_daily_averages"):
                self._shadow_backfill_done = True
                return
            averages = loader.load_history_daily_averages(
                _date.fromisoformat(missing[0]),
                _date.fromisoformat(missing[-1]))
            if not averages:
                return  # retry at the next market run
            written = 0
            for iso in missing:
                avg_ct = averages.get(iso)
                if avg_ct is None:
                    continue
                shadow_by_day[iso] = round(
                    (grid_by_day.get(iso) or 0) / 1000.0 * float(avg_ct), 4)
                written += 1
            if written:
                pc.save_data()
                self.statsmanager.save_data(force=True)
                self.logger.log.info(
                    f"Shadow cost backfill: wrote {written} day(s) "
                    f"({missing[0]}..{missing[-1]}) from Awattar history.")
            self._shadow_backfill_done = True
        except Exception as e:
            self.logger.log.warning(
                f"Shadow cost backfill failed: {e}")

    def _load_shadow_items(self):
        """Load the configured shadow market (config.shadow_market =
        a markets[] entry name; empty = off) through the ORIGINAL
        market machinery: a persistent second Itemlist instance run
        via perform_update(primary_override=name) -- same refresh
        triggers, backup-item retention and hourly collapse as the
        active tariff, just no failback (shadow mode). Returns the
        shadow item list, or None when off / never loaded. A failed
        cycle keeps the previous shadow data (perform_update backup
        semantics) and the next market run retries -- exactly like
        the primary feed."""
        name = str(getattr(self.config, "shadow_market", "") or "").strip()
        if not name:
            return None
        try:
            if not self.config.get_market_info(name):
                self.logger.log.warning(
                    f"Shadow market '{name}' not found in markets -- "
                    f"shadow tariff off.")
                return None
            if getattr(self, "_shadow_itemlist", None) is None:
                self._shadow_itemlist = Itemlist.create_item_list([])
            items = self._shadow_itemlist.perform_update(
                self._shadow_itemlist, primary_override=name)
            self._shadow_itemlist = items
            if not items.get_current_list():
                return None
            return items
        except Exception as e:
            self.logger.log.warning(
                f"Shadow market '{name}' load failed: {e}")
            return None

    def run_essunit(self):
        essunit = self.initialize_essunit()
        if essunit is not None:
            # Remember the latest instance for the web-side manual
            # feed-in control (the slider bridges through it into the
            # process-wide SetpointKeeper singleton).
            self._latest_essunit = essunit

            unit_config = essunit.get_config()
            active_soc_limit = essunit.get_active_soc_limit()
            soc = essunit.get_soc()

            # Persist battery capacity in Wh into the StatsManager so
            # the web layer (stats page in particular) can read it
            # without holding a reference to the essunit. Victron
            # reports capacity in Ah; get_battery_full_wh() converts
            # using the configured pack voltage. Best-effort -- if the
            # essunit can't deliver values right now (D-Bus timeout
            # etc.) we just skip this update.
            try:
                full_wh = essunit.get_battery_full_wh() or 0
                if full_wh > 0:
                    # Persist to disk (save_data=True): the stats handler
                    # creates a fresh StatsManager() on every page load,
                    # which calls load_data() and overwrites the class-
                    # level dict with whatever's on disk. RAM-only writes
                    # with save_data=False would be wiped out before the
                    # web layer ever sees them, leaving cycles=0 forever.
                    self.statsmanager.set_status_data(
                        "ess_unit", "battery_full_wh", round(float(full_wh), 1),
                    )
            except Exception as e:
                self.logger.log.debug(f"battery_full_wh persist skipped: {e}")

            delay_active_soc_limit = self.config.config_data.get("delay_grid_charging_below_active_soc_limit", False)
            self.logger.log.debug(f"Active Soc Limit: {active_soc_limit} Soc: {soc}")

            # soc is None (D-Bus hiccup) must SKIP the delay branch:
            # the old 0-default made t_soc = None reach
            # `t_soc < active_soc_limit` -> TypeError, aborting the
            # whole evaluation cycle (audit 2026-12-30).
            if (delay_active_soc_limit and soc is not None
                    and soc < (active_soc_limit if active_soc_limit is not None else 0)):
                check_limit = self.statsmanager.get_data("ess_unit", "soc_limit")
                if check_limit is None:
                    self.statsmanager.set_status_data("ess_unit", "soc_limit", active_soc_limit, save_data=False)
                    self.logger.log.info(f"Save Active Soc Limit Status: {active_soc_limit}")

                self.statsmanager.set_status_data("ess_unit", "soc_delay", 1)
                t_soc = soc #(soc // 5) * 5
                if t_soc < active_soc_limit:
                    self._apply_active_soc_limit(essunit, t_soc)

            else:
                check_limit = self.statsmanager.get_data("ess_unit", "soc_limit")

                if check_limit is not None:
                    if soc and active_soc_limit:
                        if soc > active_soc_limit:
                            t_soc = soc # (soc // 5) * 5
                            if t_soc < check_limit:
                                self._apply_active_soc_limit(essunit, t_soc)

                        if active_soc_limit > check_limit:
                            self.statsmanager.set_status_data("ess_unit", "soc_limit", active_soc_limit)
                            self.logger.log.info(f"Update Active Soc Limit Status: {active_soc_limit}")

                        if abs(soc - check_limit) <= 1:
                                # Reset to the stored value and end the delay
                                self._apply_active_soc_limit(essunit, check_limit)
                                self.statsmanager.remove_data("ess_unit", "date_soc_limit", save_data=False)
                                self.statsmanager.remove_data("ess_unit", "soc_limit", save_data=False)
                                self.statsmanager.set_status_data("ess_unit", "soc_delay", 0)

            self.power_consumption_manager.update_instance(unit_config)
            power_consumption_instance = self.power_consumption_manager.get_instance()
            if power_consumption_instance:
                if self.ws_server:
                    power_consumption_instance.set_ws_server(self.ws_server)
                power_consumption_instance.set_current_price(self.items.get_current_price(True))
                # Shadow-tariff price feed for the parallel cost
                # accounting (comparison only; None keeps last known).
                try:
                    _shadow = getattr(self, "_shadow_itemlist", None)
                    if _shadow is not None:
                        power_consumption_instance.set_shadow_current_price(
                            _shadow.get_current_price(True))
                    # Today's full hourly price curves (both tariffs)
                    # for the retroactive today-so-far shadow cost.
                    _act_today, _, _, _ = Itemlist.get_price_hour_lists(
                        self.items.get_current_list())
                    _sh_today = {}
                    if _shadow is not None:
                        _sh_today, _, _, _ = Itemlist.get_price_hour_lists(
                            _shadow.get_current_list())
                    power_consumption_instance.set_hourly_prices_today(
                        _act_today or None, _sh_today or None)
                except Exception:
                    pass
                # One-time shadow history backfill (flag-guarded;
                # also retried here because at the first run_markets
                # the power-consumption instance may not exist yet).
                self._backfill_shadow_costs()

            # if essunit is not None:
            #    essunit.get_data()
            inverter_sum_today_wh = self.process_solar_data(essunit)
            self.process_solar_forecast(inverter_sum_today_wh)
            if self.items.get_item_count() > 0:
                self.evaluate_conditions_and_control_charging_discharging(essunit)
            else:
                self.handle_no_data(essunit)

            next_minute = (self.current_time.minute // self.interval_minutes + 1) * self.interval_minutes
            if next_minute >= 60:
                next_hour = self.current_time.replace(second=0, microsecond=0, minute=0) + timedelta(hours=1)
            else:
                next_hour = self.current_time.replace(second=0, microsecond=0, minute=next_minute)
            next_run_time = next_hour
            self.logger.log.info(f"Next {essunit.get_name()} check at {next_run_time.strftime('%H:%M')}")
            return

        self.power_consumption_manager.stop_instance()
        self.logger.log.info("No enabled essunit found.")

    def run_svs(self):
        self.load_configuration()
        self.initialize_logging()
        self.config.observer.add_observer("seuss", self)
        lasttime_minute = None  # stays None so the first run fires immediately
        # Hour latch for the market refresh (audit 2026-12-30): the old
        # `minute == 0 and second == 5` test relied on hitting a
        # 1-second window every hour -- one slow cycle (MQTT/D-Bus
        # timeouts are seconds long) stepped over it and left the
        # prices stale for a full hour. The latch fires on the FIRST
        # loop iteration of each hour and retries while the item list
        # is empty.
        last_markets_hour = None

        try:
            while True:
                # Per-iteration safety net: any unhandled exception inside
                # run_markets/run_essunit/perform_test_run (e.g. a network
                # timeout that wasn't caught at the provider level) must
                # NOT kill this thread. The thread IS the main eval loop;
                # if it dies, SEUSS goes silent until the next process
                # restart. Observed 2026-06-12: ENTSO-E ReadTimeout
                # escaped entsoe.load_data, killed run_svs, no prices
                # updated for hours until kill -9 + auto-restart.
                try:
                    self.current_time = datetime.now()

                    # Queued config change from the editor: apply it in
                    # THIS thread, never in the save Timer thread.
                    if self._config_update_pending is not None:
                        pending = self._config_update_pending
                        self._config_update_pending = None
                        self._process_config_update(pending)

                    if ((self.current_time.minute == 0
                          and self.current_time.strftime("%Y%m%d%H") != last_markets_hour)
                            or self.items.get_item_count() == 0):
                        self.run_markets()
                        if self.items and self.items.get_item_count() > 0:
                            last_markets_hour = self.current_time.strftime("%Y%m%d%H")
                        if self.items:
                            next_hour = self.current_time.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                            self.logger.log.info(f"Next price check at {next_hour.strftime('%H:%M')}")
                            self.logger.log.info(
                                f"Current Spotmarket: {self.items.current_market_name}, failback: {self.items.failback_market_name}"
                            )

                    if self.current_time.minute % self.interval_minutes == 0 and self.current_time.minute != 0 and self.current_time.minute != lasttime_minute:
                        lasttime_minute = self.current_time.minute

                        count = self.items.get_item_count()
                        self.logger.log.debug(f"Item count: {count}")
                        self.logger.log.debug(f"Current hour: {self.current_time.hour}")
                        if (self.config.use_second_day and count < 25) and 13 <= self.current_time.hour < 15:
                            self.run_markets()
                        else:
                            self.run_essunit()

                        if self.items:
                            next_hour = self.current_time.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                            self.logger.log.info(f"Next price check at {next_hour.strftime('%H:%M')}")
                            self.logger.log.info(
                                f"Current Spotmarket: {self.items.current_market_name}, failback: {self.items.failback_market_name}"
                            )

                    self.perform_test_run()
                    self.handle_no_data_sleep()
                except KeyboardInterrupt:
                    raise  # Let the outer handler do graceful_exit
                except Exception as iter_exc:
                    self.logger.log.exception(
                        f"Unhandled error in run_svs iteration: {iter_exc}. "
                        f"Continuing -- next iteration will retry."
                    )

                self.current_time = datetime.now()
                sleep_time = 1 - (self.current_time.microsecond / 1_000_000)
                time.sleep(sleep_time)

        except KeyboardInterrupt:
            self.graceful_exit(signal.SIGINT, None)

    def load_configuration(self):
        self.config.load_config()

    def initialize_logging(self):
        self.logger.log.info(f"SEUSS v{version.__version__} started...")
        self.logger.log.info(f"{self.config.config_data}")

    def update_items(self):
        return self.items.perform_update(self.items)

    def initialize_essunit(self):
        if self.config.essunit is None:
            self.logger.log.warning(f"essunit is None. Try to reload config")
            self.config.load_config()

        return GenericLoaderFactory.create_loader("essunit", self.config.essunit)

    def process_solar_data(self, essunit):
        inverter_sum_today_wh = 0.0
        if essunit is not None:
            inverter_sum_today_wh = self.collect_meters_and_inverter_sum(essunit)

        return inverter_sum_today_wh

    def collect_meters_and_inverter_sum(self, essunit):
        """
        Walks the configured grid meters (for logging + the
        forward_hourly stats update) and the configured PV inverters
        (to sum their forward-counter Wh for today).

        Two outputs are produced:

        * `inverter_sum_today_wh` -- the sum of inverter forward
          counters since 00:00, returned to the caller. Used downstream
          ONLY for the "solar hour performance" log line in
          process_solar_forecast (observed-vs-forecast ratio for ops
          visibility). NOT pushed to solardata anymore -- it has been
          observed to drift ~25% from reality (e.g. 26500 Wh inverter
          sum vs ~21000 Wh actual yield), so feeding it into the
          adjustment-factor learning loop poisoned that loop.

        * `pv_measured_today_wh` -- the authoritative measured yield,
          read from PowerConsumption.daily_pv_wh (GX-bus integrated
          PV power, matches Victron VRM and the home-page "PV today"
          tile). This is what gets pushed to solardata for downstream
          consumers (openmeteo learning loop, conditions abort logic,
          stats page).
        """
        gridmeters = essunit.get_grid_meters()
        inverters = essunit.get_solar_energy()
        inverter_sum_today_wh = 0.0

        for key_outer, value_outer in gridmeters.gridmeters.items():
            customname = gridmeters.get_value(key_outer, 'CustomName')
            productname = gridmeters.get_value(key_outer, 'ProductName')
            forward = gridmeters.get_forward_kwh(key_outer)
            forward_hourly = gridmeters.get_hourly_kwh(key_outer)
            self.logger.log.debug(f"Found Gridmeter:  {productname} {customname}.")
            self.logger.log.info(
                f"{productname} {customname} today:  {round(forward, 2)} Wh, average hour: {round(forward_hourly, 2)} Wh")

            for key_inner, value_inner in value_outer.items():
                self.logger.log.debug(f"  {key_inner}: {json.loads(value_inner)['value']}")

        total_forward_hourly_list = self.statsmanager.get_data("powerconsumption","hourly_watt_average")
        total_forward_hourly = total_forward_hourly_list[0] if total_forward_hourly_list else 0.0
        manager_instance = self.power_consumption_manager.get_instance()
        pv_measured_today_wh = 0.0
        if manager_instance:
            value = manager_instance.get_hourly_average()
            consumption = manager_instance.get_daily_wh()
            pv_measured_today_wh = float(manager_instance.get_daily_pv_wh() or 0.0)
            if value > 0.0:
                total_forward_hourly = (total_forward_hourly + value) / 2
            self.logger.log.info(
                f"Consumption today: {round(consumption, 2):.2f} Wh, forecast today: {total_forward_hourly * 24:.2f} Wh average hour: {round(total_forward_hourly, 2):.2f} Wh")

            self.statsmanager.update_percent_status_data('gridmeters', 'forward_hourly', total_forward_hourly)

        for key_outer, value_outer in inverters.inverters.items():
            customname = inverters.get_value(key_outer, 'CustomName')
            productname = inverters.get_value(key_outer, 'ProductName')
            forward = inverters.get_forward_kwh(key_outer)
            inverter_sum_today_wh += float(forward)
            self.logger.log.debug(f"Found PV Inverter:  {productname} {customname}.")
            self.logger.log.info(f"{productname} {customname} yield today:  {round(forward, 2)} Wh.")

            for key_inner, value_inner in value_outer.items():
                self.logger.log.debug(f"  {key_inner}: {json.loads(value_inner)['value']}")

        self.logger.log.info(
            f"All Inverters yield today (forward-counter sum):  {round(inverter_sum_today_wh, 2)} Wh, "
            f"authoritative PV measured today (GX-bus): {round(pv_measured_today_wh, 2)} Wh.")

        # Authoritative override: the inverter forward-counter is
        # robust against SEUSS being offline (the inverter keeps
        # counting on its own). The GX-bus integration we run in
        # PowerConsumption can only count PV power it actually saw
        # tick-by-tick, so any restart, network hiccup, or process
        # downtime leaves a gap. If the forward-counter sum is higher
        # than the integrated value, the gap exists -- adopt the
        # counter value as the authoritative "PV today" so the stats
        # page, pv_wh_by_day, and the openmeteo learning loop see
        # the real yield. We only adjust UPWARD; if the counter is
        # somehow lower (forward_start race condition, counter reset)
        # we keep the integrated value to avoid going backwards.
        if (inverter_sum_today_wh > 0
                and inverter_sum_today_wh > pv_measured_today_wh):
            gap = inverter_sum_today_wh - pv_measured_today_wh
            self.logger.log.info(
                f"PV gap detected: integrator {pv_measured_today_wh:.0f} Wh "
                f"vs forward-counter {inverter_sum_today_wh:.0f} Wh "
                f"(+{gap:.0f} Wh). Adopting counter value."
            )
            try:
                if manager_instance and hasattr(manager_instance, "set_daily_pv_wh"):
                    manager_instance.set_daily_pv_wh(inverter_sum_today_wh)
                pv_measured_today_wh = inverter_sum_today_wh
            except Exception as e:
                self.logger.log.warning(
                    f"Couldn't apply forward-counter override: {e}"
                )

        # Push the authoritative value to solardata, NOT the inverter
        # forward-counter sum -- see method docstring for why.
        self.solardata.update_pv_measured_today_wh(round(pv_measured_today_wh, 2))
        # Also hand the counter sum over so the forecast learning loop
        # can cross-check both chains and skip learning while they
        # disagree (broken measurement basis, e.g. WLAN outage).
        self.solardata.update_inverter_sum_today_wh(round(inverter_sum_today_wh, 2))
        # PV-feed health for the learning veto: timestamps are USELESS
        # here -- with the DTU down the GX keeps publishing PV topics
        # with value 0, so messages never go stale. The reliable signal
        # is the balance reconstruction itself: once it has accumulated
        # a meaningful amount today, the feed is demonstrably blind and
        # the adjustment-factor learning must stay paused (measured PV
        # is structurally too low).
        try:
            est_today = float(getattr(manager_instance, "daily_pv_estimated_wh", 0) or 0)
            self.solardata.update_pv_feed_stale(est_today > 100)
        except Exception:
            pass
        return inverter_sum_today_wh

    def process_solar_forecast(self, inverter_sum_today_wh):
        forecast_provider = SolarForecastManager()
        # Now returns a dictionary
        forecast_results = forecast_provider.forecast(self.solardata)

        adj = self.statsmanager.get_data('solar', 'adjustment_factor') or [1.0]
        adj_factor = adj[0]
        efficiency_display = round(adj_factor * 100, 2)

        # Calculate expected yield from 00:00 until the end of the current hour
        # We apply the adjustment_factor to the raw forecast
        expected_until_now = (forecast_results["past_today"] + forecast_results["current_hour"]) * adj_factor

        if expected_until_now > 0.0:
            # Ops-visibility log: how does the inverter forward-counter
            # sum compare to the adjusted forecast for the same window?
            # We deliberately use the inverter sum here (not the
            # authoritative pv_measured_today_wh) because this metric
            # is meant to surface inverter-vs-model drift -- the same
            # drift that motivated switching the learning loop OFF the
            # inverter sum.
            solar_performance = round((inverter_sum_today_wh / expected_until_now) * 100, 2)

            self.logger.log.info(f"Solar hour performance (inverter sum vs adjusted forecast): {solar_performance}%.")
            self.logger.log.info(f"Current System Efficiency (Adj-Factor): {efficiency_display}%")
        else:
            self.logger.log.info(f"Solar forecast until now is zero. Current Adj-Factor: {efficiency_display}%")

    def evaluate_conditions_and_control_charging_discharging(self, essunit):
        # Previously this method was completely skipped when an essunit
        # was in observation mode -- which meant no condition evaluation
        # at all, and the user couldn't see WHAT SEUSS would do. We now
        # always run the evaluation, and let the _apply_* wrappers (in
        # control_charging / control_discharging / control_switching)
        # decide whether to actually touch the hardware. Lines prefixed
        # with [OBSERVATION] mark the points where a real run would
        # have changed state.
        condition_charging_result = ConditionResult()
        condition_discharging_result = ConditionResult()
        condition_switching_result = ConditionResult()
        conditions_instance = Conditions(self.items, essunit, self.solardata)
        conditions_instance.info()
        conditions_instance.evaluate_conditions(condition_charging_result, "charging")
        conditions_instance.evaluate_conditions(condition_discharging_result, "discharging")
        conditions_instance.evaluate_conditions(condition_switching_result, "switching")

        # Effective reserve boundary (soft while the monthly bonus is
        # reachable, else hard; folded with Venus minimum). Everything
        # above it may serve the house from the pack; at/below it the
        # gate closes so the grid covers the house and the boundary
        # is held. Used by _apply_demand_control / _apply_discharge.
        self._reserve_boundary_pct = conditions_instance._reserve_boundary_percent()
        # Active charge block = cheap hours of the current tariff.
        # During those hours the GRID serves the house and charges the
        # pack; the house-supply gate must not drain the pack against
        # the cheap tariff (PV surplus still charges it via the 0 W
        # HOLD setpoint). Peak-shaving demand overrides this in
        # _apply_demand_control / _apply_discharge.
        self._in_charge_block = any(
            blk.is_active_now()
            for blk in getattr(conditions_instance, "_charge_blocks", []))

        # Grid demand limiter first: its shaving/gate verdict feeds
        # the discharge gate applied in _apply_discharge below.
        self._apply_demand_control(essunit)

        self.control_charging(essunit, condition_charging_result)
        self.control_discharging(essunit, condition_discharging_result)
        self.control_switching(condition_switching_result, essunit=essunit)

        # Manual grid overlay guard refresh: an active slider state
        # (feed-in OR the grid-neutral hold) must survive the floors --
        # re-checked here each cycle (the slider command itself is
        # guarded at set time). The price floor applies to a feed-in
        # only; the SOC floor to both.
        try:
            if hasattr(essunit, "get_manual_feedin"):
                active, manual_w = essunit.get_manual_feedin()
                if active:
                    allowed, reason = self._manual_feedin_guard(
                        feedin=float(manual_w or 0.0) > 0)
                    if not allowed and hasattr(essunit, "update_manual_guard"):
                        essunit.update_manual_guard(allowed, reason)
        except Exception as e:
            self.logger.log.debug(
                f"manual overlay guard refresh failed: {e}")

        # Expose the current decision + battery state to the web layer
        # (/api/battery for external consumers like the thermostat).
        self._publish_ess_state(
            essunit, condition_charging_result, condition_discharging_result,
            conditions_instance,
        )

        self.items.log_items()
        self.no_data[0] = 0

    def _manual_feedin_guard(self, feedin=True):
        """
        (allowed, reason) for the manual grid overlay -- ONE guard
        truth for the slider command AND the per-cycle re-check:
          * feed-in only: price <= 0 -> feeding would PAY to export
          * always: SOC <= feedin_min_soc_percent -> the pack keeps
            its reserve (also true for the grid-neutral hold: the
            pack must serve the loads while the setpoint is 0)
        """
        try:
            price = self.items.get_current_price(True)
            if feedin:
                if price is None:
                    return False, "no price data"
                try:
                    price = float(price)
                except (TypeError, ValueError):
                    return False, "no valid price data"
                if price <= 0.0:
                    return False, f"price {price:g} ct <= 0 (feeding would pay)"
            essunit = self._latest_essunit
            if essunit is not None:
                soc = essunit.get_soc()
                if soc is not None:
                    try:
                        floor = float(getattr(
                            self.config, "feedin_min_soc_percent", 25.0))
                    except (TypeError, ValueError):
                        floor = 25.0
                    if float(soc) <= floor:
                        return False, (
                            f"SOC {float(soc):g}% <= feed-in floor "
                            f"{floor:g}%")
            return True, ""
        except Exception as e:
            return False, f"guard check failed: {e}"

    def _live_grid_demand_status(self):
        """Fresh GridDemandTracker status for the web layer (runs in
        the bottle thread): running-quarter average/elapsed and the
        month peak as measured right now by the MQTT feed thread --
        unlike the ess-state snapshot, which only refreshes per
        5-minute evaluation cycle."""
        pc = self.power_consumption_manager.get_instance()
        tracker = getattr(pc, "grid_demand", None)
        if tracker is None:
            return None
        return tracker.get_status()

    def _live_battery_status(self):
        """Fresh battery flow (W) and SOC (%) for the web layer (runs
        in the bottle thread): the MQTT thread refreshes
        P_DC_consumption_Battery and soc ~1/s, so /api/battery can
        serve them per request instead of the 5-minute cycle snapshot
        (frozen -179 W display, user 2026-12-30)."""
        pc = self.power_consumption_manager.get_instance()
        if pc is None:
            return None
        out = {}
        flow = getattr(pc, "P_DC_consumption_Battery", None)
        if flow is None:
            flow = getattr(pc, "last_battery_value", None)
        if flow is not None:
            try:
                flow = round(float(flow), 0)
                out["battery_flow_w"] = flow
                # State from the SAME live flow: the cycle snapshot's
                # state can contradict it for up to 5 minutes at a
                # direction change (both Charge and Discharge showed
                # "active (137 W)", user 2026-12-30). The flow
                # dominates whenever it is decisive (>50 W); otherwise
                # the cycle's decision state stays untouched.
                if flow > 50:
                    out["state"] = "charging"
                elif flow < -50:
                    out["state"] = "discharging"
            except (TypeError, ValueError):
                pass
        soc = getattr(pc, "soc", None)
        if soc is not None:
            try:
                out["soc_percent"] = round(float(soc), 1)
            except (TypeError, ValueError):
                pass
        return out or None

    def _set_manual_feedin(self, watts):
        """
        Web-slider callback (runs in the bottle thread): clamp to the
        configured ceiling, run the guards, then command the keeper.
        Slider protocol: -1 = deactivated, 0 = grid-neutral hold,
        > 0 = feed-in. Returns a JSON-ready status dict for the UI.
        """
        essunit = self._latest_essunit
        if essunit is None or not hasattr(essunit, "set_manual_feedin"):
            return {"status": "error", "message": "no ESS unit available"}
        try:
            watts = float(watts)
        except (TypeError, ValueError):
            return {"status": "error", "message": "invalid watts value"}
        if watts < 0.0:
            # Deactivate: always allowed (release, needs no guard).
            if not essunit.set_manual_feedin(-1.0):
                return {"status": "error",
                        "message": "manual grid overlay needs the "
                                   "hub4 setpoint path"}
            return {"status": "ok", "watts": -1.0}
        try:
            max_w = float(getattr(self.config, "feedin_max_w", 5000.0))
        except (TypeError, ValueError):
            max_w = 5000.0
        if max_w > 0 and watts > max_w:
            watts = max_w
        allowed, reason = self._manual_feedin_guard(feedin=watts > 0)
        if not allowed:
            return {"status": "refused", "message": reason, "watts": -1.0}
        if not essunit.set_manual_feedin(watts):
            return {"status": "error",
                    "message": "manual grid overlay needs the hub4 "
                               "setpoint path"}
        return {"status": "ok", "watts": watts}

    def _publish_ess_state(self, essunit, charge_result, discharge_result,
                           conditions_instance=None):
        """
        RAM-only state for the web layer -- deliberately NOT persisted
        via the StatsManager, so the thermostat endpoint costs zero
        disk writes (same SD-wear reasoning as the register topic).
        """
        # Manual grid overlay (UI slider) state. It OUTRANKS the
        # automatic modes in the keeper, so a "charging" decision must
        # not be reported as charging while the overlay owns the
        # setpoint -- the chart's observed truth would otherwise paint
        # an hour green that never charged. mode "off" (deactivated),
        # "neutral" (holding 0 W) or "feedin" (exporting the wattage).
        manual_feedin = None
        overlay_active = False
        if essunit is not None and hasattr(essunit, "get_manual_feedin"):
            try:
                active, mw = essunit.get_manual_feedin()
                mw = float(mw or 0.0)
                overlay_active = bool(active)
                manual_feedin = {
                    "active": bool(active),
                    "watts": round(mw, 1),
                    "mode": ("off" if not active
                             else "feedin" if mw > 0 else "neutral"),
                }
            except Exception:
                manual_feedin = None

        state = "idle"
        if charge_result.execute and not overlay_active:
            state = "charging"
        elif discharge_result.execute:
            state = "discharging"

        # Actual battery power flow (Victron convention: positive =
        # charging, negative = discharging), read from the live MQTT
        # integration. Under the tariff-aware HOLD the pack physically
        # charges (PV surplus, cheap hours above the grid-charge
        # target) or discharges (house supply, expensive hours above
        # the reserve boundary) while the economic conditions
        # legitimately read idle -- both the home page and external
        # consumers (thermostat "Akku" line) showed a lying "idle"
        # then (user report 2026-12-30). Mirror the real direction
        # into the reported state (>50 W = charging, < -50 W =
        # discharging), and expose the raw flow as battery_flow_w.
        battery_flow_w = None
        try:
            _pc_flow = self.power_consumption_manager.get_instance()
            if _pc_flow is not None:
                battery_flow_w = round(
                    float(_pc_flow.last_battery_value or 0.0), 0)
        except Exception:
            battery_flow_w = None
        if (state == "idle" and battery_flow_w is not None
                and not overlay_active):
            if battery_flow_w > 50:
                state = "charging"
            elif battery_flow_w < -50:
                state = "discharging"

        economic = None
        if conditions_instance is not None and \
                hasattr(conditions_instance, "get_economic_info"):
            try:
                economic = conditions_instance.get_economic_info()
            except Exception:
                economic = None

        # Per-quarter buy/skip projection for the chart's FUTURE
        # hours. The live marginal above is only valid for the
        # CURRENT quarter -- painted day-wide it vetoes every hour
        # when the pack covers the horizon now ("all olive",
        # 2026-10-05). RAM-only, same as the rest of the state.
        economic_projection = None
        if conditions_instance is not None and \
                hasattr(conditions_instance, "get_economic_projection"):
            try:
                economic_projection = \
                    conditions_instance.get_economic_projection()
            except Exception:
                economic_projection = None

        # Grid tariff (demand charge) control state: config values plus
        # the shaving flag the keeper is actually running with (the SOC
        # floor was folded in this cycle). The measured quarter average /
        # monthly peak are added by the keeper's demand tracker.
        grid_demand = None
        if getattr(self.config, "grid_tariff_enabled", False):
            shaving = False
            shaving_cap = 0.0
            charge_cap = 0.0
            try:
                if essunit is not None and \
                        hasattr(essunit, "get_demand_control"):
                    dc = essunit.get_demand_control()
                    if len(dc) > 1:
                        charge_cap = dc[1]
                    if len(dc) > 2:
                        shaving = dc[2]
                    if len(dc) > 3:
                        shaving_cap = dc[3]
            except Exception:
                shaving = False
                shaving_cap = 0.0
                charge_cap = 0.0
            try:
                _hard_state = float(getattr(
                    self.config, "grid_demand_peak_limit_w", 0.0) or 0.0)
                _cap_state = float(shaving_cap or 0.0)
            except (TypeError, ValueError):
                _hard_state, _cap_state = 0.0, 0.0
            _effective_cap = (
                _cap_state if 0 < _cap_state < _hard_state else _hard_state)
            grid_demand = {
                "enabled": True,
                "hard_limit_w": getattr(
                    self.config, "grid_demand_peak_limit_w", 0.0),
                # EFFECTIVE charge cap the keeper runs with (0 =
                # bonus already lost / not configured -> charging
                # may use up to the hard limit), not the raw config
                # soft target.
                "charge_target_w": charge_cap,
                "shaving": bool(shaving),
                "shaving_cap_w": _effective_cap,
                "soft_shaving": bool(
                    shaving and 0 < _cap_state < _hard_state),
                "gate_open": bool(
                    getattr(self, "_demand_gate_open", False)),
            }
            # Measured demand (running quarter average, monthly peak)
            # from the powerconsumption tracker.
            try:
                pc = self.power_consumption_manager.get_instance()
                tracker = getattr(pc, "grid_demand", None)
                if tracker is not None:
                    grid_demand.update(tracker.get_status())
            except Exception:
                pass

        # Rolling realtime loss/efficiency (integrated energy over
        # 15/60 min windows; None until enough data accumulated).
        _roll15 = {}
        _roll60 = {}
        try:
            _pc = self.power_consumption_manager.get_instance()
            if _pc is not None and hasattr(
                    _pc, "get_rolling_loss_efficiency"):
                _roll15 = _pc.get_rolling_loss_efficiency(15) or {}
                _roll60 = _pc.get_rolling_loss_efficiency(60) or {}
        except Exception:
            _roll15, _roll60 = {}, {}

        payload = {
            "state": state,
            # The economic BUY decision, independent of the flow-
            # mirroring "state" (see /api/prices charging_now).
            "charging_decision": bool(
                charge_result.execute and not overlay_active),
            "battery_flow_w": battery_flow_w,
            "charge_condition": charge_result.condition,
            "discharge_condition": discharge_result.condition,
            "soc_percent": essunit.get_soc() if essunit is not None else None,
            "soc_wh": (essunit.get_battery_current_wh()
                       if essunit is not None else None),
            "capacity_wh": (essunit.get_battery_full_wh()
                            if essunit is not None else None),
            "min_soc_percent": (essunit.get_battery_minimum_soc_limit()
                                if essunit is not None else None),
            # Kept for API compatibility; the backend selection was
            # removed (firmware decides hub4 vs classic per cycle).
            "control_backend": "classic",
            "max_discharge_power_register": (
                essunit.get_max_discharge_power_register()
                if essunit is not None and hasattr(
                    essunit, "get_max_discharge_power_register")
                else None),
            "max_discharge_power_config": (
                essunit.get_max_discharge_power_config()
                if essunit is not None and hasattr(
                    essunit, "get_max_discharge_power_config")
                else None),
            "charging_strategy": getattr(self.config, "charging_strategy", "cap"),
            "current_price": self.items.get_current_price(True),
            "economic": economic,
            "economic_projection": economic_projection,
            "consumption_reference": (
                conditions_instance.get_consumption_reference()
                if conditions_instance is not None and
                hasattr(conditions_instance, "get_consumption_reference")
                else None),
            "manual_feedin": manual_feedin,
            "grid_demand": grid_demand,
            "system_name": (
                essunit.get_system_name()
                if essunit is not None and hasattr(
                    essunit, "get_system_name") else None),
            "ess_unit_id": (
                getattr(essunit, "unit_id", None)
                if essunit is not None else None),
            "observation_only": bool(
                self._is_observation_mode(essunit))
            if essunit is not None else False,
            "loss_15m_w": _roll15.get("loss_w"),
            "efficiency_15m_pct": _roll15.get("efficiency_pct"),
            "loss_60m_w": _roll60.get("loss_w"),
            "efficiency_60m_pct": _roll60.get("efficiency_pct"),
            "imbalance_15m_wh": _roll15.get("imbalance_wh"),
            "timestamp": TimeUtilities.get_now().isoformat(),
        }
        try:
            if self.seuss_web is not None and \
                    hasattr(self.seuss_web, "set_ess_state"):
                self.seuss_web.set_ess_state(payload)
        except Exception as e:
            self.logger.log.warning(f"Publishing ESS state to web failed: {e}")

    def control_switching(self, condition_switching_result, essunit=None):
        # Per-IP switching: when at least one configured smart switch
        # has per-IP overrides (lowest_prices_per_ip / block_minutes_per_ip),
        # we delegate the on/off decision to the manager's per-IP
        # evaluator instead of toggling all switches in lockstep.
        # The legacy bulk path (turn_on_all / turn_off_all) is kept for
        # configurations without any per-IP overrides, so existing setups
        # behave exactly as before.
        if self._smart_switches_have_per_ip_overrides():
            charging_count = getattr(
                self.config, "number_of_lowest_prices_for_charging", 0
            ) or 0
            self.smartswitches.evaluate_per_ip(self.items, charging_count)
            return

        if condition_switching_result.execute:
            self.logger.log.info(
                f"Condition {condition_switching_result.condition} result: {condition_switching_result.execute}, switching mode is turned on."
            )
            self._apply_smartswitches(turn_on=True, essunit=essunit)

        elif condition_switching_result.condition:
            self.logger.log.info(
                f"{condition_switching_result.condition}, switching mode is turned off."
            )
            self._apply_smartswitches(turn_on=False, essunit=essunit)

        else:
            self.logger.log.info("Since none of the switching conditions are true, switching mode is turned off.")
            self._apply_smartswitches(turn_on=False, essunit=essunit)

    def _smart_switches_have_per_ip_overrides(self):
        """Return True iff any configured smart switch has a non-empty
        lowest_prices_per_ip or block_minutes_per_ip setting."""
        for entry in self.config.config_data.get("smart_switches", []):
            if not entry.get("enabled", True):
                continue
            if (str(entry.get("lowest_prices_per_ip") or "").strip()
                    or str(entry.get("block_minutes_per_ip") or "").strip()):
                return True
        return False

    def control_charging(self, essunit, condition_charging_result):
        if condition_charging_result.execute and essunit is not None:
            self.logger.log.info(
                f"Condition {condition_charging_result.condition} result: {condition_charging_result.execute}, charging is turned on.")
            self._apply_charge(essunit, "on")
            self._apply_smartswitches(turn_on=True, essunit=essunit)

            initial_data = self.statsmanager.get_data('energy', "initial_charge_state_wh")
            if not initial_data:
                self.statsmanager.set_status_data('energy', "initial_charge_state_wh", (essunit.get_battery_current_wh(), TimeUtilities.get_now().isoformat()))

            self.update_charging_statistics(essunit)

        elif condition_charging_result.condition and essunit is not None:
            self.logger.log.info(f"{condition_charging_result.condition}, charging is turned off.")
            self._apply_charge(essunit, "off")
            self._apply_smartswitches(turn_on=False, essunit=essunit)
            self.statsmanager.remove_data('energy', "initial_charge_state_wh")

        elif essunit is not None:
            self.logger.log.info("Since none of the charging conditions are true, charging is turned off.")
            self._apply_charge(essunit, "off")
            self._apply_smartswitches(turn_on=False, essunit=essunit)
            self.statsmanager.remove_data('energy', "initial_charge_state_wh")

    def control_discharging(self, essunit, condition_discharging_result):
        if condition_discharging_result.execute and essunit is not None:
            if getattr(self, "_in_charge_block", False):
                # Cheap hours of the active tariff: suppress economic
                # discharge (including veto-window fall-through) so the
                # grid serves the house and PV stays in the pack for
                # the expensive hours. Peak-shaving demand still
                # overrides the physical gate in _apply_discharge.
                self.logger.log.info(
                    f"{condition_discharging_result.condition}, "
                    "discharge suppressed during charge block "
                    "(grid serves house, PV charges pack).")
                self._apply_discharge(essunit, "off")
                return
            self.logger.log.info(
                f"Condition {condition_discharging_result.condition} result: {condition_discharging_result.execute}, discharging is turned on.")
            self._apply_discharge(essunit, "on")
        elif condition_discharging_result.condition and essunit is not None:
            self.logger.log.info(f"{condition_discharging_result.condition}, discharging is turned off.")
            self._apply_discharge(essunit, "off")
        elif essunit is not None:
            self.logger.log.info("Since none of the discharging conditions are true, discharging is turned off.")
            self._apply_discharge(essunit, "off")

    def update_charging_statistics(self, essunit):
        current_wh = essunit.get_battery_current_wh()

        stored_data = self.statsmanager.get_data('energy', "initial_charge_state_wh")
        if not stored_data:
            return

        initial_wh, timestamp_str = stored_data
        start_time = datetime.fromisoformat(timestamp_str)
        now = TimeUtilities.get_now()

        if start_time is None or start_time == 0 or current_wh <= initial_wh:
            return

        minutes_passed = (now - start_time).total_seconds() / 60
        if minutes_passed <= 0:
            return

        current_wh_per_min = (current_wh - initial_wh) / minutes_passed

        self.statsmanager.update_percent_status_data('energy', "average_charge_wh_per_min", current_wh_per_min)
        self.logger.log.debug(f"Updated charge average: {current_wh_per_min:.2f} Wh/min over {minutes_passed:.1f} min")

    def handle_no_data(self, essunit):
        self.logger.log.warning("No data available")
        self.no_data[0] += 1
        if essunit is not None:
            self.logger.log.info("There are currently no prices, so the charging mode is turned off.")
            # Copy-paste fix (audit 2026-12-30): this call went to
            # _apply_discharge, so "charging off" never reached the
            # charger and the off-call cancelled the discharge-on
            # below -- with no prices the pack drained or charged on
            # a stale state instead of both being set deliberately.
            self._apply_charge(essunit, "off")
            self.logger.log.info("There are currently no prices, so the discharging mode is turned on.")
            self._apply_discharge(essunit, "on")

    def perform_test_run(self):
        test_run = os.environ.get('TESTRUN')
        if test_run is not None:
            self.graceful_exit(signal.SIGINT, None)

    # ------------------------------------------------------------------
    # Hardware-write wrappers that respect `only_observation`.
    #
    # When an essunit is in observation mode, we still let SEUSS run
    # the full conditions/abort evaluation (so the user can see in the
    # log what would happen), but we do NOT actually flip charge state,
    # discharge state, the active SOC limit, or the smartswitch relays.
    # Each wrapper logs an [OBSERVATION] line describing what would
    # have happened.
    #
    # IMPORTANT: every direct call to `essunit.set_charge(...)`,
    # `essunit.set_discharge(...)`, `essunit.set_active_soc_limit(...)`
    # and `self.smartswitches.turn_on_all()/turn_off_all()` in the
    # control flow goes through one of these wrappers instead. New
    # places that need to write hardware must use these wrappers --
    # bypassing them would silently break observation mode.
    # ------------------------------------------------------------------

    def _is_observation_mode(self, essunit):
        """True if the given essunit is configured `only_observation: true`."""
        if essunit is None:
            return False
        try:
            info = self.config.get_essunit_info(essunit.get_name())
            return bool(info.get("only_observation", False))
        except Exception:
            return False

    def _house_supply_gate_open(self, essunit):
        """SD gate for house supply from the pack (2026-12-29).

        Effective boundary = hard/soft reserve (when grid shaving is
        enabled) folded with the GX MinimumSocLimit; without shaving
        the GX minimum is the boundary. Above it everything may come
        from the pack (keeper HOLD publishes 0 W); at/below it the
        gate closes so the grid covers the house and the boundary is
        held. 1 % hysteresis avoids chatter right on the line.
        Unknown SOC / boundary -> closed (never drain blind).
        During an active charge block (cheap hours of the current
        tariff) it stays closed so the grid serves the house and PV
        charges the pack; peak-shaving demand still overrides it.
        """
        if getattr(self, "_in_charge_block", False):
            self._house_supply_gate_open_state = False
            return False
        try:
            soc = float(essunit.get_soc())
            venus_min = essunit.get_battery_minimum_soc_limit()
            venus_min = float(venus_min) if venus_min is not None else 0.0
            boundary = getattr(self, "_reserve_boundary_pct", None)
            boundary = float(boundary) if boundary is not None else 0.0
            boundary = max(boundary, venus_min)
            if boundary <= 0.0:
                self._house_supply_gate_open_state = False
                return False
            prev = bool(getattr(self, "_house_supply_gate_open_state", False))
            self._house_supply_gate_open_state = (
                soc > boundary + (0.0 if prev else 1.0))
            return self._house_supply_gate_open_state
        except (TypeError, ValueError, AttributeError):
            self._house_supply_gate_open_state = False
            return False

    def _apply_demand_control(self, essunit):
        """
        Push the grid demand limiter (demand charge) into the setpoint
        keeper each cycle. The hard ceiling and soft charge cap are pure
        config; the SHAVING permission folds the SOC floor in HERE because
        the keeper has no SOC reading. This is grid-setpoint regulation,
        which observation mode deliberately does NOT lock: the observer
        lock covers only the Victron charge/discharge writers (and the
        manual overlay at -1 deactivates itself).
        """
        self._demand_gate_open = False
        if essunit is None or not hasattr(essunit, "set_demand_control"):
            return
        enabled = bool(getattr(self.config, "grid_tariff_enabled", False))
        if not enabled:
            try:
                essunit.set_demand_control(0.0, 0.0, False)
            except Exception as e:
                self.logger.log.debug(
                    f"demand control reset failed: {e}")
            return
        try:
            hard = float(getattr(
                self.config, "grid_demand_peak_limit_w", 0.0) or 0.0)
            target = float(getattr(
                self.config, "grid_demand_peak_target_w", 0.0) or 0.0)
        except (TypeError, ValueError):
            hard, target = 0.0, 0.0
        shaving = bool(getattr(self.config, "grid_demand_peak_shaving", False))
        soc = None
        venus_min_soc = None
        # Month peak (closed blocks) drives BOTH soft-tier gates:
        # the shaving cap below and the charge cap -- once a block
        # has reached the soft target the bonus is gone for the
        # month, and throttling our own charging to the soft
        # target would be pointless (hard limit only).
        month_peak_w = None
        try:
            pc = self.power_consumption_manager.get_instance()
            tracker = getattr(pc, "grid_demand", None)
            if tracker is not None:
                month_peak_w = tracker.get_status().get("month_peak_w")
        except Exception:
            month_peak_w = None
        from core.griddemand import effective_charge_cap_w
        effective_charge_target_w = effective_charge_cap_w(
            hard, target, month_peak_w)
        # SOC cascade (example Venus 60 % / hard floor 65 % / soft
        # floor 70 %): each function drains down to the NEXT
        # boundary below its own --
        #   normal discharge -> soft floor while the bonus is
        #     reachable, else hard floor (Conditions reserve);
        #   soft shaving -> hard floor (soft_stop_floor below);
        #   hard shaving -> Venus minimum (hard_stop_floor below).
        # The two config floors therefore do NOT stop their own
        # tier: hard_stop is the Venus minimum read live, and the
        # hard config floor is where SOFT shaving stops.
        soft_stop_floor = None
        if shaving:
            try:
                hard_floor_cfg = float(getattr(
                    self.config,
                    "grid_demand_peak_shaving_min_soc_percent", 30.0))
            except (TypeError, ValueError):
                hard_floor_cfg = 30.0
            try:
                soc = essunit.get_soc()
            except Exception:
                soc = None
            try:
                venus_min_soc = essunit.get_battery_minimum_soc_limit()
            except Exception:
                venus_min_soc = None
            from core.griddemand import effective_soc_floor
            # Soft stops at the effective HARD floor (config folded
            # with Venus: a config below Venus collapses to Venus).
            soft_stop_floor = effective_soc_floor(
                hard_floor_cfg, venus_min_soc)
            # Hard shaving drains to the Venus minimum itself; only
            # an unknown Venus value falls back to the hard floor.
            try:
                hard_stop_floor = (
                    float(venus_min_soc) if venus_min_soc is not None
                    else soft_stop_floor)
            except (TypeError, ValueError):
                hard_stop_floor = soft_stop_floor
            # Protect the pack: no forced discharge at/below the
            # Venus minimum, and none when SOC is unknown.
            if soc is None:
                shaving = False
            else:
                try:
                    shaving = float(soc) > hard_stop_floor
                except (TypeError, ValueError):
                    shaving = False
        # Two-tier cap: the soft bonus tier (target under the hard
        # limit) while the bonus is still reachable this month and
        # the SOC sits above the hard floor (soft drains down to
        # it; below it the hard cap applies). Any doubt -> hard cap.
        shaving_cap_w = hard
        if shaving and bool(getattr(
                self.config, "grid_demand_peak_soft_shaving", False)):
            from core.griddemand import effective_shaving_cap_w
            shaving_cap_w = effective_shaving_cap_w(
                hard, target, True, soc, soft_stop_floor, month_peak_w)
        # SD discharge-gate demand: peak shaving needs the pack
        # physically allowed to discharge. Open the gate only when
        # shaving is armed (SOC above the Venus minimum) AND the running 15-min
        # block average already heads for the effective cap (>70% of
        # it — the soft tier when reachable, else the hard limit) —
        # normal quarters stay gate-closed so HOLD cannot drain the
        # pack through the estimator gap. Unknown data -> closed.
        if shaving and hard > 0.0:
            try:
                pc = self.power_consumption_manager.get_instance()
                tracker = getattr(pc, "grid_demand", None)
                if tracker is not None:
                    q_avg = float(
                        tracker.get_status().get("quarter_avg_w") or 0.0)
                    cap = shaving_cap_w if shaving_cap_w > 0.0 else hard
                    self._demand_gate_open = q_avg > 0.7 * cap
            except Exception:
                self._demand_gate_open = False
        # House supply above the reserve boundary (hard/soft folded
        # with the GX minimum): the pack may serve the house while the
        # keeper holds the grid at 0 W. At/below the boundary the gate
        # closes, the grid takes over and the boundary is held.
        if self._house_supply_gate_open(essunit):
            self._demand_gate_open = True
        try:
            essunit.set_demand_control(
                hard, effective_charge_target_w, shaving, shaving_cap_w,
                gate_open=bool(getattr(self, "_demand_gate_open", False)),
                charge_block=bool(getattr(self, "_in_charge_block", False)))
        except Exception as e:
            self.logger.log.warning(f"Grid demand control failed: {e}")

    def _apply_charge(self, essunit, state):
        if essunit is None:
            return
        if self._is_observation_mode(essunit):
            self.logger.log.info(
                f"[OBSERVATION] Would set charge -> {state} on {essunit.get_name()}"
            )
            return
        essunit.set_charge(state)

    def _apply_discharge(self, essunit, state):
        if essunit is None:
            return
        # Cheap hours of the active tariff: the GRID serves the house
        # and PV charges the pack. Even when a vetoed charge window's
        # fall-through (discharge_fallthrough_on_charge_veto) grants an
        # economic discharge, the pack must not be drained against the
        # cheap tariff (PV stays stored for the expensive hours). The
        # peak-shaving demand gate still overrides via
        # _demand_gate_open (5/10-kW tiers).
        if getattr(self, "_in_charge_block", False):
            state = "off"
        if self._is_observation_mode(essunit):
            self.logger.log.info(
                f"[OBSERVATION] Would set discharge -> {state} on {essunit.get_name()}"
            )
            return
        essunit.set_discharge(state)
        # Physical SD gate: open for planned discharge OR when peak
        # shaving needs the pack (running quarter average heading
        # for the demand limit, computed in _apply_demand_control).
        if hasattr(essunit, "set_discharge_gate"):
            try:
                essunit.set_discharge_gate(
                    str(state).lower() == "on"
                    or bool(getattr(self, "_demand_gate_open", False))
                    or self._house_supply_gate_open(essunit))
            except Exception as e:
                self.logger.log.debug(
                    f"discharge gate failed: {e}")

    def _apply_active_soc_limit(self, essunit, value):
        if essunit is None:
            return
        if self._is_observation_mode(essunit):
            self.logger.log.info(
                f"[OBSERVATION] Would set active SOC limit -> {value}% on {essunit.get_name()}"
            )
            return
        essunit.set_active_soc_limit(value)

    def _apply_smartswitches(self, turn_on, essunit=None):
        """
        Smartswitches are independent actuators (their own relays and
        loads) -- they have nothing to do with the Venus/ESS unit, so
        observation mode does NOT bind them: they switch as decided.
        The observer lock covers only the Victron charge/discharge
        writers in _apply_charge/_apply_discharge/_apply_active_soc_limit.
        """
        if turn_on:
            self.smartswitches.turn_on_all()
        else:
            self.smartswitches.turn_off_all()

    def handle_no_data_sleep(self):
        if 0 < self.no_data[0] < 4:
            sleeptime = random.randint(10, 60)
            self.logger.log.info(
                f"There is no data available, attempt number {self.no_data[0]}/3 failed. wait {sleeptime} seconds for the next attempt.")
            time.sleep(sleeptime)
        else:
            self.no_data[0] = 0  # Aktualisiere die verpackte Variable

    def handle_time_to_next_hour(self, current_time):
        next_hour = (current_time + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        time_to_next_hour = int((next_hour - current_time).total_seconds())
        self.logger.log.info(f"Next price check at {next_hour.strftime('%H:%M')}")
        if self.items:
            self.logger.log.info(
                f"Current Spotmarket: {self.items.current_market_name}, failback: {self.items.failback_market_name}")
        time.sleep(max(0, time_to_next_hour + 2))

    def graceful_exit(self, signum, frame):
        print("\r   ")  # clear ^C
        print(f"Program will be terminated... signal: {signum}")
        self.logger.log.info(f"Program will be terminated... signal: {signum}")

        # Persist FIRST: stop_instance() can hang (MQTT disconnect),
        # and Docker SIGKILLs after the grace period -- the forced
        # flush must already be on disk by then (observed 2026-12-28:
        # repeated deploys lost the unflushed RAM day state because
        # the shutdown save sat behind stop_instance()).
        self.statsmanager.save_data(force=True)
        self.power_consumption_manager.stop_instance()
        self.ws_server.stop()
        self.seuss_web.stop()
        self.svs_thread_stop_flag.set()

        sys.exit(0)

    def excepthook_handler(self, exc_type, exc_value, exc_traceback):
        self.logger.log.error(f"Unknown Exception exc_info=({exc_type}, {exc_value}, {exc_traceback})")

    def start(self):
        sys.excepthook = self.excepthook_handler

        # WebSocket-Server starten
        ws_server_thread = threading.Thread(target=self.ws_server.run, daemon=True)
        ws_server_thread.start()

        bottle_thread = threading.Thread(target=self.seuss_web.run, daemon=True)
        bottle_thread.start()

        self.svs_thread = threading.Thread(target=self.run_svs, daemon=True)
        self.svs_thread.start()

        signal.signal(signal.SIGINT, self.graceful_exit)
        signal.signal(signal.SIGTERM, self.graceful_exit)

        try:
            while not self.svs_thread_stop_flag.is_set():
                time.sleep(1)
        except KeyboardInterrupt:
            self.graceful_exit(signal.SIGINT, None)
