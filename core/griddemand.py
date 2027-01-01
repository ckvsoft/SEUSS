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

"""
GridDemandTracker: measures the grid-import demand that the Austrian
demand charge of the grid fee (from ~2027) is billed on -- the
highest 15-minute block average per calendar month.

- Fixed 15-minute blocks aligned to the clock (:00/:15/:30/:45). The
  epoch grid coincides with the local grid in Austria because the UTC
  offset (+1/+2 h) is a whole multiple of 15 minutes.
- Powered by the measured grid import (AC_GRID_POWER, positive side
  only -- export samples are 0 here, the demand is billed on the
  import direction only).
- The monthly peak is monotonic within a month and persisted through
  StatsManager (status.json). A NEW peak is force-saved (the normal
  6-h flush debounce of status.json would lose a fresh peak on a
  power cut).
- The state is read-only: the limiter/peak-shaving lives in the
  SetpointKeeper; this tracker only measures and reports.
"""

import time

from core.log import CustomLogger


class GridDemandTracker:
    BLOCK_S = 900.0          # 15 minutes
    GROUP = "griddemand"

    def __init__(self, statsmanager, logger=None):
        self.statsmanager = statsmanager
        self.logger = logger or CustomLogger()
        self.block_wh = 0.0
        self.block_start_ts = None
        self._last_power = 0.0
        self._last_ts = None
        self.month_key = None
        self.month_peak_w = 0.0
        self._last_persist_ts = 0.0
        self._load()

    # ------------------------------------------------------------------
    # Persistence (StatsManager group "griddemand")
    # ------------------------------------------------------------------

    def _load(self):
        try:
            raw_key = self.statsmanager.get_data(
                self.GROUP, "month_key")
            if isinstance(raw_key, (int, float)) and not isinstance(
                    raw_key, bool):
                # Numeric YYYYMM form written by _save (the real
                # StatsManager.set_status_data silently drops string
                # values, so a "2026-12" month_key never persisted
                # and every load looked like a new month -> peak 0).
                raw_key = f"{int(raw_key) // 100:04d}-{int(raw_key) % 100:02d}"
            if not isinstance(raw_key, str) or len(raw_key) != 7:
                # Legacy status files have no month_key at all; the
                # date_month_peak_w stamp set_status_data writes next
                # to every peak carries the month instead.
                stamp = self.statsmanager.get_data(
                    self.GROUP, "date_month_peak_w")
                raw_key = stamp[:7] if isinstance(stamp, str) and \
                    len(stamp) >= 7 else None
            self.month_key = raw_key
            raw = self.statsmanager.get_data(self.GROUP, "month_peak_w")
            self.month_peak_w = float(raw or 0.0)
            # Restore the running block when it is still the current
            # 15-min block: previously block_wh lived only in RAM, so
            # every restart/update silently discarded the energy
            # accumulated in the running block and the measured
            # month peak came out far below reality (HA showed a
            # >8 kW 15-min peak while SEUSS reported 5.2 kW).
            stored_start = self.statsmanager.get_data(
                self.GROUP, "block_start_ts")
            stored_wh = self.statsmanager.get_data(
                self.GROUP, "block_wh")
            if (isinstance(stored_start, (int, float))
                    and not isinstance(stored_start, bool)
                    and isinstance(stored_wh, (int, float))
                    and not isinstance(stored_wh, bool)):
                current_block = int(
                    time.time() // self.BLOCK_S) * self.BLOCK_S
                if float(stored_start) == float(current_block):
                    self.block_start_ts = float(stored_start)
                    self.block_wh = float(stored_wh)
        except (TypeError, ValueError):
            self.month_peak_w = 0.0
        self._check_month()

    def _check_month(self):
        """Reset the monthly demand peak on a calendar-month boundary.

        Called at construction AND on every live feed()/get_status():
        checking only in _load() left December's peak alive all through
        January when SEUSS ran across New Year without a restart
        (observed 2027-01-01: 5.19 kW from December disabled the
        5 kW soft bonus tier although January's own peak was 3.44 kW).
        """
        current = time.strftime("%Y-%m")
        if self.month_key != current:
            # New month: the demand charge resets with the calendar
            # month, so the peak starts from zero again.
            self.month_key = current
            self.month_peak_w = 0.0
            self.block_wh = 0.0
            self.block_start_ts = None
            self._save(force=True)
            self.logger.log.info(
                f"griddemand: new month {current}, demand peak reset.")

    def _save(self, force=False):
        try:
            # Numeric YYYYMM: StatsManager.set_status_data drops
            # string values, so the string form never reached disk.
            month_key_numeric = float(
                self.month_key.replace("-", "")) if self.month_key else 0.0
            self.statsmanager.set_status_data(
                self.GROUP, "month_key", month_key_numeric, save_data=False)
            self.statsmanager.set_status_data(
                self.GROUP, "month_peak_w", self.month_peak_w,
                save_data=False)
            self.statsmanager.set_status_data(
                self.GROUP, "block_wh", float(self.block_wh),
                save_data=False)
            self.statsmanager.set_status_data(
                self.GROUP, "block_start_ts",
                float(self.block_start_ts or 0.0), save_data=False)
            if force:
                self.statsmanager.save_data(force=True)
        except Exception as e:
            self.logger.log.debug(f"griddemand persist failed: {e}")

    # ------------------------------------------------------------------
    # Sampling
    # ------------------------------------------------------------------

    def feed(self, power_w, timestamp=None):
        """
        Feed one grid-import sample (W, >= 0; export reads 0). The
        caller supplies the value measured for the interval ENDING at
        `timestamp` -- like the Wh integration in powerconsumption,
        the tracker uses the PREVIOUS sample's value over dt and then
        advances. Gaps > 60 s are a restart/pause, not a measurement:
        the baseline is refreshed instead of inventing energy.
        """
        self._check_month()
        try:
            power_w = max(0.0, float(power_w))
        except (TypeError, ValueError):
            return
        if timestamp is None:
            timestamp = time.time()

        if self._last_ts is None:
            self._last_power = power_w
            self._last_ts = timestamp
            if self.block_start_ts is None:
                self.block_start_ts = int(
                    timestamp // self.BLOCK_S) * self.BLOCK_S
                self.block_wh = 0.0
            # else: restored running block from _load - keep its Wh.
            return

        dt = timestamp - self._last_ts
        if dt <= 0.0 or dt > 60.0:
            # Gap (restart/pause): never invent energy, but do not
            # throw away what this block already accumulated. Close
            # the old block first if the gap crossed a boundary.
            current_block = int(timestamp // self.BLOCK_S) * self.BLOCK_S
            if self.block_start_ts is not None \
                    and float(current_block) != float(self.block_start_ts):
                self._close_block(float(current_block))
            self._last_power = power_w
            self._last_ts = timestamp
            if self.block_start_ts is None:
                self.block_start_ts = float(current_block)
                self.block_wh = 0.0
            return

        self._accumulate(self._last_power * (dt / 3600.0), timestamp)
        self._last_power = power_w
        self._last_ts = timestamp
        # Persist the running block (throttled) so a restart within
        # the same block resumes instead of losing its energy.
        if timestamp - self._last_persist_ts >= 60.0:
            self._last_persist_ts = timestamp
            self._save(force=True)

    def _accumulate(self, wh, ts):
        block_start = int(ts // self.BLOCK_S) * self.BLOCK_S
        if self.block_start_ts is None:
            self.block_start_ts = block_start
            self.block_wh = 0.0
        # The interval belongs to the OLD block (the sample covers the
        # time since the last feed) -- add it BEFORE closing, so a
        # sample landing exactly on the boundary counts into the block
        # it actually measures.
        self.block_wh += wh
        if block_start != self.block_start_ts:
            self._close_block(block_start)

    def _close_block(self, next_block_start):
        elapsed = next_block_start - (self.block_start_ts or 0.0)
        if elapsed > 0.0:
            avg_w = self.block_wh * 3600.0 / elapsed
            if avg_w > self.month_peak_w:
                self.month_peak_w = round(avg_w, 1)
                self._save(force=True)
                self.logger.log.info(
                    f"griddemand: new month peak {self.month_peak_w:.0f} W "
                    f"({time.strftime('%Y-%m-%d %H:%M')}) "
                    f"in the {elapsed:.0f}s 15-min block.")
        self.block_start_ts = next_block_start
        self.block_wh = 0.0

    # ------------------------------------------------------------------
    # Status (API / web layer)
    # ------------------------------------------------------------------

    def get_status(self, now=None):
        """Live read-only snapshot for the API: the running quarter
        average, seconds left in the quarter, and the monthly peak."""
        self._check_month()
        now = now or time.time()
        elapsed = 0.0
        if self.block_start_ts is not None:
            elapsed = max(0.0, now - self.block_start_ts)
        quarter_avg = 0.0
        if elapsed > 0.0:
            quarter_avg = self.block_wh * 3600.0 / elapsed
        return {
            "quarter_avg_w": round(quarter_avg, 1),
            "quarter_elapsed_s": int(elapsed),
            "quarter_remaining_s": max(0, int(self.BLOCK_S - elapsed)),
            "month_key": self.month_key,
            "month_peak_w": round(self.month_peak_w, 1),
        }


def effective_shaving_cap_w(hard_w, soft_w, soft_enabled, soc_percent,
                            soft_stop_floor_percent, month_peak_w):
    """
    Two-tier demand charge: pick the import cap the keeper shaves to.

      hard_w    MUST tier (e.g. 10000 W): exceeding it even once in a
                15-minute block triggers the penalty tariff for the
                whole month -- always defended, never traded away.
      soft_w    bonus tier (e.g. 5000 W): staying below it all month
                earns the lower network fee. Nice to have only.

    SOC cascade (e.g. Venus minimum 60 %, hard floor 65 %, soft
    floor 70 %): the soft tier shaves house peaks down to soft_w
    while the bonus is still reachable (closed-block month peak
    below soft_w) AND the SOC is above soft_stop_floor_percent --
    the caller passes the effective HARD floor there, so soft
    discharge drains down to the hard floor, not to the soft
    floor. (The soft floor is where the NORMAL discharge stops
    while the bonus is reachable; that reserve lives in
    Conditions.) Below the hard floor only the hard tier remains,
    draining to the Venus minimum. Every doubt (unknown SOC,
    unknown month peak, soft not configured / not below the hard
    limit) falls back to the hard cap.
    """
    try:
        hard = float(hard_w or 0.0)
    except (TypeError, ValueError):
        hard = 0.0
    if not soft_enabled or hard <= 0.0:
        return hard
    try:
        soft = float(soft_w or 0.0)
        if soft <= 0.0 or soft >= hard:
            return hard
        if soc_percent is None or month_peak_w is None:
            return hard
        if float(soc_percent) <= float(soft_stop_floor_percent):
            return hard
        if float(month_peak_w) >= soft:
            return hard
    except (TypeError, ValueError):
        return hard
    return soft


def effective_charge_cap_w(hard_w, soft_w, month_peak_w):
    """
    Effective CHARGE-path cap (W): the soft target while the bonus
    is still reachable this month, else 0 (= off, only the hard
    limit applies in the keeper).

    The charge cap used to throttle grid-charging to the soft
    target unconditionally -- even after a closed block had
    already blown the soft tier for the month (peak >= target),
    when staying under the soft target earns nothing and only
    slows the refill. Same reachability rule as the shaving cap:
    closed-block month peak below the soft target. Unknown month
    peak -> 0 (no soft cap; the hard limit still applies).
    """
    try:
        soft = float(soft_w or 0.0)
        if soft <= 0.0 or month_peak_w is None:
            return 0.0
        return soft if float(month_peak_w) < soft else 0.0
    except (TypeError, ValueError):
        return 0.0


def effective_soc_floor(config_floor_percent, venus_min_soc_percent):
    """
    Effective SOC floor (%) for a shaving tier: the higher of the
    SEUSS config floor and the Venus ESS MinimumSocLimit.

    The Venus minimum is the internal loop's hard stop -- the pack
    never discharges below it, for any reason. A SEUSS floor below
    it would be dead configuration: SEUSS would keep clamping (and
    log shaving as active) while the inverter has already stopped
    discharging and the grid import sails over the limit. Taking
    the max keeps the SEUSS permission and the hardware stop at the
    same SOC, and a Venus minimum ABOVE a tier's config floor simply
    wins -- e.g. Venus 60 % with SEUSS hard 30 % / soft 50 % floors
    gives effective floors of 60 % / 60 % (the cascade collapses to
    the Venus minimum). In the cascade this helper folds each
    config boundary with Venus: the hard config becomes the soft
    shaving stop, the soft config the normal-discharge reserve
    while the bonus is reachable. Unknown Venus -> config alone.
    """
    try:
        floor = float(config_floor_percent)
    except (TypeError, ValueError):
        floor = 0.0
    if venus_min_soc_percent is not None:
        try:
            floor = max(floor, float(venus_min_soc_percent))
        except (TypeError, ValueError):
            pass
    return max(0.0, min(100.0, floor))