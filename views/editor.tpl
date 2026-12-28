<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{get('instance_label','SEUSS')}} — Config Editor</title>
    <link rel="stylesheet" type="text/css" href="{{base_path}}/static/styles.css">
    <link rel="shortcut icon" href="{{base_path}}/static/favicon.ico" />
</head>

<body>
    % include('header', title='Config Editor')
            <form id="meinFormular" autocomplete="off">
    <div class="container">
        <div class="left">
                <%
                # Top-level keys that get their own grouped fieldset
                # below; the generic loop should skip them.
                solar_keys = [
                    "use_solar_forecast_to_abort",
                    "solar_adj_ewma_alpha",
                    "solar_adj_min_theoretical_wh",
                    "solar_adj_min_sun_hours",
                    "solar_adj_max_daily_change",
                ]
                battery_keys = [
                    "skip_charge_when_battery_covers_expensive_phase",
                    "skip_charge_when_cheaper_cluster_coming",
                    "cheaper_cluster_min_reserve_hours",
                    "skip_charge_for_upcoming_negative_prices",
                    "smart_discharge_priority_to_expensive_hours",
                    "pv_headroom_discharge_start_soc",
                    "delay_grid_charging_below_active_soc_limit",
                    "discharge_fallthrough_on_charge_veto",
                ]
                economics_keys = [
                    "economic_price_ceiling",
                    "round_trip_efficiency",
                    "round_trip_efficiency_source",
                    "battery_wear_cost_ct_per_kwh",
                    "soc_target_resume_gap_percent",
                    "soc_target_tolerance_percent",
                ]
                # Grid tariff (Austria, from ~2027): the demand-charge
                # limiter + the SNAP/WiNAP grid-fee windows. Short
                # display names keep the editor compact -- the full
                # descriptions live in the README and the tooltips (i).
                grid_keys = [
                    "grid_tariff_enabled",
                    "peak_shaving_only",
                    "grid_demand_peak_limit_w",
                    "grid_demand_peak_target_w",
                    "grid_demand_peak_shaving",
                    "grid_demand_peak_soft_shaving",
                    "grid_demand_peak_shaving_min_soc_percent",
                    "grid_demand_peak_soft_shaving_min_soc_percent",
                    "grid_demand_reserve_hold",
                    "grid_work_price_ct",
                    "grid_zone_discount_percent",
                    "grid_zone_snap_enabled",
                    "grid_zone_winap_enabled",
                ]
                # Friendly display labels. The config KEYS never change;
                # these only replace the auto-generated "Capitalized Key
                # Name" labels in the editor so they are understandable.
                # Full descriptions live in the README / the (i) tooltips.
                # Anything not listed falls back to the auto label.
                display_labels = {
                    "time_zone": "Time zone",
                    "tariff_resolution": "Tariff resolution",
                    "vat_percent": "VAT (%)",
                    # Prices / blocks
                    "use_second_day": "Use tomorrow's prices",
                    "number_of_lowest_prices_for_charging": "Charge blocks per day",
                    "number_of_highest_prices_for_discharging": "Discharge blocks per day",
                    "number_of_lowest_prices_for_switching": "Switch blocks per day",
                    "charging_block_minutes": "Charge block length (min)",
                    "discharging_block_minutes": "Discharge block length (min)",
                    "switching_block_minutes": "Switch block length (min)",
                    "fill_gaps_with_short_clusters": "Fill gaps with short blocks",
                    "charging_price_limit": "Always-charge below (ct/kWh)",
                    "charging_price_hard_cap": "Never-charge above (ct/kWh)",
                    "charging_strategy": "Charging strategy",
                    "economic_price_ceiling": "Economic price ceiling (ct/kWh)",
                    "round_trip_efficiency": "Round-trip efficiency",
                    "round_trip_efficiency_source": "Round-trip efficiency source",
                    "battery_wear_cost_ct_per_kwh": "Battery wear cost (ct/kWh)",
                    "economic_simulation_shadow": "Simulation shadow comparison (log only)",
                    "soc_target_resume_gap_percent": "SOC-target resume gap (%)",
                    "soc_target_tolerance_percent": "SOC-target tolerance (%)",
                    # Control
                    "setpoint_refresh_seconds": "Setpoint refresh (s; 1 = realtime, allowed 1–120)",
                    "feedin_max_w": "Feed-in slider max (W)",
                    "feedin_min_soc_percent": "Feed-in min SOC (%)",
                    # Grid tariff
                    "grid_tariff_enabled": "Demand limiter / grid tariff enabled",
                    "grid_demand_peak_limit_w": "Hard limit (W) - MUST tier",
                    "grid_demand_peak_target_w": "Soft limit (W) - bonus tier / charge cap",
                    "grid_demand_peak_shaving": "Hard peak shaving (battery covers peaks over hard limit)",
                    "grid_demand_peak_soft_shaving": "Soft peak shaving (battery covers peaks over soft limit)",
                    "grid_demand_peak_shaving_min_soc_percent": "Hard boundary SOC (%) - soft shaving stops here, hard shaving goes to Venus min",
                    "grid_demand_peak_soft_shaving_min_soc_percent": "Soft boundary SOC (%) - normal discharge stops here while bonus reachable",
                    "grid_demand_reserve_hold": "Always refill reserve to boundary (any time/price)",
                    "peak_shaving_only": "Peak shaving ONLY - battery never discharges for prices",
                    "grid_work_price_ct": "Grid fee (ct/kWh)",
                    "grid_zone_discount_percent": "Zone discount (%)",
                    "grid_zone_snap_enabled": "SNAP window (summer 10-16)",
                    "grid_zone_winap_enabled": "WiNAP window (winter 23-05, from 2027)",
                    "shadow_market": "Shadow tariff market name (empty = off)",
                    # Skip / discharge flags
                    "use_solar_forecast_to_abort": "Abort charging on solar forecast",
                    "skip_charge_when_battery_covers_expensive_phase": "Skip when battery covers expensive phase",
                    "skip_charge_when_cheaper_cluster_coming": "Skip when a cheaper block is coming",
                    "cheaper_cluster_min_reserve_hours": "Cheaper-block reserve (h)",
                    "skip_charge_for_upcoming_negative_prices": "Skip for upcoming negative prices",
                    "smart_discharge_priority_to_expensive_hours": "Discharge priority to expensive hours",
                    "pv_headroom_discharge_start_soc": "PV headroom discharge start SOC (%) - 0 = off",
                    "delay_grid_charging_below_active_soc_limit": "Delay charging below Active SOC Limit",
                    "discharge_fallthrough_on_charge_veto": "Discharge fall-through on charge veto",
                    # Solar adjustment
                    "solar_adj_ewma_alpha": "Solar adj. smoothing (alpha)",
                    "solar_adj_min_theoretical_wh": "Solar adj. min yield (Wh)",
                    "solar_adj_min_sun_hours": "Solar adj. min sun hours",
                    "solar_adj_max_daily_change": "Solar adj. max daily change",
                }
                # Cap-strategy-only switches: dormant under the economic
                # strategy (the marginal rule decides; the flags are
                # simply not registered there). Hidden while economic
                # is active; they re-appear when flipping back to cap.
                cap_only_keys = {
                    "skip_charge_when_battery_covers_expensive_phase",
                    "skip_charge_when_cheaper_cluster_coming",
                    "cheaper_cluster_min_reserve_hours",
                    "charging_price_hard_cap",
                }
                # Hidden from the editor: deprecated flags. They stay
                # functional for backward compatibility (existing
                # configs keep working) but must not be configured
                # anymore -- see the DEPRECATED rows in the README.
                deprecated_keys = [
                    "skip_charge_when_battery_sufficient",
                    "skip_charge_when_battery_covers_overnext",
                    # Auto-detected since 0.8.58: measured grid-charge
                    # power wins, else GX/BMS capability. Manual value
                    # ignored (goes stale after hardware changes).
                    "charge_power_watts",
                    # Inert since the dynamic_ess removal (2026-10):
                    # every value resolves to classic; the real control
                    # channel picks itself per firmware (hub4 -> the
                    # RAM setpoint keeper, else the classic registers).
                    # Nothing left to choose -- hidden, documented in
                    # the README table.
                    "control_backend",
                    # Diagnostic rollout switch for the simulation
                    # shadow comparison (default off, log-only). Not an
                    # end-user setting -- kept functional in config,
                    # hidden from the editor like the deprecated keys.
                    "economic_simulation_shadow",
                ]
                grouped_keys = set(solar_keys + battery_keys + economics_keys + grid_keys + deprecated_keys)
                section_keys = ["ess_unit", "markets", "prices", "pv_panels", "smart_switches", "solar_forecast_providers"]
                %>
                <label class="tooltip" for="cfgSectionJump">Jump to section:</label>
                <select id="cfgSectionJump" name="cfgSectionJump">
                    <option value="">Select section…</option>
                    <option value="cfg-general">General</option>
                    <option value="cfg-solar">Solar forecast tuning</option>
                    <option value="cfg-charging-prices">Charging &amp; Prices</option>
                    <option value="cfg-grid">Grid Tariff</option>
                </select>
                <details class="cfg-section" id="cfg-general">
                    <summary>General</summary>
                % for key, value in config.items():
                    % if key not in section_keys and key not in grouped_keys and key not in deprecated_keys:
                        <%
                        if tooltips and key in tooltips:
                            title = tooltips.get(key)
                            additional = ' \u2139\ufe0f'
                        else:
                            title = ''
                            additional = ''
                        end
                        formatted_text = display_labels.get(key, " ".join(word.capitalize() for word in key.split("_"))) + additional
                        %>
                        <label class="tooltip" for="{{ key }}" title="{{ title }}">{{ formatted_text }}</label>
                        % if isinstance(value, bool):
                            <input type="hidden" id="{{ key }}_hidden" name="{{ key }}" value="off">
                            <input type="checkbox" id="{{ key }}" name="{{ key }}" {{ 'checked' if value == True else '' }}><br/>
                        % elif key == "log_level":
                            <select id="{{ key }}" name="{{ key }}">
                                <option value="DEBUG" {{ 'selected' if value == 'DEBUG' else '' }}>DEBUG</option>
                                <option value="ERROR" {{ 'selected' if value == 'ERROR' else '' }}>ERROR</option>
                                <option value="WARNING" {{ 'selected' if value == 'WARNING' else '' }}>WARNING</option>
                                <option value="INFO" {{ 'selected' if value == 'INFO' else '' }}>INFO</option>
                            </select><br>
                        % elif key == "tariff_resolution":
                            <select id="{{ key }}" name="{{ key }}">
                                <option value="hourly" {{ 'selected' if value == 'hourly' else '' }}>Hourly</option>
                                <option value="quarterly" {{ 'selected' if value == 'quarterly' else '' }}>Quarterly (15 min)</option>
                            </select><br>
                        % elif key == "shadow_market":
                            <select id="{{ key }}" name="{{ key }}">
                                <option value="" {{ 'selected' if not value else '' }}>(off)</option>
                                % for _m in config.get("markets", []):
                                    % if _m.get("name"):
                                        <option value="{{ _m['name'] }}" {{ 'selected' if value == _m['name'] else '' }}>{{ _m['name'] }}</option>
                                    % end
                                % end
                            </select><br>
                        % else:
                            <input type="text" id="{{ key }}" name="{{ key }} " value="{{ value }}"><br>
                        % end
                    % end
                % end

                </details>

                <details class="cfg-section" id="cfg-solar">
                    <summary>Solar forecast tuning</summary>
                    % for key in solar_keys:
                        % if key in config:
                            <%
                            value = config[key]
                            if tooltips and key in tooltips:
                                title = tooltips.get(key)
                                additional = ' \u2139\ufe0f'
                            else:
                                title = ''
                                additional = ''
                            end
                            formatted_text = display_labels.get(key, " ".join(word.capitalize() for word in key.split("_"))) + additional
                            %>
                            <label class="tooltip" for="{{ key }}" title="{{ title }}">{{ formatted_text }}</label>
                            % if isinstance(value, bool):
                                <input type="hidden" id="{{ key }}_hidden" name="{{ key }}" value="off">
                                <input type="checkbox" id="{{ key }}" name="{{ key }}" {{ 'checked' if value == True else '' }}><br/>
                            % else:
                                <input type="text" id="{{ key }}" name="{{ key }}" value="{{ value }}"><br>
                            % end
                        % end
                    % end
                </details>

                <details class="cfg-section" id="cfg-charging-prices" open>
                    <summary>Charging &amp; Prices</summary>
                    % if isinstance(config.get("prices"), list) and config["prices"] and "charging_strategy" in config["prices"][0]:
                        <%
                        strategy_value = config["prices"][0]["charging_strategy"]
                        if tooltips and "charging_strategy" in tooltips:
                            title = tooltips.get("charging_strategy")
                            additional = ' \u2139\ufe0f'
                        else:
                            title = ''
                            additional = ''
                        end
                        %>
                        <label class="tooltip" for="prices:charging_strategy" title="{{ title }}">{{ " ".join(word.capitalize() for word in "charging_strategy".split("_")) }}{{ additional }}</label><br>
                        <select id="prices:charging_strategy" name="prices:charging_strategy">
                            <option value="cap" {{ 'selected' if strategy_value == 'cap' else '' }}>Cap (hard cap blocks charging)</option>
                            <option value="economic" {{ 'selected' if strategy_value == 'economic' else '' }}>Economic (marginal displaced price)</option>
                        </select><br>
                        <br>
                    % end
                    % for key in battery_keys:
                        % if key in config:
                            <div class="cfg-row" data-cap-only="{{ '1' if key in cap_only_keys else '0' }}" {{ !('style="display:none;"' if economic_mode and key in cap_only_keys else '') }}>
                            <%
                            value = config[key]
                            if tooltips and key in tooltips:
                                title = tooltips.get(key)
                                additional = ' \u2139\ufe0f'
                            else:
                                title = ''
                                additional = ''
                            end
                            formatted_text = display_labels.get(key, " ".join(word.capitalize() for word in key.split("_"))) + additional
                            %>
                            <label class="tooltip" for="{{ key }}" title="{{ title }}">{{ formatted_text }}</label>
                            % if isinstance(value, bool):
                                <input type="hidden" id="{{ key }}_hidden" name="{{ key }}" value="off">
                                <input type="checkbox" id="{{ key }}" name="{{ key }}" {{ 'checked' if value == True else '' }}><br/>
                            % else:
                                <input type="text" id="{{ key }}" name="{{ key }}" value="{{ value }}"><br>
                            % end
                            </div>
                        % end
                    % end
                <h3 class="cfg-subhead">Economic tunables</h3>
                    % for key in economics_keys:
                        % if key in config:
                            <%
                            value = config[key]
                            if tooltips and key in tooltips:
                                title = tooltips.get(key)
                                additional = ' \u2139\ufe0f'
                            else:
                                title = ''
                                additional = ''
                            end
                            formatted_text = display_labels.get(key, " ".join(word.capitalize() for word in key.split("_"))) + additional
                            %>
                            <label class="tooltip" for="{{ key }}" title="{{ title }}">{{ formatted_text }}</label>
                            % if isinstance(value, bool):
                                <input type="hidden" id="{{ key }}_hidden" name="{{ key }}" value="off">
                                <input type="checkbox" id="{{ key }}" name="{{ key }}" {{ 'checked' if value == True else '' }}><br/>
                            % elif key == "round_trip_efficiency_source":
                                <select id="{{ key }}" name="{{ key }}">
                                    <option value="config" {{ 'selected' if value == 'config' else '' }}>Config value</option>
                                    <option value="measured" {{ 'selected' if value == 'measured' else '' }}>Measured (last 14 days)</option>
                                </select><br>
                            % else:
                                <input type="text" id="{{ key }}" name="{{ key }}" value="{{ value }}"><br>
                            % end
                        % end
                    % end
                </details>

                <details class="cfg-section" id="cfg-grid">
                    <summary>Grid Tariff</summary>
                    % venus_min_hint = get('venus_min_soc_percent', None)
                    % if venus_min_hint is not None:
                        <p><strong>Hint:</strong> Venus minimum SOC is currently {{ '%g' % venus_min_hint }}%. The two SOC boundaries below (hard/soft) can never go below it — a lower entry is raised to {{ '%g' % venus_min_hint }}% when saved, because the Venus minimum is the pack's hard discharge stop.</p>
                    % end
                    % for key in grid_keys:
                        % if key in config:
                            <%
                            value = config[key]
                            label = display_labels.get(
                                key, " ".join(word.capitalize()
                                              for word in key.split("_")))
                            if tooltips and key in tooltips:
                                title = tooltips.get(key)
                                additional = ' \u2139\ufe0f'
                            else:
                                title = ''
                                additional = ''
                            end
                            if venus_min_hint is not None and key in ("grid_demand_peak_shaving_min_soc_percent", "grid_demand_peak_soft_shaving_min_soc_percent"):
                                title = (title + ' ' if title else '') + f"Venus minimum SOC currently {venus_min_hint:g}%; entries below it are raised to it on save."
                            end
                            %>
                            <label class="tooltip" for="{{ key }}" title="{{ title }}">{{ label }}{{ additional }}</label>
                            % if isinstance(value, bool):
                                <input type="hidden" id="{{ key }}_hidden" name="{{ key }}" value="off">
                                <input type="checkbox" id="{{ key }}" name="{{ key }}" {{ 'checked' if value == True else '' }}>
                            % else:
                                <input type="text" id="{{ key }}" name="{{ key }}" value="{{ value }}">
                            % end
                            <br/>
                        % end
                    % end
                % if isinstance(config["prices"], list):
                    <h3 class="cfg-subhead">Prices &amp; blocks</h3>
                        % for price_data in config["prices"]:
                            % for field_key, field_value in price_data.items():
                                % if field_key == "charging_strategy":
                                    % continue
                                % end
                                <%
                                cap_only = field_key in cap_only_keys
                                if tooltips and field_key in tooltips:
                                    title=tooltips.get(field_key)
                                    additional=' ℹ️'
                                else:
                                    title = ''
                                    additional= ''
                                end
                                formatted_text = display_labels.get(field_key, " ".join(word.capitalize() for word in field_key.split("_"))) + additional
                                %>
                                <div class="cfg-row" data-cap-only="{{ '1' if cap_only else '0' }}" {{ !('style="display:none;"' if economic_mode and cap_only else '') }}>
                                <label class="tooltip" for="prices:{{ field_key }}" title="{{ title }}">{{ formatted_text }}</label>{{! '' if isinstance(field_value, bool) else '<br/>' }}
                                % if isinstance(field_value, bool):
                                    <input type="hidden" id="prices:{{ field_key }}_hidden" name="prices:{{ field_key }}" value="off">
                                    <input type="checkbox" id="prices:{{ field_key }}" name="prices:{{ field_key }}" {{ 'checked' if field_value == True else '' }}><br/>
                                % else:
                                    <input type="text" id="prices:{{ field_key }}" name="prices:{{ field_key }}" value="{{ field_value }}"><br>
                                % end
                                </div>
                            % end
                        % end
                    </details>
                % else:
                    <p>Prices is not a list!</p>
                    </details>
                % end
        </div>

        <div class="right">
                <label class="tooltip" for="selectedSection">Select Section:</label>
                <select id="selectedSection" name="selectedSection">
                    <option value="ess_unit">Ess Unit</option>
                    <option value="markets">Markets</option>
                    <option value="pv_panels">Pv Panels</option>
                    <option value="smart_switches">Smart Switches</option>
                    <option value="solar_forecast_providers">Solar Forecast Providers</option>
                </select>

                <button id="sendSectionButton" type="button">Send Section</button>
                <div id="sectionFields_ess_unit" style="display: none;"></div>
                <div id="sectionFields_markets" style="display: none;"></div>
                <div id="sectionFields_pv_panels" style="display: none;"></div>
                <div id="sectionFields_smart_switches" style="display: none;"></div>
                <div id="sectionFields_solar_forecast_providers" style="display: none;"></div>

                <input type="submit" value="Save Configuration">
        </div>
    </div>
            </form>

    % include('footer')

    <script src="static/js/editor.js"></script>
    <script>
        var config = {{ !json_config }};
        var tooltips = {{ !tooltips }};
        var names = {{ !names }};
    </script>
    <script>
        // Charging-strategy toggle: instantly show/hide the cap-only
        // switches (dormant under economic) WITHOUT save + reload --
        // mirrors the server-side rendering (same rows, same note).
        (function () {
            var strat = document.getElementById('prices:charging_strategy');
            if (!strat) return;
            var note = document.getElementById('economic-note');
            var rows = document.querySelectorAll('.cfg-row[data-cap-only="1"]');
            function apply() {
                var economic = (strat.value === 'economic');
                if (note) note.style.display = economic ? '' : 'none';
                for (var i = 0; i < rows.length; i++) {
                    rows[i].style.display = economic ? 'none' : '';
                }
            }
            strat.addEventListener('change', apply);
            strat.addEventListener('input', apply);
            apply();
        })();
    </script>

</body>

</html>
