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

from datetime import datetime, timedelta, timezone

from core.config import Config
from core.statsmanager import StatsManager
from core.log import CustomLogger
from core.utils import Utils


class ConditionResult:
    def __init__(self):
        self.execute = False
        self.condition = ""


class Conditions:
    """
    Builds and evaluates the charging / discharging / switching conditions.

    Block-based model:
    - Charging is allowed when `now` lies within an active "lowest charge
      block" -- a sliding 60min (configurable) window of consecutive
      quarter items with the cheapest average price.
    - Discharging is allowed when `now` lies within an active "highest
      discharge block", PROVIDED there is enough battery surplus left to
      cover consumption until the next charge block.
    - Switching uses its own block selection (independent count and
      block-minutes) so the user can run smart switches longer than the
      ESS charge window when needed.

    Hard cap is checked against the BLOCK AVERAGE, not the current
    quarter price. So a single expensive 15min slot inside an otherwise
    cheap 60min block won't abort charging mid-block.

    charging_strategy selects the price rule:
      "cap"      -- classic per-quarter hard cap (see above).
      "economic" -- marginal displaced price rule (merit-order stack);
                    the hard cap becomes a pure outlier leash
                    (economic_price_ceiling). See _compute_economic_context().
    """

    def __init__(self, itemlist, essunit, solardata=None):
        self.items = itemlist
        self.essunit = essunit
        # solardata is optional -- callers that don't have a solar
        # subsystem (or have it disabled) can leave it None. The solar
        # forecast abort condition only registers when both
        # `use_solar_forecast_to_abort` is set AND solardata is present.
        self.solardata = solardata
        self.config = Config()
        self.logger = CustomLogger()
        self.statsmanager = StatsManager()
        self.available_surplus = 0.0
        self.current_price = itemlist.get_current_price()
        self.charging_price_limit = Utils.convert_to_millicents(
            self.config.charging_price_limit
        )
        self.charging_price_hard_cap = Utils.convert_to_millicents(
            self.config.charging_price_hard_cap
        )
        self.available_operation_modes = ["switching", "charging", "discharging"]
        # Per-cycle flag: a charging allow-condition matched but the
        # charging-abort chain vetoed the shot. Reset at the start of
        # every charging evaluation, set in evaluate_conditions. Fresh
        # when the discharging evaluation runs next (seusscore evaluates
        # charging first, then discharging). Consumed by the
        # "Abort discharge while charging is allowed" lambda when
        # discharge_fallthrough_on_charge_veto is on.
        self.charging_window_vetoed = False
        self.conditions_by_operation_mode = {
            mode: {} for mode in self.available_operation_modes
        }
        self.abort_conditions_by_operation_mode = {
            mode + "_abort": {} for mode in self.available_operation_modes
        }
        self._consumption_ref_day = None  # log only

        # Pre-compute the active blocks once. evaluate_conditions reuses
        # them across all three modes.
        self._charge_blocks = self.items.get_lowest_charging_blocks(
            self.config.number_of_lowest_prices_for_charging,
            block_minutes=self.config.charging_block_minutes,
        )
        # Peak-shaving only: no expensive-hour discharge blocks at all.
        # NOTE: count 0 alone would NOT stop price discharge -- the
        # surplus rule in _build_discharging_conditions is a standalone
        # condition and is gated separately there.
        discharge_count = (
            0 if getattr(self.config, "peak_shaving_only", False)
            else self.config.number_of_highest_prices_for_discharging)
        self._discharge_blocks = self.items.get_highest_discharging_blocks(
            discharge_count,
            block_minutes=self.config.discharging_block_minutes,
            exclude_blocks=self._charge_blocks,
            fill_gaps=getattr(self.config, "fill_gaps_with_short_clusters", True),
        )

        # Switching uses its own count, falling back to the charging count
        # if the switching key is absent / zero.
        switching_count = self.config.number_of_lowest_prices_for_switching
        if not switching_count:
            switching_count = self.config.number_of_lowest_prices_for_charging
        self._switching_blocks = self.items.get_lowest_charging_blocks(
            switching_count,
            block_minutes=self.config.switching_block_minutes,
        )

        # ------------------------------------------------------------------
        # Charging strategy ("cap" = classic hard cap, "economic" =
        # marginal displaced price / merit-order rule). The economic
        # context is computed ONCE per evaluation cycle here -- every
        # abort condition and the web/API layer reuse it, so all three
        # control paths answer from the same numbers.
        # ------------------------------------------------------------------
        self.charging_strategy = getattr(self.config, "charging_strategy", "cap")
        self.round_trip_efficiency = self._normalized_efficiency()
        self.charge_power_w, self.charge_power_source = (
            self._resolve_charge_power_w()
        )
        self.economic_info = self._compute_economic_context()
        # Last simulation-shadow comparison of this cycle (see
        # _simulation_shadow_compare); None until the charging
        # evaluation actually ran the economic abort.
        self._simulation_shadow = None

        self._build_charging_conditions()
        self._build_discharging_conditions()
        self._build_switching_conditions()
        self._build_abort_conditions()

    # ------------------------------------------------------------------
    # Logging summary
    # ------------------------------------------------------------------

    def info(self):
        self.logger.log.info(
            f"Current price: {self.items.get_current_price(True)} Cent/kWh"
        )
        avg_today, avg_tomorrow = self.items.get_average_price_by_date(True)
        self.logger.log.info(f"Average price Today: {avg_today} Cent/kWh")
        if avg_tomorrow:
            self.logger.log.info(f"Average price Tomorrow: {avg_tomorrow} Cent/kWh")

        # Group blocks by local date so the log shows the per-day
        # breakdown. With use_second_day=True the totals are typically
        # double the configured count -- one set per day -- which can
        # otherwise look wrong to the user.
        from core.timeutilities import TimeUtilities

        def _by_day(blocks):
            buckets = {}
            for blk in blocks:
                local = TimeUtilities.convert_utc_to_local(
                    blk.get_start_datetime(), False
                )
                if local is None:
                    continue
                key = local.date() if hasattr(local, "date") else None
                if key is None:
                    continue
                buckets.setdefault(key, 0)
                buckets[key] += 1
            return buckets

        charge_by_day = _by_day(self._charge_blocks)
        discharge_by_day = _by_day(self._discharge_blocks)
        switching_by_day = _by_day(self._switching_blocks)

        def _fmt(buckets):
            if not buckets:
                return "0"
            parts = [f"{d.isoformat()}={n}" for d, n in sorted(buckets.items())]
            return f"{sum(buckets.values())} ({', '.join(parts)})"

        self.logger.log.info(
            f"Charging blocks: {_fmt(charge_by_day)} x "
            f"{self.config.charging_block_minutes}min, "
            f"Discharging blocks: {_fmt(discharge_by_day)} x "
            f"{self.config.discharging_block_minutes}min, "
            f"Switching blocks: {_fmt(switching_by_day)} x "
            f"{self.config.switching_block_minutes}min"
        )

        for i, blk in enumerate(self._charge_blocks, start=1):
            self.logger.log.info(
                f"lowestprice_block_{i} {blk.describe(localtime=True)}"
            )
            if self.config.log_level == "DEBUG":
                self.logger.log.debug(
                    f"lowestprice_block_{i} quarters: "
                    f"{blk.describe_quarters(localtime=True)}"
                )

        for i, blk in enumerate(self._discharge_blocks, start=1):
            self.logger.log.info(
                f"highestprice_block_{i} {blk.describe(localtime=True)}"
            )
            if self.config.log_level == "DEBUG":
                self.logger.log.debug(
                    f"highestprice_block_{i} quarters: "
                    f"{blk.describe_quarters(localtime=True)}"
                )

        # SOC summary
        soc_wh = self.essunit.get_battery_current_wh() if self.essunit else 0
        min_soc_wh = self.essunit.get_battery_min_wh() if self.essunit else 0
        if soc_wh and min_soc_wh:
            self.logger.log.info(
                f"Current SOC: {soc_wh / 1000:.2f} kWh, "
                f"Min SOC: {min_soc_wh / 1000:.2f} kWh"
            )

    # ------------------------------------------------------------------
    # Helpers for building condition dicts
    # ------------------------------------------------------------------

    @staticmethod
    def _make_block_active_condition(block):
        """Return a callable that checks 'is now inside this block'."""
        return lambda: block.is_active_now()

    def _build_charging_conditions(self):
        # Reserve refill FIRST (opt-in, grid_demand_reserve_hold):
        # whenever the SOC sits below the demand reserve boundary
        # this condition matches before every price/window rule and
        # evaluate_conditions skips the price aborts for it -- the
        # user asked to top the reserve back up regardless of time
        # and price. The demand caps live in the keeper and still
        # apply while refilling.
        refill_boundary = self._reserve_boundary_percent(
            require_hold=True)
        if refill_boundary is not None:
            self.conditions_by_operation_mode["charging"].update({
                f"Reserve refill -- SOC below demand reserve "
                f"boundary {refill_boundary:g}%":
                    lambda: self._reserve_refill_active()
            })

        # Always-on rule: price below limit
        self.conditions_by_operation_mode["charging"].update({
            f"charging_price_limit "
            f"({Utils.millicent_to_cent(self.charging_price_limit)}) "
            f"> {Utils.millicent_to_cent(self.current_price)}":
                lambda: self.charging_price_limit > self.current_price
        })

        # One condition per active charge block: "now in block N?"
        for i, blk in enumerate(self._charge_blocks, start=1):
            key = (
                f"lowestprice_block_{i} {blk.describe(localtime=True)} "
                f"active"
            )
            self.conditions_by_operation_mode["charging"][key] = (
                self._make_block_active_condition(blk)
            )

    def _build_discharging_conditions(self):
        # Peak-shaving only: suppress the WHOLE price-discharge path --
        # the expensive-hour block conditions AND the standalone
        # surplus condition below (which grants discharge whenever SOC
        # exceeds the bridge reserve, block or not). With no condition
        # matching, the discharge evaluation stays off and the keeper
        # idles in HOLD, where the grid demand limiter's clamp is the
        # only remaining discharge trigger.
        if getattr(self.config, "peak_shaving_only", False):
            self._discharge_allow_set = None
            self.conditions_by_operation_mode["discharging"].update({
                "Price discharge disabled (peak-shaving only)": lambda: False
            })
            return
        # Surplus check first -- pre-compute and stash a description.
        future_high = self.items.get_future_high_blocks_until_next_low(
            self._discharge_blocks, self._charge_blocks
        )
        current_soc, min_soc, required_capacity = (
            self._calculate_available_surplus(future_high)
        )
        # Total minutes of discharging window we still face before next
        # charge. For a block that's currently active we want the
        # REMAINING duration, not the full one -- otherwise the log
        # line keeps reporting 120 minutes for a 2h block until it
        # fully expires, even though only 30 minutes are actually left.
        from datetime import datetime, timezone
        now_utc = datetime.now(timezone.utc)
        future_minutes = 0
        for blk in future_high:
            blk_end = blk.get_end_datetime() if hasattr(blk, "get_end_datetime") else None
            if blk_end is None:
                # Fallback: compute from start + total duration.
                blk_start = blk.get_start_datetime()
                if blk_start is None:
                    continue
                if blk_start.tzinfo is None:
                    blk_start = blk_start.replace(tzinfo=timezone.utc)
                from datetime import timedelta
                blk_end = blk_start + timedelta(minutes=blk.get_duration_minutes() or 0)
            if blk_end.tzinfo is None:
                blk_end = blk_end.replace(tzinfo=timezone.utc)
            remaining_seconds = max(0, (blk_end - now_utc).total_seconds())
            future_minutes += int(remaining_seconds / 60)

        # Smart-discharge priority: if the user has enabled it AND the
        # battery's usable energy can't cover the FULL remaining
        # expensive phase, pre-compute a set of allowed discharge
        # blocks that prioritises the most expensive ones. Cheaper
        # discharge blocks get dropped from the allow-set so the grid
        # covers them instead, saving the battery for the priciest
        # hours. The set is rebuilt on every Conditions instantiation,
        # so it reflects the current SOC each evaluation cycle.
        self._discharge_allow_set = self._compute_smart_discharge_allow_set(
            future_high, current_soc, min_soc
        )

        self.conditions_by_operation_mode["discharging"].update({
            f"Discharge allowed: {self.available_surplus / 1000:.2f} kWh "
            f"surplus (SOC: {current_soc / 1000:.2f} kWh, expensive minutes: "
            f"{future_minutes}, required capacity: "
            f"{required_capacity / 1000:.2f} kWh)":
                lambda fh=future_high: self._calculate_discharge_conditions(fh)
        })

        # PV headroom discharge (2026-12-28, owner request): the
        # whole-phase bridge formula above can NEVER grant a
        # discharge on a flat tariff -- worst-day bridge (~9 kWh) +
        # reserve floor (~11 kWh) exceeds the pack (17.25 kWh), so
        # the threshold sits above 100 % SOC. The pack then rides at
        # 80-100 % while the next sunny day's surplus can only be
        # exported. This rule is decoupled from the bridge math:
        # once the SOC has touched the configured start threshold
        # (pv_headroom_discharge_start_soc, 0 = off) on a day, every
        # active discharge block may drain the pack down to the
        # effective reserve boundary -- the SAME line the
        # reserve-hold keeps, so the two can never seesaw (no
        # discharge-to-65-then-grid-refill-to-70). Day-latched
        # (persists across restarts, resets at midnight), so a
        # discharge interrupted at e.g. 80 % resumes without waiting
        # for the threshold again. Deliberately placed BEFORE the
        # per-block loop: it is independent of the smart-discharge
        # allow-set (draining to the boundary in whichever expensive
        # block is active is the purpose, not an optimization). The
        # boundary remains the hard stop -- the peak-shaving reserve
        # is never touched, and while the SOC is below the boundary
        # the reserve-refill charging condition keeps matching, so
        # the "Abort discharge while charging is allowed" abort
        # cannot conflict (both are never true at the same SOC).
        self._pv_headroom_armed = self._pv_headroom_update_latch()
        if self._pv_headroom_armed:
            self.conditions_by_operation_mode["discharging"].update({
                f"PV headroom discharge: SOC touched "
                f"{float(getattr(self.config, 'pv_headroom_discharge_start_soc', 0) or 0):g}% "
                f"today -> discharging PV surplus down to the reserve "
                f"boundary":
                    self._pv_headroom_discharge_active
            })

        # Per-block "now active" conditions. When smart-discharge is
        # active and a block is NOT in the allow-set, we replace the
        # active-now check with a constant False so the block never
        # triggers discharge -- letting the grid cover that block's
        # hours instead.
        for i, blk in enumerate(self._discharge_blocks, start=1):
            key = (
                f"highestprice_block_{i} {blk.describe(localtime=True)} "
                f"active"
            )
            if (self._discharge_allow_set is not None
                    and blk not in self._discharge_allow_set):
                # Smart-discharge says: skip this block, save the
                # battery for pricier blocks. Mark with a clear key
                # so the user can see in the log why discharge didn't
                # fire here.
                key = (
                    f"highestprice_block_{i} {blk.describe(localtime=True)} "
                    f"SKIPPED by smart-discharge (battery prioritised "
                    f"to higher-priced blocks)"
                )
                self.conditions_by_operation_mode["discharging"][key] = (
                    lambda: False
                )
            else:
                self.conditions_by_operation_mode["discharging"][key] = (
                    self._make_block_discharge_condition(blk, future_high)
                )

    def _compute_smart_discharge_allow_set(self, future_high, current_soc_wh, min_soc_wh):
        """
        Return a set of discharge-blocks that are allowed to actually
        discharge, prioritising the most expensive ones. Returns None
        if smart-discharge is disabled or doesn't apply (battery has
        enough headroom for the full phase).

        Algorithm:
          1. If feature flag off -> None (legacy behaviour: every
             discharge block is allowed if surplus permits).
          2. Compute total energy needed to cover the full upcoming
             expensive phase (future_high) at avg consumption.
          3. If usable_soc >= total_required, the battery can cover
             the whole phase -> allow all blocks (return None).
          4. Otherwise, sort blocks by price descending and accumulate
             expected consumption for each block until usable_soc is
             exhausted. Return the set of blocks above the cut.

        Returned: a set of block objects, or None.
        """
        if not getattr(self.config, "smart_discharge_priority_to_expensive_hours", False):
            return None
        if not future_high:
            return None

        usable_soc_wh = max(0.0, (current_soc_wh or 0) - (min_soc_wh or 0))
        if usable_soc_wh <= 0:
            # Nothing to allocate -- no discharge possible at all.
            # Returning empty set means "no blocks allowed".
            return set()

        avg_list = self.statsmanager.get_data(
            "powerconsumption", "hourly_watt_average"
        )
        # Expected average consumption: the EWMA value of the
        # (value, count) store -- never an array-mean over the pair:
        # the count field dilutes the average, largest right after
        # every restart. See _watt_average for the history.
        avg_per_hour = round(self._watt_average(avg_list), 2)
        if avg_per_hour <= 0:
            # No consumption history -- can't make a meaningful split,
            # default to legacy behaviour.
            return None

        # Only blocks BEFORE the next charge window compete for the
        # current budget -- blocks after it are re-allocated on a
        # refilled pack (PV / cheap window) and must not starve the
        # hours we have to bridge right now.
        from datetime import datetime, timezone, timedelta
        now_utc = datetime.now(timezone.utc)
        next_charge_start = self._next_charge_start_after(now_utc)
        if next_charge_start is not None:
            def _start_utc(blk):
                s = blk.get_start_datetime()
                if s is not None and s.tzinfo is None:
                    s = s.replace(tzinfo=timezone.utc)
                return s
            future_high = [
                blk for blk in future_high
                if _start_utc(blk) is not None
                and _start_utc(blk) < next_charge_start
            ]
            if not future_high:
                return None

        block_costs = []  # list of (block, energy_wh, avg_price)
        for blk in future_high:
            blk_end = blk.get_end_datetime() if hasattr(blk, "get_end_datetime") else None
            if blk_end is None:
                blk_start = blk.get_start_datetime()
                if blk_start is None:
                    continue
                if blk_start.tzinfo is None:
                    blk_start = blk_start.replace(tzinfo=timezone.utc)
                blk_end = blk_start + timedelta(minutes=blk.get_duration_minutes() or 0)
            if blk_end.tzinfo is None:
                blk_end = blk_end.replace(tzinfo=timezone.utc)
            remaining_h = max(0.0, (blk_end - now_utc).total_seconds() / 3600)
            energy_wh = remaining_h * avg_per_hour
            try:
                price = blk.get_avg_price(convert=False)
            except (TypeError, ValueError):
                price = 0
            block_costs.append((blk, energy_wh, price))

        if not block_costs:
            return None

        # Total needed to cover full phase at avg consumption.
        total_required = sum(e for _, e, _ in block_costs) * 1.10

        if usable_soc_wh >= total_required:
            # Comfortable -- allow all blocks (legacy behaviour).
            return None

        # Tight -- prioritise the most expensive blocks.
        # Sort descending by price.
        block_costs.sort(key=lambda t: t[2], reverse=True)
        allow = set()
        budget_wh = usable_soc_wh
        for blk, energy_wh, _price in block_costs:
            # Accept the block if at least its first slice fits. We
            # don't partial-allow blocks (the discharge gate is binary
            # per block); any block we accept consumes its full
            # expected energy from the budget.
            if energy_wh <= budget_wh:
                allow.add(blk)
                budget_wh -= energy_wh
            else:
                # Doesn't fully fit -- skip it. The remaining budget
                # may still fit a cheaper-but-shorter later block.
                continue

        self.logger.log.info(
            f"Smart-discharge: usable_soc={usable_soc_wh:.0f}Wh, "
            f"phase_required={total_required:.0f}Wh -> "
            f"allowing {len(allow)}/{len(block_costs)} discharge blocks "
            f"(highest-price first)."
        )
        return allow

    def _build_switching_conditions(self):
        # Switching mirrors charging: per-block "now active" check.
        # Hard cap and price limit are NOT applied here -- the switching
        # logic only cares about block membership. The abort conditions
        # below handle cap behaviour separately.
        for i, blk in enumerate(self._switching_blocks, start=1):
            key = (
                f"switch_block_{i} {blk.describe(localtime=True)} active"
            )
            self.conditions_by_operation_mode["switching"][key] = (
                self._make_block_active_condition(blk)
            )

    def _build_abort_conditions(self):
        """
        Hard caps and overrides. Hard cap is checked against the
        currently active charging block's AVERAGE price, not the current
        quarter -- so a single expensive quarter inside an otherwise cheap
        block doesn't abort the block mid-run.

        Charging strategy decides which price rule is registered:

        * "cap"      -- the classic per-quarter hard cap (unchanged
          behaviour, the rule this system has always run).
        * "economic" -- the marginal displaced price rule replaces the
          hard cap as the decision rule: charge while quarter price /
          round-trip efficiency is below the price of the most expensive
          hour an additional charged kWh would displace. The hard cap is
          DEMOTED to a pure outlier leash (economic_price_ceiling) that
          only catches broken feed data.
        """
        if self.charging_strategy == "economic":
            marginal = self.economic_info.get("marginal_price")
            marginal_txt = self._cent_str(marginal) if marginal is not None else "n/a"
            self.abort_conditions_by_operation_mode["charging_abort"].update({
                f"Abort charge - above economic threshold "
                f"(eff. price > marginal {marginal_txt} ct/kWh)":
                    self._abort_charging_economic
            })
            self.abort_conditions_by_operation_mode["charging_abort"].update({
                "Abort charge - price above economic ceiling (outlier leash)":
                    self._abort_charging_above_economic_ceiling
            })
            Conditions._note_economic_flags_subsumed()
        else:
            self.abort_conditions_by_operation_mode["charging_abort"].update({
                "Abort charge condition - Block average exceeds hard cap":
                    self._abort_charging_block_above_hard_cap
            })

        # Always-on safety abort: don't try to charge past the SOC
        # target the user has set in the Victron Scheduler. Without
        # this, SEUSS happily reports "charging is turned on" while
        # the battery is already at 100% and the inverter has nothing
        # left to charge -- the symptom that triggered this fix. The
        # check uses the live scheduler-SOC value from D-Bus so a
        # change in the Victron UI takes effect immediately on the
        # next evaluation cycle.
        self.abort_conditions_by_operation_mode["charging_abort"].update({
            "Abort charge - SOC target reached":
                self._abort_charging_soc_target_reached
        })

        # Solar forecast abort: skip charging when both
        #   (a) total expected solar (today + tomorrow) covers two days
        #       of average consumption, AND
        #   (b) current SOC alone covers consumption until the next solar
        #       event.
        # Both must hold -- (a) alone would drain the battery overnight
        # if today is mostly past; (b) alone would skip charging on a
        # week of bad weather. Together they only skip when we're truly
        # in the comfort zone.
        #
        # Only registered when the config flag is on AND we actually have
        # solardata to check against. The user can flip the flag without
        # restart -- conditions are rebuilt on every evaluation cycle.
        if (getattr(self.config, "use_solar_forecast_to_abort", False)
                and self.solardata is not None):
            self.abort_conditions_by_operation_mode["charging_abort"].update({
                "Abort charge - solar forecast covers consumption "
                "and battery is sufficient":
                    self._abort_charging_solar_forecast_sufficient
            })

        # Cheaper-cluster-coming: even while inside a cheap cluster
        # (i.e. SEUSS would normally charge), skip if a strictly
        # cheaper cluster is due later AND a forward simulation of
        # the pack's SOC across the full remaining shelter chain
        # never goes negative. Prevents "charging at 23 ct when 19 ct
        # will come in 2 hours" while still being safe if the horizon
        # gets tight.
        #
        # Registered BEFORE covers_expensive_phase on purpose: the
        # abort loop stops at the first True, and this check is the
        # more specific one -- when both would fire, the user should
        # see "cheaper cluster coming" (with the price it's waiting
        # for) in the log, not the generic expensive-phase message.
        if getattr(self.config, "skip_charge_when_cheaper_cluster_coming", False) \
                and self.charging_strategy != "economic":
            self.abort_conditions_by_operation_mode["charging_abort"].update({
                "Abort charge - strictly cheaper cluster coming and "
                "battery bridges the gap safely":
                    self._abort_charging_cheaper_cluster_coming
            })

        # Current preferred check: abort if the battery covers the entire
        # upcoming expensive phase by itself (until the next charge cluster
        # of any price). Broader and more correct horizon than the older
        # checks above. Conservative: doesn't model recharge from the
        # next cluster, only counts what's in the pack right now.
        if getattr(self.config, "skip_charge_when_battery_covers_expensive_phase", False) \
                and self.charging_strategy != "economic":
            self.abort_conditions_by_operation_mode["charging_abort"].update({
                "Abort charge - battery covers entire expensive phase "
                "until next charge cluster":
                    self._abort_charging_battery_covers_expensive_phase
            })

        # Negative-price-ahead optimisation: when the upcoming spot
        # market has at least one quarter priced below zero, prefer
        # to keep battery headroom open for that "free" energy rather
        # than burning it on a current cheap-but-positive quarter.
        # The check internally decides whether the SOC + expected
        # consumption till then will be enough -- so a small negative
        # window with a near-full battery will skip cheap charging,
        # but a long negative window will still allow current charging
        # because the battery couldn't absorb all of it anyway.
        if getattr(self.config, "skip_charge_for_upcoming_negative_prices", False):
            self.abort_conditions_by_operation_mode["charging_abort"].update({
                "Abort charge - negative-price quarters ahead "
                "and battery will have room":
                    self._abort_charging_negative_price_ahead
            })

        # Switching uses the same hard cap rule by default.
        self.abort_conditions_by_operation_mode["switching_abort"].update({
            "Abort switching - Block average exceeds hard cap":
                self._abort_switching_block_above_hard_cap
        })

        # Discharge pause while a charge window matches. With
        # discharge_fallthrough_on_charge_veto ON, a window whose charge
        # shot was vetoed THIS cycle (charging_window_vetoed, set in
        # evaluate_conditions -- charging runs before discharging) lets
        # the battery fall through to the regular discharge rules
        # (surplus / phase-required planner math untouched); a
        # genuinely running charge (allow matched, no veto) still
        # pauses discharge as before. Flag OFF = historical behaviour,
        # byte-for-byte the same dict entry.
        if getattr(self.config, "discharge_fallthrough_on_charge_veto", False):
            self.abort_conditions_by_operation_mode["discharging_abort"].update({
                "Abort discharge while charging is allowed":
                    lambda: any(
                        c() for c in
                        self.conditions_by_operation_mode.get("charging", {}).values()
                    ) and not self.charging_window_vetoed
            })
        else:
            self.abort_conditions_by_operation_mode["discharging_abort"].update({
                "Abort discharge while charging is allowed":
                    lambda: any(
                        c() for c in
                        self.conditions_by_operation_mode.get("charging", {}).values()
                    )
            })

    def _abort_charging_block_above_hard_cap(self):
        """
        True if any charging-condition is matched but the CURRENT QUARTER
        (the item that contains 'now') has a price above the hard cap.

        We deliberately check the per-quarter price rather than the
        block average -- so a single expensive quarter inside an
        otherwise cheap charge cluster will pause SEUSS for that 15 min
        rather than letting it charge anyway. This mirrors the chart,
        where such quarters show as olive instead of green.
        """
        return self._current_quarter_above_hard_cap()

    # ------------------------------------------------------------------
    # Economic charging strategy ("charging_strategy": "economic")
    #
    # Replaces the absolute hard cap with the economically correct
    # question: "Is buying this kWh now cheaper than the grid purchase
    # it will displace later?" The displaced price is the price of the
    # most expensive hour an ADDITIONAL charged kWh can cover -- the
    # merit-order stack of the upcoming expensive phase, cut off at the
    # energy the battery can actually supply (usable SOC + what fits
    # into the remaining charge window at the auto-detected charge
    # power, after
    # round-trip losses).
    #
    # Charge when:  quarter_price / round_trip_efficiency <= marginal
    # ------------------------------------------------------------------

    _economic_note_logged = False

    # SOC-target abort latch (class-level: Conditions objects are
    # rebuilt every evaluation cycle, instance state would be lost).
    #Once tripped the SOC-target abort stays engaged until the SOC
    # drops below the resume threshold (target - 1% - gap). Set/reset
    # in _abort_charging_soc_target_reached().
    _soc_target_latched = False

    # Bridge-check latch: one verdict per charge window.
    _bridge_latch_key = None
    _bridge_latch_verdict = True

    @classmethod
    def _note_economic_flags_subsumed(cls):
        """Log ONCE per process that the SOC-based skip flags are
        subsumed by the economic rule and therefore ignored."""
        if cls._economic_note_logged:
            return
        cls._economic_note_logged = True
        from core.log import CustomLogger
        CustomLogger().log.info(
            "charging_strategy=economic: skip_charge_when_cheaper_cluster_coming "
            "and skip_charge_when_battery_covers_expensive_phase are subsumed by "
            "the marginal-price rule and are IGNORED. The economic rule already "
            "skips charging when the battery (plus future cheap windows) covers "
            "the expensive phase, and charges above the old cap when the battery "
            "would run empty otherwise."
        )

    @staticmethod
    def _watt_average(avg_list):
        """
        Read the EWMA hourly-average watt value from a StatsManager
        per-percent store. The store keeps (value, count) as a
        2-field list: count is the number of hourly entries MERGED
        into the average -- never a second sample.

        BUG fixed 2026-10-05 (three call sites): the old array-mean
        `sum(values)/len(values)` over [704.9, 2] returned
        (704.9 + 2) / 2 = 353 W -- the count diluted the average.
        The dilution is largest right after every restart (count
        resets into RAM): an 8-hour phase was seen as 2824 Wh instead
        of ~5.6 kWh, the economic walk concluded "supply covers
        everything" and the marginal collapsed to 0.00 ct -- every
        cheap hour was vetoed (all charge-block hours olive in the
        chart). Count grows per runtime-hour, so the error faded
        with uptime -- "some green before the restart, all olive
        after" was exactly this.

        Returns 0.0 for anything that is not a positive number.
        """
        if isinstance(avg_list, (list, tuple)) and avg_list:
            value = avg_list[0]
        elif isinstance(avg_list, (list, tuple)):
            return 0.0
        else:
            value = avg_list
        if isinstance(value, bool):
            return 0.0
        try:
            value = float(value)
        except (TypeError, ValueError):
            return 0.0
        return value if value > 0.0 else 0.0

    # Measured round-trip efficiency: minimum charged energy over
    # the look-back window before the ratio is trusted.
    MEASURED_RTE_MIN_CHARGED_WH = 50_000.0
    MEASURED_RTE_DAYS = 14

    def _measured_round_trip_efficiency(self):
        """
        Discharge/charge Wh of the last MEASURED_RTE_DAYS complete
        days from the statistics, clamped [0.5, 1.0], or None when
        the window holds too little cycling to trust (fresh install,
        weekend-only battery, ...). Today is excluded -- its partial
        totals would bias the ratio. Same value on both sides of the
        loss accounting (charge cost and delivered supply), exactly
        like the config scalar it replaces.
        """
        stats = getattr(self, "statsmanager", None)
        if stats is None:
            return None
        try:
            from datetime import date as _date, timedelta as _td
            today = _date.today()
            oldest = (today - _td(days=self.MEASURED_RTE_DAYS)).isoformat()
            today_iso = today.isoformat()

            def _window_total(key):
                by_day = stats.get_data("powerconsumption", key)
                if not isinstance(by_day, dict):
                    return 0.0
                total = 0.0
                for day_iso, value in by_day.items():
                    if not (oldest <= str(day_iso) < today_iso):
                        continue
                    try:
                        total += max(0.0, float(value or 0.0))
                    except (TypeError, ValueError):
                        continue
                return total

            charged = _window_total("battery_charge_wh_by_day")
            discharged = _window_total("battery_discharge_wh_by_day")
        except Exception:
            return None
        if charged < self.MEASURED_RTE_MIN_CHARGED_WH or discharged <= 0:
            return None
        return max(0.5, min(1.0, discharged / charged))

    def _normalized_efficiency(self):
        try:
            efficiency = float(getattr(
                getattr(self, "config", None),
                "round_trip_efficiency", 0.90))
        except (TypeError, ValueError):
            efficiency = 0.90
        efficiency = max(0.5, min(1.0, efficiency))
        self._measured_rte = None
        source = getattr(
            getattr(self, "config", None),
            "round_trip_efficiency_source", "config")
        if isinstance(source, str) and source.strip().lower() == "measured":
            measured = self._measured_round_trip_efficiency()
            self._measured_rte = measured
            if measured is not None:
                return measured
        return efficiency

    def _soc_target_tolerance_percent(self):
        """Trip tolerance below the SOC target (default 1 %)."""
        try:
            tolerance = float(getattr(
                getattr(self, "config", None),
                "soc_target_tolerance_percent", 1.0))
        except (TypeError, ValueError):
            tolerance = 1.0
        return max(0.0, min(10.0, tolerance))

    def _battery_wear_cost_ct(self):
        """Configured wear cost in ct/kWh discharged (default 0)."""
        try:
            wear = float(getattr(
                getattr(self, "config", None),
                "battery_wear_cost_ct_per_kwh", 0.0))
        except (TypeError, ValueError):
            wear = 0.0
        return max(0.0, min(100.0, wear))

    def _battery_wear_cost_internal(self):
        """Wear cost on the internal potency-14 price scale."""
        return float(Utils.convert_to_millicents(
            self._battery_wear_cost_ct()))

    @staticmethod
    def _pick_charge_power_w(measured, capability):
        """
        Resolution order (measured-first, 2026-10-05):

          1. MEASURED -- last_grid_charge_power_w, auto-calibrated from
             real grid-charge sessions (rolling peak, 7-day freshness).
             The measurement is the truth about what the system
             actually delivers (tapering near full SOC, BMS derating,
             wiring limits) and beats any theoretical ceiling -- the
             old max(measured, capability) let the capability ceiling
             win and inflated the supply/deficit math.
          2. CAPABILITY -- essunit.get_max_charge_capability_w()
             (MaxChargeCurrent setting x BMS CCL x pack voltage), only
             when nothing has ever been measured (fresh install).
          3. DEFAULT  -- conservative built-in 2500 W.

        Returns (watts, source).
        """
        if measured and measured > 0:
            return float(measured), "measured"
        if capability and capability > 0:
            return float(capability), "capability"
        return 2500.0, "default"

    def _resolve_charge_power_w(self):
        """
        Charging throughput (W) for the window-throughput math. There is
        deliberately NO manual config knob: a static value goes stale
        after every hardware change (charger current raised, 3-phase
        retrofit). Delegates to _pick_charge_power_w() (measured
        first -- see there for the resolution order and rationale).

        Returns (watts, source).
        """
        measured = self._get_estimated_grid_charge_w()
        capability = 0.0
        try:
            if self.essunit is not None and \
                    hasattr(self.essunit, "get_max_charge_capability_w"):
                cap = self.essunit.get_max_charge_capability_w()
                if cap and cap > 0:
                    capability = float(cap)
        except Exception:
            capability = 0.0
        return self._pick_charge_power_w(measured, capability)

    @staticmethod
    def _marginal_from_stack(stack, supply_wh):
        """
        Pure merit-order math, kept static so it is unit-testable.

        stack:  list of (price_millicent, consumption_wh) tuples.
        supply: usable battery energy in Wh.

        Returns the price (millicents) of the most expensive hour that
        an additional charged kWh would displace: walk the stack from
        the most expensive hour down, accumulating consumption; the
        first hour that pushes the cumulative sum past the supply is
        the marginal one. 0.0 when the supply covers the whole phase
        (nothing left to displace -> never worth buying), None for an
        empty stack.
        """
        if not stack:
            return None
        cumulative = 0.0
        for price, wh in sorted(stack, key=lambda pair: pair[0], reverse=True):
            cumulative += wh
            if cumulative > supply_wh:
                return float(price)
        return 0.0

    def _item_charge_covered(self, it):
        """
        True when >= 50% of the item lies inside a charge block
        (i.e. this quarter is charging time). Single membership
        truth for the economic-context walk AND the chart
        projection -- two implementations here would drift.
        """
        from datetime import timezone
        qs = it.get_start_datetime()
        qe = it.get_end_datetime()
        if qs is None or qe is None:
            return False
        if qs.tzinfo is None:
            qs = qs.replace(tzinfo=timezone.utc)
        if qe.tzinfo is None:
            qe = qe.replace(tzinfo=timezone.utc)
        duration = (qe - qs).total_seconds() / 60.0
        if duration <= 0:
            return False
        for blk in self._charge_blocks:
            bs = blk.get_start_datetime()
            be = blk.get_end_datetime()
            if bs is None or be is None:
                continue
            if bs.tzinfo is None:
                bs = bs.replace(tzinfo=timezone.utc)
            if be.tzinfo is None:
                be = be.replace(tzinfo=timezone.utc)
            overlap = (min(be, qe) - max(bs, qs)).total_seconds() / 60.0
            if overlap >= duration * 0.5:
                return True
        return False

    @staticmethod
    def _merit_cut(offers, need_wh, fallback):
        """
        Merit-order cut: accumulate the cheapest (price, Wh) offers
        until the need is covered -- the price of the last offer needed
        is the cut price. No offers -> fallback.
        """
        if not offers:
            return fallback
        covered = 0.0
        cut = fallback
        for price, wh in sorted(offers, key=lambda o: o[0]):
            if covered >= need_wh:
                break
            covered += wh
            cut = price
        return cut

    def _compute_economic_context(self):
        """
        Compute the merit-order context for the current evaluation
        cycle. All prices internally in millicents; get_economic_info()
        converts them for display/API use.
        """
        info = {
            "strategy": self.charging_strategy,
            "marginal_price": None,
            "threshold_quarter_price": None,
            "phase_quarters": 0,
            "phase_consumption_wh": 0.0,
            "supply_wh": 0.0,
            "usable_soc_wh": 0.0,
            "charge_energy_wh": 0.0,
            "preload_deficit_wh": 0.0,
            "serving_chain_price": None,
            "consumption_profile": "none",
            "profile_days": 0,
            "pv_credit_wh": 0.0,
            "battery_wear_cost_ct": self._battery_wear_cost_ct(),
            "round_trip_efficiency_source": (
                "measured" if str(getattr(
                    getattr(self, "config", None),
                    "round_trip_efficiency_source", "config")
                ).strip().lower() == "measured" else "config"),
            "measured_round_trip_efficiency": getattr(
                self, "_measured_rte", None),
            "basis": "inactive" if self.charging_strategy != "economic" else "unknown",
        }
        if self.charging_strategy != "economic":
            return info
        try:
            from datetime import datetime, timezone

            now_utc = datetime.now(timezone.utc)
            # Drop items without usable timestamps FIRST -- a None in the
            # sort key would throw inside sort() and leave the list
            # UNSORTED, which silently breaks the chain/phase walk below
            # (observed live with mixed ENTSO-E fallback series).
            items = [
                it for it in self.items.get_current_list()
                if it.get_start_datetime() is not None
                and it.get_end_datetime() is not None
            ]

            _charge_covered = self._item_charge_covered

            # Chronological order is essential for the chain/phase walk.
            items.sort(key=lambda it: it.get_start_datetime())

            # Expected consumption: historical hourly average from the
            # StatsManager as the flat fallback; the median hour-of-day
            # profile (below) weighs the phase when history exists.
            # Read BEFORE the stack build -- the stack carries Wh, not
            # hours.
            hourly_avg_w = 0.0
            stats_ok = False
            avg_list = self.statsmanager.get_data(
                "powerconsumption", "hourly_watt_average"
            )
            # (value, count) store: read the VALUE only -- folding the
            # count into an array mean halved the average right after
            # every restart (marginal collapsed to 0.00 ct, every
            # cheap hour vetoed -- observed 2026-10-05).
            hourly_avg_w = self._watt_average(avg_list)
            if hourly_avg_w > 0.0:
                stats_ok = True

            # Forecast profile (median hourly shape of the last
            # PROFILE_DAYS complete days): the stack weighs each phase
            # by WHEN its load actually happens instead of spreading
            # one flat W value over every hour. The flat average stays
            # the fallback while no usable history exists. The
            # worst-day reference remains the safety/reserve profile
            # in the bridge and required-capacity checks.
            forecast_profile, forecast_days = \
                self._forecast_consumption_profile()
            if forecast_profile is not None:
                stats_ok = True

            def _consumption_wh_between(q_start, q_end):
                if forecast_profile is not None:
                    return self._profile_wh_between(
                        forecast_profile, q_start, q_end)
                return hourly_avg_w * (
                    q_end - q_start).total_seconds() / 3600.0

            # PV credit (conservative): forecasted PV inside a
            # NON-charge phase only reduces that quarter's drain,
            # floored at 0. Surplus PV never raises the simulated
            # pack here -- in reality it would charge it, but
            # crediting that needs headroom/power modelling the
            # stack deliberately skips. Applied credit is reported
            # in info["pv_credit_wh"] so device logs show the effect.
            pv_credit_wh = 0.0

            def _net_wh_between(q_start, q_end):
                nonlocal pv_credit_wh
                load_wh = _consumption_wh_between(q_start, q_end)
                pv_wh = self._pv_forecast_wh_between(q_start, q_end)
                credit = min(load_wh, max(0.0, pv_wh))
                pv_credit_wh += credit
                return load_wh - credit

            # Charge quarters are grid-served while charging and carry
            # no displaced-consumption value. The phase therefore spans
            # the NON-charge quarters from the end of the CURRENT charge
            # chain until the start of the next chain (or data end).
            # Chain-aware matters for ADJACENT clusters: with a 4h
            # midday valley the naive "until next charge block" phase
            # degenerates to one hour, the marginal collapses to 0 and
            # the whole valley would be skipped while the expensive
            # evening runs on grid.
            #
            # Stack contract: (price, consumption_Wh) -- duration_h is
            # converted to Wh HERE (profile between the quarter bounds,
            # flat average as fallback). (Passing raw hours made the
            # marginal compare hours against Wh-supply and collapse to
            # 0 on every cycle.)
            stack = []
            phase_hours = 0.0
            phase_wh = 0.0
            i = 0
            n = len(items)
            # Start at the first non-expired item. Expired quarters
            # BEFORE the chain would otherwise break the leading-chain
            # detection: at 01:05 the expired midnight quarter made the
            # walk treat the ACTIVE chain as "future chain", the phase
            # collapsed to no-phase and the DESS grid-charged a FULL
            # battery for an hour (2980 Wh @ 29.1 ct, 2026-09-30).
            while i < n:
                q_end = items[i].get_end_datetime()
                if q_end is None:
                    i += 1
                    continue
                if q_end.tzinfo is None:
                    q_end = q_end.replace(tzinfo=timezone.utc)
                if q_end > now_utc:
                    break
                i += 1
            chain_skip_start = None
            while i < n and _charge_covered(items[i]):
                if chain_skip_start is None:
                    chain_skip_start = i
                i += 1  # skip the current contiguous charge chain
            while i < n:
                if _charge_covered(items[i]):
                    break  # next chain reached -> phase ends here
                it = items[i]
                q_start = it.get_start_datetime()
                q_end = it.get_end_datetime()
                if q_start.tzinfo is None:
                    q_start = q_start.replace(tzinfo=timezone.utc)
                if q_end.tzinfo is None:
                    q_end = q_end.replace(tzinfo=timezone.utc)
                if q_end > now_utc:
                    try:
                        price = float(it.get_price(convert=False))
                    except (TypeError, ValueError):
                        i += 1
                        continue
                    duration_h = (q_end - q_start).total_seconds() / 3600.0
                    quarter_wh = _net_wh_between(q_start, q_end)
                    stack.append((price, quarter_wh))
                    phase_hours += duration_h
                    phase_wh += quarter_wh
                i += 1
            info["phase_quarters"] = len(stack)

            # Battery supply for the phase: usable SOC now + the energy
            # the remainder of the CURRENT charge CHAIN can still add
            # (delivered Wh, i.e. after round-trip losses), CAPPED by
            # the pack headroom -- a chain can never charge more than
            # fits between the current SOC and full. Future chains lie
            # beyond the phase boundary -- they refill the pack for the
            # NEXT phase, not this one.
            usable_wh = 0.0
            full_wh = 0.0
            current_soc_wh = 0.0
            if self.essunit is not None:
                try:
                    current_soc_wh = float(
                        self.essunit.get_battery_current_wh() or 0)
                    min_wh = float(self.essunit.get_battery_min_wh() or 0)
                    full_wh = float(self.essunit.get_battery_full_wh() or 0)
                    usable_wh = max(0.0, current_soc_wh - min_wh)
                except Exception:
                    usable_wh = full_wh = current_soc_wh = 0.0

            # Chain remainder: minutes of charge-covered quarters from
            # now until the CURRENT charge chain ends. Adjacent charge
            # blocks merge into one chain -- the supply for the merit
            # order includes everything the rest of the chain can still
            # deliver (the rank semantics keep the decision stable and
            # taper the marginal to zero at the chain's end).
            #
            # Start at the FIRST NON-EXPIRED quarter (mirror of the
            # leading-chain fix above): expired chains earlier in the
            # list must neither seed the walk nor end it -- otherwise
            # chain_minutes collapses to 0 whenever any earlier chain
            # has expired (i.e. always after midnight), the supply
            # loses the whole chain refill and the economic rule buys
            # early-chain quarters it should defer. The chain must also
            # begin EXACTLY at that quarter -- a later (future) chain
            # refills the NEXT phase, not this one, and must not count
            # into this supply.
            chain_minutes = 0.0
            start_idx = 0
            while start_idx < n:
                q_end = items[start_idx].get_end_datetime()
                if q_end is None:
                    start_idx += 1
                    continue
                if q_end.tzinfo is None:
                    q_end = q_end.replace(tzinfo=timezone.utc)
                if q_end > now_utc:
                    break
                start_idx += 1
            for it in items[start_idx:]:
                if not _charge_covered(it):
                    break  # current chain ended (or never started)
                qs = it.get_start_datetime()
                qe = it.get_end_datetime()
                if qs.tzinfo is None:
                    qs = qs.replace(tzinfo=timezone.utc)
                if qe.tzinfo is None:
                    qe = qe.replace(tzinfo=timezone.utc)
                overlap = (qe - max(qs, now_utc)).total_seconds() / 60.0
                if overlap > 0:
                    chain_minutes += overlap
            charge_minutes = chain_minutes
            chain_energy_wh = (
                    self.charge_power_w
                    * (chain_minutes / 60.0)
                    * self.round_trip_efficiency
            )
            headroom_wh = max(0.0, full_wh - current_soc_wh)
            charge_energy_wh = min(chain_energy_wh, headroom_wh)
            supply_wh = usable_wh + charge_energy_wh

            info.update({
                "usable_soc_wh": usable_wh,
                "charge_energy_wh": charge_energy_wh,
                "supply_wh": supply_wh,
                "phase_consumption_wh": phase_wh,
                "consumption_profile": (
                    "hourly-median" if forecast_profile is not None
                    else "flat-average"),
                "profile_days": forecast_days,
                "pv_credit_wh": pv_credit_wh,
                "charge_power_w": self.charge_power_w,
                "charge_power_source": self.charge_power_source,
            })

            if not stack:
                # Nothing ahead (data gap at horizon end): keep the
                # normal block flow instead of forcing an abort.
                info["basis"] = "no-phase"
                return info

            if stats_ok:
                marginal = self._marginal_from_stack(stack, supply_wh)
                info["basis"] = "stats"
            else:
                # No usable consumption history (fresh install, wiped
                # stats): fall back to the phase-average price. Charging
                # stays possible up to an average-price-equivalent level
                # instead of degenerating into "always" or "never".
                marginal = sum(p for p, _ in stack) / len(stack)
                info["basis"] = "fallback"

            # --- Pre-load look-ahead -----------------------------------
            # The phase-local marginal above only values energy for the
            # stretch up to the NEXT charge chain. When that phase is
            # already covered (marginal 0), a cheap CURRENT window would
            # be skipped even though the phase AFTER the next chain runs
            # a deficit -- and the serving chain may be MORE expensive
            # than the current hour (cheap night, pricier midday). Look
            # one window ahead: value the current buy at the serving
            # chain's average price for that far deficit, so the pack
            # pre-loads whenever the current hour is the cheaper
            # supplier. The far deficit shrinks 1:1 with the usable SOC
            # while pre-loading, so the buy self-limits to exactly what
            # the far phase needs (pack headroom caps it physically
            # anyway). A genuinely covered horizon yields deficit <= 0
            # and keeps the phase-local marginal 0 -- covered days still
            # buy nothing.
            # NOTE (2026-10-05): the old `and i < n` gate suppressed the
            # preload look-ahead EXACTLY when the phase walk exhausted
            # the item list (phase runs from the current chain's end all
            # the way to the horizon -- no next chain found, i == n).
            # In that state the fallback below (serving = the CURRENT
            # chain's remainder, built precisely for this case on
            # 2026-10-04) never ran: the marginal stayed 0.00 and the
            # veto killed the whole running chain -- "alles olive".
            # The branch itself is fully guarded (`serving_prices and
            # far_stack`, deficit check), so the gate is removed.
            if stats_ok and (marginal is None or marginal <= 0.0):
                serving_prices = []
                serving_offers = []  # (raw price, delivered Wh) per quarter
                j = i
                while j < n and _charge_covered(items[j]):
                    qe = items[j].get_end_datetime()
                    if qe.tzinfo is None:
                        qe = qe.replace(tzinfo=timezone.utc)
                    if qe > now_utc:
                        try:
                            price = float(items[j].get_price(convert=False))
                            qs = items[j].get_start_datetime()
                            if qs.tzinfo is None:
                                qs = qs.replace(tzinfo=timezone.utc)
                            overlap_h = max(
                                0.0, (qe - max(qs, now_utc)).total_seconds()
                                / 3600.0)
                            serving_prices.append(price)
                            serving_offers.append((price, self.charge_power_w
                                                   * overlap_h
                                                   * self.round_trip_efficiency))
                        except (TypeError, ValueError):
                            pass
                    j += 1
                if not serving_prices and chain_skip_start is not None:
                    # Chain-fallback (2026-10-04): the phase walk
                    # SKIPPED the running/planned chain (i sits behind
                    # it) -- its remaining quarters ARE the serving
                    # chain. Without them serving stayed empty, the
                    # marginal collapsed to 0 and the veto killed
                    # exactly the chain the math relied on ("all
                    # olive" at 35% SOC; correct again after a
                    # restart because the anchor then fit).
                    j = chain_skip_start
                    while j < n and _charge_covered(items[j]):
                        qe = items[j].get_end_datetime()
                        if qe.tzinfo is None:
                            qe = qe.replace(tzinfo=timezone.utc)
                        if qe > now_utc:
                            try:
                                price = float(
                                    items[j].get_price(convert=False))
                                qs = items[j].get_start_datetime()
                                if qs.tzinfo is None:
                                    qs = qs.replace(tzinfo=timezone.utc)
                                overlap_h = max(0.0, (qe - max(
                                    qs, now_utc)).total_seconds() / 3600.0)
                                serving_prices.append(price)
                                serving_offers.append((price, self.
                                                       charge_power_w
                                                       * overlap_h
                                                       * self.
                                                       round_trip_efficiency))
                            except (TypeError, ValueError):
                                pass
                        j += 1
                far_stack = []
                k = j
                while k < n:
                    if _charge_covered(items[k]):
                        break  # window after the far phase -> not ours
                    it = items[k]
                    qs = it.get_start_datetime()
                    qe = it.get_end_datetime()
                    if qs.tzinfo is None:
                        qs = qs.replace(tzinfo=timezone.utc)
                    if qe.tzinfo is None:
                        qe = qe.replace(tzinfo=timezone.utc)
                    if qe > now_utc:
                        try:
                            price = float(it.get_price(convert=False))
                        except (TypeError, ValueError):
                            k += 1
                            continue
                        far_stack.append(
                            (price, _net_wh_between(qs, qe)))
                    k += 1
                deficit_wh = 0.0
                if serving_prices and far_stack:
                    # Pack state when the serving chain starts: the
                    # current phase drains the battery by exactly the
                    # stack Wh already weighed per quarter above
                    # (profile shape or flat average).
                    soc_at_chain = max(0.0, usable_wh - phase_wh)
                    deficit_wh = (
                        sum(wh for _, wh in far_stack) - soc_at_chain)
                    if deficit_wh > 0.0:
                        serving_avg = (
                            sum(serving_prices) / len(serving_prices))
                        cut_price = self._merit_cut(
                            serving_offers, deficit_wh, serving_avg)
                        # Marginal on the input side (RTE-divided) so the
                        # veto can compare the raw quarter price directly.
                        eff_marginal = (
                            cut_price / self.round_trip_efficiency
                            + self._battery_wear_cost_internal())
                        if eff_marginal > (marginal or 0.0):
                            marginal = eff_marginal
                            info["basis"] = "preload"
                            info["preload_deficit_wh"] = deficit_wh
                            info["serving_chain_price"] = serving_avg
                if deficit_wh <= 0.0:
                    # Pack sits below the scheduler target: buy now
                    # only if no CHEAPER future charging quarter can
                    # fill the target gap. Merit-correct (2026-10-05):
                    # the reference is a cut over ALL future charging
                    # quarters (later ones of the running chain + all
                    # following chains), not just the nearest chain --
                    # a window used to pass its own test (02:00 @ 35.5
                    # vs itself) and the night blocks never vetoed
                    # against a 25-31 ct midday chain.
                    target_soc = (self.essunit.get_scheduler_soc()
                                  if self.essunit else None)
                    current_soc = (self.essunit.get_soc()
                                   if self.essunit else None)
                    if (target_soc and current_soc is not None
                            and current_soc < target_soc
                            and full_wh > 0):
                        gap_wh = max(
                            0.0,
                            (float(target_soc) - float(current_soc))
                            / 100.0 * full_wh)
                        offers = []
                        for it in items:
                            if not _charge_covered(it):
                                continue
                            qs = it.get_start_datetime()
                            qe = it.get_end_datetime()
                            if qs is None or qe is None:
                                continue
                            if qs.tzinfo is None:
                                qs = qs.replace(tzinfo=timezone.utc)
                            if qe.tzinfo is None:
                                qe = qe.replace(tzinfo=timezone.utc)
                            if qs <= now_utc:
                                continue  # running quarter: not an alternative
                            try:
                                price = float(it.get_price(convert=False))
                            except (TypeError, ValueError):
                                continue
                            offers.append((
                                price,
                                self.charge_power_w
                                * (qe - qs).total_seconds() / 3600.0
                                * self.round_trip_efficiency))
                        cut_price = self._merit_cut(offers, gap_wh, None)
                        if cut_price is not None:
                            eff_marginal = (
                                cut_price / self.round_trip_efficiency
                                + self._battery_wear_cost_internal())
                            if eff_marginal > (marginal or 0.0):
                                marginal = eff_marginal
                                info["basis"] = "preload"
                                info["serving_chain_price"] = cut_price

            # Far-stack PV credits accumulate in the preload block
            # above, after the info.update copy -- refresh the total.
            info["pv_credit_wh"] = pv_credit_wh
            info["marginal_price"] = marginal
            if marginal is not None and marginal > 0:
                # Highest quarter price still worth charging:
                # cur / eff + wear <= marginal
                #   <=>  cur <= (marginal - wear) * eff
                info["threshold_quarter_price"] = max(
                    0.0,
                    marginal - self._battery_wear_cost_internal()
                ) * self.round_trip_efficiency
            return info
        except Exception as e:
            self.logger.log.warning(
                f"Economic context computation failed: {e}. "
                "Economic rule inactive this cycle."
            )
            info["basis"] = "error"
            return info

    def _abort_charging_economic(self):
        """
        True when charging the current quarter is not worth it: the
        quarter price divided by the round-trip efficiency exceeds the
        marginal displaced price of the upcoming expensive phase.

        Precondition: no veto while the pack cannot cover the demand
        until the cheaper refill (bridge check).
        """
        if not self._charge_window_bridge_feasible():
            self.logger.log.debug(
                "Economic veto skipped: the pack cannot bridge the "
                "foreseeable consumption until the next charge window "
                "(bridge check)."
            )
            return False
        marginal = self.economic_info.get("marginal_price")
        cur = self.items.get_current_price(convert=False)
        if cur is None or marginal is None:
            return False
        try:
            effective = (float(cur) / self.round_trip_efficiency
                         + self._battery_wear_cost_internal())
        except (TypeError, ZeroDivisionError, ValueError):
            return False
        should_abort = effective > marginal
        if should_abort:
            self.logger.log.info(
                f"Economic abort: quarter {self._cent_str(cur)} ct "
                f"(eff. {self._cent_str(effective)} ct after RTE+wear) "
                f"> marginal {self._cent_str(marginal)} ct "
                f"(basis: {self.economic_info.get('basis')}, "
                f"supply {self.economic_info.get('supply_wh', 0):.0f} Wh vs "
                f"phase {self.economic_info.get('phase_consumption_wh', 0):.0f} Wh)."
            )
            self._record_abort_fired("economic")
        return should_abort

    def _cent_str(self, potency_value):
        """Format an internal potency-scale price value as a
        human-readable Cent/kWh string. Utils.millicent_to_cent returns
        a formatted STRING, so a plain :.2f on its result fails."""
        try:
            return f"{float(Utils.millicent_to_cent(potency_value)):.2f}"
        except (TypeError, ValueError):
            return "?"

    def _abort_charging_above_economic_ceiling(self):
        """
        Outlier leash for the economic strategy: never charge above
        economic_price_ceiling regardless of the marginal math. This
        protects against broken price feeds (bogus 500 ct quarters),
        NOT against genuinely expensive -- but real -- days.
        """
        try:
            ceiling = Utils.convert_to_millicents(
                float(getattr(self.config, "economic_price_ceiling", 60))
            )
        except (TypeError, ValueError):
            ceiling = Utils.convert_to_millicents(60)
        cur = self.items.get_current_price(convert=False)
        if cur is None:
            return False
        try:
            return int(cur) > ceiling
        except (TypeError, ValueError):
            return False

    def get_economic_info(self):
        """
        Economic context in DISPLAY units (Cent/kWh) for the web layer
        and the /api/battery endpoint. Safe to call anytime.
        """
        info = dict(self.economic_info or {})
        for key in ("marginal_price", "threshold_quarter_price",
                    "serving_chain_price"):
            value = info.get(key)
            if value is None:
                info[key] = None
            else:
                try:
                    info[key] = round(float(Utils.millicent_to_cent(value)), 3)
                except (TypeError, ValueError):
                    info[key] = None
        info["round_trip_efficiency"] = self.round_trip_efficiency
        info["charge_power_w"] = round(self.charge_power_w, 1)
        info["charge_power_source"] = self.charge_power_source
        shadow = getattr(self, "_simulation_shadow", None)
        if shadow is not None:
            info["simulation_shadow"] = shadow
        return info

    def get_economic_projection(self):
        """
        Cached wrapper: one Conditions instance serves exactly one
        evaluation cycle, and the chart state publish asks for the
        projection right after the charging evaluation (which may
        already have computed it for the simulation shadow). The
        chronological simulation runs at most once per instance.
        """
        if "_economic_projection_cache" in self.__dict__:
            return self.__dict__["_economic_projection_cache"]
        result = self._compute_economic_projection()
        self.__dict__["_economic_projection_cache"] = result
        return result

    def _compute_economic_projection(self):
        """
        Per-quarter buy/skip verdicts for the FUTURE charge windows,
        for the web chart/API (green/olive). NOT the live marginal:
        that one is only valid for the CURRENT quarter -- marginal 0
        means "the pack covers the horizon NOW", and painted
        day-wide it vetoes EVERY charge hour ("all olive",
        2026-10-05: 90% pack, 25 ct midday chain) even though the
        cheapest windows DO charge once the pack drains through the
        expensive phases.

        Chronological simulation with the same math as the live
        branches: the pack starts at the current SOC, drains by the
        reference consumption profile (flat average fallback) net of
        forecasted PV through non-charge (and vetoed charge)
        quarters and refills by charge power * RTE per bought
        quarter. Each chain first faces the BRIDGE CHECK (mirror of
        the live precondition): a chain the pack cannot bridge until
        the next window charges outright. Otherwise each charge
        quarter faces the live tests in order:
        SOC-target latch (trip/resume), survival deficit vs the
        phase after the chain (merit cut over the chain's own
        remaining quarters), else the merit cut over the cheaper
        FUTURE quarters for the gap to the scheduler target (the
        running quarter is not its own alternative; the RTE cancels
        on both comparison sides). The outlier ceiling always
        applies.

        Returns {local_date_iso: {"hour:quarter": buy_bool}} for
        the charge-covered quarters from now to the data horizon,
        or None when the projection cannot run (non-economic
        strategy, no consumption history, no ESS reads): the web
        layer then falls back to the live marginal veto.
        """
        if self.charging_strategy != "economic":
            return None
        try:
            from datetime import datetime, timezone
            from core.timeutilities import TimeUtilities

            now_utc = datetime.now(timezone.utc)
            items = [
                it for it in self.items.get_current_list()
                if it.get_start_datetime() is not None
                and it.get_end_datetime() is not None
            ]
            items.sort(key=lambda it: it.get_start_datetime())
            n = len(items)

            hourly_avg_w = self._watt_average(self.statsmanager.get_data(
                "powerconsumption", "hourly_watt_average"))
            if hourly_avg_w <= 0.0 or self.essunit is None:
                return None
            profile, _ref_day = self._reference_consumption_profile()

            def _wh_between(start_dt, end_dt):
                # Net drain: forecasted PV inside the window offsets
                # load, floored at 0 (same conservative credit as the
                # live stack -- surplus PV never raises the simulated
                # pack). Bought charge quarters refill separately
                # below, so PV there is not double-counted.
                if profile is not None:
                    load_wh = self._profile_wh_between(
                        profile, start_dt, end_dt)
                else:
                    load_wh = hourly_avg_w * (
                        end_dt - start_dt).total_seconds() / 3600.0
                pv_wh = self._pv_forecast_wh_between(start_dt, end_dt)
                return max(0.0, load_wh - max(0.0, pv_wh))
            current_soc_wh = float(
                self.essunit.get_battery_current_wh() or 0)
            min_wh = float(self.essunit.get_battery_min_wh() or 0)
            full_wh = float(self.essunit.get_battery_full_wh() or 0)
            if full_wh <= 0.0 or current_soc_wh <= 0.0:
                return None
            target_soc = self.essunit.get_scheduler_soc()
            if target_soc is None:
                return None
            target_soc = float(target_soc)

            rte = float(self.round_trip_efficiency or 0.0)
            power_w = float(self.charge_power_w or 0.0)
            if rte <= 0.0 or power_w <= 0.0:
                return None

            try:
                gap_pct = max(0.0, float(getattr(
                    self.config, "soc_target_resume_gap_percent", 2.0)))
            except (TypeError, ValueError):
                gap_pct = 2.0
            target_abs = target_soc / 100.0 * full_wh
            trip_abs = (target_soc - self._soc_target_tolerance_percent()) \
                / 100.0 * full_wh
            resume_abs = trip_abs - gap_pct / 100.0 * full_wh
            try:
                ceiling = Utils.convert_to_millicents(float(
                    getattr(self.config, "economic_price_ceiling", 60)))
            except (TypeError, ValueError):
                ceiling = Utils.convert_to_millicents(60)

            def _qdt(it):
                qs = it.get_start_datetime()
                qe = it.get_end_datetime()
                if qs.tzinfo is None:
                    qs = qs.replace(tzinfo=timezone.utc)
                if qe.tzinfo is None:
                    qe = qe.replace(tzinfo=timezone.utc)
                return qs, qe

            def _price(it):
                try:
                    return float(it.get_price(convert=False))
                except (TypeError, ValueError):
                    return None

            def _offer(idx):
                pp = _price(items[idx])
                if pp is None:
                    return None
                s2, e2 = _qdt(items[idx])
                return (pp, power_w
                        * (e2 - s2).total_seconds() / 3600.0
                        * rte)

            # Same anchor as the economic walk: the first
            # non-expired quarter.
            start = 0
            while start < n:
                if _qdt(items[start])[1] > now_utc:
                    break
                start += 1
            if start >= n:
                return None

            # Chains of contiguous charge quarters, each with the
            # far-phase consumption until the next chain (or the
            # data end) -- same chain/phase model as the walk. own_wh is
            # the chain's OWN consumption (its quarters), needed by the
            # bridge check below ("without charging, what does the pack
            # have to serve?").
            chains = []
            i = start
            while i < n:
                if not self._item_charge_covered(items[i]):
                    i += 1
                    continue
                j = i
                while j < n and self._item_charge_covered(items[j]):
                    j += 1
                far_wh = 0.0
                k = j
                while k < n and not self._item_charge_covered(items[k]):
                    s2, e2 = _qdt(items[k])
                    far_wh += _wh_between(s2, e2)
                    k += 1
                own_wh = 0.0
                for k in range(i, j):
                    s2, e2 = _qdt(items[k])
                    own_wh += _wh_between(s2, e2)
                chains.append((i, j, far_wh, own_wh))
                i = j

            def _chain_of(idx):
                for a, b, fw, ow in chains:
                    if a <= idx < b:
                        return a, b, fw, ow
                return None

            bridge_verdict = {}  # chain start -> live bridge verdict
            pack = current_soc_wh
            latched = bool(type(self)._soc_target_latched)
            projection = {}
            for i in range(start, n):
                it = items[i]
                qs, qe = _qdt(it)
                dur_h = (qe - qs).total_seconds() / 3600.0
                if dur_h <= 0.0:
                    continue
                if not self._item_charge_covered(it):
                    pack = max(min_wh, pack - _wh_between(qs, qe))
                    continue
                price = _price(it)
                if price is None:
                    continue
                local = TimeUtilities.convert_utc_to_local(qs, False)
                if local is None:
                    continue
                day_map = projection.setdefault(
                    local.date().isoformat(), {})
                key = "%d:%d" % (local.hour, local.minute // 15)

                buy = False
                if latched and pack <= resume_abs:
                    latched = False
                if pack >= trip_abs:
                    latched = True
                bridge_ok = True
                if not latched:
                    cut = None
                    chain = _chain_of(i)
                    if chain is not None:
                        a, b, far_wh, own_wh = chain
                        bridge_ok = bridge_verdict.get(a)
                        if bridge_ok is None:
                            # Without charging, THIS chain's own
                            # quarters plus the far phase have to come
                            # out of the pack. Same reserve as the live
                            # check (10 % of the pack).
                            bridge_ok = max(0.0, pack - min_wh) >= (
                                own_wh + far_wh + 0.10 * pack)
                            bridge_verdict[a] = bridge_ok
                        if bridge_ok:
                            deficit_wh = far_wh - max(0.0, pack - min_wh)
                            if deficit_wh > 0.0:
                                # Survival: this chain must refill for
                                # the phase after it -- merit cut over
                                # its own remaining quarters (the
                                # running quarter included, like the
                                # live serving offers).
                                offers = []
                                for k in range(i, b):
                                    offer = _offer(k)
                                    if offer is not None:
                                        offers.append(offer)
                                cut = self._merit_cut(
                                    offers, deficit_wh, None)
                            else:
                                # Buffer: cheaper future quarters fill
                                # the gap to the scheduler target.
                                gap_wh = max(0.0, target_abs - pack)
                                if gap_wh > 0.0:
                                    offers = []
                                    for k in range(i + 1, n):
                                        if not self._item_charge_covered(
                                                items[k]):
                                            continue
                                        offer = _offer(k)
                                        if offer is not None:
                                            offers.append(offer)
                                    cut = self._merit_cut(
                                        offers, gap_wh, None)
                    if bridge_ok:
                        if (cut is not None and price <= cut
                                and price <= ceiling):
                            buy = True
                    elif price <= ceiling:
                        # Bridge check failed: the pack cannot hold out
                        # until the next window, so the chain charges
                        # regardless of the (now meaningless) price
                        # comparison. The outlier ceiling still applies.
                        buy = True
                    if buy:
                        pack = min(full_wh, pack + power_w * dur_h * rte)
                if not buy:
                    # Vetoed charge window: with the discharge
                    # fall-through active (discharge_fallthrough_
                    # on_charge_veto, surplus rules decide), an
                    # allowed discharge -> FREE self-consumption:
                    # the battery serves the loads, the pack drains.
                    pack = max(min_wh, pack - _wh_between(qs, qe))
                day_map[key] = buy
            return projection if projection else None
        except Exception:
            return None

    def _simulation_shadow_compare(self, live_economic_abort):
        """
        Simulation shadow (observation only, never controls): compare
        the live marginal verdict for the CURRENT quarter against the
        chronological projection's buy/skip verdict for the same
        quarter. buy=True in the projection corresponds to
        live_economic_abort=False. Comparable only inside a
        charge-covered quarter (the projection carries verdicts only
        there). The full comparison rides along in
        economic_info["simulation_shadow"]; disagreements are logged
        at INFO so a week of shadow mode can be grepped from the
        device log. Any failure leaves control untouched.
        """
        shadow = {
            "comparable": False,
            "live_buy": None,
            "sim_buy": None,
            "agree": None,
            "quarter": None,
        }
        try:
            if getattr(self, "charging_strategy", None) != "economic":
                self._simulation_shadow = shadow
                return shadow
            projection = self.get_economic_projection()
            if not projection:
                self._simulation_shadow = shadow
                return shadow
            from datetime import datetime, timezone
            now_utc = datetime.now(timezone.utc)
            current = None
            for it in self.items.get_current_list():
                qs = it.get_start_datetime()
                qe = it.get_end_datetime()
                if qs is None or qe is None:
                    continue
                if qs.tzinfo is None:
                    qs = qs.replace(tzinfo=timezone.utc)
                if qe.tzinfo is None:
                    qe = qe.replace(tzinfo=timezone.utc)
                if qs <= now_utc < qe:
                    current = it
                    break
            if current is None or not self._item_charge_covered(current):
                self._simulation_shadow = shadow
                return shadow
            from core.timeutilities import TimeUtilities
            local = TimeUtilities.convert_utc_to_local(
                current.get_start_datetime(), False)
            if local is None:
                self._simulation_shadow = shadow
                return shadow
            day_iso = local.date().isoformat()
            key = "%d:%d" % (local.hour, local.minute // 15)
            sim_buy = projection.get(day_iso, {}).get(key)
            if sim_buy is None:
                self._simulation_shadow = shadow
                return shadow
            live_buy = not bool(live_economic_abort)
            shadow.update({
                "comparable": True,
                "live_buy": live_buy,
                "sim_buy": bool(sim_buy),
                "agree": live_buy == bool(sim_buy),
                "quarter": f"{day_iso} {key}",
            })
            self._simulation_shadow = shadow
            if shadow["agree"]:
                self.logger.log.debug(
                    f"Simulation shadow: agree on quarter "
                    f"{shadow['quarter']} (buy={live_buy})."
                )
            else:
                self.logger.log.info(
                    f"Simulation shadow DISAGREE on quarter "
                    f"{shadow['quarter']}: live economic buy="
                    f"{live_buy} vs simulation buy={bool(sim_buy)} "
                    f"(control unchanged, shadow observation only)."
                )
            return shadow
        except Exception as e:
            self.logger.log.debug(
                f"Simulation shadow comparison failed: {e}. "
                "Control unchanged."
            )
            self._simulation_shadow = shadow
            return shadow

    def _window_avg_price_milli(self, win_start, win_end):
        """
        Overlap-weighted average quarter price (internal potency scale)
        of an hour window. None when no priced item overlaps the window.
        """
        from datetime import timezone

        total = 0.0
        minutes = 0.0
        for it in self.items.get_current_list():
            qs = it.get_start_datetime()
            qe = it.get_end_datetime()
            if qs is None or qe is None:
                continue
            if qs.tzinfo is None:
                qs = qs.replace(tzinfo=timezone.utc)
            if qe.tzinfo is None:
                qe = qe.replace(tzinfo=timezone.utc)
            overlap = (min(qe, win_end) - max(qs, win_start)).total_seconds() / 60.0
            if overlap <= 0:
                continue
            try:
                price = float(it.get_price(convert=False))
            except (TypeError, ValueError):
                continue
            total += price * overlap
            minutes += overlap
        if minutes <= 0:
            return None
        return total / minutes

    def _price_blocks_window(self, window_price_milli):
        """
        Apply the active charging strategy's price rule to an hour
        window's average price (internal potency scale). True when the
        strategy would refuse to charge that window.
        """
        if window_price_milli is None:
            return False
        try:
            if self.charging_strategy == "economic":
                marginal = self.economic_info.get("marginal_price")
                if marginal is None:
                    return False
                return (window_price_milli / self.round_trip_efficiency
                        + self._battery_wear_cost_internal()) > marginal
            cap = Utils.convert_to_millicents(
                float(self.config.charging_price_hard_cap)
            )
            if cap is None:
                return False
            return window_price_milli > cap
        except (TypeError, ValueError):
            return False


    def _abort_charging_soc_target_reached(self):
        """
        True if the battery has already reached (or exceeded) the SOC
        target configured in the Victron Scheduler. Always-on safety:
        there's no scenario where charging past this target is useful,
        and without the check SEUSS keeps reporting "charging on" while
        the inverter has nothing to do.

        Reads the live values:
          * current_soc           -- via essunit.get_soc()
          * scheduler_soc target  -- via essunit.get_scheduler_soc()

        Falls back to "don't abort" on any read failure, so a transient
        D-Bus glitch can't lock charging out entirely.

        Includes a configurable tolerance (soc_target_tolerance_percent,
        default 1%) so the abort doesn't oscillate around the threshold
        due to SOC measurement noise.

        Resume hysteresis (soc_target_resume_gap_percent, default 2%):
        the abort LATCHES once tripped and only releases when the SOC
        falls below target - tolerance - gap. Without it the band at the trip
        boundary has zero width -- observed live as 5-minute
        grid-charge bursts with two SD Day-writes each (2026-10-05).
        """
        try:
            if not self.essunit:
                return False
            current_soc = self.essunit.get_soc()
            scheduler_soc = self.essunit.get_scheduler_soc()
            if current_soc is None or scheduler_soc is None:
                return False

            try:
                gap = float(getattr(
                    self.config, "soc_target_resume_gap_percent", 2.0))
            except (TypeError, ValueError):
                gap = 2.0
            if gap < 0.0:
                gap = 0.0

            # Latch lives on the class: Conditions objects are rebuilt
            # per evaluation cycle, instance state would be lost.
            cls = type(self)
            trip_at = float(scheduler_soc) \
                - self._soc_target_tolerance_percent()
            resume_below = trip_at - gap
            soc = float(current_soc)

            if not cls._soc_target_latched:
                if soc >= trip_at:
                    cls._soc_target_latched = True
                    self.logger.log.info(
                        f"SOC-target abort: current_soc={current_soc}% "
                        f">= scheduler_soc_target={scheduler_soc}% "
                        f"(with 1% tolerance), charging is unnecessary."
                    )
                    self._record_abort_fired("soc_target")
                    return True
                return False

            if soc <= resume_below:
                cls._soc_target_latched = False
                self.logger.log.info(
                    f"SOC-target resume: current_soc={current_soc}% < "
                    f"{resume_below:.1f}% (target {float(scheduler_soc):.0f}%), "
                    f"charging allowed again."
                )
                return False
            return True
        except Exception as e:
            self.logger.log.warning(
                f"SOC-target abort check failed: {e}. "
                "Keeping charging allowed."
            )
            return False

    def _abort_switching_block_above_hard_cap(self):
        return self._current_quarter_above_hard_cap()

    def _abort_charging_solar_forecast_sufficient(self):
        """
        True if BOTH of these hold:
          (a) Today's + tomorrow's adjusted solar forecast covers at
              least two days of average consumption.
          (b) Current battery SOC alone covers consumption until the
              next "solar event" (sunrise tomorrow if we're past sunset
              today, end of today's daylight otherwise) plus a safety
              margin.

        The double check is on purpose. Either condition alone has a
        well-known failure mode:

          * (a) alone fails when the day is mostly over -- we'd skip
            charging tonight on the strength of "tomorrow will be
            sunny", then drain the battery overnight.
          * (b) alone fails on a streak of bad-weather days -- the SOC
            check works for the next 12h but doesn't see that day 2/3/4
            won't recharge either.

        Combining them means we only skip charging when we're in the
        comfort zone on BOTH the long horizon (forecast) and the short
        horizon (battery). Anything else -> charging stays allowed.

        Returns False on any error or missing data, which is the safe
        side: we'd rather charge a battery we didn't need to than skip
        charging we did need.
        """
        try:
            sd = self.solardata
            if sd is None:
                return False

            # ---- (a) Two-day horizon: forecast vs consumption ----
            forecast_today = sd.forecast_today_wh or 0.0
            forecast_tomorrow = sd.forecast_tomorrow_wh or 0.0
            total_forecast_wh = forecast_today + forecast_tomorrow

            # Consumption baseline. `daily_watt_average` from the stats
            # manager is the projected hourly-average consumption in
            # Wh/h (despite the name -- see
            # PowerConsumptionBase.get_daily_average which divides
            # projected daily Wh by 24). So:
            #   avg_hourly_wh        = avg_list[0]   # Wh per hour
            #   one-day consumption  = avg_hourly_wh * 24
            #   two-day consumption  = avg_hourly_wh * 48
            avg_list = self.statsmanager.get_data(
                "powerconsumption", "daily_watt_average"
            )
            avg_hourly_wh = (
                round(avg_list[0], 2)
                if isinstance(avg_list, (list, tuple)) and avg_list
                else 0.0
            )

            # If we have no consumption history yet (fresh install,
            # stats reset, etc.) we can't honestly evaluate either
            # condition. Defer -- charging stays allowed until we have
            # data to reason about.
            if avg_hourly_wh <= 0:
                self.logger.log.debug(
                    "Solar abort: no consumption history yet, "
                    "keeping charging allowed."
                )
                return False

            two_day_consumption_wh = avg_hourly_wh * 48.0

            condition_a = total_forecast_wh >= two_day_consumption_wh

            # ---- (b) Short horizon: SOC vs consumption-until-solar ----
            from core.timeutilities import TimeUtilities
            now = TimeUtilities.get_now()

            target_dt = self._next_solar_target(now)
            if target_dt is None:
                # Missing sunrise/sunset data -> can't safely evaluate.
                self.logger.log.debug(
                    "Solar abort: sunrise/sunset data missing, "
                    "keeping charging allowed."
                )
                return False

            hours_until_solar = max(
                (target_dt - now).total_seconds() / 3600.0, 0.0
            )

            # Required reserve in Wh: hourly avg * hours-until-solar +
            # 10% safety buffer (mirrors the discharge-side calculation).
            required_until_solar_wh = (
                avg_hourly_wh * hours_until_solar * 1.10
            )

            current_soc_wh = (
                self.essunit.get_battery_current_wh()
                if self.essunit else 0
            ) or 0
            min_soc_wh = (
                self.essunit.get_battery_min_wh()
                if self.essunit else 0
            ) or 0

            usable_soc_wh = max(0.0, current_soc_wh - min_soc_wh)

            condition_b = usable_soc_wh >= required_until_solar_wh

            self.logger.log.debug(
                f"Solar abort check: "
                f"(a) forecast={total_forecast_wh:.0f}Wh "
                f"vs 2-day consumption={two_day_consumption_wh:.0f}Wh "
                f"-> {condition_a}; "
                f"(b) usable_soc={usable_soc_wh:.0f}Wh "
                f"vs required_until_solar={required_until_solar_wh:.0f}Wh "
                f"(over {hours_until_solar:.1f}h) -> {condition_b}"
            )

            result = condition_a and condition_b
            if result:
                # Log the same numbers at INFO so the user sees WHY
                # the skip fired without having to flip the log level.
                self.logger.log.info(
                    f"Solar-abort details: "
                    f"forecast={total_forecast_wh:.0f}Wh, "
                    f"2-day-consumption={two_day_consumption_wh:.0f}Wh, "
                    f"usable_soc={usable_soc_wh:.0f}Wh, "
                    f"required_until_solar={required_until_solar_wh:.0f}Wh "
                    f"(over {hours_until_solar:.1f}h)."
                )
                self._record_abort_fired("solar_forecast")
            return result

        except Exception as e:
            self.logger.log.error(
                f"Solar forecast abort check failed: {e}. "
                "Keeping charging allowed."
            )
            return False

    def _next_solar_target(self, now):
        """
        Return the next "meaningful solar event" datetime (in local
        timezone) the battery has to hold out for. We always use
        tomorrow's sunrise as the conservative target -- the SOC has to
        last through the rest of today AND the night, because today's
        remaining yield may be small.

        Returns None if sunrise data is missing or unparseable.
        """
        sd = self.solardata
        if sd is None:
            return None

        sunrise_str = sd.sunrise_tomorrow_day
        if not sunrise_str:
            return None

        from datetime import datetime
        from core.timeutilities import TimeUtilities

        try:
            naive = datetime.strptime(sunrise_str, "%Y-%m-%dT%H:%M")
            # OpenMeteo returns sunrise in the requested timezone (we
            # pass `timezone=config.time_zone`), so the naive value is
            # already wall-clock local time. Attach the same tz that
            # `now` carries so the subtraction below is valid. With
            # pytz that needs localize(), not replace().
            tz = getattr(TimeUtilities, "TZ", None)
            if tz is not None and hasattr(tz, "localize"):
                return tz.localize(naive)
            # Fallback for non-pytz tzinfo (e.g. zoneinfo)
            return naive.replace(tzinfo=tz) if tz else naive
        except (ValueError, TypeError) as e:
            self.logger.log.debug(
                f"Solar abort: cannot parse sunrise '{sunrise_str}': {e}"
            )
            return None

    # ------------------------------------------------------------------
    # Battery-range abort
    # ------------------------------------------------------------------

    def _abort_charging_battery_covers_expensive_phase(self):
        """
        Skip the current charge attempt if the battery's currently-usable
        SOC alone covers consumption all the way through the upcoming
        expensive phase, until the next charge cluster (the next time
        SEUSS would actively charge).

        "Expensive phase" =
            from now until the start of the next cheap charge cluster
            (regardless of price -- it's the next moment SEUSS would
            actively charge, which ends the phase by definition).

        Here we look at the actual horizon: we don't care if the next
        charge cluster is cheaper; we just care that there IS one
        coming, because that's when we'd be re-charging anyway.

        Conservative on purpose: doesn't model how much the next
        charge cluster will recharge. Only counts what's already in
        the pack. So a True here is genuinely safe -- if the user has
        enough headroom right now to bridge the entire expensive phase
        AND maintain min_soc, charging now is unnecessary.

        Returns False (= don't skip) on missing data.
        """
        try:
            if not self._charge_blocks:
                return False

            # Find the next charge cluster after now -- any price is
            # fine, because the question is "when do we next get to
            # actively charge again?" not "is it cheaper than now?".
            from datetime import datetime, timezone
            now_utc = datetime.now(timezone.utc)

            # Read the current quarter's price so we can filter out
            # "fake" charge clusters -- ones that are cheaper than the
            # rest of the expensive phase but NOT cheaper than the
            # current quarter. Waiting for a "shelter" that isn't
            # actually cheaper than right now is worse than charging
            # right now, since it also uses up the battery in between.
            cur_price_mc = None
            try:
                cur_price_mc = self.items.get_current_price(convert=False)
                if cur_price_mc is not None:
                    cur_price_mc = int(cur_price_mc)
            except (TypeError, ValueError):
                cur_price_mc = None

            future_charge_blocks = []
            for blk in self._charge_blocks:
                if blk.is_expired():
                    continue
                blk_start = blk.get_start_datetime()
                if blk_start is None:
                    continue
                if blk_start.tzinfo is None:
                    blk_start = blk_start.replace(tzinfo=timezone.utc)
                if blk_start <= now_utc:
                    # Active or already-started cluster -- treat as now.
                    continue
                future_charge_blocks.append((blk_start, blk))

            if not future_charge_blocks:
                # No future charge cluster known -- can't define the
                # phase end. Don't skip; let the normal evaluation
                # handle the current cycle.
                return False

            future_charge_blocks.sort(key=lambda x: x[0])
            future_charge_starts = [s for s, _ in future_charge_blocks]

            # ------------------------------------------------------------
            # Filter "fake shelters" out of the list of future clusters
            # ------------------------------------------------------------
            # A "fake shelter" is a future charge cluster that:
            #   (a) is priced HIGHER than the current quarter, OR
            #   (b) is a short (1h) island surrounded by expensive
            #       quarters on BOTH sides -- i.e. it doesn't mark the
            #       real end of the expensive phase.
            #
            # Without this filter, SEUSS would skip charging right now
            # (28.93 ct) because a single 1h cluster later (e.g. 29.23 ct
            # at 18:00) is technically classified as a "charge cluster"
            # by the top-N-cheap-quarters logic. But that cluster is
            # neither cheaper than now nor a real safe harbour: 14 more
            # expensive hours follow it. If we wait, we waste battery
            # and end up paying MORE for the top-up.
            #
            # A cluster is only a valid shelter if it's cheaper than
            # now AND either (i) contiguous with a run of cluster hours
            # that adds up to enough headroom, or (ii) followed by a
            # sustained cheap window. We approximate "(i) or (ii)" with:
            # the cluster's own duration + the gap until the NEXT
            # cluster (or price-list end) has to represent a >=1.5h
            # cheap window.
            filtered_blocks = []
            for i, (start_i, blk_i) in enumerate(future_charge_blocks):
                try:
                    blk_price = int(blk_i.get_avg_price(convert=False))
                except (TypeError, ValueError):
                    # Can't judge price -- keep to be safe (matches old
                    # behaviour before this filter existed).
                    filtered_blocks.append((start_i, blk_i))
                    continue

                # Filter (a): must be cheaper than current quarter.
                if cur_price_mc is not None and blk_price >= cur_price_mc:
                    continue

                # Filter (b): must not be a lone 1h island. Check gap
                # BACK to previous kept cluster and FORWARD to next
                # future cluster.
                blk_end = blk_i.get_end_datetime()
                if blk_end is not None and blk_end.tzinfo is None:
                    blk_end = blk_end.replace(tzinfo=timezone.utc)
                blk_dur_h = 0.0
                if blk_end is not None:
                    blk_dur_h = max(
                        0.0, (blk_end - start_i).total_seconds() / 3600
                    )

                # Distance to next future cluster. If none, we treat
                # it as "far enough" -- last cluster in the list is
                # implicitly a shelter.
                gap_forward_h = None
                if i + 1 < len(future_charge_blocks):
                    next_start = future_charge_blocks[i + 1][0]
                    gap_forward_h = max(
                        0.0, (next_start - blk_end).total_seconds() / 3600
                    ) if blk_end is not None else 0.0

                # A short (<=1h) cluster followed within 1.5h by another
                # cluster is an island: not a real end of the expensive
                # phase. Skip it.
                if (
                    blk_dur_h <= 1.0
                    and gap_forward_h is not None
                    and gap_forward_h < 1.5
                ):
                    continue

                filtered_blocks.append((start_i, blk_i))

            if not filtered_blocks:
                # No valid shelter in sight -- the entire remaining
                # horizon is expensive relative to right now. We can't
                # skip; charge now.
                self.logger.log.debug(
                    "Expensive-phase abort: no valid cheaper shelter "
                    "found in future clusters (all higher than current "
                    "price or fake 1h islands). Allowing charge."
                )
                return False

            # Replace future_charge_starts with the filtered set so the
            # subsequent gap-based phase_end selection walks only real
            # shelters.
            future_charge_starts = [s for s, _ in filtered_blocks]

            # Find the next REAL expensive phase. The naive
            # `min(future_charge_starts)` would be the next cluster --
            # but if cheap hours run consecutively (e.g. 11, 12, 13, 14
            # are all charge clusters), the gap between them is only
            # one hour and the bridge would always evaluate as
            # "0.2h until next cluster, easy to bridge", causing the
            # battery to never fill up during the long cheap window
            # in preparation for an actual long expensive evening.
            #
            # Walk the sorted list of future cluster starts and find
            # the FIRST cluster that has a >= 1h gap to the previous
            # one. That cluster is the start of the post-expensive
            # cheap window; the expensive phase ends right there.
            future_charge_starts.sort()
            phase_end = future_charge_starts[0]
            cluster_block_h = 1.0  # blocks are 60 min
            gap_threshold_h = 1.5  # >1h gap = expensive phase between
            for i, start in enumerate(future_charge_starts):
                if i == 0:
                    continue
                prev = future_charge_starts[i - 1]
                gap_h = (start - prev).total_seconds() / 3600.0
                if gap_h >= gap_threshold_h:
                    phase_end = start
                    break
            else:
                # All future clusters are contiguous -- the expensive
                # phase only starts AFTER the last one. So the phase
                # ends with the last known cluster's end + 1h-block.
                # This is the conservative choice: we plan for the
                # expensive phase to be at least one hour long.
                phase_end = future_charge_starts[-1]

            total_hours = max(
                0.0, (phase_end - now_utc).total_seconds() / 3600
            )
            if total_hours <= 0:
                return False

            # Required reserve = avg consumption × hours × 1.10 buffer.
            avg_list = self.statsmanager.get_data(
                "powerconsumption", "hourly_watt_average"
            )
            avg_consumption_per_hour = (
                round(avg_list[0], 2) if avg_list else 0
            )
            if avg_consumption_per_hour <= 0:
                return False
            required_wh = total_hours * avg_consumption_per_hour * 1.10

            # Current usable SOC = full × (current - min) %.
            current_soc_wh = (
                self.essunit.get_battery_current_wh()
                if self.essunit else 0
            ) or 0
            min_soc_wh = (
                self.essunit.get_battery_min_wh()
                if self.essunit else 0
            ) or 0
            usable_soc_wh = max(0.0, current_soc_wh - min_soc_wh)

            should_skip = usable_soc_wh >= required_wh

            # Layer 2: forward-simulate the shelter chain to verify
            # that even IF we skip charging now, subsequent shelters
            # will refill enough to bridge the remaining expensive
            # phases without emptying the pack. See
            # _simulate_shelter_chain for the reasoning; if it returns
            # False, override the layer-1 skip decision.
            if should_skip and filtered_blocks:
                chain_ok, trace = self._simulate_shelter_chain(
                    filtered_blocks, usable_soc_wh, current_soc_wh,
                    min_soc_wh, avg_consumption_per_hour, now_utc,
                )
                if chain_ok is False:
                    self.logger.log.info(
                        f"Expensive-phase abort: layer-1 said OK but "
                        f"shelter-chain simulation says SOC would go "
                        f"negative. Charging anyway. Trace: {trace}"
                    )
                    should_skip = False

            self.logger.log.debug(
                f"Expensive-phase abort: phase_end={phase_end.isoformat()}, "
                f"total_hours={total_hours:.1f}h, "
                f"required={required_wh:.0f}Wh, "
                f"usable_soc={usable_soc_wh:.0f}Wh, "
                f"skip={should_skip}"
            )
            if should_skip:
                self.logger.log.info(
                    f"Expensive-phase abort details: "
                    f"phase ends at next charge cluster "
                    f"{phase_end.astimezone().strftime('%Y-%m-%d %H:%M')} "
                    f"({total_hours:.1f}h from now), "
                    f"required={required_wh:.0f}Wh, "
                    f"usable_soc={usable_soc_wh:.0f}Wh."
                )
                self._record_abort_fired("battery_expensive_phase")
            return should_skip

        except Exception as e:
            self.logger.log.error(
                f"Expensive-phase abort check failed: {e}. "
                "Keeping charging allowed."
            )
            return False

    def _get_estimated_grid_charge_w(self):
        """
        Estimated grid-charging power (W) taken from live/persisted
        measurements. The value is written by PowerConsumption whenever
        both battery_power AND grid_power are simultaneously positive
        (= grid is feeding the pack). Returns 0 if no measurement has
        ever been recorded -- in that case Layer-2 simulation is
        skipped and we fall back to the Layer-1 answer.
        """
        try:
            val = self.statsmanager.get_data(
                "powerconsumption", "last_grid_charge_power_w"
            )
            # New format: {"w": <peak>, "ts": <epoch>}. Legacy format:
            # a bare number. Support both.
            if isinstance(val, dict):
                w = val.get("w", 0)
                if isinstance(w, (int, float)) and w > 0:
                    return float(w)
            elif isinstance(val, (int, float)) and val > 0:
                return float(val)
        except Exception:
            pass
        return 0.0

    def _current_soc_pct_safe(self):
        """Best-effort SOC percentage read; returns 50.0 if unavailable
        (a neutral midpoint so `full_wh` fallback math stays sane)."""
        try:
            if self.essunit:
                s = self.essunit.get_soc()
                if isinstance(s, (int, float)) and 0 <= s <= 100:
                    return float(s)
        except Exception:
            pass
        return 50.0

    def _simulate_shelter_chain(
        self, filtered_blocks, usable_soc_wh, current_soc_wh,
        min_soc_wh, avg_consumption_per_hour, now_utc,
    ):
        """
        Forward-simulate the pack's SOC across the remaining chain of
        real shelter clusters. Between each pair, drain at the
        recent-average hourly consumption. At each shelter, top up by
        (cluster_duration_h × estimated_grid_charge_w), capped at the
        pack's usable ceiling.

        If the simulated SOC ever crosses zero, layer-1's optimistic
        "we can bridge until phase_end" is wrong on the wider horizon
        and skipping charging right now would leave the pack empty
        during a later expensive stretch.

        Returns (chain_ok: bool | None, trace: str). `None` means the
        simulation could not run (missing data); the caller should
        keep the layer-1 answer in that case.
        """
        from datetime import timezone

        grid_charge_w = self._get_estimated_grid_charge_w()
        if grid_charge_w <= 0:
            return (None, "no grid_charge_w measurement yet")

        # Pack usable ceiling: try full_wh from essunit; else derive
        # roughly from current SOC.
        full_wh = None
        try:
            if self.essunit and hasattr(self.essunit, "get_battery_full_wh"):
                full_wh = self.essunit.get_battery_full_wh()
        except Exception:
            full_wh = None
        if not full_wh or full_wh <= 0:
            soc_pct = self._current_soc_pct_safe()
            if soc_pct > 1:
                full_wh = current_soc_wh / (soc_pct / 100.0)
            else:
                full_wh = current_soc_wh
        full_wh = max(full_wh, current_soc_wh)
        usable_ceiling = max(0.0, full_wh - min_soc_wh)

        sim_soc = usable_soc_wh
        prev_time = now_utc
        trace_parts = []
        for start_i, blk_i in filtered_blocks:
            drain_h = max(
                0.0, (start_i - prev_time).total_seconds() / 3600
            )
            sim_soc -= drain_h * avg_consumption_per_hour
            if sim_soc < 0:
                trace_parts.append(
                    f"drained {drain_h:.1f}h to "
                    f"{start_i.astimezone().strftime('%H:%M')} "
                    f"-> SOC {sim_soc:.0f}Wh (negative)"
                )
                return (False, "; ".join(trace_parts))
            blk_end = blk_i.get_end_datetime()
            if blk_end is not None and blk_end.tzinfo is None:
                blk_end = blk_end.replace(tzinfo=timezone.utc)
            cluster_dur_h = (
                (blk_end - start_i).total_seconds() / 3600
                if blk_end is not None else 1.0
            )
            add_wh = cluster_dur_h * grid_charge_w
            sim_soc = min(usable_ceiling, sim_soc + add_wh)
            trace_parts.append(
                f"drain {drain_h:.1f}h, then charge {cluster_dur_h:.1f}h "
                f"@ {grid_charge_w:.0f}W = +{add_wh:.0f}Wh, "
                f"SOC={sim_soc:.0f}Wh"
            )
            prev_time = blk_end or start_i

        # Post-last-shelter drain until end of price horizon.
        try:
            item_list = getattr(self.items, "_item_list", [])
            if item_list:
                horizon_end = item_list[-1].get_end_datetime()
                if horizon_end is not None and horizon_end.tzinfo is None:
                    horizon_end = horizon_end.replace(tzinfo=timezone.utc)
                if horizon_end and horizon_end > prev_time:
                    drain_h = (horizon_end - prev_time).total_seconds() / 3600
                    sim_soc -= drain_h * avg_consumption_per_hour
                    trace_parts.append(
                        f"post-shelter drain {drain_h:.1f}h -> "
                        f"SOC {sim_soc:.0f}Wh"
                    )
                    if sim_soc < 0:
                        return (False, "; ".join(trace_parts))
        except Exception:
            pass

        return (True, "; ".join(trace_parts))

    def _abort_charging_negative_price_ahead(self):
        """
        Skip the current charge attempt when there is at least one future
        quarter (today or tomorrow) priced below zero AND the battery
        will have enough headroom to absorb that future cheap-as-free
        energy without needing the current quarter's charge.

        Logic:
          1. Find all future quarters in the price list whose price is
             strictly negative (< 0 ct/kWh). If none, do nothing.
          2. NEVER skip when the current quarter is itself negative --
             we must charge as much as possible while we're being paid
             for it.
          3. Compute how many Wh the battery still has room to absorb:
                headroom_wh = full_wh - current_soc_wh
          4. Compute how many Wh we could plausibly push in during the
             negative quarters (sum of quarter durations × max charge
             rate from config). This is the "free slot we want to keep
             empty for".
          5. Compute how many Wh we expect to consume between now and
             the first negative quarter (avg consumption × hours_until).
             That's energy the battery will release naturally.
          6. Skip when:
                headroom_wh + expected_consumption_wh >= absorbable_negative_wh
             ie. by the time the negative quarters arrive, we'll have at
             least that many empty Wh to fill -- so spending money on
             *positive*-price charging right now would be wasted.

        Returns False on any error so charging stays allowed when in doubt.
        """
        try:
            from datetime import datetime, timezone

            # Step 1+2: scan future items.
            cur_price = self.items.get_current_price(convert=False)
            if cur_price is not None:
                try:
                    if int(cur_price) < 0:
                        # Currently paid to charge -- don't skip.
                        return False
                except (TypeError, ValueError):
                    pass

            now_utc = datetime.now(timezone.utc)
            negative_items = []
            first_negative_start = None
            for it in getattr(self.items, "_item_list", []):
                start = it.get_start_datetime()
                if start is None:
                    continue
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
                if start <= now_utc:
                    continue
                try:
                    if int(it.get_price(False)) < 0:
                        negative_items.append(it)
                        if first_negative_start is None or start < first_negative_start:
                            first_negative_start = start
                except (TypeError, ValueError):
                    continue

            if not negative_items:
                return False  # nothing to optimise for

            # Step 3: battery headroom right now.
            full_wh = (self.essunit.get_battery_full_wh() if self.essunit else 0) or 0
            current_soc = (self.essunit.get_soc() if self.essunit else 0) or 0
            current_soc_wh = (current_soc / 100.0) * full_wh
            headroom_wh = max(0.0, full_wh - current_soc_wh)

            # Step 4: how much energy the negative quarters could absorb.
            # Items are 15min long (quarter-resolution) regardless of
            # tariff_resolution. Use charge_rate from config; fall back
            # to a sensible default if the user hasn't pinned one.
            charge_rate_w = float(getattr(self.config, "charge_rate", 0) or 0)
            if charge_rate_w <= 0:
                # Best-effort fallback: ESS max DC charging current
                # (Settings/CGwacs/MaxChargePower) isn't always available
                # via essunit; assume a conservative 3 kW so we still
                # gate on something reasonable. The user should set
                # charge_rate in the config for accurate results.
                charge_rate_w = 3000.0
            quarter_duration_h = 0.25
            absorbable_negative_wh = (
                len(negative_items) * charge_rate_w * quarter_duration_h
            )

            # Step 5: expected consumption between now and the first
            # negative quarter -- this empties the battery on its own.
            hours_until_first_neg = max(
                (first_negative_start - now_utc).total_seconds() / 3600.0, 0.0
            )
            avg_list = self.statsmanager.get_data(
                "powerconsumption", "hourly_watt_average"
            )
            avg_hourly_wh = (
                round(avg_list[0], 2)
                if isinstance(avg_list, (list, tuple)) and avg_list
                else 0.0
            )
            expected_consumption_wh = avg_hourly_wh * hours_until_first_neg

            # Step 6: skip iff the battery will have room for the
            # negative-price energy by the time it arrives.
            should_skip = (
                headroom_wh + expected_consumption_wh >= absorbable_negative_wh
            )

            self.logger.log.debug(
                f"Negative-price-ahead abort: {len(negative_items)} negative quarter(s) "
                f"starting {first_negative_start.isoformat()}, "
                f"absorbable={absorbable_negative_wh:.0f}Wh, "
                f"headroom_now={headroom_wh:.0f}Wh, "
                f"hours_until={hours_until_first_neg:.1f}h, "
                f"expected_consumption={expected_consumption_wh:.0f}Wh, "
                f"skip={should_skip}"
            )
            if should_skip:
                self.logger.log.info(
                    f"Negative-price-ahead abort details: "
                    f"{len(negative_items)} negative quarter(s) ahead "
                    f"({absorbable_negative_wh:.0f}Wh absorbable), "
                    f"battery has {headroom_wh:.0f}Wh free now and will "
                    f"free another ~{expected_consumption_wh:.0f}Wh by "
                    f"consuming until they start in {hours_until_first_neg:.1f}h."
                )
                self._record_abort_fired("negative_price_ahead")
            return should_skip

        except Exception as e:
            self.logger.log.error(
                f"Negative-price-ahead abort check failed: {e}. "
                "Keeping charging allowed."
            )
            return False

    def _pv_forecast_wh_between(self, t0_utc, t1_utc):
        """
        Sum of forecast PV Wh inside [t0_utc, t1_utc).

        Uses today's per-hour forecast array
        (solar.forecast_hourly_wh_by_day[today], adjusted values as
        captured by the solar provider). For days without an hourly
        array (tomorrow), falls back to spreading the day total
        (solar.forecast_tomorrow_wh) evenly across 08:00-18:00 local
        -- crude, but far better than assuming zero sun when the
        chain simulation reaches into tomorrow.

        Returns 0.0 on any missing data so the simulation stays
        conservative.
        """
        try:
            from datetime import datetime, timedelta
            import pytz
            tz = pytz.timezone(self.config.time_zone)

            hourly_by_day = self.statsmanager.get_data(
                "solar", "forecast_hourly_wh_by_day"
            ) or {}
            if not isinstance(hourly_by_day, dict):
                hourly_by_day = {}
            tomorrow_total = self.statsmanager.get_data(
                "solar", "forecast_tomorrow_wh"
            ) or 0
            now_local = datetime.now(tz)
            tomorrow_iso = (now_local + timedelta(days=1)).strftime('%Y-%m-%d')

            total = 0.0
            t = t0_utc
            while t < t1_utc:
                hour_start = t.replace(minute=0, second=0, microsecond=0)
                hour_end = hour_start + timedelta(hours=1)
                seg_start = max(t0_utc, hour_start)
                seg_end = min(t1_utc, hour_end)
                frac = max(
                    0.0, (seg_end - seg_start).total_seconds() / 3600
                )

                t_local = seg_start.astimezone(tz)
                day_iso = t_local.strftime('%Y-%m-%d')
                hour = t_local.hour

                wh_hour = 0.0
                arr = hourly_by_day.get(day_iso)
                if isinstance(arr, list) and len(arr) == 24:
                    try:
                        wh_hour = float(arr[hour] or 0)
                    except (TypeError, ValueError):
                        wh_hour = 0.0
                elif day_iso == tomorrow_iso and tomorrow_total and 8 <= hour < 18:
                    try:
                        wh_hour = float(tomorrow_total) / 10.0
                    except (TypeError, ValueError):
                        wh_hour = 0.0

                total += wh_hour * frac
                t = hour_end
            return total
        except Exception:
            return 0.0

    def _abort_charging_cheaper_cluster_coming(self):
        """
        Skip the current charge attempt when a strictly cheaper future
        charge cluster exists AND a forward simulation of the pack's
        SOC across the remaining shelter chain never goes negative.

        Rationale: SEUSS is right now inside a cheap cluster (e.g.
        23 ct) so its normal condition would say "charging on". But
        the price list shows a materially cheaper cluster ahead
        (e.g. 19 ct in 2h). If the pack has enough energy AND PV is
        actively topping it up AND that cheaper cluster can then
        cover the following expensive phase, there's no reason to
        pay the extra ct/kWh right now.

        Decision:
          1. `charging_price_limit` safety floor wins -- never skip
             when the current price is already at or below the
             always-on floor the user configured.
          2. Find the earliest future charge block whose average
             price is STRICTLY lower than the reference price we'd
             be paying if we charged this cycle.
          3. If none exists -> current attempt is already the
             cheapest; don't skip.
          4. Forward-simulate SOC through every subsequent charge
             cluster (drain between them at
             hourly_watt_average, top up during them at
             `last_grid_charge_power_w` capped by pack full).
          5. If the simulation ever crosses zero -> skipping is
             unsafe, don't skip. Otherwise -> skip.

        Returns False on any missing data (SOC, avg consumption,
        grid-charge power) -- when in doubt, keep charging allowed
        (matches the pattern of the other abort checks).
        """
        try:
            # ------------------------------------------------------------
            # 1) charging_price_limit safety floor
            # ------------------------------------------------------------
            cur = self.items.get_current_price(convert=False)
            if cur is not None:
                try:
                    if int(cur) <= self.charging_price_limit:
                        self.logger.log.info(
                            "Cheaper-cluster-coming abort: current price at "
                            "or below charging_price_limit -- not skipping."
                        )
                        return False
                except (TypeError, ValueError):
                    pass

            # ------------------------------------------------------------
            # 2) find the next STRICTLY-cheaper future charge block
            # ------------------------------------------------------------
            from datetime import datetime, timezone
            now_utc = datetime.now(timezone.utc)

            # Reference price = active block's avg, or current-quarter.
            active_block = None
            for blk in self._charge_blocks:
                if blk.is_active_now():
                    active_block = blk
                    break
            if active_block is not None:
                try:
                    reference_price = int(active_block.get_avg_price(convert=False))
                except (TypeError, ValueError):
                    return False
            else:
                if cur is None:
                    return False
                try:
                    reference_price = int(cur)
                except (TypeError, ValueError):
                    return False

            future_cheaper = []
            for blk in self._charge_blocks:
                if blk is active_block:
                    continue
                if blk.is_expired():
                    continue
                blk_start = blk.get_start_datetime()
                if blk_start is None:
                    continue
                if blk_start.tzinfo is None:
                    blk_start = blk_start.replace(tzinfo=timezone.utc)
                if blk_start <= now_utc:
                    continue
                try:
                    blk_price = int(blk.get_avg_price(convert=False))
                except (TypeError, ValueError):
                    continue
                if blk_price < reference_price:
                    future_cheaper.append((blk_start, blk))

            if not future_cheaper:
                self.logger.log.info(
                    "Cheaper-cluster-coming abort: no strictly cheaper "
                    "future block found -- not skipping."
                )
                return False

            future_cheaper.sort(key=lambda pair: pair[0])
            target_start, target_block = future_cheaper[0]

            # ------------------------------------------------------------
            # 3) prerequisites for the shelter-chain simulation
            # ------------------------------------------------------------
            avg_list = self.statsmanager.get_data(
                "powerconsumption", "hourly_watt_average"
            )
            avg_hourly_wh = (
                round(avg_list[0], 2)
                if isinstance(avg_list, (list, tuple)) and avg_list
                else 0.0
            )
            if avg_hourly_wh <= 0:
                self.logger.log.info(
                    "Cheaper-cluster-coming abort: no consumption history "
                    "yet -- not skipping."
                )
                return False

            grid_charge_w_raw = self.statsmanager.get_data(
                "powerconsumption", "last_grid_charge_power_w"
            )
            # New format {"w":..,"ts":..} (rolling 7-day peak) or legacy
            # bare number. Use the helper so both paths stay consistent.
            grid_charge_w = self._get_estimated_grid_charge_w()
            if grid_charge_w <= 0:
                self.logger.log.info(
                    "Cheaper-cluster-coming abort: no measured grid-charge "
                    "power yet -- not skipping (waiting for first grid-charge "
                    "cycle to calibrate)."
                )
                return False

            # Safety reserve: the simulated SOC must stay above this
            # margin (N hours of average consumption, configurable via
            # cheaper_cluster_min_reserve_hours) at every point. Note
            # the simulation already runs in "usable Wh" -- min-SOC is
            # subtracted below -- so this reserve sits ON TOP of the
            # pack's configured minimum, giving headroom for forecast
            # and consumption estimation errors.
            reserve_hours = max(
                0.0,
                float(getattr(
                    self.config, "cheaper_cluster_min_reserve_hours", 2.0
                ) or 0.0),
            )
            reserve_wh = reserve_hours * avg_hourly_wh

            current_soc_wh = (
                self.essunit.get_battery_current_wh()
                if self.essunit else 0
            ) or 0

            # Min-SOC floor = the pack's configured MinimumSocLimit
            # (get_battery_min_wh converts the user's % to Wh via full
            # capacity). This is the static floor the user set, e.g.
            # 10%. We deliberately do NOT use ActiveSocLimit here: in
            # this Victron setup that is the same CGwacs/BatteryLife
            # floor, and SEUSS itself lowers it dynamically during the
            # delay-grid-charging logic, so reading it back as a floor
            # would move with SEUSS's own actions instead of the real
            # user minimum.
            #
            # If the reading is momentarily unavailable (D-Bus/MQTT
            # hiccup -> 0 or None) we do NOT fall back to 0, which
            # would silently drop the floor for this cycle and let the
            # simulation drain below the real minimum. Instead we
            # refuse to skip and let charging proceed safely.
            min_soc_wh = 0.0
            have_min = False
            try:
                if self.essunit:
                    m = self.essunit.get_battery_min_wh()
                    if isinstance(m, (int, float)) and m > 0:
                        min_soc_wh = float(m)
                        have_min = True
            except Exception:
                pass

            if not have_min:
                self.logger.log.info(
                    "Cheaper-cluster-coming abort: no reliable min-SOC "
                    "reading (MinimumSocLimit empty) -- not skipping, "
                    "charging proceeds to stay safe."
                )
                return False

            usable_soc_wh = max(0.0, current_soc_wh - min_soc_wh)

            # Pack usable ceiling (full - min). Fall back to a rough
            # estimate from current SOC% if get_battery_full_wh isn't
            # exposed by this essunit.
            full_wh = None
            try:
                if self.essunit and hasattr(self.essunit, "get_battery_full_wh"):
                    full_wh = self.essunit.get_battery_full_wh()
            except Exception:
                full_wh = None
            if not full_wh or full_wh <= 0:
                soc_pct = 50.0
                try:
                    if self.essunit:
                        s = self.essunit.get_soc()
                        if isinstance(s, (int, float)) and 1 <= s <= 100:
                            soc_pct = float(s)
                except Exception:
                    pass
                full_wh = current_soc_wh / (soc_pct / 100.0)
            full_wh = max(full_wh, current_soc_wh)
            usable_ceiling = max(0.0, full_wh - min_soc_wh)

            # ------------------------------------------------------------
            # 4) forward simulation
            # ------------------------------------------------------------
            # Build ordered list of future charge blocks (cheaper AND
            # not-cheaper) so the simulation walks the full remaining
            # chain, not just the cheaper subset -- otherwise we'd
            # miss the recharge from any non-cheaper cluster that
            # follows the cheaper target.
            all_future_blocks = []
            for blk in self._charge_blocks:
                if blk is active_block:
                    continue
                if blk.is_expired():
                    continue
                blk_start = blk.get_start_datetime()
                if blk_start is None:
                    continue
                if blk_start.tzinfo is None:
                    blk_start = blk_start.replace(tzinfo=timezone.utc)
                if blk_start <= now_utc:
                    continue
                all_future_blocks.append((blk_start, blk))
            all_future_blocks.sort(key=lambda pair: pair[0])

            sim_soc = usable_soc_wh
            prev_time = now_utc
            trace_parts = []
            chain_ok = True

            for start_i, blk_i in all_future_blocks:
                drain_h = max(
                    0.0, (start_i - prev_time).total_seconds() / 3600
                )
                pv_wh = self._pv_forecast_wh_between(prev_time, start_i)
                sim_soc = min(
                    usable_ceiling,
                    sim_soc - drain_h * avg_hourly_wh + pv_wh,
                )
                if sim_soc < reserve_wh:
                    trace_parts.append(
                        f"drained {drain_h:.1f}h (PV +{pv_wh:.0f}Wh) to "
                        f"{start_i.astimezone().strftime('%H:%M')} "
                        f"-> SOC {sim_soc:.0f}Wh (below reserve "
                        f"{reserve_wh:.0f}Wh)"
                    )
                    chain_ok = False
                    break

                # PRE-TARGET clusters may only recharge the simulation
                # if they are STRICTLY cheaper than the block we're
                # about to skip. Otherwise the chain would justify
                # skipping the current (cheaper) block by leaning on a
                # MORE expensive intermediate charge -- observed
                # 2026-08-19: 15:00 block (28.08 ct) was skipped for a
                # next-day 27.53 ct target, with the chain surviving
                # only via the 16:00 block (29.30 ct); at 16:00 the
                # chain then failed and charging ran at 29.30 instead
                # of 28.08. Post-target clusters keep charging
                # unconditionally (their role is only the post-target
                # refill; their own skip decision happens when their
                # time comes).
                is_pre_target = start_i < target_start
                if is_pre_target:
                    try:
                        blk_i_price = int(blk_i.get_avg_price(convert=False))
                    except (TypeError, ValueError):
                        blk_i_price = None
                    if blk_i_price is None or blk_i_price >= reference_price:
                        trace_parts.append(
                            f"pass {start_i.astimezone().strftime('%H:%M')} "
                            f"(not cheaper than current -- no charge "
                            f"assumed)"
                        )
                        # No charge here; keep draining toward the next
                        # block from the same prev_time baseline.
                        blk_end = blk_i.get_end_datetime()
                        if blk_end is not None and blk_end.tzinfo is None:
                            blk_end = blk_end.replace(tzinfo=timezone.utc)
                        prev_time = blk_end or start_i
                        continue

                blk_end = blk_i.get_end_datetime()
                if blk_end is not None and blk_end.tzinfo is None:
                    blk_end = blk_end.replace(tzinfo=timezone.utc)
                cluster_dur_h = (
                    (blk_end - start_i).total_seconds() / 3600
                    if blk_end is not None else 1.0
                )
                add_wh = cluster_dur_h * grid_charge_w
                sim_soc = min(usable_ceiling, sim_soc + add_wh)
                trace_parts.append(
                    f"drain {drain_h:.1f}h (PV +{pv_wh:.0f}Wh) then charge "
                    f"{cluster_dur_h:.1f}h @ {grid_charge_w:.0f}W = "
                    f"+{add_wh:.0f}Wh, SOC={sim_soc:.0f}Wh"
                )
                prev_time = blk_end or start_i

            # Post-last-cluster drain to end of price horizon.
            if chain_ok:
                try:
                    item_list = getattr(self.items, "_item_list", []) or []
                    horizon_end = None
                    for it in item_list:
                        he = it.get_end_datetime()
                        if he is None:
                            continue
                        if he.tzinfo is None:
                            he = he.replace(tzinfo=timezone.utc)
                        if horizon_end is None or he > horizon_end:
                            horizon_end = he
                    if horizon_end and horizon_end > prev_time:
                        drain_h = (horizon_end - prev_time).total_seconds() / 3600
                        pv_wh = self._pv_forecast_wh_between(prev_time, horizon_end)
                        sim_soc = min(
                            usable_ceiling,
                            sim_soc - drain_h * avg_hourly_wh + pv_wh,
                        )
                        trace_parts.append(
                            f"post-chain drain {drain_h:.1f}h "
                            f"(PV +{pv_wh:.0f}Wh) -> SOC {sim_soc:.0f}Wh"
                        )
                        if sim_soc < reserve_wh:
                            chain_ok = False
                except Exception:
                    # If we can't peek at the horizon we still trust
                    # the mid-chain result; drain would only make the
                    # decision more conservative anyway.
                    pass

            trace = "; ".join(trace_parts) if trace_parts else "(no chain steps)"

            if not chain_ok:
                self.logger.log.info(
                    f"Cheaper-cluster-coming abort: chain simulation would "
                    f"drain the pack -- not skipping. Trace: {trace}"
                )
                return False

            # ------------------------------------------------------------
            # 5) safe to skip
            # ------------------------------------------------------------
            hours_until = (target_start - now_utc).total_seconds() / 3600.0
            self.logger.log.info(
                f"Cheaper-cluster-coming abort: strictly cheaper cluster "
                f"{target_block.describe(localtime=True)} starts in "
                f"{hours_until:.1f}h; chain simulation ends with "
                f"SOC={sim_soc:.0f}Wh (>= reserve {reserve_wh:.0f}Wh). "
                f"Skipping current charge."
            )
            self._record_abort_fired("cheaper_cluster_coming")
            return True

        except Exception as e:
            self.logger.log.error(
                f"Cheaper-cluster-coming abort check failed: {e}. "
                "Keeping charging allowed."
            )
            return False

    def _record_abort_fired(self, kind):
        """
        Increment the per-day skip counter for an abort condition so
        the stats page can show how often each one actually saved a
        charge. Counters are kept in StatsManager under the `aborts`
        group, keyed by ISO date and abort kind.

        Structure:
            stats.aborts.skip_count_by_day = {
                "solar_forecast":  {"2026-04-27": 3, "2026-04-26": 1},
                "battery_range":   {"2026-04-27": 0, "2026-04-26": 2},
            }

        Plus a running total per kind (`solar_forecast_total`, etc.)
        that survives history retention pruning.

        Best-effort: any failure is swallowed because we never want
        stats book-keeping to break a control-loop decision.
        """
        try:
            from datetime import date as _date
            today = _date.today().isoformat()

            by_day = self.statsmanager.get_data("aborts", "skip_count_by_day")
            if not isinstance(by_day, dict):
                by_day = {}
            kind_dict = by_day.get(kind)
            if not isinstance(kind_dict, dict):
                kind_dict = {}
            kind_dict[today] = int(kind_dict.get(today, 0)) + 1
            by_day[kind] = kind_dict
            # Use save_data=True so the counter survives an unexpected
            # restart between now and the next reguler save. Aborts
            # fire infrequently enough that the disk write is cheap.
            self.statsmanager.set_status_data(
                "aborts", "skip_count_by_day", by_day,
            )

            total_key = f"{kind}_total"
            current_total = self.statsmanager.get_data("aborts", total_key) or 0
            self.statsmanager.set_status_data(
                "aborts", total_key, int(current_total) + 1,
            )
        except Exception as e:
            self.logger.log.debug(f"Skip-counter update failed: {e}")

    def _find_next_cheaper_or_equal_charge_block(self):
        """
        From the pre-computed `_charge_blocks`, return the earliest
        future (non-expired, non-currently-active) block whose average
        price is <= the price level we'd be charging at right now.

        "Right now's price level" is:
          * the avg of the currently active charge block, if any;
          * otherwise the current per-quarter price.

        Returns None if no such block exists (current attempt is the
        cheapest remaining option).
        """
        from datetime import datetime, timezone
        now_utc = datetime.now(timezone.utc)

        # Establish the price reference -- what would we be paying if
        # we charged in this evaluation cycle?
        active_block = None
        for blk in self._charge_blocks:
            if blk.is_active_now():
                active_block = blk
                break

        if active_block is not None:
            reference_price = active_block.get_avg_price(convert=False)
        else:
            cur = self.items.get_current_price(convert=False)
            if cur is None:
                return None
            try:
                reference_price = int(cur)
            except (TypeError, ValueError):
                return None

        # Walk all future charge blocks, pick the earliest one that's
        # cheaper or equal. We sort by start time so "earliest" actually
        # means earliest -- the input list is greedy-by-price, not by
        # time.
        candidates = []
        for blk in self._charge_blocks:
            if blk is active_block:
                continue
            if blk.is_expired():
                continue
            blk_start = blk.get_start_datetime()
            if blk_start is None:
                continue
            if blk_start.tzinfo is None:
                blk_start = blk_start.replace(tzinfo=timezone.utc)
            if blk_start <= now_utc:
                # Active or already-started but not expired -- treat as
                # "now" and skip (we'd be charging right now anyway if
                # we wanted to).
                continue
            try:
                if blk.get_avg_price(convert=False) <= reference_price:
                    candidates.append((blk_start, blk))
            except (TypeError, ValueError):
                continue

        if not candidates:
            return None

        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]

    def _current_quarter_above_hard_cap(self):
        """
        Return True iff the item that covers 'now' has a price above
        the configured hard cap. Used for both charging and switching
        abort conditions. Falls back to False when no item covers now
        (e.g. data gap) -- in that case the caller's normal evaluation
        decides.
        """
        cur = self.items.get_current_price(convert=False)
        if cur is None:
            return False
        try:
            return int(cur) > self.charging_price_hard_cap
        except (TypeError, ValueError):
            return False

    # ------------------------------------------------------------------
    # Evaluation
    # ------------------------------------------------------------------

    def evaluate_conditions(self, condition_result, operation_mode):
        if operation_mode not in self.available_operation_modes:
            self.logger.log.error(f"Invalid operation mode: {operation_mode}")
            return

        # Reset the veto bookkeeping at every charging evaluation so the
        # discharging evaluation (which runs right after, seusscore.py) 
        # reads this cycle's truth, never a stale one.
        if operation_mode == "charging":
            self.charging_window_vetoed = False

        matched = False
        for key, func in self.conditions_by_operation_mode.get(
                operation_mode, {}).items():
            try:
                result = func()
                self.logger.log.debug(
                    f"Evaluating condition: {key} - Result: {result}"
                )
                if result and not condition_result.condition:
                    condition_result.execute = True
                    condition_result.condition = key
                    matched = True
                    if self.config.log_level != "DEBUG":
                        break
            except Exception as e:
                self.logger.log.error(f"Error evaluating condition {key}: {e}")

        if not matched:
            self.logger.log.debug(
                "No conditions matched. Skipping abort conditions."
            )
            return

        # Reserve refill is an explicit user override ("always
        # hold the boundary, regardless of when"): its matched
        # condition skips ALL price/time aborts (economic rule,
        # hard cap, cheaper cluster, solar sufficiency, SOC
        # scheduler target -- the refill boundary is the user's
        # own setting and may sit above it). The condition itself
        # stops matching once the boundary is reached, and the
        # keeper's demand caps still limit the import while
        # refilling.
        if operation_mode == "charging" and str(
                condition_result.condition or "").startswith(
                "Reserve refill"):
            self.logger.log.debug(
                "Reserve refill active -- price/time aborts "
                "skipped (keeper demand caps still apply).")
            return

        # Simulation shadow bookkeeping: remember the LIVE economic
        # verdict of this cycle (if the loop reaches it) so the
        # projection can be compared against it afterwards. Pure
        # observation -- see _simulation_shadow_compare.
        economic_abort_verdict = None
        for key, func in self.abort_conditions_by_operation_mode.get(
                operation_mode + "_abort", {}).items():
            try:
                _result = func()
                if operation_mode == "charging" and key.startswith(
                        "Abort charge - above economic threshold"):
                    economic_abort_verdict = bool(_result)
                if _result:
                    condition_result.execute = False
                    condition_result.condition = key
                    if operation_mode == "charging":
                        # Vetoed charge shot. Fall-through discharge
                        # only while the bridge check holds; otherwise
                        # hold (grid serves the loads).
                        self.charging_window_vetoed = True
                        if getattr(
                                self.config,
                                "discharge_fallthrough_on_charge_veto",
                                False):
                            if self._charge_window_bridge_feasible():
                                self.logger.log.info(
                                    "Charge window vetoed (%s) -- discharge "
                                    "fall-through active, surplus rules "
                                    "decide.", key
                                )
                            else:
                                self.charging_window_vetoed = False
                                self.logger.log.info(
                                    "Charge window vetoed (%s) -- fall-through "
                                    "suppressed (bridge check): the pack "
                                    "cannot hold out until the next charge "
                                    "window, keeping the energy; the grid "
                                    "serves the loads.", key
                                )
                    break
            except Exception as e:
                self.logger.log.error(
                    f"Error evaluating abort condition {key}: {e}"
                )

        # Simulation shadow: observation only, after the decision is
        # final. Never touches condition_result.
        if operation_mode == "charging" \
                and economic_abort_verdict is not None \
                and getattr(getattr(self, "config", None),
                            "economic_simulation_shadow", False):
            self._simulation_shadow_compare(economic_abort_verdict)

    # ------------------------------------------------------------------
    # Surplus / discharge math
    # ------------------------------------------------------------------

    def _next_charge_start_after(self, now_utc):
        """Start of the next charge block after now_utc (or None)."""
        from datetime import timezone
        next_start = None
        for blk in self._charge_blocks:
            blk_start = (
                blk.get_start_datetime()
                if hasattr(blk, "get_start_datetime") else None)
            if blk_start is None:
                continue
            if blk_start.tzinfo is None:
                blk_start = blk_start.replace(tzinfo=timezone.utc)
            if blk_start > now_utc and (
                    next_start is None or blk_start < next_start):
                next_start = blk_start
        return next_start

    def _charge_chains(self):
        """Merged, time-sorted charge windows [(start, end), ...]."""
        from datetime import timezone

        windows = []
        for blk in self._charge_blocks:
            blk_start = (blk.get_start_datetime()
                         if hasattr(blk, "get_start_datetime") else None)
            blk_end = (blk.get_end_datetime()
                       if hasattr(blk, "get_end_datetime") else None)
            if blk_start is None or blk_end is None:
                continue
            if blk_start.tzinfo is None:
                blk_start = blk_start.replace(tzinfo=timezone.utc)
            if blk_end.tzinfo is None:
                blk_end = blk_end.replace(tzinfo=timezone.utc)
            if blk_end <= blk_start:
                continue
            windows.append([blk_start, blk_end])
        windows.sort(key=lambda win: win[0])

        merged = []
        for win_start, win_end in windows:
            if merged and win_start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], win_end)
            else:
                merged.append([win_start, win_end])
        return [(win_start, win_end) for win_start, win_end in merged]

    def _charge_bridge_demand(self):
        """Demand up to the cheaper refill: (demand_wh, horizon_end, key)."""
        from datetime import datetime, timezone

        avg_list = self.statsmanager.get_data(
            "powerconsumption", "hourly_watt_average")
        avg_per_hour = round(self._watt_average(avg_list), 2)
        if avg_per_hour <= 0.0:
            return None, None, None

        now_utc = datetime.now(timezone.utc)
        chains = self._charge_chains()
        if not chains:
            return None, None, None

        current = None
        for idx, (win_start, win_end) in enumerate(chains):
            if win_start <= now_utc < win_end:
                current = idx
                break
        window_key = (chains[current][0].isoformat()
                      if current is not None else None)

        # Cheapest remaining charge quarter -- the refill the economic
        # rule compares against. Only relevant while it is actually
        # cheaper than the current quarter, otherwise this is no
        # deferral.
        cheapest_start = None
        cheapest_price = None
        try:
            cur_price = self.items.get_current_price(convert=False)
        except Exception:
            cur_price = None
        for it in self.items.get_current_list():
            if not self._item_charge_covered(it):
                continue
            q_start = it.get_start_datetime()
            if q_start is None:
                continue
            if q_start.tzinfo is None:
                q_start = q_start.replace(tzinfo=timezone.utc)
            if q_start <= now_utc:
                continue
            try:
                price = float(it.get_price(convert=False))
            except (TypeError, ValueError):
                continue
            if cheapest_price is None or price < cheapest_price:
                cheapest_price = price
                cheapest_start = q_start

        horizon_end = None
        if (cheapest_start is not None and cur_price is not None
                and cheapest_price < float(cur_price)):
            # Deferral target: the refill starts with the window holding
            # the cheapest remaining quarter. Inside the running window
            # it starts at that quarter (clamped to now).
            for win_start, win_end in chains:
                if win_start <= cheapest_start < win_end:
                    horizon_end = (win_start if win_start > now_utc
                                   else cheapest_start)
                    break
            else:
                horizon_end = cheapest_start

        if horizon_end is None or horizon_end <= now_utc:
            # No cheaper refill ahead: horizon = the next charge window
            # after the running one (mirror of _calculate_required_
            # capacity's fallback when there is none).
            if current is not None and current + 1 < len(chains):
                horizon_end = chains[current + 1][0]
            else:
                for win_start, _win_end in chains:
                    if win_start > now_utc:
                        horizon_end = win_start
                        break
        if horizon_end is None or horizon_end <= now_utc:
            # No further charge window inside the known horizon: fall
            # back to the last known block end (mirror of
            # _calculate_required_capacity) so the check still sees a
            # finite horizon instead of going silent -- and silently
            # dropping the precondition.
            for blk in (list(self._charge_blocks)
                        + list(self._discharge_blocks)):
                blk_end = (blk.get_end_datetime()
                           if hasattr(blk, "get_end_datetime") else None)
                if blk_end is None:
                    continue
                if blk_end.tzinfo is None:
                    blk_end = blk_end.replace(tzinfo=timezone.utc)
                if horizon_end is None or blk_end > horizon_end:
                    horizon_end = blk_end
        if horizon_end is None or horizon_end <= now_utc:
            return None, None, None

        hours = (horizon_end - now_utc).total_seconds() / 3600.0
        demand_wh = hours * avg_per_hour
        profile, ref_day = self._reference_consumption_profile()
        self._consumption_ref_day = ref_day
        if profile is not None:
            demand_wh = self._profile_wh_between(
                profile, now_utc, horizon_end)
        return demand_wh, horizon_end, window_key

    def _charge_window_bridge_feasible(self):
        """
        Latched per window: does the pack cover the demand until the
        cheaper refill (<- the veto's "we do not have to charge" claim)?
        True -> veto allowed; False -> charge, and no fall-through.
        """
        cls = type(self)
        try:
            if not self.essunit:
                return True
            demand_wh, horizon_end, window_key = self._charge_bridge_demand()
            if demand_wh is None:
                return True

            if window_key is not None and cls._bridge_latch_key == window_key:
                return cls._bridge_latch_verdict

            current_soc_wh = float(self.essunit.get_battery_current_wh() or 0)
            min_wh = float(self.essunit.get_battery_min_wh() or 0)
            usable_wh = max(0.0, current_soc_wh - min_wh)
            reserve_wh = 0.10 * current_soc_wh
            verdict = usable_wh >= demand_wh + reserve_wh

            if window_key is not None:
                cls._bridge_latch_key = window_key
                cls._bridge_latch_verdict = verdict

            try:
                from core.timeutilities import TimeUtilities
                local_end = TimeUtilities.convert_utc_to_local(
                    horizon_end, False)
                end_txt = (local_end.strftime("%H:%M")
                           if local_end is not None else "?")
            except Exception:
                end_txt = horizon_end.isoformat()
            if verdict:
                message = "pack holds out, price veto allowed."
            else:
                message = ("pack does NOT hold out: charging, no economic "
                           "veto (and no fall-through discharge in this "
                           "window).")
            ref_day = getattr(self, "_consumption_ref_day", None)
            source = (f" (worst day {ref_day})" if ref_day
                      else " (flat long-term average)")
            if window_key is not None:
                self.logger.log.info(
                    f"Charge-window bridge check: usable "
                    f"{usable_wh / 1000:.2f} kWh vs demand "
                    f"{demand_wh / 1000:.2f} kWh + reserve "
                    f"{reserve_wh / 1000:.2f} kWh until the refill "
                    f"opportunity ({end_txt}){source} -> {message}")
            return verdict
        except Exception as e:
            self.logger.log.warning(
                f"Charge-window bridge check failed: {e}. "
                "Keeping the economic rule unchanged."
            )
            return True

    REFERENCE_DAYS = 7  # look-back window for the reference day

    @staticmethod
    def reference_consumption_day(by_day, days=REFERENCE_DAYS, today=None):
        """
        Recent day with the highest consumption in hourly_wh_by_day:
        (profile, day_iso, total_wh), or (None, None, 0.0). One truth for
        the demand reference (control, chart, stats page).
        """
        if not isinstance(by_day, dict):
            return None, None, 0.0
        from datetime import date as _date, timedelta as _td
        if today is None:
            today = _date.today()
        oldest = (today - _td(days=days)).isoformat()
        candidates = []
        for day_iso, values in by_day.items():
            if not isinstance(values, (list, tuple)) or len(values) != 24:
                continue
            if str(day_iso) < oldest:
                continue
            try:
                profile = [float(v or 0.0) for v in values]
            except (TypeError, ValueError):
                continue
            total = sum(profile)
            if total > 0.0:
                candidates.append((total, str(day_iso), profile))
        if not candidates:
            return None, None, 0.0
        total, day_iso, profile = max(candidates, key=lambda c: c[0])
        return profile, day_iso, total

    def _reference_consumption_profile(self):
        """
        Hourly shape (Wh per local hour) of the worst of the last
        REFERENCE_DAYS days: (profile, day_iso), or (None, None) when
        there is no recent hourly history (callers use the flat average).
        """
        try:
            profile, day_iso, total = self.reference_consumption_day(
                self.statsmanager.get_data(
                    "powerconsumption", "hourly_wh_by_day"))
        except Exception as e:
            self.logger.log.debug(
                f"Consumption reference profile unavailable: {e}")
            return None, None
        if profile is None:
            return None, None
        self.logger.log.debug(
            f"Consumption reference day {day_iso}: {total:.0f} Wh "
            f"(worst of the last {self.REFERENCE_DAYS} days)")
        return profile, day_iso

    PROFILE_DAYS = 14       # look-back window for the forecast profile
    PROFILE_MIN_DAYS = 3    # complete days before a profile is trusted

    @staticmethod
    def average_consumption_profile(by_day, days=PROFILE_DAYS, today=None):
        """
        Median hourly shape (Wh per local hour) over the last `days`
        COMPLETE days in hourly_wh_by_day: (profile, n_days), or
        (None, n_days) when fewer than PROFILE_MIN_DAYS usable days
        exist (callers then fall back to the flat hourly average).

        Median, not mean: one guest-heavy or holiday day must not
        inflate every future evening. Today is excluded -- its array
        still holds zeros for the hours that have not happened yet.
        This is the FORECAST profile; reserve/safety checks keep using
        the worst-day reference above.
        """
        if not isinstance(by_day, dict):
            return None, 0
        from datetime import date as _date, timedelta as _td
        if today is None:
            today = _date.today()
        oldest = (today - _td(days=days)).isoformat()
        today_iso = today.isoformat()
        profiles = []
        for day_iso, values in by_day.items():
            day_iso = str(day_iso)
            if day_iso < oldest or day_iso >= today_iso:
                continue
            if not isinstance(values, (list, tuple)) or len(values) != 24:
                continue
            try:
                profile = [float(v or 0.0) for v in values]
            except (TypeError, ValueError):
                continue
            if any(v < 0.0 for v in profile) or sum(profile) <= 0.0:
                continue
            profiles.append(profile)
        if len(profiles) < Conditions.PROFILE_MIN_DAYS:
            return None, len(profiles)
        median_profile = []
        for hour in range(24):
            column = sorted(p[hour] for p in profiles)
            mid = len(column) // 2
            if len(column) % 2:
                median_profile.append(column[mid])
            else:
                median_profile.append(
                    (column[mid - 1] + column[mid]) / 2.0)
        return median_profile, len(profiles)

    def _forecast_consumption_profile(self):
        """
        Median profile of the recent complete days: (profile, n_days),
        or (None, n_days) -- callers fall back to the flat average.
        """
        try:
            profile, n_days = self.average_consumption_profile(
                self.statsmanager.get_data(
                    "powerconsumption", "hourly_wh_by_day"))
        except Exception as e:
            self.logger.log.debug(
                f"Forecast consumption profile unavailable: {e}")
            return None, 0
        if profile is None:
            self.logger.log.debug(
                f"Forecast consumption profile: only {n_days} usable "
                f"day(s) (< {self.PROFILE_MIN_DAYS}), flat average.")
            return None, n_days
        self.logger.log.debug(
            f"Forecast consumption profile: median of {n_days} days "
            f"({sum(profile):.0f} Wh/day shape).")
        return profile, n_days

    def get_consumption_reference(self):
        """{"day": iso, "wh": total, "hourly": [24]} or None (API/stats)."""
        try:
            profile, day_iso, total = self.reference_consumption_day(
                self.statsmanager.get_data(
                    "powerconsumption", "hourly_wh_by_day"))
        except Exception:
            return None
        if profile is None:
            return None
        return {
            "day": day_iso,
            "wh": round(total, 1),
            "hourly": [round(v, 1) for v in profile],
        }

    @staticmethod
    def _profile_wh_between(profile, start_dt, end_dt):
        """Wh of a 24-hour profile over [start, end), partial hours pro rata."""
        from datetime import timedelta
        from core.timeutilities import TimeUtilities

        if not profile:
            return 0.0
        local_start = TimeUtilities.convert_utc_to_local(start_dt, False)
        local_end = TimeUtilities.convert_utc_to_local(end_dt, False)
        if local_start is None or local_end is None:
            return 0.0
        if local_end <= local_start:
            return 0.0
        total = 0.0
        cursor = local_start
        while cursor < local_end:
            next_hour = cursor.replace(
                minute=0, second=0, microsecond=0) + timedelta(hours=1)
            slice_end = min(next_hour, local_end)
            fraction = (slice_end - cursor).total_seconds() / 3600.0
            total += profile[cursor.hour] * fraction
            cursor = slice_end
        return total

    def _calculate_required_capacity(self, future_high_blocks):
        """
        Required reserve = expected consumption over the wall-clock span
        we still need to bridge before the next charge block -- counted
        ONCE. The old per-block remainder sum was a triangular overcount
        (17 sequential blocks summed ~150 h of "time until block end"
        instead of ~17 h), inflating the reserve to ~131 kWh -- 12x the
        pack -- which pinned the discharge surplus to zero and blocked
        every discharge.

        Uses the worst recent day's hourly profile; flat average as the
        fallback when there is no recent history.
        """
        avg_list = self.statsmanager.get_data(
            "powerconsumption", "hourly_watt_average"
        )
        # Expected average consumption: the EWMA value of the
        # (value, count) store (see _watt_average) -- the array-mean
        # over the pair diluted the reserve the same way it diluted
        # the phase walk above.
        avg_consumption_per_hour = round(self._watt_average(avg_list), 2)

        from datetime import datetime, timezone
        now_utc = datetime.now(timezone.utc)

        # Wall-clock span from now to the next charge opportunity
        # (counted once -- hours are hours, however many blocks sit in
        # between). Fall back to the last high block's end when no
        # charge block lies ahead in the known horizon.
        next_charge_start = self._next_charge_start_after(now_utc)
        if next_charge_start is not None:
            span_end = next_charge_start
        else:
            span_end = None
            for blk in future_high_blocks:
                blk_end = (
                    blk.get_end_datetime()
                    if hasattr(blk, "get_end_datetime") else None)
                if blk_end is None:
                    continue
                if blk_end.tzinfo is None:
                    blk_end = blk_end.replace(tzinfo=timezone.utc)
                if span_end is None or blk_end > span_end:
                    span_end = blk_end
        if span_end is None:
            return 0.0

        total_minutes = max(
            0.0, (span_end - now_utc).total_seconds() / 60.0)
        profile, ref_day = self._reference_consumption_profile()
        if profile is not None:
            required = self._profile_wh_between(
                profile, now_utc, span_end) * 1.10
        else:
            required = (total_minutes / 60.0) * avg_consumption_per_hour * 1.10
        self.logger.log.debug(
            f"Required capacity: {required:.2f} Wh "
            f"(reference day {ref_day or 'flat average'})")
        return required

    def _reserve_boundary_percent(self, require_hold=False):
        """Demand reserve boundary (%), or None when inactive.

        The boundary down to which the NORMAL discharge may drain
        (and, with grid_demand_reserve_hold on, the boundary the
        battery is refilled back up to): the soft floor while the
        monthly bonus is still reachable, otherwise the hard
        floor. Cascade example (Venus 60 / hard 65 / soft 70):
        normal stops at 70 % while the bonus is open, at 65 % once
        it is lost; soft shaving then spends down to 65 % and hard
        shaving to the Venus minimum. Effective floors fold the
        Venus minimum in (max of config and Venus), exactly like
        the keeper side."""
        try:
            cfg = self.config
            if not bool(getattr(cfg, "grid_tariff_enabled", False)):
                return None
            if not bool(getattr(cfg, "grid_demand_peak_shaving", False)):
                return None
            if require_hold and not bool(getattr(
                    cfg, "grid_demand_reserve_hold", False)):
                return None
            venus_min_pct = None
            try:
                venus_min_pct = self.essunit.get_battery_minimum_soc_limit()
            except Exception:
                venus_min_pct = None
            from core.griddemand import effective_soc_floor
            hard_floor = effective_soc_floor(
                float(getattr(
                    cfg, "grid_demand_peak_shaving_min_soc_percent", 30.0)
                    or 30.0),
                venus_min_pct)
            reserve_pct = hard_floor
            # Soft tier reserve only while the bonus is still
            # reachable this month (closed-block peak below target).
            target_w = float(getattr(
                cfg, "grid_demand_peak_target_w", 0.0) or 0.0)
            if (bool(getattr(cfg, "grid_demand_peak_soft_shaving", False))
                    and target_w > 0):
                month_peak_w = None
                try:
                    month_peak_w = float(
                        self.statsmanager.get_data(
                            "griddemand", "month_peak_w") or 0.0)
                except Exception:
                    month_peak_w = None
                if month_peak_w is not None and month_peak_w < target_w:
                    soft_floor = effective_soc_floor(
                        float(getattr(
                            cfg,
                            "grid_demand_peak_soft_shaving_min_soc_percent",
                            50.0) or 50.0),
                        venus_min_pct)
                    reserve_pct = max(reserve_pct, soft_floor)
            return reserve_pct
        except Exception:
            return None

    def _reserve_refill_active(self):
        """True while reserve-hold is on and the SOC sits below the
        reserve boundary -- charge right away, regardless of time
        and price. Unknown SOC -> False (never refill blind)."""
        boundary = self._reserve_boundary_percent(require_hold=True)
        if boundary is None:
            return False
        try:
            soc_pct = float(self.essunit.get_soc())
        except (TypeError, ValueError, AttributeError):
            return False
        return soc_pct < boundary

    def _shaving_reserve_min_wh(self):
        """SOC floor (Wh) the economic discharge must preserve for
        peak shaving, or 0 when shaving is not configured/active.

        The shaving floors (hard tier, and the soft tier while the
        monthly bonus is still reachable) only ever gated the
        shaving discharge itself -- the normal economic discharge
        balanced against the Venus minimum only and routinely
        drained the pack below them (verified live: SOC 61 % at a
        65 % hard floor, shaving long since disarmed). Reserving
        the floor here makes the tiers actually available when a
        peak arrives. Effective floors fold the Venus minimum in
        (max of config and Venus), exactly like the keeper side."""
        try:
            reserve_pct = self._reserve_boundary_percent()
            if reserve_pct is None:
                return 0.0
            full_wh = float(self.essunit.get_battery_full_wh() or 0)
            if full_wh <= 0:
                return 0.0
            return reserve_pct / 100.0 * full_wh
        except Exception:
            return 0.0

    def _calculate_available_surplus(self, future_high_blocks):
        if not self.essunit:
            self.available_surplus = 0
            return 0, 0, 0
        current_soc = self.essunit.get_battery_current_wh() or 0
        min_soc = self.essunit.get_battery_min_wh() or 0
        # Preserve the peak-shaving reserve: economic discharge may
        # not eat the SOC the shaving tiers need to stay armed.
        min_soc = max(min_soc, self._shaving_reserve_min_wh())
        required = self._calculate_required_capacity(future_high_blocks)
        buffer = 0.10 * current_soc
        self.available_surplus = max(
            0, current_soc - min_soc - buffer - required
        )
        self.logger.log.debug(
            f"Available surplus: {self.available_surplus:.2f} Wh"
        )
        return current_soc, min_soc, required

    def _above_reserve_boundary(self):
        """True while the SOC sits above the normal-discharge
        reserve boundary (soft floor while the bonus is reachable,
        else hard floor). No boundary configured (tariff/shaving
        off) -> True, i.e. legacy block behaviour. Unreadable SOC
        with an active boundary -> False (never blindly drain
        through the reserve)."""
        boundary_pct = self._reserve_boundary_percent()
        if boundary_pct is None:
            return True
        try:
            current_wh = float(self.essunit.get_battery_current_wh() or 0)
            full_wh = float(self.essunit.get_battery_full_wh() or 0)
        except Exception:
            return False
        if full_wh <= 0:
            return False
        return current_wh > boundary_pct / 100.0 * full_wh

    # ------------------------------------------------------------------
    # PV headroom discharge (2026-12-28, owner request)
    # ------------------------------------------------------------------

    def _pv_headroom_update_latch(self):
        """Refresh the day-latch: True once the SOC has touched the
        configured start threshold today.

        Persisted in StatsManager (ess_unit group) so a SEUSS restart
        mid-discharge keeps the window open -- an interrupted run at
        e.g. 80 % resumes in the next active discharge block instead
        of waiting for the threshold again. The date key resets it
        at midnight. The latch stays armed for the whole day (even
        after the boundary was reached once): any energy ABOVE the
        boundary can only have come from PV -- grid charging stops
        at the scheduler target (= boundary) -- so selling it in a
        discharge block is always the intended headroom case."""
        start_pct = float(getattr(
            self.config, "pv_headroom_discharge_start_soc", 0) or 0)
        if start_pct <= 0:
            return False
        stats = getattr(self, "statsmanager", None)
        today = datetime.now().strftime("%Y-%m-%d")
        # set_status_data auto-writes the date_pv_headroom_armed key
        # with today's date on every store, and rejects bool/string
        # values -- the latch is therefore 1/0 (int).
        stored_date = (
            stats.get_data("ess_unit", "date_pv_headroom_armed")
            if stats is not None else None)
        armed = bool(
            stored_date == today
            and stats is not None
            and stats.get_data("ess_unit", "pv_headroom_armed"))
        if stored_date not in (None, today) and stats is not None:
            # Stale latch from a previous day: clear (RAM-only, the
            # re-dating is harmless -- armed stays 0 until the
            # threshold is touched again).
            stats.set_status_data(
                "ess_unit", "pv_headroom_armed", 0, save_data=False)
        try:
            soc = float(self.essunit.get_soc())
        except (TypeError, ValueError, AttributeError):
            soc = None
        if soc is not None and soc >= start_pct and not armed:
            armed = True
            if stats is not None:
                stats.set_status_data(
                    "ess_unit", "pv_headroom_armed", 1, save_data=True)
            self.logger.log.info(
                f"PV headroom discharge armed: SOC {soc:g}% touched the "
                f"start threshold {start_pct:g}% -- today's PV surplus "
                f"above the reserve boundary will be discharged in "
                f"active discharge blocks.")
        self._pv_headroom_armed = armed
        return armed

    def _pv_headroom_stop_percent(self):
        """Effective stop line for the headroom discharge: the same
        reserve boundary the normal discharge preserves and the
        reserve-hold refills to (soft floor while the bonus is
        reachable, else hard floor). No boundary configured
        (tariff/shaving off) -> None: without a floor the headroom
        rule stays off (never blindly drain toward the Venus
        minimum)."""
        return self._reserve_boundary_percent()

    def _pv_headroom_discharge_active(self):
        """Condition body: armed (day-latch) AND a discharge block
        active NOW AND SOC above the stop boundary. The boundary is
        the hard stop -- once reached, the reserve-hold keeps the
        line, and below it the refill charging condition matches, so
        this rule and the refill can never fight over the same SOC.
        SOC unreadable -> False (never drain blind)."""
        if not getattr(self, "_pv_headroom_armed", False):
            return False
        try:
            soc = float(self.essunit.get_soc())
        except (TypeError, ValueError, AttributeError):
            return False
        stop_pct = self._pv_headroom_stop_percent()
        if stop_pct is None or soc <= stop_pct:
            return False
        for blk in self._discharge_blocks or []:
            if blk.is_active_now():
                return True
        return False

    def _make_block_discharge_condition(self, blk, future_high):
        """Block-active condition gated by the NORMAL discharge
        permission. The per-block conditions used to fire on
        'block active' alone, bypassing the surplus/reserve math
        entirely -- an active highest-price block drained the pack
        straight through the hard/soft reserve boundary (and, with
        reserve-hold refilling to the boundary, immediately undid
        the refill). Blocks now require the SOC to sit above the
        reserve boundary; with reserve-hold on they additionally
        require the full surplus permission (buffer/required
        headroom), so charge-to-boundary and block discharge do
        not seesaw around the boundary every cycle."""
        def _check():
            if not blk.is_active_now():
                return False
            if not self._above_reserve_boundary():
                return False
            if self._reserve_boundary_percent(require_hold=True) \
                    is not None:
                return self._calculate_discharge_conditions(future_high)
            return True
        return _check

    def _calculate_discharge_conditions(self, future_high_blocks):
        if not self.essunit:
            return False
        current_soc = self.essunit.get_battery_current_wh() or 0
        min_soc = self.essunit.get_battery_min_wh() or 0
        min_soc = max(min_soc, self._shaving_reserve_min_wh())
        required = self._calculate_required_capacity(future_high_blocks)

        if future_high_blocks:
            max_dischargeable = current_soc - (required + min_soc)
            if max_dischargeable < 0:
                return False
            return min(self.available_surplus, max_dischargeable) > 0

        return self.available_surplus > 0

    # ------------------------------------------------------------------
    # External access (used by web layer)
    # ------------------------------------------------------------------

    def get_charge_blocks(self):
        return self._charge_blocks

    def get_discharge_blocks(self):
        return self._discharge_blocks

    def get_switching_blocks(self):
        return self._switching_blocks
