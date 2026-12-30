<!-- stats.tpl -->
<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{get('instance_label','SEUSS')}} — Statistics</title>
    <link rel="stylesheet" type="text/css" href="{{base_path}}/static/styles.css">
    <link rel="shortcut icon" href="{{base_path}}/static/favicon.ico" />
    <style>
        /*
         * Stats page layout. The global body uses
         * `display: flex; align-items: center` which makes flex-item
         * children take their content width and centre. We force the
         * stats containers to full width so the grid spreads out.
         *
         * Note also: styles.css has a generic `.active { animation:
         * spin ... }` rule meant for the loading spinner. The Today
         * tab has class="active" and would inherit that spin -- which
         * is why we override animation:none below for the tabs.
         */
        .stats-container {
            width: 99%;
            box-sizing: border-box;
        }

        .stats-tabs {
            display: flex;
            gap: 1em;
            padding: 0.5em 1em;
            border-bottom: 1px solid #ccc;
            margin-bottom: 1em;
            flex-wrap: wrap;
        }
        .stats-tabs a {
            color: #4285f4;
            text-decoration: none;
            font-weight: bold;
            cursor: pointer;
        }
        .stats-tabs a.active {
            color: #2a8a2a;
            animation: none;
        }

        .stats-tile-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 12px;
            padding: 0 1em 1em 1em;
            box-sizing: border-box;
            width: 100%;
        }
        .stats-tile {
            background: #fff;
            border: 1px solid #ccc;
            border-left: 4px solid #3fff33;
            padding: 10px 14px;
            border-radius: 4px;
        }
        .stats-tile .label {
            font-size: 0.85em;
            color: #555;
            text-transform: uppercase;
            letter-spacing: 0.05em;
        }
        .stats-tile .value {
            font-size: 1.6em;
            color: #4285f4;
            font-weight: bold;
            margin-top: 4px;
        }
        .stats-tile .unit {
            font-size: 0.6em;
            color: #888;
            margin-left: 4px;
        }
        .stats-tile.cost .value {
            color: #d04040;
        }
        .stats-tile.pv .pv-est {
            display: block;
            font-size: 0.72em;
            color: #e8a33d;
            margin-top: 2px;
        }
        .stats-tile.pv .value {
            color: #2a8a2a;
        }
        .stats-tile.skip .value {
            color: #b87333;
        }

        .stats-compare {
            margin: 1em;
            border-collapse: collapse;
            width: calc(100% - 2em);
            background: #fff;
        }
        .stats-compare th, .stats-compare td {
            padding: 8px 12px;
            border-bottom: 1px solid #eee;
            text-align: right;
        }
        .stats-compare th {
            background: #f7f7f7;
            color: #333;
        }
        .stats-compare th:first-child,
        .stats-compare td:first-child {
            text-align: left;
            color: #555;
        }

        .stats-details summary { cursor: pointer; opacity: 0.75; }
        .stats-section-heading {
            padding: 0 1em;
            margin-top: 1em;
            margin-bottom: 0.4em;
            color: #4285f4;
        }

        .stats-note {
            color: #888;
            font-style: italic;
            padding: 0 1em;
        }

        body.dark-mode .stats-tile,
        body.dark-mode .stats-compare {
            background: #2a2a2a;
            border-color: #444;
            color: #ccc;
        }
        body.dark-mode .stats-compare th {
            background: #1a1a1a;
            color: #ccc;
        }
        body.dark-mode .stats-tile .label {
            color: #aaa;
        }
        body.dark-mode .stats-tabs {
            border-bottom-color: #444;
        }
    </style>
</head>

