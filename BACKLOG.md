# SEUSS Backlog

Ideas and known small issues. Updated for fix6 / Statistics Part 1.

## Victron DBus register audit

The MaxDischargePower setter in `essunit/victron.py` writes to
`/Settings/CGwacs/MaxDischargePower`. Since Venus OS 3.5 some of
these settings have changed behavior -- a few are reportedly being
ignored or not persisted to NVRAM. Worth a sweep through the
codebase to verify each register path is still authoritative on
current Venus OS, and to consider DVCC-based paths where the old
ESS-menu options have been retired (e.g. "Limit Charge Power").

## Statistics Part 2

`/stats` currently only has Today / Yesterday tabs functional;
7 Days / Month / Year are stubbed. Lifting them needs:

  * **Longer history retention.** The `*_by_day` dicts in StatsManager
    grow unbounded right now -- nothing trims old entries. Decide on
    retention (e.g. 13 months for year-comparisons) and add cleanup
    in save_day().
  * **Hourly granularity per day** for the "Generation vs Consumption"
    intraday chart in the original mockup. Currently we only retain
    `hourly_wh` for the *current* hour. Need a `hourly_wh_by_day`
    dict (date -> [24]) populated from save_hour().
  * **SOC time-series.** Today only the last value is in WS. Add a
    ringbuffer (96 samples/day at 15-min resolution) that resets at
    midnight.
  * **Forecast vs Actual.** Persist the OpenMeteo per-hour forecast
    at the moment it's computed, then compare against measured at the
    end of each hour. Both go into a date-keyed dict.
  * **Charge vs Discharge split.** Today we only track absolute
    throughput. Splitting needs the BATTERY_POWER sign convention
    confirmed -- positive = discharge in Victron is the assumption,
    not yet validated in the live system.
  * **Cycles & RTE.** Once Charge/Discharge are split, cycles =
    daily_charge_wh / battery_capacity_wh (capacity from essunit),
    RTE = daily_discharge_wh / daily_charge_wh.
  * **Grid Export accumulator.** Needs the negative-flow side of
    AC_GRID_POWER. Symmetric to `daily_grid_wh` (positive flow).
  * **Skip counters** for `use_solar_forecast_to_abort` and
    `skip_charge_when_battery_sufficient` -- show how often each
    abort condition actually fired.

## Efficiency / Loss refactor (Part 1.5)

The momentary efficiency calculation in
`PowerDataHandler.process_data()` has known issues:

  * `last_loss_efficiency` "sticky" caching gives a stale view of the
    system -- once loss > 0 fires, the value is held until the next
    loss > 0 frame, which can be hours.
  * Battery charging counted as `usable_energy` -- hides charging
    losses entirely.
  * Inverter standby losses get attributed to specific instants
    rather than averaged over the day.

Better approach: daily energy balance in Wh:

    energy_in  = pv_wh + max(grid_wh, 0) + discharge_wh
    energy_out = consumption_wh + max(export_wh, 0)
    battery_balance = charge_wh - discharge_wh
    daily_loss = energy_in - energy_out - battery_balance
    daily_efficiency = energy_out / (energy_in - battery_balance)

Requires Charge/Discharge split (Part 2 dependency). Battery internal
losses remain invisible because we can't measure DC before vs. after
the charger -- unless P_DC_inverter_Charger is populated by the
user's MQTT setup; the field exists but is not yet wired.

## OpenMeteo: total_area + efficiency vs totPower (RESOLVED)

`OpenMeteo._panel_area_m2` now derives the area from totPower
(1 kWp = 5 m² at a fixed 20 % module efficiency) when total_area is
unset/0; total_area stays in the template/config as the per-panel
size input, only the per-panel efficiency knob is gone (fixed
20 % internally, with an explicit legacy efficiency value still
honoured when present). Existing configs keep their exact historic
scale (and trained adjustment factors); the learned
actual-vs-forecast factors absorb the remaining derating.

## Naming: `current_hour_solar_yield`

Field in `solar/solardata.py` named `current_hour_solar_yield` but
populated in `core/seusscore.py:get_total_solar_yield` with the
day-so-far inverter total. The name is misleading; the value is
correct. Rename to `today_yield_so_far_wh` at next major refactor.

## D-Bus power consumption

`powerconsumption/powerconsumptiondbus.py` exists as a stub but is
not wired into `PowerConsumptionManager` (which only recognises
`type == "mqtt"`). README mentions "Direct control with D-BUS is in
the works". When wired up, the DBus implementation needs to honour
the new `update(..., pv_power=)` parameter from fix6.

## solar.efficiency duplicates solar.adjustment_factor

Two stats keys hold the same info at different scales:

  * `solar.adjustment_factor` -- e.g. 0.85
  * `solar.efficiency`        -- e.g. 85.0  (= adjustment_factor * 100)

Both written together in `solar/openmeteo.py` after each learning
step. Could probably consolidate.
