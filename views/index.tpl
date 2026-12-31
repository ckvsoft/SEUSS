<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{get('instance_label','SEUSS')}} — Status Info</title>
    <link rel="stylesheet" type="text/css" href="{{base_path}}/static/styles.css">
    <link rel="shortcut icon" href="{{base_path}}/static/favicon.ico" />
</head>
<body>
    % include('header', title='Status')

    <div class="container">
        <div class="left">
            <!-- SVG-Code oder andere Inhalte -->
            <h1>Today</h1>
            <div id="chart_svg">{{ !chart_svg }}</div>
            <h1>Tomorrow</h1>
            <div id="next_chart_svg">{{ !next_chart_svg }}</div>
        </div>
        <div class="right">
            <p id="datetime">Current date and time: -</p>
            <p>Version: {{ version }}
% if update_available:
            <span class="update-note"> — Update verfügbar: {{ latest_version }}</span>
% end
            <button id="seuss-update-btn" type="button"{{! ' disabled' if get('update_requested', False) else ''}}>{{update_button_label}}</button>
            <span id="seuss-update-hint">
% if get('update_requested', False):
Update bereits angefordert – wird in Kuerze auf dem Host ausgefuehrt …
% end
            </span>
            </p>
            <div class="legend-soc-container">
                <div id="legend_svg">
                    {{ !legend_svg }}
                </div>

                <div id="soc-container">
                    <div class="soc-label">SOC</div>
                    <div id="soc-value">-- %</div>
                    <div id="charge-reason" style="font-size:0.85em;opacity:0.85;margin-top:2px;max-width:340px"></div>
                    <div id="discharge-reason" style="font-size:0.85em;opacity:0.85;margin-top:2px;max-width:340px"></div>
                </div>
            </div>
            <div>
                <div>
                    <div class="realtime-header">
                        <h1>Realtime Data</h1>
                        <div class="loading-circle" id="loadingCircle"></div>
                    </div>
                </div>
                <div class="realtime-container">
                    <div class="realtime-left">
                        <div id="averageWh">Average: -</div>
                        <div id="power">Power: -</div>
                        <div id="grid_power">Gridpower: -</div>
                        <div id="battery_power">Batterypower: -</div>
                        <div id="pv">Pv: -</div>
                        <div id="loss">Loss (15 min): -</div>
                        <div id="efficiency">Efficiency (15 min): -</div>
                    </div>
                    <div class="realtime-right">
                        <div id="averageWhD">Average Now: -</div>
                        <div id="consumptionD">Consumption today: -</div>
                        <div id="gridD">Grid today: -</div>
                        <div id="gridExportD">Grid export today: -</div>
                        <div id="gridH">Grid this hour: -</div>
                        <div id="pvD">PV today: -</div>
                        <div id="batteryChargeD">Battery charged today: -</div>
                        <div id="batteryChargeSplitD">Charge source (PV / grid): -</div>
                        <div id="batteryDischargeD">Battery discharged today: -</div>
                        <div id="costs">Current Hour Costs: -</div>
                        <div id="total_costs_today">Total Costs Today: -</div>
                        <div id="consumptionRef">Demand reference: -</div>
                        <div id="maxDischargeLimit">Inverter limit: -</div>
                    </div>
                </div>
            </div>
            % if grid_tariff_enabled:
            <div id="grid-demand-panel">
                <h1>Grid Demand (15 min)</h1>
                <div class="realtime-left">
                    <div id="gdQuarter">This quarter: - kW</div>
                    <div id="gdRemaining">Next quarter in: -</div>
                    <div id="gdPeak">Month peak: - kW</div>
                    <div id="gdLimit">Limit: - kW</div>
                    <div id="gdChargeCap"></div>
                </div>
                <div class="feedin-note">
                    The highest 15-minute average grid import of the month
                    drives the demand charge. SEUSS caps it at the limit;
                    this is SEUSS's own measurement (the utility meter is
                    authoritative). Refreshed every few seconds.
                </div>
            </div>
            % end
            <div id="feedin-panel">
                <h1>Grid Setpoint (manual)</h1>
                <div class="feedin-row">
                    <input type="range" id="feedinSlider" min="-1"
                           max="{{ feedin_max }}" step="1" value="-1">
                    <span id="feedinValue">deactivated</span>
                </div>
                <div id="feedinStatus">inactive</div>
                <div class="feedin-note">
                    &minus;1&nbsp;= deactivated (SEUSS's automatic modes
                    own the setpoint). 0&nbsp;W = hold the grid neutral
                    &mdash; no import, no export, the pack/PV serve the
                    loads. &gt;&nbsp;0&nbsp;W = feed into the grid (PV
                    first, pack second). A feed-in auto-stops at price
                    &le;&nbsp;0 or below the SOC floor; the neutral hold
                    stops below the SOC floor too.
                </div>
            </div>
        </div>
    </div>

    % include('footer')

    <script>
        let ws; // Declare WebSocket globally
        let reconnectInterval = 5000; // Time (in ms) to wait before trying to reconnect
        let reconnectAttempts = 0; // Count of reconnection attempts
        const maxReconnectAttempts = 10; // Optional: Maximum reconnection attempts (or use infinite retries)
        // Build a list of WebSocket URL candidates and try them in order.
        // Slot 0: same-host same-port path /ws -- the right answer when
        //   SEUSS sits behind a reverse proxy that terminates TLS on a
        //   non-default port (e.g. https://example.com:50000/) and routes
        //   /ws by path. The browser only ever sees the proxy's URL, so
        //   a path-based route is the cleanest way to keep WS working.
        // Slot 1: this instance's published WebSocket port, injected
        //   by the server (SEUSS_PUBLIC_WS_PORT; 8765 for plain LAN
        //   installs, the mapped host port under Docker). It must be
        //   THIS instance's port -- a hardcoded 8765 binds to whichever
        //   SEUSS owns that host port when several run on one host.
        // The first candidate that connects within ~2.5s wins; otherwise
        // we move on. After a successful connection that later drops,
        // reconnect uses the same winning URL until 10 failures, then
        // restarts the scan.
        const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        const host = window.location.hostname;
        const pagePort = window.location.port || (window.location.protocol === 'https:' ? '443' : '80');
        const publicWsPort = {{get('public_ws_port', 8765)}};
        const wsCandidates = [
            `${protocol}//${host}:${pagePort}{{base_path}}/ws`,
            `${protocol}//${host}:${publicWsPort}`,
        ];
        let wsCandidateIndex = 0;
        let wsUrl = wsCandidates[0];
        // Once we successfully open a WS to a candidate, lock onto it.
        // Reconnects after a working session retry the same URL --
        // candidate-cycling only matters during initial discovery.
        let wsLockedIn = false;
        let lastUpdatedHour = -1;  // Flag für die letzte aktualisierte Stunde
        let lastChartsRefreshMs = 0;  // Zeitstempel des letzten Chart-Refresh

        // Chart-Refresh (Fix 2026-12-31, WS-Trigger):
        // Der WS sendet sekündlich den Live-Snapshot, aber KEINE Charts --
        // die Balken muessen weiterhin /get_charts holen. Das alte
        // `minute === 0` im 1-s-Timer verpasste bei gedrosselten Tabs
        // das Fenster und liess die Balken stundenlang alt. Jetzt trig-
        // gert jede WS-Nachricht den Refresh (30 s Drossel), der 1-s-
        // Timer bleibt Fallback (5 min / Stundenwechsel) und das Wecken
        // eines Tabs holt sofort nach.
        function refreshChartsIfDue(minIntervalMs) {
            const now = Date.now();
            if (now - lastChartsRefreshMs > minIntervalMs) {
                lastChartsRefreshMs = now;
                lastUpdatedHour = new Date().getHours();
                updateCharts();
            }
        }

        setInterval(function () {
            var currentDate = new Date();
            document.getElementById('datetime').innerHTML = 'Current date and time: ' + currentDate;

            var currentHour = currentDate.getHours();
            refreshChartsIfDue(currentHour !== lastUpdatedHour ? 0 : 300000);

        }, 1000); // Jede Sekunde laufen lassen

        document.addEventListener('visibilitychange', function () {
            if (!document.hidden) refreshChartsIfDue(0);
        });
        window.addEventListener('pageshow', function () {
            refreshChartsIfDue(0);
        });

        function connectWebSocket() {
            // If we've burned through all candidates without ever
            // reaching ws.onopen, cycle back and start over rather
            // than retrying the same dead URL forever.
            ws = new WebSocket(wsUrl);
            console.log('Trying WebSocket: ' + wsUrl);

            // Failsafe: a dead URL on the first slot may not raise
            // onerror/onclose for a long time on some browsers (ERR_
            // CONNECTION_REFUSED takes ~30s). Time out after 3s and
            // hop to the next candidate ourselves.
            let probeTimer = setTimeout(() => {
                if (ws && ws.readyState === WebSocket.CONNECTING) {
                    console.log('WebSocket probe timeout for ' + wsUrl);
                    try { ws.close(); } catch (e) { /* noop */ }
                }
            }, 3000);

            ws.onopen = function () {
                clearTimeout(probeTimer);
                console.log('Connected to the WebSocket server at ' + wsUrl);
                reconnectAttempts = 0;
                wsLockedIn = true;  // remember the working URL across reconnects
            };

            ws.onmessage = function (event) {
                console.log('Message from server:', event.data);
                // WS-Takt als zuverlaessiger Chart-Trigger (30 s Drossel).
                refreshChartsIfDue(30000);

                try {
                    const data = JSON.parse(event.data);

                    function updateValue(id, label, value, unit = "") {
                        const element = document.getElementById(id);
                        if (element && typeof value === "number") {
                            element.textContent = `${label}: ${value.toFixed(2)} ${unit}`;
                        }
                    }

                    updateValue("averageWh", "Average", data.averageWh, "Wh");
                    updateValue("averageWhD", "Average Now", data.averageWhD, "Wh");
                    updateValue("power", "Power", data.power, "W");
                    updateValue("grid_power", "Gridpower", data.grid_power, "W");
                    updateValue("battery_power", "Batterypower", data.battery_power, "W");
                    updateValue("costs", "Current Hour Costs", data.costs, "¢");
                    updateValue("total_costs_today", "Total Costs Today", data.total_costs_today, "¢");
                    updateValue("loss", "Loss (15 min)", data.loss, "W");
                    updateValue("efficiency", "Efficiency (15 min)", data.efficiency, "%");
                    if (typeof data.loss !== "number") {
                        const lossEl = document.getElementById("loss");
                        if (lossEl) lossEl.textContent = "Loss (15 min): -";
                    }
                    if (typeof data.efficiency !== "number") {
                        const effEl = document.getElementById("efficiency");
                        if (effEl) effEl.textContent = "Efficiency (15 min): -";
                    }
                    if (data.pv_stale && typeof data.pv_estimate === "number") {
                        // PV feed dropped out (e.g. DTU/WLAN outage):
                        // show the forecast-based estimate, clearly
                        // marked, instead of a bogus 0 W in daylight.
                        const pvEl = document.getElementById("pv");
                        if (pvEl) {
                            pvEl.textContent =
                                `PV: ~${data.pv_estimate.toFixed(0)} W (reconstructed, feed down)`;
                        }
                    } else {
                        updateValue("pv", "PV", data.pv, "W");
                    }
                    updateValue("consumptionD", "Consumption today", data.consumptionD, "Wh");
                    {
                        const el = document.getElementById("consumptionRef");
                        if (el && data.consumptionRef) {
                            el.textContent =
                                `Demand reference: ${data.consumptionRef}`;
                        }
                    }
                    updateValue("gridD", "Grid today", data.gridD, "Wh");
                    updateValue("gridExportD", "Grid export today", data.gridExportD, "Wh");
                    updateValue("gridH", "Grid this hour", data.gridH, "Wh");
                    {
                        // "PV today": measured Wh, plus the balance-
                        // reconstructed share (amber-ish suffix) while
                        // the PV feed was down.
                        const el = document.getElementById("pvD");
                        if (el && typeof data.pvD === "number") {
                            let txt = `PV today: ${data.pvD.toFixed(2)} Wh`;
                            if (typeof data.pvD_est === "number" && data.pvD_est > 0) {
                                txt += ` (+${data.pvD_est.toFixed(0)} est)`;
                            }
                            el.textContent = txt;
                        }
                    }
                    updateValue("batteryChargeD", "Battery charged today", data.batteryChargeD, "Wh");
                    if (typeof data.batteryPvChargeD === "number" && typeof data.batteryGridChargeD === "number") {
                        const splitEl = document.getElementById("batteryChargeSplitD");
                        if (splitEl) splitEl.textContent = "Charge source (PV / grid): " + data.batteryPvChargeD.toFixed(0) + " / " + data.batteryGridChargeD.toFixed(0) + " Wh";
                    }
                    updateValue("batteryDischargeD", "Battery discharged today", data.batteryDischargeD, "Wh");
                    if (data.soc !== undefined && data.soc !== null) {
                        document.getElementById("soc-value").textContent = data.soc.toFixed(0) + " %";
                    }

                    // 🔄 Ladeanimation aktivieren
                    const loadingCircle = document.getElementById("loadingCircle");
                    if (loadingCircle) {
                        loadingCircle.classList.add("active");

                        // Nach 1.5 Sekunden die Animation wieder entfernen
                        setTimeout(() => {
                            loadingCircle.classList.remove("active");
                        }, 1500);
                    }
                } catch (error) {
                    console.error("Error processing server message:", error);
                }
            };

            ws.onerror = function (error) {
                console.error('WebSocket error on ' + wsUrl + ':', error);
            };

            ws.onclose = function () {
                clearTimeout(probeTimer);
                console.log('Connection to ' + wsUrl + ' closed');
                // If we've never had a successful connection on this
                // URL, advance to the next candidate. Once a candidate
                // worked (wsLockedIn=true), stick with it -- a drop
                // after a successful session is a transient network
                // issue, not a config problem.
                if (!wsLockedIn) {
                    wsCandidateIndex = (wsCandidateIndex + 1) % wsCandidates.length;
                    wsUrl = wsCandidates[wsCandidateIndex];
                }
                attemptReconnect();
            };
        }

        function attemptReconnect() {
            if (reconnectAttempts < maxReconnectAttempts || maxReconnectAttempts === 0) {
                reconnectAttempts++;
                console.log(`Attempting to reconnect... (Attempt ${reconnectAttempts})`);
                setTimeout(() => {
                    connectWebSocket();
                }, reconnectInterval);
            } else {
                console.warn('Max reconnection attempts reached. Stopping reconnection.');
            }
        }

        function updateCharts() {
            console.log('fetch /get_charts');
            fetch('{{base_path}}/get_charts', { cache: 'no-store' })  // Unified API endpoint
                .then(response => response.json())  // Parse JSON response
                .then(data => {
                    if (data.today_chart !== undefined) {
                        const todayChart = document.getElementById("chart_svg");
                        if (todayChart) todayChart.innerHTML = data.today_chart;
                    }

                    if (data.tomorrow_chart !== undefined) {
                        const tomorrowChart = document.getElementById("next_chart_svg");
                        if (tomorrowChart) tomorrowChart.innerHTML = data.tomorrow_chart;
                    }

                    if (data.legend_svg !== undefined) {
                        const legend_svg = document.getElementById("legend_svg");
                        if (legend_svg) legend_svg.innerHTML = data.legend_svg;
                    }
                })
                .catch(error => console.error("Error updating charts:", error));

            console.log("Charts refreshed");
        }

        // ---- Manual grid overlay slider ----
        // POST /api/feedin {"watts": N} debounced while dragging.
        // Protocol: -1 = deactivated, 0 = grid-neutral hold, > 0 =
        // feed-in. The guards (price <= 0 for a feed-in, SOC floor for
        // both) answer in the response.
        const feedinSlider = document.getElementById('feedinSlider');
        const feedinValue = document.getElementById('feedinValue');
        const feedinStatus = document.getElementById('feedinStatus');
        if (feedinSlider && feedinValue && feedinStatus) {
            let feedinTimer = null;
            // The range is 1-step so that both special states stay
            // reachable (-1 off, 0 neutral); everything above snaps to
            // whole hundreds to keep the wattages round.
            const snapFeedin = (v) => {
                v = parseInt(v, 10);
                if (isNaN(v) || v < 0) return -1;
                if (v <= 50) return 0;
                return Math.round(v / 100) * 100;
            };
            const labelFeedin = (v) => {
                if (v < 0) return 'deactivated';
                if (v === 0) return '0 W (grid-neutral)';
                return v + ' W feed-in';
            };
            const sendFeedin = () => {
                const watts = parseInt(feedinSlider.value, 10);
                fetch('{{base_path}}/api/feedin', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ watts: watts })
                }).then(r => r.json()).then(res => {
                    if (res.status === 'ok') {
                        const w = parseInt(res.watts, 10);
                        feedinSlider.value = w;
                        feedinValue.textContent = labelFeedin(w);
                        feedinStatus.textContent = w < 0
                            ? 'inactive'
                            : w === 0
                                ? 'holding the grid at 0 W'
                                : 'feeding ' + w + ' W into the grid';
                    } else {
                        feedinStatus.textContent =
                            'stopped: ' + (res.message || res.status);
                        feedinSlider.value = -1;
                        feedinValue.textContent = labelFeedin(-1);
                    }
                }).catch(() => {
                    feedinStatus.textContent = 'send failed';
                });
            };
            feedinSlider.addEventListener('input', () => {
                const v = snapFeedin(feedinSlider.value);
                feedinSlider.value = v;
                feedinValue.textContent = labelFeedin(v);
                clearTimeout(feedinTimer);
                feedinTimer = setTimeout(sendFeedin, 400);
            });
        }

        // Grid demand display (Leistungspreis demand charge): poll the
        // RAM-only /api/battery snapshot every 5 s and show the running
        // 15-minute quarter average, the monthly peak and the limit.
        function gdFmtKw(w) {
            if (w === null || w === undefined || isNaN(w)) return "-";
            return (w / 1000).toFixed(2) + " kW";
        }
        function updateGridDemand() {
            var panel = document.getElementById('grid-demand-panel');
            var maxDischarge = document.getElementById('maxDischargeLimit');
            if (!panel && !maxDischarge) return;
            fetch('{{base_path}}/api/battery')
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    var crEl = document.getElementById('charge-reason');
                    if (crEl) crEl.textContent = 'Charge: ' + (d.charge_condition || ((d.state === 'charging' || (typeof d.battery_flow_w === 'number' && d.battery_flow_w > 50)) ? ('active (' + Math.round(Math.abs(d.battery_flow_w || 0)) + ' W)') : 'idle'));
                    var drEl = document.getElementById('discharge-reason');
                    if (drEl) drEl.textContent = 'Discharge: ' + (d.discharge_condition || ((d.state === 'discharging' || (typeof d.battery_flow_w === 'number' && d.battery_flow_w < -50)) ? ('active (' + Math.round(Math.abs(d.battery_flow_w || 0)) + ' W)') : 'idle'));
                    var updBtnSync = document.getElementById('seuss-update-btn');
                    var updHintSync = document.getElementById('seuss-update-hint');
                    if (updBtnSync && updHintSync) {
                        if (d.update_requested) {
                            updBtnSync.disabled = true;
                            if (!updHintSync.textContent) updHintSync.textContent = ' Update bereits angefordert – wird in Kuerze auf dem Host ausgefuehrt …';
                        } else if (updHintSync.textContent.indexOf('abgeschlossen') === -1 && updHintSync.textContent.indexOf('angefordert') !== -1) {
                            updBtnSync.disabled = false;
                            updHintSync.textContent = '';
                        }
                    }
                    if (maxDischarge) {
                        var fmtLimit = function (v) {
                            if (v === null || v === undefined) return '-';
                            return v < 0 ? 'off' : Math.round(v) + ' W';
                        };
                        maxDischarge.textContent = 'Inverter limit (GX/SEUSS): ' +
                            fmtLimit(d.max_discharge_power_register) + ' / ' +
                            fmtLimit(d.max_discharge_power_config);
                        maxDischarge.title =
                            'SD register MaxDischargePower (GX ESS "Limit '
                            + 'inverter power"): -1 = off/unlimited, '
                            + '0 = discharge blocked, >0 = watt cap. '
                            + 'SEUSS uses it as the discharge gate: writes 0 '
                            + 'while discharge is off and restores the '
                            + 'SEUSS config value (ess_unit '
                            + 'max_discharge_power, shown after the slash) '
                            + 'when discharge is granted.';
                    }
                    if (!panel) return;
                    var gd = d && d.grid_demand;
                    if (!gd) { panel.style.display = 'none'; return; }
                    panel.style.display = '';
                    var q = document.getElementById('gdQuarter');
                    if (q) q.textContent = 'This quarter: ' + gdFmtKw(gd.quarter_avg_w);
                    var rem = document.getElementById('gdRemaining');
                    if (rem && gd.quarter_remaining_s != null) {
                        var s = Math.max(0, parseInt(gd.quarter_remaining_s, 10));
                        rem.textContent = 'Next quarter in: ' +
                            Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2);
                    }
                    var pk = document.getElementById('gdPeak');
                    if (pk) pk.textContent = 'Month peak: ' + gdFmtKw(gd.month_peak_w);
                    var lim = document.getElementById('gdLimit');
                    if (lim) lim.textContent = 'Limit: ' + gdFmtKw(gd.hard_limit_w);
                    var cc = document.getElementById('gdChargeCap');
                    if (cc) {
                        var capTxt = '';
                        if (gd.soft_shaving) capTxt = 'Soft shaving cap: ' + gdFmtKw(gd.shaving_cap_w) + ' (hard limit ' + gdFmtKw(gd.hard_limit_w) + ')';
                        else if (gd.shaving) capTxt = 'Shaving armed (hard tier)';
                        else if (gd.charge_target_w) capTxt = 'Soft charge cap: ' + gdFmtKw(gd.charge_target_w);
                        cc.textContent = capTxt;
                        cc.style.display = capTxt ? '' : 'none';
                    }
                })
                .catch(function () { /* keep last values */ });
        }
        if (document.getElementById('grid-demand-panel') ||
            document.getElementById('maxDischargeLimit')) {
            setInterval(updateGridDemand, 5000);
            updateGridDemand();
        }

        var updBtn = document.getElementById('seuss-update-btn');
        if (updBtn) {
            var CURRENT_VERSION = '{{version}}';
            updBtn.addEventListener('click', function () {
                var hint = document.getElementById('seuss-update-hint');
                updBtn.disabled = true;
                if (hint) hint.textContent = ' Update wird angefordert …';
                fetch('{{base_path}}/api/update', { method: 'POST' })
                    .then(function (r) { return r.json(); })
                    .then(function (d) {
                        if (d.status === 'queued') {
                            if (hint) hint.textContent = ' Update angefordert – wird in Kuerze auf dem Host ausgefuehrt …';
                            var tries = 0;
                            var timer = setInterval(function () {
                                tries++;
                                fetch('{{base_path}}/api/battery')
                                    .then(function (r) { return r.json(); })
                                    .then(function (bd) {
                                        if (bd && bd.version && bd.version !== CURRENT_VERSION) {
                                            clearInterval(timer);
                                            if (hint) hint.textContent = ' Update abgeschlossen (' + bd.version + ') – Seite wird neu geladen …';
                                            setTimeout(function () { location.reload(); }, 1500);
                                        }
                                    })
                                    .catch(function () { /* Container startet neu - weiter warten */ });
                                if (tries >= 180) {
                                    clearInterval(timer);
                                    if (hint) hint.textContent = ' Update dauert laenger als erwartet – bitte Seite neu laden und Version pruefen.';
                                    updBtn.disabled = false;
                                }
                            }, 5000);
                        } else if (d.status === 'current') {
                            if (hint) hint.textContent = ' ' + (d.detail || ('Bereits aktuell (' + CURRENT_VERSION + ').'));
                            updBtn.disabled = false;
                        } else {
                            if (hint) hint.textContent = ' Fehler: ' + (d.message || d.detail || 'unbekannt');
                            updBtn.disabled = false;
                        }
                    })
                    .catch(function () {
                        if (hint) hint.textContent = ' Fehler beim Anfordern';
                        updBtn.disabled = false;
                    });
            });
        }

        // Initialize WebSocket connection
        connectWebSocket();

    </script>

</body>

</html>