<body>
    % include('header', title='Statistics')

    <div class="stats-container">

    <div class="stats-tabs">
        <a class="active" data-range="today">[ Today ]</a>
        <a data-range="yesterday">[ Yesterday ]</a>
        <a data-range="week">[ 7 Days ]</a>
        <a data-range="month">[ Month ]</a>
        <a data-range="year">[ Year ]</a>
    </div>

    <%
        # Render the "today" data initially. The JS switcher rewrites
        # tile values from the data-* attributes on the grid -- no
        # round-trip to the server needed.
        active = stats["today"]
    %>

    <div class="stats-tile-grid"
         data-today-iso="{{ stats['today']['iso'] }}"
         data-today-consumption="{{ stats['today']['consumption_wh'] }}"
         data-today-grid="{{ stats['today']['grid_wh'] }}"
         data-today-grid-export="{{ stats['today']['grid_export_wh'] }}"
         data-today-pv="{{ stats['today']['pv_wh'] }}"
         data-today-pv-est="{{ stats['today']['pv_est_wh'] }}"
         data-today-battery-charge="{{ stats['today']['battery_charge_wh'] }}"
         data-today-battery-discharge="{{ stats['today']['battery_discharge_wh'] }}"
         data-today-cost="{{ stats['today']['cost_eur'] }}"
          data-today-shadow-cost="{{ stats['today']['shadow_cost_eur'] }}"
          data-today-saved="{{ stats['today']['saved_vs_shadow_eur'] }}"
          data-today-covered-cost="{{ stats['today']['covered_cost_eur'] }}"
          data-today-battery-benefit="{{ stats['today']['battery_benefit_eur'] }}"
         data-today-cycles="{{ stats['today']['cycles'] }}"
         data-today-rte="{{ stats['today']['rte_pct'] }}"
         data-today-loss="{{ stats['today']['loss_wh'] }}"
         data-today-imbalance="{{ stats['today']['imbalance_wh'] }}"
         data-today-solar-skips="{{ stats['today']['solar_skips'] }}"
         data-today-economic-skips="{{ stats['today']['economic_skips'] }}"
         data-today-cheaper-cluster-skips="{{ stats['today']['cheaper_cluster_skips'] }}"
         data-today-battery-expensive-phase-skips="{{ stats['today']['battery_expensive_phase_skips'] }}"
         data-today-soc-target-skips="{{ stats['today']['soc_target_skips'] }}"
         data-today-negative-price-skips="{{ stats['today']['negative_price_skips'] }}"
         data-yesterday-iso="{{ stats['yesterday']['iso'] }}"
         data-yesterday-consumption="{{ stats['yesterday']['consumption_wh'] }}"
         data-yesterday-grid="{{ stats['yesterday']['grid_wh'] }}"
         data-yesterday-grid-export="{{ stats['yesterday']['grid_export_wh'] }}"
         data-yesterday-pv="{{ stats['yesterday']['pv_wh'] }}"
         data-yesterday-pv-est="{{ stats['yesterday']['pv_est_wh'] }}"
         data-yesterday-battery-charge="{{ stats['yesterday']['battery_charge_wh'] }}"
         data-yesterday-battery-discharge="{{ stats['yesterday']['battery_discharge_wh'] }}"
         data-yesterday-cost="{{ stats['yesterday']['cost_eur'] }}"
          data-yesterday-shadow-cost="{{ stats['yesterday']['shadow_cost_eur'] }}"
          data-yesterday-saved="{{ stats['yesterday']['saved_vs_shadow_eur'] }}"
          data-yesterday-covered-cost="{{ stats['yesterday']['covered_cost_eur'] }}"
          data-yesterday-battery-benefit="{{ stats['yesterday']['battery_benefit_eur'] }}"
         data-yesterday-cycles="{{ stats['yesterday']['cycles'] }}"
         data-yesterday-rte="{{ stats['yesterday']['rte_pct'] }}"
         data-yesterday-loss="{{ stats['yesterday']['loss_wh'] }}"
         data-yesterday-imbalance="{{ stats['yesterday']['imbalance_wh'] }}"
         data-yesterday-solar-skips="{{ stats['yesterday']['solar_skips'] }}"
         data-yesterday-economic-skips="{{ stats['yesterday']['economic_skips'] }}"
         data-yesterday-cheaper-cluster-skips="{{ stats['yesterday']['cheaper_cluster_skips'] }}"
         data-yesterday-battery-expensive-phase-skips="{{ stats['yesterday']['battery_expensive_phase_skips'] }}"
         data-yesterday-soc-target-skips="{{ stats['yesterday']['soc_target_skips'] }}"
         data-yesterday-negative-price-skips="{{ stats['yesterday']['negative_price_skips'] }}"
         data-week-iso="{{ stats['week']['iso'] }}"
         data-week-consumption="{{ stats['week']['consumption_wh'] }}"
         data-week-grid="{{ stats['week']['grid_wh'] }}"
         data-week-grid-export="{{ stats['week']['grid_export_wh'] }}"
         data-week-pv="{{ stats['week']['pv_wh'] }}"
         data-week-pv-est="{{ stats['week']['pv_est_wh'] }}"
         data-week-battery-charge="{{ stats['week']['battery_charge_wh'] }}"
         data-week-battery-discharge="{{ stats['week']['battery_discharge_wh'] }}"
         data-week-cost="{{ stats['week']['cost_eur'] }}"
          data-week-shadow-cost="{{ stats['week']['shadow_cost_eur'] }}"
          data-week-saved="{{ stats['week']['saved_vs_shadow_eur'] }}"
          data-week-covered-cost="{{ stats['week']['covered_cost_eur'] }}"
          data-week-battery-benefit="{{ stats['week']['battery_benefit_eur'] }}"
         data-week-cycles="{{ stats['week']['cycles'] }}"
         data-week-rte="{{ stats['week']['rte_pct'] }}"
         data-week-loss="{{ stats['week']['loss_wh'] }}"
         data-week-imbalance="{{ stats['week']['imbalance_wh'] }}"
         data-week-solar-skips="{{ stats['week']['solar_skips'] }}"
         data-week-economic-skips="{{ stats['week']['economic_skips'] }}"
         data-week-cheaper-cluster-skips="{{ stats['week']['cheaper_cluster_skips'] }}"
         data-week-battery-expensive-phase-skips="{{ stats['week']['battery_expensive_phase_skips'] }}"
         data-week-soc-target-skips="{{ stats['week']['soc_target_skips'] }}"
         data-week-negative-price-skips="{{ stats['week']['negative_price_skips'] }}"
         data-month-iso="{{ stats['month']['iso'] }}"
         data-month-consumption="{{ stats['month']['consumption_wh'] }}"
         data-month-grid="{{ stats['month']['grid_wh'] }}"
         data-month-grid-export="{{ stats['month']['grid_export_wh'] }}"
         data-month-pv="{{ stats['month']['pv_wh'] }}"
         data-month-pv-est="{{ stats['month']['pv_est_wh'] }}"
         data-month-battery-charge="{{ stats['month']['battery_charge_wh'] }}"
         data-month-battery-discharge="{{ stats['month']['battery_discharge_wh'] }}"
         data-month-cost="{{ stats['month']['cost_eur'] }}"
          data-month-shadow-cost="{{ stats['month']['shadow_cost_eur'] }}"
          data-month-saved="{{ stats['month']['saved_vs_shadow_eur'] }}"
          data-month-covered-cost="{{ stats['month']['covered_cost_eur'] }}"
          data-month-battery-benefit="{{ stats['month']['battery_benefit_eur'] }}"
         data-month-cycles="{{ stats['month']['cycles'] }}"
         data-month-rte="{{ stats['month']['rte_pct'] }}"
         data-month-loss="{{ stats['month']['loss_wh'] }}"
         data-month-imbalance="{{ stats['month']['imbalance_wh'] }}"
         data-month-solar-skips="{{ stats['month']['solar_skips'] }}"
         data-month-economic-skips="{{ stats['month']['economic_skips'] }}"
         data-month-cheaper-cluster-skips="{{ stats['month']['cheaper_cluster_skips'] }}"
         data-month-battery-expensive-phase-skips="{{ stats['month']['battery_expensive_phase_skips'] }}"
         data-month-soc-target-skips="{{ stats['month']['soc_target_skips'] }}"
         data-month-negative-price-skips="{{ stats['month']['negative_price_skips'] }}"
         data-year-iso="{{ stats['year']['iso'] }}"
         data-year-consumption="{{ stats['year']['consumption_wh'] }}"
         data-year-grid="{{ stats['year']['grid_wh'] }}"
         data-year-grid-export="{{ stats['year']['grid_export_wh'] }}"
         data-year-pv="{{ stats['year']['pv_wh'] }}"
         data-year-pv-est="{{ stats['year']['pv_est_wh'] }}"
         data-year-battery-charge="{{ stats['year']['battery_charge_wh'] }}"
         data-year-battery-discharge="{{ stats['year']['battery_discharge_wh'] }}"
         data-year-cost="{{ stats['year']['cost_eur'] }}"
          data-year-shadow-cost="{{ stats['year']['shadow_cost_eur'] }}"
          data-year-saved="{{ stats['year']['saved_vs_shadow_eur'] }}"
          data-year-covered-cost="{{ stats['year']['covered_cost_eur'] }}"
          data-year-battery-benefit="{{ stats['year']['battery_benefit_eur'] }}"
         data-year-cycles="{{ stats['year']['cycles'] }}"
         data-year-rte="{{ stats['year']['rte_pct'] }}"
         data-year-loss="{{ stats['year']['loss_wh'] }}"
         data-year-imbalance="{{ stats['year']['imbalance_wh'] }}"
         data-year-solar-skips="{{ stats['year']['solar_skips'] }}"
         data-year-economic-skips="{{ stats['year']['economic_skips'] }}"
         data-year-cheaper-cluster-skips="{{ stats['year']['cheaper_cluster_skips'] }}"
         data-year-battery-expensive-phase-skips="{{ stats['year']['battery_expensive_phase_skips'] }}"
         data-year-soc-target-skips="{{ stats['year']['soc_target_skips'] }}"
         data-year-negative-price-skips="{{ stats['year']['negative_price_skips'] }}">

        <div class="stats-tile">
            <div class="label">Range</div>
            <div class="value" id="tile-date" style="font-size:1.0em;">{{ active['iso'] }}</div>
        </div>

        <div class="stats-tile">
            <div class="label">House Consumption</div>
            <div class="value">
                <span id="tile-consumption">{{ "{:.0f}".format(active['consumption_wh']) }}</span>
                <span class="unit">Wh</span>
            </div>
        </div>

        <div class="stats-tile">
            <div class="label">Grid Import</div>
            <div class="value">
                <span id="tile-grid">{{ "{:.0f}".format(active['grid_wh']) }}</span>
                <span class="unit">Wh</span>
            </div>
        </div>

        <div class="stats-tile pv">
            <div class="label">Grid Export</div>
            <div class="value">
                <span id="tile-grid-export">{{ "{:.0f}".format(active['grid_export_wh']) }}</span>
                <span class="unit">Wh</span>
            </div>
        </div>

        <div class="stats-tile pv">
            <div class="label">PV Production</div>
            <div class="value">
                <span id="tile-pv">{{ "{:.0f}".format(active['pv_wh']) }}</span>
                <span class="unit">Wh</span>
                % if (active.get('pv_est_wh') or 0) > 0:
                <span id="tile-pv-est" class="pv-est" title="Reconstructed from the energy balance while the PV feed (DTU/WLAN) was down: house + battery charge + export - import - discharge. Real measurements, shown separately from the metered PV.">+{{ "{:.0f}".format(active['pv_est_wh']) }} Wh est.</span>
                % else:
                <span id="tile-pv-est" class="pv-est" style="display:none" title="Reconstructed from the energy balance while the PV feed (DTU/WLAN) was down."></span>
                % end
            </div>
        </div>

        <div class="stats-tile">
            <div class="label">Battery Charged</div>
            <div class="value">
                <span id="tile-battery-charge">{{ "{:.0f}".format(active['battery_charge_wh']) }}</span>
                <span class="unit">Wh</span>
            </div>
        </div>

        <div class="stats-tile">
            <div class="label">Battery Discharged</div>
            <div class="value">
                <span id="tile-battery-discharge">{{ "{:.0f}".format(active['battery_discharge_wh']) }}</span>
                <span class="unit">Wh</span>
            </div>
        </div>

        <div class="stats-tile">
            <div class="label">Cycles</div>
            <div class="value"
                 title="Battery cycles in this range = charge_wh / battery_capacity_wh. Capacity ({{ stats['battery_capacity_wh'] }} Wh) is auto-detected from the pack voltage on first essunit loop after start. If you see exactly 0.0 it usually means either (a) no charging has happened in the range yet, or (b) the essunit hasn't reported a valid battery voltage yet so capacity is still unknown -- check the log for 'Detected … LiFePO4 system' to confirm detection ran.">
                <span id="tile-cycles">{{ "{:.3f}".format(active['cycles']) }}</span>
            </div>
        </div>

        <div class="stats-tile"
             title="Round-trip efficiency: how much of the energy you put INTO the battery comes back OUT (discharge_wh / charge_wh × 100). For a healthy LFP system the long-term average is around 92-96%. Short ranges where the battery was net-drained (started high, no full charge yet) show '--' because RTE is only meaningful when a full charge AND discharge have both happened in the range. Look at the Month/Year tabs for a realistic figure.">
            <div class="label">RTE</div>
            <div class="value">
                <span id="tile-rte">{{ "--" if active['rte_pct'] < 0 else "{:.1f}".format(active['rte_pct']) }}</span>
                <span class="unit">%</span>
            </div>
        </div>

        <div class="stats-tile"
             title="Energy 'loss' integrated over the range: max(input − usable, 0). 'Input' = battery discharge + grid import + PV. 'Usable' = AC consumption + grid export + battery charge. Realistically this is mostly inverter / wiring losses and should be a single-digit percent of the total throughput.">
            <div class="label">Loss</div>
            <div class="value">
                <span id="tile-loss">{{ "{:.0f}".format(active['loss_wh']) }}</span>
                <span class="unit">Wh</span>
            </div>
        </div>

        <div class="stats-tile"
             title="Signed energy imbalance integrated over the range: input − usable WITHOUT the max(...,0) clamp. A POSITIVE value is normal -- it equals the inverter / wiring loss. A NEGATIVE value means SEUSS recorded more consumption than the known sources can supply, which points at a missing source (e.g. a PV inverter not registered with the GX) or a sign-convention issue with one of the sensors. Use this together with Loss to spot whether the daily energy balance actually closes.">
            <div class="label">Imbalance</div>
            <div class="value">
                <span id="tile-imbalance">{{ "{:+.0f}".format(active['imbalance_wh']) }}</span>
                <span class="unit">Wh</span>
            </div>
        </div>

        <div class="stats-tile cost"
             title="Stored as cents internally; shown as EUR. While shadow data exists for this range, this tile shows the covered-period cost (same scope as Shadow Cost (covered)) and the full-range total as a sub-line -- so the three cost tiles always compare like with like.">
            <div class="label" id="tile-cost-label">
% if active.get('covered_cost_eur') is not None:
Grid Cost (covered)
% else:
Grid Cost
% end
            </div>
            <div class="value">
                <span id="tile-cost"
                      title="{{ '{:.4f}'.format(active['covered_cost_eur'] if active.get('covered_cost_eur') is not None else active['cost_eur']) }} ¢">
% if active.get('covered_cost_eur') is not None:
{{ "{:.4f}".format(active['covered_cost_eur'] / 100.0) }}
% else:
{{ "{:.4f}".format(active['cost_eur'] / 100.0) }}
% end
                </span>
                <span class="unit">€</span>
            </div>
            <div id="tile-cost-full" style="font-size:0.75em; opacity:0.8;">
% if active.get('covered_cost_eur') is not None and active.get('covered_cost_eur') != active.get('cost_eur'):
full range: {{ "{:.4f}".format(active['cost_eur'] / 100.0) }} €
% end
            </div>
        </div>

        <div class="stats-tile cost"
             title="What the SAME grid imports would have cost under the shadow tariff (comparison only, config shadow_market), summed over days WITH shadow data only (since {{ stats.get('shadow_first_date') or 'no shadow data yet' }}; today: covered hours only). Price difference on actual imports -- no re-simulation of battery behaviour.">
            <div class="label">Shadow Cost</div>
            <div class="value">
                <span id="tile-shadow-cost">
% if active.get('shadow_cost_eur') is not None:
{{ "{:.4f}".format(active['shadow_cost_eur'] / 100.0) }}
% else:
—
% end
                </span>
                <span class="unit">€</span>
            </div>
        </div>

        <div class="stats-tile cost"
             title="Shadow Cost (covered) minus Grid Cost (covered): positive = your active tariff was cheaper (you saved that amount vs the shadow), negative = the shadow would have been cheaper.">
            <div class="label">Saved vs Shadow</div>
            <div class="value">
                <span id="tile-saved-shadow" style="{{ 'color:#2e9e2e;' if active.get('saved_vs_shadow_eur') is not None and active['saved_vs_shadow_eur'] >= 0 else ('color:#d33;' if active.get('saved_vs_shadow_eur') is not None else '') }}">
% if active.get('saved_vs_shadow_eur') is not None:
{{ "{:+.4f}".format(active['saved_vs_shadow_eur'] / 100.0) }}
% else:
—
% end
                </span>
                <span class="unit">€</span>
            </div>
        </div>

        <div class="stats-tile cost"
             title="Battery benefit vs buying everything directly from the grid: discharged energy valued at the price at discharge time (avoided cost) minus grid-charged energy valued at charge-time prices (PV surplus charging counts 0). Round-trip losses are included implicitly (you charge more than you discharge). Positive = battery use paid off, negative = direct grid would have been cheaper.">
            <div class="label">Battery Benefit</div>
            <div class="value">
                <span id="tile-battery-benefit" style="{{ 'color:#2e9e2e;' if active.get('battery_benefit_eur') is not None and active['battery_benefit_eur'] >= 0 else ('color:#d33;' if active.get('battery_benefit_eur') is not None else '') }}">
% if active.get('battery_benefit_eur') is not None:
{{ "{:+.4f}".format(active['battery_benefit_eur'] / 100.0) }}
% else:
—
% end
                </span>
                <span class="unit">€</span>
            </div>
        </div>

        <div class="stats-tile"
             title="Where today's battery charging energy came from: PV-charged vs grid-charged Wh. Attribution: PV covers the charging first; only energy beyond the PV production of a tick counts as grid-charged (dispatch-agnostic, correct for the tariff-aware hold).">
            <div class="label">Charge Source PV / Grid</div>
            <div class="value">
                <span>{{ int(round(active.get('battery_pv_charge_wh', 0) or 0)) }}</span>
                <span style="opacity:0.6">/</span>
                <span>{{ int(round(active.get('battery_grid_charge_wh', 0) or 0)) }}</span>
                <span class="unit">Wh</span>
            </div>
        </div>

        <div class="stats-tile skip"
             title="How often the solar-forecast abort condition skipped a charge in this range.">
            <div class="label">Solar Skips</div>
            <div class="value">
                <span id="tile-solar-skips">{{ active['solar_skips'] }}</span>
            </div>
        </div>

        <div class="stats-tile skip"
             title="How often the economic marginal-price rule vetoed a charge in this range (the live economic abort).">
            <div class="label">Economic Vetoes</div>
            <div class="value">
                <span id="tile-economic-skips">{{ active['economic_skips'] }}</span>
            </div>
        </div>

        <div class="stats-tile skip"
             title="How often charging was skipped because a cheaper cluster is coming soon.">
            <div class="label">Cheaper-Cluster Skips</div>
            <div class="value">
                <span id="tile-cheaper-cluster-skips">{{ active['cheaper_cluster_skips'] }}</span>
            </div>
        </div>

        <div class="stats-tile skip"
             title="How often the 'covers entire expensive phase' abort skipped a charge in this range. Fires when the battery alone covers consumption until the next charge cluster of any price -- the recommended successor to the older battery-range / overnext aborts.">
            <div class="label">Expensive Phase Skips</div>
            <div class="value">
                <span id="tile-battery-expensive-phase-skips">{{ active['battery_expensive_phase_skips'] }}</span>
            </div>
        </div>

        <div class="stats-tile skip"
             title="Always-on safety abort: how often charging was skipped because the battery already reached the SOC target configured in the Victron Scheduler (with 1% tolerance). If this is non-zero you've avoided pointless 'charge-to-100%-while-already-there' cycles.">
            <div class="label">SOC Target Skips</div>
            <div class="value">
                <span id="tile-soc-target-skips">{{ active['soc_target_skips'] }}</span>
            </div>
        </div>

        <div class="stats-tile skip"
             title="Optimisation abort: how often charging was skipped because at least one upcoming quarter has a negative spot price AND the battery will have enough headroom to absorb it. Saves money by leaving room in the battery for energy you'll be PAID to take. Only counts when skip_charge_for_upcoming_negative_prices is enabled in the config.">
            <div class="label">Negative Price Skips</div>
            <div class="value">
                <span id="tile-negative-price-skips">{{ active['negative_price_skips'] }}</span>
            </div>
        </div>
    </div>

    %# Solar Forecast tiles. Originally lived in their own section
    %# further down the page (between "Lifetime Skip Counters" and the
    %# Intraday chart), but we now show them right under the main tile
    %# grid -- they belong with the other "today" KPIs at the top.
    %# Kept as a separate <div class="stats-tile-grid"> instead of
    %# folding them into the main grid above so the heading and the
    %# explanatory paragraph still work as a self-contained section.
    %#
    %# "Forecast Today" reads the FROZEN morning forecast persisted by
    %# openmeteo (statsmanager 'solar' / 'forecast_pv_wh_by_day' under
    %# today's ISO date). It used to read 'forecast_today_wh' which is
    %# a hybrid (measured + adjusted-rest) that converges to the
    %# actual value over the day -- mathematically tidy but useless
    %# as a comparison point because by 23:59 it always equals
    %# Measured Today regardless of how off the morning forecast was.
    %# The "Rest Today" tile, derived from that same hybrid, was
    %# removed for the same reason.
    % sf = stats.get('solar_forecast', {}) or {}
    % has_forecast = sf.get('today_wh') is not None
    <h3 class="stats-section-heading">Solar Forecast</h3>
    % if not has_forecast:
        <details class="stats-details"><summary>Details</summary><p style="font-size: 0.9em; opacity: 0.85; margin: 0.4em 0 0.8em 0;">
            No solar forecast recorded yet. The forecast runs as part of the
            normal evaluation cycle when at least one PV panel is enabled in
            the configuration and at least one solar forecast provider is
            reachable.
        </p></details>
    % else:
        <details class="stats-details"><summary>Details</summary><p style="font-size: 0.9em; opacity: 0.85; margin: 0.4em 0 0.8em 0;">
            <b>Forecast Today</b> = the forecast captured by the active provider
            at its first run today (frozen for the day, falling back to the
            current live value if the morning capture failed).
            <b>Measured Today</b> = cumulative PV yield since 00:00.
            <b>Forecast Tomorrow</b> = the adjusted forecast for the full next
            day. The <b>adjustment factor</b> is the EWMA-smoothed ratio of
            recent actual yield vs. the raw provider forecast, clipped to
            [0.2, 2.0]. SEUSS multiplies every raw provider number by this
            before showing it.
        </p></details>
        <div class="stats-tile-grid">
            <div class="stats-tile"
                 title="Adjusted total-day PV yield prediction the active provider made on its first run today, frozen for the rest of the day. If today's morning capture failed, falls back to the current live forecast value. Compare with Measured Today as the day progresses to see how close the model came.">
                <div class="label">Forecast Today</div>
                <div class="value">
                    <span>{{ "{:.0f}".format(sf.get('today_wh') or 0) }}</span>
                    <span class="unit">Wh</span>
                </div>
            </div>
            <div class="stats-tile"
                 title="Adjusted forecast for tomorrow.">
                <div class="label">Forecast Tomorrow</div>
                <div class="value">
                    <span>{{ "{:.0f}".format(sf.get('tomorrow_wh') or 0) }}</span>
                    <span class="unit">Wh</span>
                </div>
            </div>
            <div class="stats-tile"
                 title="Measured PV yield since 00:00, sourced from PowerConsumption.daily_pv_wh (GX-bus integrated, matches Victron VRM and the home-page tile).">
                <div class="label">Measured Today</div>
                <div class="value">
                    <span>{{ "{:.0f}".format(sf.get('measured_today_wh') or 0) }}</span>
                    <span class="unit">Wh</span>
                </div>
            </div>
            <div class="stats-tile"
                 title="Daytime-average cloud cover forecast from the active provider for today (sunrise to sunset). Higher = more clouds = less PV yield. Open-Meteo factors this into its GTI / yield forecast internally; Solcast does not expose cloud cover and this tile may be blank when Solcast is active. Shown here so the user can see WHY a forecast is low on a given day.">
                <div class="label">Cloud Cover Today</div>
                <div class="value">
                    % cc_today = sf.get('cloudcover_today_avg_pct')
                    <span>{{ "--" if cc_today is None else "{:.0f}".format(cc_today) }}</span>
                    <span class="unit">%</span>
                </div>
            </div>
            <div class="stats-tile"
                 title="Daytime-average cloud cover forecast for tomorrow.">
                <div class="label">Cloud Cover Tomorrow</div>
                <div class="value">
                    % cc_tm = sf.get('cloudcover_tomorrow_avg_pct')
                    <span>{{ "--" if cc_tm is None else "{:.0f}".format(cc_tm) }}</span>
                    <span class="unit">%</span>
                </div>
            </div>
            <div class="stats-tile"
                 title="System-efficiency multiplier learned from history. 1.00 = forecast is right on target; below 1.0 = real yield consistently below forecast (e.g. dirty panels, partial shading); above 1.0 = better than forecast.">
                <div class="label">Adjustment Factor</div>
                <div class="value">
                    % adj = sf.get('adjustment_factor')
                    <span>{{ "--" if adj is None else "{:.2f}".format(adj) }}</span>
                </div>
            </div>
            <%
                ap = sf.get('active_provider') or {}
                ap_name = ap.get('name')
                ap_age_str = ap.get('age_str')
            %>
            <div class="stats-tile"
                 title="Which solar forecast provider produced the current numbers. The manager tries enabled providers in priority order (primary first, then fallbacks) and stops at the first success. The tile updates every evaluation cycle.">
                <div class="label">Active Provider</div>
                <div class="value">
                    <span style="font-size: 0.8em;">{{ ap_name or "--" }}</span>
                    % if ap_age_str:
                        <span class="unit">{{ ap_age_str }}</span>
                    % end
                </div>
            </div>
        </div>
    % end

    %# Layout: tiles (above) -> charts (here) -> tables (below).
    %# All charts grouped together so the comparable visualisations
    %# sit next to each other; tables come last because they are
    %# reference-detail and don't need to draw the eye.

    <h3 class="stats-section-heading">Intraday: Hourly Consumption</h3>
    % if stats.get('consumption_reference'):
    <div class="stats-note">
        Demand reference used by the charge/discharge check:
        <b>{{ stats['consumption_reference']['day'] }}</b>
        with {{ "{:.0f}".format(stats['consumption_reference']['wh']) }} Wh
        (highest of the last 7 days) &mdash; its hourly shape is budgeted,
        not the long-term average.
    </div>
    % end
    <div style="padding: 0 1em 1em 1em; overflow-x: auto;">
        {{ !stats['intraday_svg'] }}
    </div>

    <h3 class="stats-section-heading">Last 30 Days</h3>
    <div style="padding: 0 1em 1em 1em; overflow-x: auto;">
        {{ !stats['history_svg'] }}
    </div>

    %# Today's solar chart -- cumulative forecast vs. cumulative
    %# actual PV over the day. Wakes up after the first provider
    %# run of the day captures the morning forecast, then the actual
    %# curve grows hour by hour as PV is integrated. Useful as a
    %# real-time "are we tracking the model?" gauge.
    <h3 class="stats-section-heading">Today's Solar: Forecast vs. Actual</h3>
    <div style="padding: 0 1em 1em 1em; overflow-x: auto;">
        {{ !stats['today_solar_svg'] }}
    </div>

    %# Solar history chart -- forecast vs. actual PV yield over the
    %# retention window. Lets the user see whether the adjustment
    %# factor is converging on something sensible (forecast line and
    %# actual line should track each other after a few sunny days),
    %# and spot bad days where reality went deeply below model
    %# (e.g. unexpected overcast) or above (e.g. unusually clear
    %# winter day where the model under-predicted).
    <h3 class="stats-section-heading">Solar: Forecast vs. Actual (history)</h3>
    <div style="padding: 0 1em 1em 1em; overflow-x: auto;">
        {{ !stats['solar_history_svg'] }}
    </div>

    <h3 class="stats-section-heading">Today vs. Yesterday</h3>
    <table class="stats-compare">
        <thead>
            <tr>
                <th>Metric</th>
                <th>Today so far ({{ stats['today']['iso'] }})</th>
                <th>Yesterday ({{ stats['yesterday']['iso'] }})</th>
            </tr>
        </thead>
        <tbody>
            <tr>
                <td>House consumption</td>
                <td>{{ "{:.0f}".format(stats['today']['consumption_wh']) }} Wh</td>
                <td>{{ "{:.0f}".format(stats['yesterday']['consumption_wh']) }} Wh</td>
            </tr>
            <tr>
                <td>Grid import</td>
                <td>{{ "{:.0f}".format(stats['today']['grid_wh']) }} Wh</td>
                <td>{{ "{:.0f}".format(stats['yesterday']['grid_wh']) }} Wh</td>
            </tr>
            <tr>
                <td>Grid export</td>
                <td>{{ "{:.0f}".format(stats['today']['grid_export_wh']) }} Wh</td>
                <td>{{ "{:.0f}".format(stats['yesterday']['grid_export_wh']) }} Wh</td>
            </tr>
            <tr>
                <td>PV production</td>
                <td>{{ "{:.0f}".format(stats['today']['pv_wh']) }} Wh</td>
                <td>{{ "{:.0f}".format(stats['yesterday']['pv_wh']) }} Wh</td>
            </tr>
            <tr>
                <td>Battery charged</td>
                <td>{{ "{:.0f}".format(stats['today']['battery_charge_wh']) }} Wh</td>
                <td>{{ "{:.0f}".format(stats['yesterday']['battery_charge_wh']) }} Wh</td>
            </tr>
            <tr>
                <td>Battery discharged</td>
                <td>{{ "{:.0f}".format(stats['today']['battery_discharge_wh']) }} Wh</td>
                <td>{{ "{:.0f}".format(stats['yesterday']['battery_discharge_wh']) }} Wh</td>
            </tr>
            <tr>
                <td>Cycles</td>
                <td>{{ "{:.3f}".format(stats['today']['cycles']) }}</td>
                <td>{{ "{:.3f}".format(stats['yesterday']['cycles']) }}</td>
            </tr>
            <tr>
                <td>Loss</td>
                <td>{{ "{:.0f}".format(stats['today']['loss_wh']) }} Wh</td>
                <td>{{ "{:.0f}".format(stats['yesterday']['loss_wh']) }} Wh</td>
            </tr>
            <tr>
                <td>Imbalance (signed)</td>
                <td>{{ "{:+.0f}".format(stats['today']['imbalance_wh']) }} Wh</td>
                <td>{{ "{:+.0f}".format(stats['yesterday']['imbalance_wh']) }} Wh</td>
            </tr>
            <tr>
                <td>Solar-forecast skips</td>
                <td>{{ stats['today']['solar_skips'] }}</td>
                <td>{{ stats['yesterday']['solar_skips'] }}</td>
            </tr>
            <tr>
                <td>Economic-veto skips</td>
                <td>{{ stats['today']['economic_skips'] }}</td>
                <td>{{ stats['yesterday']['economic_skips'] }}</td>
            </tr>
            <tr>
                <td>Cheaper-cluster skips</td>
                <td>{{ stats['today']['cheaper_cluster_skips'] }}</td>
                <td>{{ stats['yesterday']['cheaper_cluster_skips'] }}</td>
            </tr>
            <tr>
                <td>Expensive-phase skips</td>
                <td>{{ stats['today']['battery_expensive_phase_skips'] }}</td>
                <td>{{ stats['yesterday']['battery_expensive_phase_skips'] }}</td>
            </tr>
            <tr>
                <td>SOC-target skips</td>
                <td>{{ stats['today']['soc_target_skips'] }}</td>
                <td>{{ stats['yesterday']['soc_target_skips'] }}</td>
            </tr>
            <tr>
                <td>Negative-price skips</td>
                <td>{{ stats['today']['negative_price_skips'] }}</td>
                <td>{{ stats['yesterday']['negative_price_skips'] }}</td>
            </tr>
            <tr>
                <td>Grid cost</td>
                <td title="{{ '{:.4f}'.format(stats['today']['cost_eur']) }} ¢">{{ "{:.4f}".format(stats['today']['cost_eur'] / 100.0) }} €</td>
                <td title="{{ '{:.4f}'.format(stats['yesterday']['cost_eur']) }} ¢">{{ "{:.4f}".format(stats['yesterday']['cost_eur'] / 100.0) }} €</td>
            </tr>
            <tr>
                <td>Grid cost (shadow tariff)</td>
                <td>
% if stats['today'].get('shadow_cost_eur') is not None:
{{ "{:.4f}".format(stats['today']['shadow_cost_eur'] / 100.0) }} €
% else:
—
% end
                </td>
                <td>
% if stats['yesterday'].get('shadow_cost_eur') is not None:
{{ "{:.4f}".format(stats['yesterday']['shadow_cost_eur'] / 100.0) }} €
% else:
—
% end
                </td>
            </tr>
            <tr>
                <td>Battery charge source (PV / grid, Wh)</td>
                <td>{{ int(round(stats['today'].get('battery_pv_charge_wh', 0) or 0)) }} / {{ int(round(stats['today'].get('battery_grid_charge_wh', 0) or 0)) }}</td>
                <td>{{ int(round(stats['yesterday'].get('battery_pv_charge_wh', 0) or 0)) }} / {{ int(round(stats['yesterday'].get('battery_grid_charge_wh', 0) or 0)) }}</td>
            </tr>
            <tr>
                <td>Battery benefit vs direct grid (+ = battery paid off)</td>
                <td{{! ' style="color:#2e9e2e"' if stats['today'].get('battery_benefit_eur') is not None and stats['today']['battery_benefit_eur'] >= 0 else (' style="color:#d33"' if stats['today'].get('battery_benefit_eur') is not None else '')}}>
% if stats['today'].get('battery_benefit_eur') is not None:
{{ "{:+.4f}".format(stats['today']['battery_benefit_eur'] / 100.0) }} €
% else:
—
% end
                </td>
                <td{{! ' style="color:#2e9e2e"' if stats['yesterday'].get('battery_benefit_eur') is not None and stats['yesterday']['battery_benefit_eur'] >= 0 else (' style="color:#d33"' if stats['yesterday'].get('battery_benefit_eur') is not None else '')}}>
% if stats['yesterday'].get('battery_benefit_eur') is not None:
{{ "{:+.4f}".format(stats['yesterday']['battery_benefit_eur'] / 100.0) }} €
% else:
—
% end
                </td>
            </tr>
            <tr>
                <td>Saved vs shadow (+ = active cheaper)</td>
                <td{{! ' style="color:#2e9e2e"' if stats['today'].get('saved_vs_shadow_eur') is not None and stats['today']['saved_vs_shadow_eur'] >= 0 else (' style="color:#d33"' if stats['today'].get('saved_vs_shadow_eur') is not None else '')}}>
% if stats['today'].get('saved_vs_shadow_eur') is not None:
{{ "{:+.4f}".format(stats['today']['saved_vs_shadow_eur'] / 100.0) }} €
% else:
—
% end
                </td>
                <td{{! ' style="color:#2e9e2e"' if stats['yesterday'].get('saved_vs_shadow_eur') is not None and stats['yesterday']['saved_vs_shadow_eur'] >= 0 else (' style="color:#d33"' if stats['yesterday'].get('saved_vs_shadow_eur') is not None else '')}}>
% if stats['yesterday'].get('saved_vs_shadow_eur') is not None:
{{ "{:+.4f}".format(stats['yesterday']['saved_vs_shadow_eur'] / 100.0) }} €
% else:
—
% end
                </td>
            </tr>
        </tbody>
    </table>

    <h3 class="stats-section-heading">Battery Sessions
        <button type="button" id="sessions-toggle"
                style="margin-left:1em; font-size:0.75em; padding:0.2em 0.6em; cursor:pointer;">
            Show day totals instead
        </button>
    </h3>
    <details class="stats-details"><summary>Details</summary><p style="font-size: 0.9em; opacity: 0.85; margin: 0.4em 0 0.8em 0;">
        Continuous charge/discharge phases that ignore the midnight rollover.
        Better than per-day totals when a discharge spans two calendar days
        (e.g. evening to next afternoon). The current session is what's
        happening right now; below it, the last 7 days of finalised sessions.
        Brief reversals (PV blip during discharge) of less than 10 minutes are
        absorbed into the same session.
    </p></details>
    % bs = stats.get('battery_sessions', {}) or {}
    % cur = bs.get('current') or {}
    % hist = bs.get('history') or []
    % if cur.get('type'):
        <div class="stats-tile-grid">
            <div class="stats-tile">
                <div class="label">Running ({{ cur.get('type', '') }})</div>
                <div class="value">
                    <span>{{ "{:.0f}".format(cur.get('wh', 0) or 0) }}</span>
                    <span class="unit">Wh</span>
                </div>
            </div>
            <div class="stats-tile">
                <div class="label">Started</div>
                <div class="value">
                    <span style="font-size:0.75em">{{ (cur.get('start') or '--')[:16].replace('T', ' ') }}</span>
                </div>
            </div>
            <div class="stats-tile">
                <div class="label">SOC start → now</div>
                <div class="value">
                    <span>{{ "--" if cur.get('soc_start_pct') is None else "{:.0f}".format(cur.get('soc_start_pct')) }}</span>
                    <span class="unit">→ {{ "--" if cur.get('soc_now_pct') is None else "{:.0f}".format(cur.get('soc_now_pct')) }}%</span>
                </div>
            </div>
        </div>
    % else:
        <p style="opacity:0.6; font-style:italic;">No active charge or discharge session right now.</p>
    % end
    % if hist:
        <table class="stats-compare" style="margin-top:1em;">
            <thead>
                <tr><th>Type</th><th>Start</th><th>Duration</th><th>Energy</th><th>SOC</th></tr>
            </thead>
            <tbody>
                % for s in reversed(hist):
                <tr>
                    <td>{{ s.get('type', '--') }}</td>
                    <td>{{ (s.get('start') or '--')[:16].replace('T', ' ') }}</td>
                    <td>{{ "--" if s.get('duration_h') is None else "{:.1f} h".format(s.get('duration_h')) }}</td>
                    <td>{{ "{:.0f}".format(s.get('wh', 0) or 0) }} Wh</td>
                    <td>{{ "--" if s.get('soc_start_pct') is None else "{:.0f}".format(s.get('soc_start_pct')) }}% → {{ "--" if s.get('soc_end_pct') is None else "{:.0f}".format(s.get('soc_end_pct')) }}%</td>
                </tr>
                % end
            </tbody>
        </table>
    % else:
        <p style="opacity:0.6; font-style:italic;">No completed sessions yet -- the table will fill in as battery cycles complete.</p>
    % end

    <div id="day-totals-block" style="display:none;">
        <h4 class="stats-section-heading" style="margin-top:1.5em;">Per-day battery totals (calendar-day chunks)</h4>
        <p style="font-size: 0.9em; opacity: 0.85;">
            The legacy per-day view: charge and discharge totals reset at midnight,
            so a session spanning two days appears split.
        </p>
        <table class="stats-compare">
            <thead>
                <tr>
                    <th>Day</th>
                    <th>Charged</th>
                    <th>Discharged</th>
                </tr>
            </thead>
            <tbody>
                <tr>
                    <td>Today ({{ stats['today']['iso'] }})</td>
                    <td>{{ "{:.0f}".format(stats['today']['battery_charge_wh']) }} Wh</td>
                    <td>{{ "{:.0f}".format(stats['today']['battery_discharge_wh']) }} Wh</td>
                </tr>
                <tr>
                    <td>Yesterday ({{ stats['yesterday']['iso'] }})</td>
                    <td>{{ "{:.0f}".format(stats['yesterday']['battery_charge_wh']) }} Wh</td>
                    <td>{{ "{:.0f}".format(stats['yesterday']['battery_discharge_wh']) }} Wh</td>
                </tr>
                <tr>
                    <td>7 Days</td>
                    <td>{{ "{:.0f}".format(stats['week']['battery_charge_wh']) }} Wh</td>
                    <td>{{ "{:.0f}".format(stats['week']['battery_discharge_wh']) }} Wh</td>
                </tr>
            </tbody>
        </table>
    </div>

    <h3 class="stats-section-heading">Today's Hourly Energy Balance</h3>
    <details class="stats-details"><summary>Details</summary><p style="font-size: 0.9em; opacity: 0.85; margin: 0.4em 0 0.8em 0;">
        Per-hour breakdown of today's energy balance. <b>Loss</b> is non-negative
        (input − usable when positive), typical inverter / wiring loss should be
        a few percent of throughput. <b>Imbalance</b> is signed: a NEGATIVE value
        means consumption exceeded the known sources for that hour, which points
        at a missing source or a sensor sign issue. Hours with no activity yet
        (loss = 0 and imbalance = 0) are hidden so the table only shows what's
        actually happened today.
    </p></details>
    <table class="stats-compare">
        <thead>
            <tr>
                <th>Hour</th>
                <th>Loss</th>
                <th>Imbalance (signed)</th>
            </tr>
        </thead>
        <tbody>
            % nonzero_rows = [hb for hb in stats.get('hourly_balance', []) if hb['loss_wh'] != 0 or hb['imbalance_wh'] != 0]
            % if not nonzero_rows:
            <tr>
                <td colspan="3" style="text-align:center; opacity:0.6; font-style:italic;">
                    No activity recorded yet for today.
                </td>
            </tr>
            % end
            % for hb in nonzero_rows:
            <tr>
                <td>{{ "{:02d}:00".format(hb['hour']) }}</td>
                <td>{{ "{:.0f}".format(hb['loss_wh']) }} Wh</td>
                <td>{{ "{:+.0f}".format(hb['imbalance_wh']) }} Wh</td>
            </tr>
            % end
        </tbody>
    </table>

    <h3 class="stats-section-heading">Lifetime Skip Counters</h3>
    <table class="stats-compare">
        <thead>
            <tr>
                <th>Metric</th>
                <th>All-time</th>
            </tr>
        </thead>
        <tbody>
            <tr>
                <td>Solar-forecast skips total</td>
                <td>{{ stats['solar_skip_total'] }}</td>
            </tr>
            <tr>
                <td>Economic-veto skips total</td>
                <td>{{ stats['economic_skip_total'] }}</td>
            </tr>
            <tr>
                <td>Cheaper-cluster skips total</td>
                <td>{{ stats['cheaper_cluster_skip_total'] }}</td>
            </tr>
            <tr>
                <td>Expensive-phase skips total</td>
                <td>{{ stats['battery_expensive_phase_skip_total'] }}</td>
            </tr>
            <tr>
                <td>SOC-target skips total</td>
                <td>{{ stats['soc_target_skip_total'] }}</td>
            </tr>
            <tr>
                <td>Negative-price skips total</td>
                <td>{{ stats['negative_price_skip_total'] }}</td>
            </tr>
        </tbody>
    </table>

    <h3 class="stats-section-heading">Grid Demand (Peak)</h3>
    <table class="stats-compare">
        <tbody>
            <tr><td>Month peak (15-min average)</td><td>{{ "{:.0f}".format(stats['grid_demand'].get('month_peak_w', 0) or 0) }} W</td></tr>
            <tr><td>Hard limit</td><td>{{ "{:.0f}".format(stats['grid_demand'].get('hard_limit_w', 0) or 0) }} W</td></tr>
            <tr><td>Soft target (0 = off)</td><td>{{ "{:.0f}".format(stats['grid_demand'].get('charge_target_w', 0) or 0) }} W</td></tr>
            <tr><td>Effective cap now</td><td>{{ "{:.0f}".format(stats['grid_demand'].get('shaving_cap_w', stats['grid_demand'].get('hard_limit_w', 0)) or 0) }} W</td></tr>
            <tr><td>Quarter average (running)</td><td>{{ "{:.0f}".format(stats['grid_demand'].get('quarter_avg_w', 0) or 0) }} W</td></tr>
            <tr><td>Quarter remaining</td><td>{{ stats['grid_demand'].get('quarter_remaining_s', 0) or 0 }} s</td></tr>
            <tr><td>Shaving armed</td><td>{{ 'yes' if stats['grid_demand'].get('shaving') else 'no' }}</td></tr>
            <tr><td>Discharge gate open (demand)</td><td>{{ 'yes' if stats['grid_demand'].get('gate_open') else 'no' }}</td></tr>
        </tbody>
    </table>
    <p style="font-size: 0.9em; opacity: 0.85; margin: 0.4em 0 0.8em 0;">Snapshot at page load. Live values: index-page Grid Demand panel / <code>/api/battery</code>.</p>

    <p class="stats-note">
        % if stats['history_days_available'] == 0:
            No completed days in history yet -- the Yesterday / 7 Days / Month / Year
            tabs will populate as SEUSS keeps running.
        % else:
            {{ stats['history_days_available'] }} day(s) of completed history
            available.
        % end
    </p>

    </div><!-- /stats-container -->

    % include('footer')

    <script>
        // Tab switcher. We have data for all five ranges as data-*
        // attributes on the grid; switching just rewrites tile values
        // and the highlighted date. No fetch needed.
        (function() {
            const grid = document.querySelector('.stats-tile-grid');
            if (!grid) return;
            const tabs = document.querySelectorAll('.stats-tabs a[data-range]');

            const formatNum = (v, decimals) => {
                const n = parseFloat(v);
                if (isNaN(n)) return '0';
                return n.toFixed(decimals);
            };

            const setText = (id, val) => {
                const el = document.getElementById(id);
                if (el) el.textContent = val;
            };

            function showRange(range) {
                const get = key => grid.getAttribute('data-' + range + '-' + key);

                setText('tile-date', get('iso'));
                setText('tile-consumption', formatNum(get('consumption'), 0));
                setText('tile-grid', formatNum(get('grid'), 0));
                setText('tile-grid-export', formatNum(get('grid-export'), 0));
                setText('tile-pv', formatNum(get('pv'), 0));
                const pvEst = parseFloat(get('pv-est')) || 0;
                const pvEstEl = document.getElementById('tile-pv-est');
                if (pvEstEl) {
                    if (pvEst > 0) {
                        pvEstEl.textContent = '+' + pvEst.toFixed(0) + ' Wh est.';
                        pvEstEl.style.display = '';
                    } else {
                        pvEstEl.style.display = 'none';
                    }
                }
                setText('tile-battery-charge', formatNum(get('battery-charge'), 0));
                setText('tile-battery-discharge', formatNum(get('battery-discharge'), 0));
                setText('tile-cycles', formatNum(get('cycles'), 3));
                // RTE -1 marker = invalid (discharge > charge), render as "--"
                const rteRaw = parseFloat(get('rte'));
                setText('tile-rte', (isNaN(rteRaw) || rteRaw < 0) ? '--' : rteRaw.toFixed(1));
                const rteTile = document.getElementById('tile-rte');
                if (rteTile) {
                    const rteBox = rteTile.closest('.stats-tile');
                    if (rteBox) rteBox.style.display =
                        (range === 'today' || range === 'yesterday') ? 'none' : '';
                }
                setText('tile-loss', formatNum(get('loss'), 0));
                // Imbalance: keep the explicit sign so users see + vs -.
                const imb = parseFloat(get('imbalance')) || 0;
                const imbEl = document.getElementById('tile-imbalance');
                if (imbEl) imbEl.textContent = (imb >= 0 ? '+' : '') + imb.toFixed(0);
                setText('tile-solar-skips', get('solar-skips') || '0');
                setText('tile-economic-skips', get('economic-skips') || '0');
                setText('tile-cheaper-cluster-skips', get('cheaper-cluster-skips') || '0');
                setText('tile-battery-expensive-phase-skips', get('battery-expensive-phase-skips') || '0');
                setText('tile-soc-target-skips', get('soc-target-skips') || '0');
                setText('tile-negative-price-skips', get('negative-price-skips') || '0');

                // Cost: stored in cents, shown as EUR; tooltip keeps cents.
                // Scope rule: while shadow data exists for this range,
                // the Grid Cost tile shows the COVERED-period cost
                // (same scope as Shadow Cost/Saved) and the full-range
                // total moves to the sub-line -- the three tiles must
                // never mix scopes (full day vs partial shadow).
                const costRaw = parseFloat(get('cost')) || 0;
                const coveredRaw = parseFloat(get('covered-cost'));
                const hasCovered = !isNaN(coveredRaw);
                const tileCost = document.getElementById('tile-cost');
                if (tileCost) {
                    const shownRaw = hasCovered ? coveredRaw : costRaw;
                    tileCost.textContent = (shownRaw / 100.0).toFixed(4);
                    tileCost.setAttribute('title', shownRaw.toFixed(4) + ' ¢' + (hasCovered ? ' (covered period)' : ''));
                }
                const tileCostLabel = document.getElementById('tile-cost-label');
                if (tileCostLabel) {
                    tileCostLabel.textContent = hasCovered ? 'Grid Cost (covered)' : 'Grid Cost';
                }
                const tileCostFull = document.getElementById('tile-cost-full');
                if (tileCostFull) {
                    tileCostFull.textContent = (hasCovered && coveredRaw !== costRaw)
                        ? ('full range: ' + (costRaw / 100.0).toFixed(4) + ' €') : '';
                }
                // Shadow twin + saving (shadow − actual; + = active
                // tariff was cheaper). 'None' attr = no shadow data.
                const shadowRaw = parseFloat(get('shadow-cost'));
                const tileShadowCost = document.getElementById('tile-shadow-cost');
                const tileSavedShadow = document.getElementById('tile-saved-shadow');
                if (tileShadowCost) {
                    if (isNaN(shadowRaw)) {
                        tileShadowCost.textContent = '—';
                        tileShadowCost.setAttribute('title', '');
                    } else {
                        tileShadowCost.textContent = (shadowRaw / 100.0).toFixed(4);
                        tileShadowCost.setAttribute('title', shadowRaw.toFixed(4) + ' ¢');
                    }
                }
                if (tileSavedShadow) {
                    // Server-computed over shadow-covered days/hours
                    // only (never full-range active minus partial
                    // shadow -- that mismatch showed -2.76 EUR).
                    const savedRaw = parseFloat(get('saved'));
                    if (isNaN(savedRaw)) {
                        tileSavedShadow.textContent = '—';
                        tileSavedShadow.style.color = '';
                        tileSavedShadow.setAttribute('title', '');
                    } else {
                        tileSavedShadow.textContent = (savedRaw >= 0 ? '+' : '') + (savedRaw / 100.0).toFixed(4);
                        tileSavedShadow.style.color = savedRaw >= 0 ? '#2e9e2e' : '#d33';
                        tileSavedShadow.setAttribute('title', savedRaw.toFixed(4) + ' ¢ (shadow − actual, covered days/hours only)');
                    }
                }
                const tileBatteryBenefit = document.getElementById('tile-battery-benefit');
                if (tileBatteryBenefit) {
                    const benefitRaw = parseFloat(get('battery-benefit'));
                    if (isNaN(benefitRaw)) {
                        tileBatteryBenefit.textContent = '—';
                        tileBatteryBenefit.style.color = '';
                        tileBatteryBenefit.setAttribute('title', '');
                    } else {
                        tileBatteryBenefit.textContent = (benefitRaw >= 0 ? '+' : '') + (benefitRaw / 100.0).toFixed(4);
                        tileBatteryBenefit.style.color = benefitRaw >= 0 ? '#2e9e2e' : '#d33';
                        tileBatteryBenefit.setAttribute('title', benefitRaw.toFixed(4) + ' ¢ (avoided discharge value − grid charging cost)');
                    }
                }

                tabs.forEach(t => {
                    if (t.getAttribute('data-range') === range) {
                        t.classList.add('active');
                    } else {
                        t.classList.remove('active');
                    }
                });
            }

            tabs.forEach(tab => {
                tab.addEventListener('click', e => {
                    e.preventDefault();
                    showRange(tab.getAttribute('data-range'));
                });
            });

            // Live updates via WebSocket: when the "Today" tab is the
            // active one, refresh the daily totals from the same WS
            // payload that the status page consumes. The data-* grid
            // attributes are also updated so re-clicking "Today" later
            // shows the fresh values, and other tabs stay snapshot-ed
            // at their server-render time. Skips, RTE, Cycles and Loss
            // are not in the WS payload (they're computed server-side
            // from per-day history) so they remain at the server-rendered
            // value until the page is reloaded.
            // Two-candidate auto-detect for the WS URL:
            //   slot 0: same-host:same-port/ws  -- works behind a reverse
            //           proxy that routes /ws by path
            //   slot 1: same-host:<this instance's published WS port>
            //           injected by the server (SEUSS_PUBLIC_WS_PORT,
            //           8765 for plain LAN installs)
            // The first candidate that connects wins and is locked in.
            const wsProtocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
            const wsHost = window.location.hostname;
            const wsPagePort = window.location.port || (window.location.protocol === 'https:' ? '443' : '80');
            const publicWsPort = {{get('public_ws_port', 8765)}};
            const wsCandidates = [
                wsProtocol + '//' + wsHost + ':' + wsPagePort + '{{base_path}}/ws',
                wsProtocol + '//' + wsHost + ':' + publicWsPort,
            ];
            let wsCandidateIndex = 0;
            let wsUrl = wsCandidates[0];
            let wsLockedIn = false;

            let ws;
            let reconnectAttempts = 0;
            const maxReconnectAttempts = 10;
            const reconnectInterval = 5000;

            function isTodayActive() {
                const activeTab = document.querySelector('.stats-tabs a.active');
                if (!activeTab) return false;
                return activeTab.getAttribute('data-range') === 'today';
            }

            function applyLiveUpdate(data) {
                if (!data || typeof data !== 'object') return;

                // Map WS payload keys -> (data-today-* attribute, tile-id)
                const map = [
                    ['consumptionD',       'consumption',        'tile-consumption',        0],
                    ['gridD',              'grid',               'tile-grid',               0],
                    ['gridExportD',        'grid-export',        'tile-grid-export',        0],
                    ['pvD',                'pv',                 'tile-pv',                 0],
                    ['batteryChargeD',     'battery-charge',     'tile-battery-charge',     0],
                    ['batteryDischargeD',  'battery-discharge',  'tile-battery-discharge',  0],
                    ['lossD',              'loss',               'tile-loss',               0],
                ];

                map.forEach(entry => {
                    const wsKey = entry[0], attrKey = entry[1], tileId = entry[2], decimals = entry[3];
                    const v = data[wsKey];
                    if (typeof v !== 'number') return;
                    grid.setAttribute('data-today-' + attrKey, v);
                    if (isTodayActive()) {
                        setText(tileId, v.toFixed(decimals));
                    }
                });

                // Imbalance is signed -- keep the +/- prefix when shown.
                if (typeof data.imbalanceD === 'number') {
                    grid.setAttribute('data-today-imbalance', data.imbalanceD);
                    if (isTodayActive()) {
                        const imbEl = document.getElementById('tile-imbalance');
                        if (imbEl) {
                            imbEl.textContent = (data.imbalanceD >= 0 ? '+' : '') + data.imbalanceD.toFixed(0);
                        }
                    }
                }

                // total_costs_today is in cents on the WS bus, EUR on the
                // tile (matching the existing showRange() conversion).
                if (typeof data.total_costs_today === 'number') {
                    grid.setAttribute('data-today-cost', data.total_costs_today);
                    if (isTodayActive()) {
                        const tileCost = document.getElementById('tile-cost');
                        if (tileCost) {
                            tileCost.textContent = (data.total_costs_today / 100.0).toFixed(4);
                            tileCost.setAttribute('title', data.total_costs_today.toFixed(4) + ' \u00a2');
                        }
                    }
                }
                if (typeof data.total_shadow_costs_today === 'number') {
                    grid.setAttribute('data-today-shadow-cost', data.total_shadow_costs_today);
                    if (isTodayActive()) {
                        const tileShadowCost = document.getElementById('tile-shadow-cost');
                        const tileSavedShadow = document.getElementById('tile-saved-shadow');
                        if (tileShadowCost) {
                            tileShadowCost.textContent = (data.total_shadow_costs_today / 100.0).toFixed(4);
                            tileShadowCost.setAttribute('title', data.total_shadow_costs_today.toFixed(4) + ' \u00a2');
                        }
                        // Grid Cost tile scope: with retrocomputed
                        // full today-so-far shadow costs the covered
                        // scope IS the full day -- show the full-range
                        // value (already set above) under the plain
                        // label; without retro, covered-hours scope.
                        const tileCostLive = document.getElementById('tile-cost');
                        const tileCostLabelLive = document.getElementById('tile-cost-label');
                        const tileCostFullLive = document.getElementById('tile-cost-full');
                        if (tileCostLive && data.shadow_today_retro) {
                            tileCostLive.textContent = (data.total_costs_today / 100.0).toFixed(4);
                            tileCostLive.setAttribute('title', data.total_costs_today.toFixed(4) + ' \u00a2');
                            if (tileCostLabelLive) tileCostLabelLive.textContent = 'Grid Cost';
                            if (tileCostFullLive) tileCostFullLive.textContent = '';
                        } else if (tileCostLive && typeof data.active_costs_shadow_hours_today === 'number') {
                            tileCostLive.textContent = (data.active_costs_shadow_hours_today / 100.0).toFixed(4);
                            tileCostLive.setAttribute('title', data.active_costs_shadow_hours_today.toFixed(4) + ' \u00a2 (covered period)');
                            if (tileCostLabelLive) tileCostLabelLive.textContent = 'Grid Cost (covered)';
                            if (tileCostFullLive && typeof data.total_costs_today === 'number') {
                                tileCostFullLive.textContent = 'full range: ' + (data.total_costs_today / 100.0).toFixed(4) + ' \u20ac';
                            }
                        }
                        if (tileSavedShadow && typeof data.total_costs_today === 'number') {
                            const coveredActive = data.shadow_today_retro
                                ? data.total_costs_today
                                : ((typeof data.active_costs_shadow_hours_today === 'number')
                                    ? data.active_costs_shadow_hours_today
                                    : data.total_costs_today);
                            const savedRaw = data.total_shadow_costs_today - coveredActive;
                            tileSavedShadow.textContent = (savedRaw >= 0 ? '+' : '') + (savedRaw / 100.0).toFixed(4);
                            tileSavedShadow.style.color = savedRaw >= 0 ? '#2e9e2e' : '#d33';
                            tileSavedShadow.setAttribute('title', savedRaw.toFixed(4) + ' \u00a2 (shadow \u2212 actual)');
                        }
                    }
                }
                if (typeof data.battery_benefit_today === 'number') {
                    grid.setAttribute('data-today-battery-benefit', data.battery_benefit_today);
                    if (isTodayActive()) {
                        const tileBatteryBenefit = document.getElementById('tile-battery-benefit');
                        if (tileBatteryBenefit) {
                            const benefitRaw = data.battery_benefit_today;
                            tileBatteryBenefit.textContent = (benefitRaw >= 0 ? '+' : '') + (benefitRaw / 100.0).toFixed(4);
                            tileBatteryBenefit.style.color = benefitRaw >= 0 ? '#2e9e2e' : '#d33';
                            tileBatteryBenefit.setAttribute('title', benefitRaw.toFixed(4) + ' \u00a2 (avoided discharge value \u2212 grid charging cost)');
                        }
                    }
                }
            }

            function connectWS() {
                ws = new WebSocket(wsUrl);
                console.log('Trying WebSocket: ' + wsUrl);
                let probeTimer = setTimeout(() => {
                    if (ws && ws.readyState === WebSocket.CONNECTING) {
                        try { ws.close(); } catch (e) { /* noop */ }
                    }
                }, 3000);
                ws.onopen = function() {
                    clearTimeout(probeTimer);
                    reconnectAttempts = 0;
                    wsLockedIn = true;
                };
                ws.onmessage = function(event) {
                    try {
                        const data = JSON.parse(event.data);
                        applyLiveUpdate(data);
                    } catch (err) {
                        // Non-JSON payload or partial frame -- ignore.
                    }
                };
                ws.onclose = function() {
                    clearTimeout(probeTimer);
                    if (!wsLockedIn) {
                        wsCandidateIndex = (wsCandidateIndex + 1) % wsCandidates.length;
                        wsUrl = wsCandidates[wsCandidateIndex];
                    }
                    if (reconnectAttempts < maxReconnectAttempts) {
                        reconnectAttempts++;
                        setTimeout(connectWS, reconnectInterval);
                    }
                };
                ws.onerror = function() { /* close handler will reconnect */ };
            }

            connectWS();

            // Battery sessions toggle: clicking the button hides the
            // session view and shows the legacy per-day totals block,
            // and back. Persists choice in sessionStorage so a tab
            // refresh keeps the chosen view.
            const toggleBtn = document.getElementById('sessions-toggle');
            const dayBlock = document.getElementById('day-totals-block');
            // Anchor: the section heading + everything until the day-block.
            const sessionHeading = toggleBtn ? toggleBtn.closest('h3') : null;
            function applyView(showDay) {
                if (!sessionHeading || !dayBlock) return;
                let n = sessionHeading.nextElementSibling;
                while (n && n !== dayBlock) {
                    n.style.display = showDay ? 'none' : '';
                    n = n.nextElementSibling;
                }
                dayBlock.style.display = showDay ? '' : 'none';
                if (toggleBtn) {
                    toggleBtn.textContent = showDay ? 'Show sessions instead' : 'Show day totals instead';
                }
            }
            if (toggleBtn) {
                toggleBtn.addEventListener('click', function() {
                    const cur = dayBlock.style.display !== 'none';
                    applyView(!cur);
                });
            }
        })();
    </script>
</body>
</html>
