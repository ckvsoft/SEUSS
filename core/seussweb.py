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
import re
import time
from datetime import datetime, timedelta

from core.utils import Utils
from bottle import template, static_file, response, request, redirect
import bottle
import copy
import json
import os, sys, glob
import zipfile
import threading
import urllib.request
import core.version as version

from core.config import Config
from core.logreader import LogReader
from core.log import CustomLogger
from core.gridtariff import GridTariff
from spotmarket.abstract_classes.itemlist import Itemlist


def _public_ws_port():
    """Browser-visible WebSocket port of THIS instance.

    Inside Docker the WebSocket server always listens on container
    port 8765, but the browser needs the HOST port it is published
    on -- which differs per instance when several SEUSS containers
    share one host (prod + observation). hardcoding 8765 in the
    views made a second instance silently fall back to whichever
    instance owns host port 8765 and display ITS live data. Docker
    Compose passes the published port in as SEUSS_PUBLIC_WS_PORT;
    direct Venus/LAN installs leave it unset (8765, legacy)."""
    try:
        port = int(os.environ.get("SEUSS_PUBLIC_WS_PORT", "") or 8765)
    except (TypeError, ValueError):
        return 8765
    return port if 1 <= port <= 65535 else 8765


def _base_path():
    """URL prefix when SEUSS sits behind a reverse proxy subpath.

    Empty (default) = classic root deployment. Set SEUSS_BASE_PATH=/seuss
    (compose passes it from .env) for a reverse-proxy subpath: routes
    are then dual-mounted (root AND prefix, so plain LAN access keeps
    working), template URLs and the same-port websocket candidate
    carry the prefix, while the SEUSS_PUBLIC_WS_PORT direct-port
    candidate keeps working for plain LAN access.
    """
    raw = (os.environ.get("SEUSS_BASE_PATH", "") or "").strip()
    if raw in ("", "/"):
        return ""
    return "/" + raw.strip("/")


_LATEST_VERSION_CACHE = {"at": 0.0, "value": None}


def _version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except Exception:
        return (0,)


def _latest_version(force=False):
    """Neuste SEUSS-Version (dev-Branch auf GitHub), 10 min gecached.

    Faellt bei Netzwerk-/Parse-Fehlern still auf den letzten bekannten
    Wert (oder None) zurueck - die Statusseite darf dadurch nie
    blockieren oder fehlerhaft werden. force=True umgeht den Cache
    (frischer Check auf Knopfdruck).
    """
    now = time.time()
    if not force and now - _LATEST_VERSION_CACHE["at"] < 600:
        return _LATEST_VERSION_CACHE["value"]
    try:
        with urllib.request.urlopen(
                "https://raw.githubusercontent.com/ckvsoft/SEUSS/dev/core/version.py",
                timeout=5) as r:
            text = r.read().decode("utf-8", "replace")
        m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
        if m:
            _LATEST_VERSION_CACHE.update(at=now, value=m.group(1))
            return m.group(1)
    except Exception:
        pass
    _LATEST_VERSION_CACHE["at"] = now
    return _LATEST_VERSION_CACHE["value"]


def _update_available(force=False):
    latest = _latest_version(force=force)
    if not latest:
        return False, None
    return _version_tuple(latest) > _version_tuple(version.__version__), latest

class SEUSSWeb:
    def __init__(self):
        # Erstelle die Bottle-App und integriere Socket.IO
        self.app = bottle.Bottle()
        main_script_path = os.path.abspath(sys.argv[0])
        self.main_script_directory = os.path.dirname(main_script_path)
        self.view_path = os.path.join(self.main_script_directory, 'views')
        self.static_dir = os.path.join(self.main_script_directory, 'views/static')

        self.config = Config()
        self.logger = CustomLogger()
        self.market_items = Itemlist()
        # Shadow tariff item list (comparison only, display ghost
        # bars in the chart + /api/prices averages). Set by
        # seusscore per market run; None = feature off.
        self.shadow_market_items = None
        self.fee = ""
        # RAM-only mirror of the last control decision + battery state,
        # updated by seusscore every evaluation cycle. Deliberately NOT
        # persisted (see _publish_ess_state) so the /api/battery polling
        # endpoint costs zero SD writes.
        self._ess_state = {}
        # Manual grid feed-in control (set by seusscore): callable
        # watts -> status-dict, bridging into the SetpointKeeper.
        self._feedin_control = None
        # Live grid-demand tracker status (set by seusscore): callable
        # -> tracker.get_status() dict. The ess-state snapshot only
        # refreshes per evaluation cycle (5 min), which froze the
        # running-quarter panel between cycles and made its jumps
        # look wild; api_battery overlays these LIVE measured values
        # (quarter average/elapsed/remaining, month peak) per request.
        self._grid_demand_status_provider = None
        # LIVE battery flow/SOC provider for /api/battery (set by
        # seusscore; see set_battery_live_provider): without it the
        # payload's battery_flow_w is the 5-minute cycle snapshot
        # and appears frozen between cycles (user 2026-12-30).
        self._battery_live_provider = None
        # RAM-only freeze of past hours' charge decisions (green/olive),
        # keyed by ISO-date -> {hour: color}. Without it the chart
        # re-paints HISTORY with the current marginal: hours that were
        # green when they passed flipped olive later (or the reverse),
        # contradicting the evaluation log and the SOC curve.
        self._frozen_hour_colors = {}
        # RAM-only per-hour observed states (what SEUSS actually DID:
        # charging / idle / discharging), recorded from the evaluation
        # payloads. The frozen hour colours are derived from these, so
        # history reflects reality, not a re-computation.
        self._hour_state_observations = {}
        self._log_seeded = False

        self.base_path = _base_path()

        # Routen einrichten
        self.setup_routes()

    def save_config(self, config):
        config = Utils.encode_passwords_in_base64(config)
        self.logger.log.info(f"save configuration to {self.config.config_file}")
        self.config.save_config(config)
        self.config.load_config()
        self.logger.log.info(f"{self.config.config_data}")

        # restart = os.path.join(self.main_script_directory, 'restart.sh')
        # if os.path.exists('/data/rc.local'):
        #    subprocess.run(['bash', restart])

    def serve_static(self, filename):
        return static_file(filename, root=self.static_dir)

    def _root_redirect(self):
        redirect(self.base_path + '/')

    def _instance_info(self):
        """(label, mode, unit_id) identifying THIS SEUSS instance in
        the UI: Venus system name when published (ess-state mirror),
        else the short portal id; mode live/observation from the
        deployment (env guard or ess_unit only_observation flags) --
        the Venus itself cannot know the observer's intent."""
        state = self._ess_state or {}
        uid = state.get("ess_unit_id") or None
        sysname = state.get("system_name") or None
        units = []
        try:
            units = [u for u in (self.config.ess_units or [])
                     if isinstance(u, dict) and u.get("enabled", True)]
        except Exception:
            units = []
        if not uid and units:
            live = [u for u in units if not u.get("only_observation")]
            uid = (live or units)[0].get("unit_id")
        if os.environ.get("SEUSS_OBSERVATION_ONLY") == "1":
            obs = True
        elif state.get("observation_only") is not None:
            obs = bool(state.get("observation_only"))
        else:
            obs = bool(units) and all(
                u.get("only_observation") for u in units)
        if obs:
            mode = "observation"
        elif units or uid or state:
            mode = "live"
        else:
            mode = "unknown"
        identity = sysname or (
            f"…{str(uid)[-4:]}" if uid else "SEUSS")
        mode_label = {"live": "Live", "observation": "Observation"}.get(
            mode, "SEUSS")
        return f"{identity} · {mode_label}", mode, uid

    def setup_routes(self):
        # Dual-mount when a base path is set: the same routes exist
        # under the prefix (reverse proxy) AND at the root (plain LAN
        # access keeps working exactly as before -- http://host:5002/
        # and /api/... stay valid, frontend URLs carry the prefix
        # either way and resolve through the prefixed mount).
        prefixes = [""] + ([self.base_path] if self.base_path else [])
        for b in prefixes:
            if b:
                self.app.route(b, method='GET', callback=self._root_redirect)
            self.app.route(b + '/', method='GET', callback=self.index)
            self.app.route(b + '/editor', method='GET', callback=self.editor)
            self.app.route(b + '/logview', method='GET', callback=self.logview)
            self.app.route(b + '/stats', method='GET', callback=self.stats)
            self.app.route(b + '/save_config', method='POST', callback=self.save_config_route)
            self.app.route(b + '/static/<filename:path>', method='GET', callback=self.serve_static)
            self.app.route(b + '/download_log', method='POST', callback=self.download_log)
            self.app.route(b + '/update_log', method='GET', callback=self.update_log)
            self.app.route(b + '/check_is_online', method='GET', callback=self.check_is_online)
            self.app.route(b + '/add_config_entry', method='POST', callback=self.add_config_entry)
            self.app.route(b + '/get_charts', method='GET', callback=self.get_charts)
            self.app.route(b + '/api/prices', method='GET', callback=self.api_prices)
            self.app.route(b + '/api/battery', method='GET', callback=self.api_battery)
            self.app.route(b + '/api/feedin', method='POST', callback=self.api_feedin_set)
        self.app.route(b + '/api/update', method='POST', callback=self.api_update_request)

    def add_config_entry(self):
        param_name = request.json.get('param_name')

        # Check if the parameter name is valid
        if param_name in self.config.config_data:
            # Suche den vorhandenen Eintrag in der Konfiguration mit dem Parameter-Namen
            existing_entry = self.config.config_data[param_name]

            # Check if the entry was found
            if existing_entry:
                new_entry = copy.deepcopy(existing_entry[0])
                taken_names = {entry.get("name") for entry in existing_entry}
                base_name = new_entry.get("name") or param_name
                count = 2
                while f"{base_name} {count}" in taken_names:
                    count += 1
                new_entry["name"] = f"{base_name} {count}"
                self.config.config_data[param_name].append(new_entry)

                return {'status': 'success', 'config': self.config.config_data}
            else:
                return {'status': 'error', 'message': 'Existing entry not found'}
        else:
            return {'status': 'error', 'message': 'Invalid parameter name'}

    def set_item_list(self, items):
        self.market_items = items
        self.fee = next(
            (entry['fee'] for entry in self.config.config_data['markets']
             if entry.get('name', '').lower() == self.market_items.current_market_name.lower()),
            ""
        )

    def set_shadow_item_list(self, items):
        """Shadow tariff items from seusscore (comparison only --
        never used for control decisions, only chart ghost bars
        and the /api/prices shadow averages)."""
        self.shadow_market_items = items

    def _shadow_hour_averages(self, target_date):
        """{hour: avg ct/kWh} of the shadow tariff for target_date,
        or {} when no shadow list / no data. Also returns the
        shadow market display name (second tuple element)."""
        items = getattr(self, "shadow_market_items", None)
        if items is None:
            return {}, None
        try:
            if not items.get_current_list():
                return {}, None
            q_prices = Itemlist.get_quarter_prices(
                items.get_current_list(), target_date)
            by_hour = {}
            for (hour, _q), price in q_prices.items():
                by_hour.setdefault(hour, []).append(price)
            averages = {
                h: sum(v) / len(v) for h, v in by_hour.items() if v}
            name = (getattr(items, "current_market_name", None)
                    or str(getattr(self.config, "shadow_market", "") or "")
                    or None)
            return averages, name
        except Exception:
            return {}, None

    def set_feedin_control(self, fn):
        """Called by seusscore at startup: registers the callable
        (watts -> status dict) that guards and commands the manual
        grid feed-in through the SetpointKeeper."""
        if callable(fn):
            self._feedin_control = fn

    def set_grid_demand_status_provider(self, fn):
        """Called by seusscore at startup: registers the callable
        returning the LIVE GridDemandTracker status dict, so
        api_battery can overlay the running quarter / month peak
        fresh per request instead of the 5-minute cycle snapshot."""
        if callable(fn):
            self._grid_demand_status_provider = fn

    def set_battery_live_provider(self, fn):
        """Called by seusscore at startup: registers the callable
        returning the LIVE battery flow (W) and SOC (%), fed
        continuously by the MQTT thread, so api_battery serves them
        fresh per request instead of the 5-minute cycle snapshot."""
        if callable(fn):
            self._battery_live_provider = fn

    def set_ess_state(self, state):
        """Called by seusscore after every evaluation cycle. Keeps the
        latest decision + battery snapshot in RAM only, and records the
        observed per-hour state (charging/idle/...) so past chart hours
        can freeze their TRUE colour instead of a retro-active veto
        computation."""
        if isinstance(state, dict):
            self._ess_state = state
            try:
                ts = str(state.get("timestamp") or "")
                day, hour = ts[:10], int(ts[11:13])
                quarter = int(ts[14:16]) // 15
                obs = self._hour_state_observations.setdefault(day, {})
                # Per-QUARTER record: the latest state of each 15-min
                # slice -- lets the current hour render a split (e.g.
                # charged until the SOC target hit mid-hour).
                hour_obs = obs.setdefault(hour, {})
                hour_obs[quarter] = str(state.get("state"))
                if len(self._hour_state_observations) > 3:
                    for old in sorted(self._hour_state_observations)[:-3]:
                        self._hour_state_observations.pop(old, None)
            except Exception:
                pass

    def _effective_price_ceiling(self):
        """
        The price ceiling the CHART should paint:

        * strategy "cap"      -> charging_price_hard_cap (the rule that
                                 actually blocks charging)
        * strategy "economic" -> economic_price_ceiling (the outlier
                                 leash; the real economic threshold is
                                 dynamic and shown via /api/battery)
        """
        if getattr(self.config, "charging_strategy", "cap") == "economic":
            return getattr(self.config, "economic_price_ceiling",
                           self.config.charging_price_hard_cap)
        return self.config.charging_price_hard_cap

    def api_feedin_set(self):
        """
        Manual grid overlay slider endpoint (POST; watts in the body as
        JSON {"watts": 3000} or a form field "watts"). Slider protocol:
        -1 (or any negative) = deactivated, 0 = grid-neutral hold
        (setpoint held at 0 W), > 0 = feed that many watts into the
        grid. The guards (price <= 0 for a feed-in, SOC floor for both)
        live in the controller callback -- a refusal carries the reason.
        """
        response.content_type = 'application/json'
        if self._feedin_control is None:
            return json.dumps({
                "status": "error",
                "message": "feed-in control not available (no ESS unit yet)",
            })
        try:
            try:
                body = request.json or {}
            except Exception:
                body = {}
            raw = body.get("watts", None)
            if raw is None:
                raw = request.forms.get("watts", 0)
            result = self._feedin_control(raw)
            if not isinstance(result, dict):
                result = {"status": "error", "message": "unexpected result"}
            return json.dumps(result)
        except Exception as e:
            return json.dumps({"status": "error", "message": str(e)})


    def _update_request_path(self):
        """Marker file the UI update button drops (see
        api_update_request): in the state dir next to status.json
        when SEUSS_STATUS_PATH is set (Docker), else data/state."""
        status_path = os.environ.get('SEUSS_STATUS_PATH', '')
        if status_path:
            req_dir = os.path.dirname(os.path.abspath(status_path))
        else:
            req_dir = os.path.join(
                self.main_script_directory, 'data', 'state')
        return os.path.join(req_dir, 'update.requested')

    def _update_requested(self):
        """True while a UI update request is still pending pickup by
        the host watcher (marker file present). Lets the status page
        show the pending state persistently across reloads instead
        of re-enabling the button every time."""
        try:
            return os.path.exists(self._update_request_path())
        except Exception:
            return False

    def api_update_request(self):
        """Update ueber die Weboberflaeche anfordern.

        Die App selbst kann den Host nicht neu bauen (kein Docker im
        Container) - sie schreibt nur eine Anforderungsdatei in den
        State-Ordner. scripts/seuss_update_watcher.sh (5-Minuten-
        Timer/Cron, Beispiele in extras/docker-autoupdate/) holt die
        Datei ab, fuehrt das normale Update aus; das Update-Skript
        loescht die Datei danach. Ohne installierten Watcher passiert
        gar nichts -- wiederholtes Klicken schreibt nur dieselbe
        Datei neu.
        """
        response.content_type = 'application/json'
        _avail, _latest = _update_available(force=True)
        if _latest is not None and not _avail:
            # Already current -- possibly AHEAD of the fetched latest
            # (dev build newer than the raw-GitHub value, e.g. CI bump
            # not propagated yet). Report the running version as the
            # latest known, never the older fetched one (the UI used
            # to print "Bereits aktuell (0.8.233)" on a 0.8.234 build).
            return json.dumps({
                "status": "current",
                "latest_version": version.__version__,
                "detail": "Bereits aktuell (" + version.__version__ + ").",
            })
        try:
            req_path = self._update_request_path()
            os.makedirs(os.path.dirname(req_path), exist_ok=True)
            with open(req_path, 'w', encoding='utf-8') as fh:
                fh.write(datetime.now().isoformat() + "\n")
            return json.dumps({
                "status": "queued",
                "detail": "Update auf dem Host angefordert - wird in "
                          "Kuerze ausgefuehrt, die Seite ist dann kurz "
                          "nicht erreichbar.",
            })
        except Exception as e:
            return json.dumps({"status": "error", "message": str(e)})


    def api_battery(self):
        """
        Machine-readable battery/decision snapshot for external
        consumers (e.g. a thermostat display). Companion to /api/prices.

        Returns the last evaluation's decision (charging / discharging /
        idle), SOC, capacity and -- in the "economic" strategy -- the
        computed marginal displaced price and the effective charge
        threshold. Data is RAM-only and refreshed every evaluation
        cycle; check "timestamp" for staleness before acting on it.

        Never raises on missing data: before the first evaluation cycle
        the payload comes back with state "unknown".
        """
        state = dict(self._ess_state or {})
        if not state:
            state = {
                "state": "unknown",
                "soc_percent": None,
                "soc_wh": None,
                "capacity_wh": None,
                "min_soc_percent": None,
                "control_backend": None,
                "charging_strategy": getattr(
                    self.config, "charging_strategy", "cap"),
                "current_price": self.market_items.get_current_price(
                    convert=True),
                "economic": None,
                "timestamp": None,
            }
        # Live-measured demand values over the cycle snapshot: the
        # tracker is fed continuously by the MQTT thread, so quarter
        # average / elapsed / remaining / month peak are read fresh
        # here. The cycle-owned fields (limits, caps, gate) stay as
        # published by the last evaluation.
        if self._grid_demand_status_provider is not None:
            try:
                _live_gd = self._grid_demand_status_provider()
            except Exception:
                _live_gd = None
            if isinstance(_live_gd, dict) and _live_gd:
                _gd = dict(state.get("grid_demand") or {})
                _gd.update(_live_gd)
                state["grid_demand"] = _gd
        # LIVE battery flow / SOC over the cycle snapshot: the MQTT
        # thread refreshes them ~1/s, the cycle snapshot only every
        # 5 minutes -- the frozen -179 W display (user 2026-12-30).
        if self._battery_live_provider is not None:
            try:
                _live_batt = self._battery_live_provider()
            except Exception:
                _live_batt = None
            if isinstance(_live_batt, dict):
                for _k in ("battery_flow_w", "soc_percent", "state"):
                    _v = _live_batt.get(_k)
                    if _v is not None:
                        state[_k] = _v
        _ilabel, _imode, _iuid = self._instance_info()
        state["instance_label"] = _ilabel
        state["instance_mode"] = _imode
        if _iuid and not state.get("ess_unit_id"):
            state["ess_unit_id"] = _iuid
        state["prices_url"] = self.base_path + "/api/prices"
        response.set_header('Cache-Control', 'no-store')
        _upd_avail, _latest = _update_available()
        state["version"] = version.__version__
        state["latest_version"] = _latest
        state["update_available"] = bool(_upd_avail)
        state["update_requested"] = self._update_requested()
        response.content_type = 'application/json'
        return json.dumps(state)


    def get_charts(self, as_json=True):

        # Hourly price data for the chart bars (4 quarters averaged per hour).
        data, _, next_data, _ = Itemlist.get_price_hour_lists(
            self.market_items.get_current_list()
        )

        # Block-based charge/discharge selections.
        # We pass the blocks themselves to the SVG generator, which colours
        # individual quarter slices within each hourly bar based on block
        # membership -- so a 14:30-15:30 block visibly straddles the
        # boundary between the 14h and 15h bars.
        charge_blocks = self.market_items.get_lowest_charging_blocks(
            self.config.number_of_lowest_prices_for_charging,
            block_minutes=self.config.charging_block_minutes,
        )
        discharge_blocks = self.market_items.get_highest_discharging_blocks(
            (0 if getattr(self.config, "peak_shaving_only", False)
             else self.config.number_of_highest_prices_for_discharging),
            block_minutes=self.config.discharging_block_minutes,
            exclude_blocks=charge_blocks,
            fill_gaps=getattr(self.config, "fill_gaps_with_short_clusters", True),
        )

        # Diagnostic logging: show how many items per local date and how
        # many blocks fall on which day. This makes it obvious if either
        # tomorrow's items are missing or tomorrow's blocks weren't found.
        from core.timeutilities import TimeUtilities
        logger = self.logger if hasattr(self, "logger") else None
        try:
            from core.log import CustomLogger
            log = CustomLogger().log
            items_per_day = {}
            for it in self.market_items.get_current_list():
                local = TimeUtilities.convert_utc_to_local(
                    it.get_start_datetime(), False
                )
                if local is not None:
                    items_per_day.setdefault(local.date(), 0)
                    items_per_day[local.date()] += 1
            log.debug(f"chart: items per local day: {items_per_day}")
            log.debug(f"chart: today_data hours: {sorted(data.keys())}")
            log.debug(f"chart: next_data hours: {sorted(next_data.keys())}")

            charge_per_day = {}
            for blk in charge_blocks:
                local = TimeUtilities.convert_utc_to_local(
                    blk.get_start_datetime(), False
                )
                if local is not None:
                    charge_per_day.setdefault(local.date(), 0)
                    charge_per_day[local.date()] += 1
            discharge_per_day = {}
            for blk in discharge_blocks:
                local = TimeUtilities.convert_utc_to_local(
                    blk.get_start_datetime(), False
                )
                if local is not None:
                    discharge_per_day.setdefault(local.date(), 0)
                    discharge_per_day[local.date()] += 1
            log.debug(
                f"chart: charge blocks per day: {charge_per_day}, "
                f"discharge blocks per day: {discharge_per_day}"
            )
        except Exception as exc:
            # Logging must never break the chart endpoint.
            pass

        chart_svg = self.generate_chart_svg(
            data, charge_blocks, discharge_blocks, tomorrow=False
        )
        next_chart_svg = self.generate_chart_svg(
            next_data, charge_blocks, discharge_blocks, tomorrow=True
        )

        legend_svg = self.generate_legend_svg()

        if as_json:
            response.content_type = 'application/json'
            return json.dumps({
                "today_chart": chart_svg,
                "tomorrow_chart": next_chart_svg,
                "legend_svg": legend_svg
            })

        return chart_svg, next_chart_svg, legend_svg

    def api_prices(self):
        """
        Machine-readable price snapshot used by external consumers
        (e.g. the thermostat2 hot-water controller polling this URL).
        Returns JSON with the current quarter price, whether we are
        inside a cheap charging block, hourly price curves for today
        and tomorrow and the effective hard cap.

        For each hour of today/tomorrow a per-hour color flag is also
        returned ("green" = cheap charging block, "red" = discharge
        block, "gray" = neutral) that mirrors the SEUSS web chart, so
        external displays can render the price curve as colored bars
        without parsing SVG. Colors are PRICE-based: green marks the
        cheap hours of the day for household loads -- whether the
        battery buys there is reported separately (charging_now).

        Never raises on missing data -- a missing current price just
        comes back as None so the consumer can fall back to its own
        hysteresis instead of crashing the request.
        """
        current_price = self.market_items.get_current_price(convert=True)
        avg_today, avg_tomorrow = self.market_items.get_average_price_by_date(True)

        # Shadow tariff (comparison only): unweighted daily averages
        # + hourly curves of the inactive second tariff, so external
        # displays can show "spot would have cost X vs your zone Y".
        shadow_market_name = None
        shadow_avg_today = shadow_avg_tomorrow = None
        shadow_prices_today = shadow_prices_tomorrow = {}
        _shadow_items = getattr(self, "shadow_market_items", None)
        if _shadow_items is not None:
            try:
                if _shadow_items.get_current_list():
                    shadow_market_name = (
                        getattr(_shadow_items, "current_market_name", None)
                        or str(getattr(self.config, "shadow_market", "") or "")
                        or None)
                    shadow_avg_today, shadow_avg_tomorrow = \
                        _shadow_items.get_average_price_by_date(True)
                    _s_today, _, _s_tomorrow, _ = \
                        Itemlist.get_price_hour_lists(
                            _shadow_items.get_current_list())
                    shadow_prices_today = {
                        str(h): v for h, v in sorted(_s_today.items())}
                    shadow_prices_tomorrow = {
                        str(h): v for h, v in sorted(_s_tomorrow.items())}
            except Exception:
                shadow_market_name = None
                shadow_prices_today = shadow_prices_tomorrow = {}

        # Hourly price curves (dict hour -> avg cent) for the UI chart.
        data, _, next_data, _ = Itemlist.get_price_hour_lists(
            self.market_items.get_current_list()
        )

        # SNAP/WiNAP discount windows per hour (list of 24; "" when the
        # grid tariff is off). Lets external displays mark the zones.
        zone_today = [z or "" for z in self._zone_hours(self._target_date(False))]
        zone_tomorrow = [z or "" for z in self._zone_hours(self._target_date(True))]

        # Cheap-block detection: mirrored from core/conditions.py so the
        # API answer matches what SEUSS itself would decide right now.
        in_charge_block = False
        charge_blocks, discharge_blocks = [], []
        try:
            count = getattr(self.config, "number_of_lowest_prices_for_charging", 0) or 0
            block_minutes = getattr(self.config, "charging_block_minutes", 60) or 60
            blocks = self.market_items.get_lowest_charging_blocks(
                count, block_minutes=block_minutes
            )
            charge_blocks = blocks
            in_charge_block = any(b.is_active_now() for b in blocks)
            discharge_blocks = self.market_items.get_highest_discharging_blocks(
                (0 if getattr(self.config, "peak_shaving_only", False)
                 else getattr(self.config, "number_of_highest_prices_for_discharging", 0) or 0),
                block_minutes=getattr(self.config, "discharging_block_minutes", 60) or 60,
                exclude_blocks=charge_blocks,
                fill_gaps=getattr(self.config, "fill_gaps_with_short_clusters", True),
            )
        except Exception:
            in_charge_block = False

        # Per-hour bar colors for today/tomorrow (mirrors generate_chart_svg).
        # Same semantics as the chart's slice shading:
        #   green  -- charge-block hour and the strategy buys here
        #   olive  -- charge-block hour but the strategy vetoes the
        #             purchase (economic: need already covered; cap:
        #             above hard cap) -- the LOG says "Abort charge",
        #             so the display must NOT claim green
        #   orange -- charge-block hour vetoed AND the battery actually
        #             discharged (fall-through) -- LIVE for the current
        #             hour via the observed quarters, frozen for past
        #             hours
        #   red    -- discharge block (expensive)
        #   gray   -- neutral / hold
        # in_cheap_block stays PRICE-based (household signal: cheap power
        # NOW -> flexible loads); the battery decision is charging_now.
        self._ensure_log_seeded()
        today_key = SEUSSWeb._target_date(False).isoformat()
        veto = self._charge_veto()
        colors_today = self._hour_colors(
            charge_blocks, discharge_blocks, tomorrow=False,
            hour_prices=data, veto=veto,
            verdicts=self._projection_day(SEUSSWeb._target_date(False)),
            observed=self._hour_state_observations.get(today_key),
        )
        colors_today = self._freeze_past_decisions(
            colors_today, self._target_date(False), veto, data)
        # Tomorrow: SAME veto projection as today -- the day boundary
        # must not be an artificial cut (pre-5abc33b the projection
        # stopped at midnight). The projection is a live estimate
        # (refreshed per cycle); the past-hours freeze takes over the
        # physical truth hour by hour.
        colors_tomorrow = self._hour_colors(
            charge_blocks, discharge_blocks, tomorrow=True,
            hour_prices=next_data, veto=veto,
            verdicts=self._projection_day(SEUSSWeb._target_date(True)),
        )

        strategy = getattr(self.config, "charging_strategy", "cap")
        ess_state = self._ess_state or {}
        economic = ess_state.get("economic") or {}
        # The BUY decision, not the physical flow: since the state
        # mirrors the live battery flow (2026-12-30), "charging" also
        # covers a passive PV surplus charge -- external consumers
        # asking "is SEUSS buying power now?" need the decision.
        charging_now = bool(ess_state.get("charging_decision"))

        response.content_type = 'application/json'
        return json.dumps({
            "current_price": current_price,
            # PRICE-BASED household signal: "cheap power available NOW
            # -> good time for flexible loads". True in every charge-
            # block hour. The BATTERY decision is charging_now.
            "in_cheap_block": in_charge_block,
            "in_charge_block": in_charge_block,
            "charging_now": charging_now,
            "charging_strategy": strategy,
            "economic": economic or None,
            "hard_cap": getattr(self.config, "charging_price_hard_cap", None),
            "charging_price_limit": getattr(self.config, "charging_price_limit", None),
            "avg_today": avg_today,
            "avg_tomorrow": avg_tomorrow,
            "prices_today": {str(h): v for h, v in sorted(data.items())},
            "prices_tomorrow": {str(h): v for h, v in sorted(next_data.items())},
            "colors_today": colors_today,
            "colors_tomorrow": colors_tomorrow,
            "zone_today": zone_today,
            "zone_tomorrow": zone_tomorrow,
            "market": getattr(self.market_items, "current_market_name", None),
            # Shadow tariff (comparison only; None when off/no data).
            # Averages are UNWEIGHTED daily means of hourly prices --
            # a hint, not a bill simulation (no consumption weighting).
            "shadow_market": shadow_market_name,
            "shadow_avg_today": shadow_avg_today,
            "shadow_avg_tomorrow": shadow_avg_tomorrow,
            "shadow_prices_today": shadow_prices_today,
            "shadow_prices_tomorrow": shadow_prices_tomorrow,
            "timestamp": datetime.now().astimezone().isoformat(),
        })

    def _charge_veto(self):
        """
        Callable price_cent -> True when the active strategy would NOT
        buy this window. Used by the API hour colors AND the web chart
        slice shading so both agree with the evaluation log:
          economic -- quarter / round_trip_efficiency above the current
                      marginal displaced price
          cap      -- quarter above the hard cap
        """
        strategy = getattr(self.config, "charging_strategy", "cap")
        ess_state = self._ess_state or {}
        economic = ess_state.get("economic") or {}
        marginal_cent = None
        hard_cap_cent = None
        if strategy == "economic":
            marginal_cent = economic.get("marginal_price")
        else:
            hard_cap_cent = getattr(
                self.config, "charging_price_hard_cap", None)
        rte = float(getattr(self.config, "round_trip_efficiency", 0.9) or 0.9)

        def veto(price_cent):
            if price_cent is None:
                return False
            try:
                if strategy == "economic":
                    if marginal_cent is None:
                        # No economic verdict published yet (fresh boot,
                        # state gap until the first evaluation cycle).
                        # Never claim GREEN before the rule has spoken --
                        # this fake all-green was exactly what users saw
                        # for the first minutes after every install.
                        return True
                    return (float(price_cent) / rte) > marginal_cent
                if hard_cap_cent is None:
                    return False
                return float(price_cent) > float(hard_cap_cent)
            except (TypeError, ValueError):
                return False

        return veto

    def _projection_day(self, target_date):
        """
        Per-quarter buy verdicts of the latest evaluation cycle's
        economic projection for the given LOCAL date:
        {"hour:quarter": buy_bool}. None when the projection is
        missing (fresh boot, non-economic strategy, no stats) --
        callers fall back to the live marginal veto.
        """
        try:
            proj = (self._ess_state or {}).get("economic_projection")
            if not isinstance(proj, dict):
                return None
            day = proj.get(target_date.isoformat())
            return day if isinstance(day, dict) else None
        except Exception:
            return None

    @staticmethod
    def _hour_colors(charge_blocks, discharge_blocks, tomorrow=False,
                     hour_prices=None, veto=None, verdicts=None,
                     observed=None):
        """
        Build a 24-element list of per-hour colors for the chart/API:
        "green" when the hour is part of a cheap charging block and the
        strategy buys there, "olive" when it is one but the strategy
        vetoes the purchase (the log says "Abort charge" -- the display
        must not claim green), "red" when it is part of a discharging
        block, otherwise "gray". Mirrors the slice-coloring in
        generate_chart_svg so the thermostat's bar display agrees with
        the SEUSS web chart. ORANGE marks a charge-block hour where the
        battery actually DISCHARGED (discharge fall-through on a vetoed
        charge window). It comes from TWO sources: `observed` (the
        per-quarter evaluation states of TODAY -- this keeps the
        CURRENT hour live: the freeze layer alone could only paint
        orange AFTER the hour had passed, user report 2026-10-07) and,
        for past hours without live observations, the freeze layer.

        veto: callable price_cent -> True when the active strategy
        would NOT buy this window (economic marginal rule / hard cap).
        verdicts: {"hour:quarter": buy_bool} from the latest
        evaluation cycle's economic PROJECTION (a per-quarter
        simulation of the same math). Preferred over veto for future
        hours: the live marginal is only valid for the CURRENT
        quarter -- painted day-wide it vetoes every hour when the
        pack covers the horizon now ("all olive", 2026-10-05).
        observed: {hour: {quarter: "charging"|"discharging"|"idle"}}
        for the SAME day (today only; None for tomorrow). It only ever
        UPGRADES a charge hour (observed activity wins over the
        projection); hours without a positive observation keep the
        computed colour, so the start of a charge window does not
        flicker olive before the first charging cycle.
        """
        target = SEUSSWeb._target_date(tomorrow)
        charge_quarters = SEUSSWeb._collect_quarter_keys(charge_blocks, target)
        discharge_quarters = SEUSSWeb._collect_quarter_keys(discharge_blocks, target)

        hours = {}
        for h in range(24):
            has_charge = any((h, q) in charge_quarters for q in range(4))
            has_discharge = any((h, q) in discharge_quarters for q in range(4))
            if has_charge:
                color = "green"
                states = set((observed or {}).get(h, {}).values())
                if "charging" in states:
                    # Physical truth (any hour, live): it really charged.
                    hours[str(h)] = "green"
                    continue
                if "discharging" in states:
                    # Charge window vetoed + fall-through: the battery
                    # actually served the loads -- orange, not the
                    # olive "held" half-truth.
                    hours[str(h)] = "orange"
                    continue
                if verdicts is not None:
                    known = [verdicts.get("%d:%d" % (h, q))
                             for q in range(4)]
                    known = [v for v in known if v is not None]
                    if known:
                        # Any buying quarter -> the hour charges
                        # (possibly only partially).
                        color = "green" if any(known) else "olive"
                        hours[str(h)] = color
                        continue
                if veto is not None and hour_prices is not None:
                    hour_cent = hour_prices.get(h, hour_prices.get(str(h)))
                    if veto(hour_cent):
                        color = "olive"
                hours[str(h)] = color
            elif has_discharge:
                hours[str(h)] = "red"
            else:
                hours[str(h)] = "gray"
        return hours

    def _seed_observations_from_log(self):
        """
        Reconstruct today's per-hour charging truth from the SEUSS log
        (tmpfs -- zero extra disk writes). Seeds the observed states so
        past hours keep their TRUE colour across SEUSS restarts: every
        cycle logs "charging/discharging is turned on/off", which maps
        exactly to the green/olive/orange display semantics (charging /
        held / fall-through discharge).
        """
        try:
            path = getattr(self.config, "log_file_path", None) or "/tmp/seuss.log"
            today = datetime.now().strftime("%y%m%d")
            day = datetime.now().strftime("%Y-%m-%d")
            obs = self._hour_state_observations.setdefault(day, {})
            charging = False
            discharging = False
            state_known = False
            with open(path, "r", errors="replace") as fh:
                for line in fh:
                    m = re.match(r"\[.\s+(\d{6})\s+(\d{2}):(\d{2}):", line)
                    if not m:
                        continue
                    if m.group(1) != today:
                        continue  # not today
                    hour = int(m.group(2))
                    quarter = int(m.group(3)) // 15
                    if re.search(r"(?<!dis)charging is turned on\.", line):
                        charging = True
                        discharging = False
                        state_known = True
                    elif re.search(r"(?<!dis)charging is turned off\.", line):
                        charging = False
                        state_known = True
                    elif re.search(r"discharging is turned on\.", line):
                        discharging = True
                        charging = False
                        state_known = True
                    elif re.search(r"discharging is turned off\.", line):
                        discharging = False
                        state_known = True
                    if state_known:
                        # Per-quarter record of the OBSERVED state --
                        # charging, DISCHARGING (fall-through truth,
                        # painted orange) and not-charging quarters.
                        # Same-second on/off line pairs overwrite per
                        # quarter, the LAST line of a cycle wins.
                        obs.setdefault(hour, {})[quarter] = (
                            "charging" if charging
                            else "discharging" if discharging
                            else "idle")
        except Exception:
            pass

    def _ensure_log_seeded(self):
        """One-shot log reconstruction of today's observed quarters.
        Idempotent per process: only the first render after a restart
        reads the log, every later call is a no-op flag check."""
        if not self._log_seeded:
            self._log_seeded = True
            self._seed_observations_from_log()

    def _freeze_past_decisions(self, colors, target_date, veto, hour_prices):
        """
        Freeze each PAST hour's green/olive/orange verdict from what
        SEUSS actually DID (observed evaluation states), not from the
        current veto math: an hour where charging was observed is
        green; a charge-block hour where the battery actually
        DISCHARGED (discharge fall-through on a vetoed charge window)
        is orange; a charge-block hour without observed charging is
        olive. Hours with no observations (e.g. SEUSS restarted
        mid-day) keep the first-seen computed colour. The current and
        future hours stay live (the veto may flip inside the hour).
        RAM-only; keeps the last 3 days.
        """
        self._ensure_log_seeded()
        now_hour = datetime.now().hour
        key = target_date.isoformat()
        frozen = self._frozen_hour_colors.setdefault(key, {})
        observed = self._hour_state_observations.get(key, {})
        # Never freeze while no economic verdict is published (fresh
        # boot, state gap): the gap veto is conservative-olive and
        # freezing it would pin WRONG colours until midnight.
        verdict_ok = (self._ess_state or {}).get("economic", {}).get(
            "marginal_price") is not None
        for h_str, color in list(colors.items()):
            try:
                hour = int(h_str)
            except (TypeError, ValueError):
                continue
            if hour >= now_hour or color not in ("green", "olive"):
                continue
            if hour in observed:
                # Physical truth: charging observed -> green, battery
                # served the loads in a vetoed charge window (fall-
                # through) -> orange, else olive (vetoed, held).
                states = set(observed[hour].values())
                if "charging" in states:
                    frozen_colour = "green"
                elif "discharging" in states:
                    frozen_colour = "orange"
                else:
                    frozen_colour = "olive"
            elif hour in frozen:
                frozen_colour = frozen[hour]
            elif verdict_ok and hour_prices is not None:
                price = hour_prices.get(hour, hour_prices.get(str(hour)))
                if price is None:
                    continue  # no price, no verdict -- freeze nothing
                frozen_colour = color
            else:
                continue  # verdict gap -- stay unfrozen, retry next render
            frozen[hour] = frozen_colour
            colors[h_str] = frozen_colour
        if len(self._frozen_hour_colors) > 3:
            for old in sorted(self._frozen_hour_colors.keys())[:-3]:
                self._frozen_hour_colors.pop(old, None)
        return colors

    def index(self):
        chart_svg, next_chart_svg, legend_svg = self.get_charts(False)

        try:
            feedin_max = int(float(getattr(
                self.config, "feedin_max_w", 5000.0) or 5000.0))
        except (TypeError, ValueError):
            feedin_max = 5000

        _upd_avail, _upd_latest = _update_available()
        response.set_header('Cache-Control', 'no-store')
        return template('index', chart_svg=chart_svg, legend_svg=legend_svg, next_chart_svg=next_chart_svg,
                        version=version.__version__, root=self.view_path,
                        public_ws_port=_public_ws_port(), base_path=self.base_path,
                        update_available=_upd_avail, latest_version=_upd_latest,
                        update_requested=self._update_requested(),
                        update_button_label=("Update jetzt" if _upd_avail else "Nach Update suchen"),
                        instance_label=self._instance_info()[0], instance_mode=self._instance_info()[1],
                        feedin_max=feedin_max,
                        grid_tariff_enabled=bool(getattr(
                            self.config, "grid_tariff_enabled", False)))

    def logview(self):
        reader = LogReader()
        hide_debug = False
        if self.config.log_level == "DEBUG":
            hide_debug = True

        log_content = reader.get_log_data_for_frontend(not hide_debug)

        return template('logview', log_content=log_content, hide_debug=hide_debug, base_path=self.base_path, instance_label=self._instance_info()[0], instance_mode=self._instance_info()[1])

    def stats(self):
        """
        Statistics overview page. Reads per-day history dicts that the
        PowerConsumption layer accumulates into the StatsManager and
        derives:
          * raw daily totals (consumption / grid / pv / etc.)
          * battery cycles  = charge_wh / battery_capacity_wh
          * battery RTE     = discharge_wh / charge_wh * 100
          * abort skip counters per day + lifetime totals
          * aggregated rows for the 7-day / month / year tabs

        All data prep happens server-side; the template renders.
        """
        from datetime import date, timedelta
        from core.statsmanager import StatsManager

        sm = StatsManager()

        def _get_dict(group, key):
            v = sm.get_data(group, key)
            return v if isinstance(v, dict) else {}

        consumption_by_day = _get_dict("powerconsumption", "consumption_wh_by_day")
        grid_by_day = _get_dict("powerconsumption", "grid_wh_by_day")
        grid_export_by_day = _get_dict("powerconsumption", "grid_export_wh_by_day")
        pv_by_day = _get_dict("powerconsumption", "pv_wh_by_day")
        pv_est_by_day = _get_dict("powerconsumption", "pv_estimated_wh_by_day")
        battery_charge_by_day = _get_dict("powerconsumption", "battery_charge_wh_by_day")
        battery_discharge_by_day = _get_dict("powerconsumption", "battery_discharge_wh_by_day")
        loss_by_day = _get_dict("powerconsumption", "loss_wh_by_day")
        imbalance_by_day = _get_dict("powerconsumption", "imbalance_wh_by_day")
        # Today-only per-hour breakdown (24-element dict, keys "0".."23").
        loss_by_hour_today = _get_dict("powerconsumption", "loss_wh_by_hour_today")
        imbalance_by_hour_today = _get_dict("powerconsumption", "imbalance_wh_by_hour_today")
        costs_by_day = _get_dict("powerconsumption", "energy_costs_by_day")
        shadow_costs_by_day = _get_dict(
            "powerconsumption", "energy_costs_shadow_by_day")
        batt_grid_cost_by_day = _get_dict(
            "powerconsumption", "battery_grid_charge_cost_by_day")
        batt_avoided_by_day = _get_dict(
            "powerconsumption", "battery_avoided_cost_by_day")
        batt_pv_charge_by_day = _get_dict(
            "powerconsumption", "battery_pv_charge_wh_by_day")
        batt_grid_charge_by_day = _get_dict(
            "powerconsumption", "battery_grid_charge_wh_by_day")
        # Today's per-hour cost dicts (for covered-hours comparison
        # on the first shadow day, when the shadow feed started
        # mid-day: active cost must then only count the hours that
        # also have shadow data, never the full day).
        shadow_costs_by_hour = _get_dict(
            "powerconsumption", "energy_costs_shadow_by_hour")
        costs_by_hour_today = _get_dict(
            "powerconsumption", "energy_costs_by_hour")
        # Retroactive FULL today-so-far shadow cost: both tariffs'
        # hourly prices for today are known and the active per-hour
        # costs are stored, so the shadow feed starting mid-day does
        # not truncate today's comparison (user: "Gridkosten heute
        # bis jetzt -- Schatten hätte gekostet bis jetzt?").
        _shadow_today_full = None
        try:
            _shadow_items_rt = getattr(self, "shadow_market_items", None)
            if _shadow_items_rt is not None \
                    and _shadow_items_rt.get_current_list() \
                    and costs_by_hour_today:
                _act_today, _, _, _ = Itemlist.get_price_hour_lists(
                    self.market_items.get_current_list())
                _sh_today, _, _, _ = Itemlist.get_price_hour_lists(
                    _shadow_items_rt.get_current_list())
                _tot = 0.0
                _seen = False
                for _hs, _cost_c in costs_by_hour_today.items():
                    _ap = _act_today.get(int(_hs)) \
                        if str(_hs).lstrip("-").isdigit() else None
                    _sp = _sh_today.get(int(_hs)) \
                        if str(_hs).lstrip("-").isdigit() else None
                    if _ap is not None and _sp is not None and float(_ap) > 0:
                        _tot += (float(_cost_c or 0)) * (float(_sp) / float(_ap))
                        _seen = True
                if _seen:
                    _shadow_today_full = _tot
        except Exception:
            _shadow_today_full = None

        # Skip-counter dict from the abort-condition tracking.
        skip_count_by_day = _get_dict("aborts", "skip_count_by_day")
        solar_skip_by_day = skip_count_by_day.get("solar_forecast") if isinstance(skip_count_by_day.get("solar_forecast"), dict) else {}
        economic_skip_by_day = skip_count_by_day.get("economic") if isinstance(skip_count_by_day.get("economic"), dict) else {}
        cheaper_cluster_skip_by_day = skip_count_by_day.get("cheaper_cluster_coming") if isinstance(skip_count_by_day.get("cheaper_cluster_coming"), dict) else {}
        battery_expensive_phase_skip_by_day = skip_count_by_day.get("battery_expensive_phase") if isinstance(skip_count_by_day.get("battery_expensive_phase"), dict) else {}
        soc_target_skip_by_day = skip_count_by_day.get("soc_target") if isinstance(skip_count_by_day.get("soc_target"), dict) else {}
        negative_price_skip_by_day = skip_count_by_day.get("negative_price_ahead") if isinstance(skip_count_by_day.get("negative_price_ahead"), dict) else {}

        # Lifetime skip totals.
        solar_skip_total = sm.get_data("aborts", "solar_forecast_total") or 0
        economic_skip_total = sm.get_data("aborts", "economic_total") or 0
        cheaper_cluster_skip_total = sm.get_data("aborts", "cheaper_cluster_coming_total") or 0
        battery_expensive_phase_skip_total = sm.get_data("aborts", "battery_expensive_phase_total") or 0
        soc_target_skip_total = sm.get_data("aborts", "soc_target_total") or 0
        negative_price_skip_total = sm.get_data("aborts", "negative_price_ahead_total") or 0

        # Battery capacity for cycle calc -- read from StatsManager
        # where seusscore.run_essunit persists it. Victron reports
        # capacity in Ah (changes with state-of-charge / aging), the
        # essunit converts to Wh via the pack voltage; we pull the
        # already-converted value. Falls back to 0 if not yet written
        # (first run before the first essunit cycle); cycles then
        # render as 0 too, which is honest -- we don't fake a number.
        battery_capacity_wh = sm.get_data("ess_unit", "battery_full_wh") or 0
        try:
            battery_capacity_wh = float(battery_capacity_wh)
        except (TypeError, ValueError):
            battery_capacity_wh = 0

        today_iso = date.today().isoformat()
        yesterday_iso = (date.today() - timedelta(days=1)).isoformat()

        def _covered_for_day(iso_date, shadow_v, active_v):
            """Active cost over the shadow-covered part of a day
            (today: covered hours only when the feed started
            mid-day), or None without shadow data."""
            if shadow_v is None:
                return None
            if iso_date == today_iso and _shadow_today_full is not None:
                # Retrocomputed full day-so-far scope.
                return active_v or 0
            if iso_date == today_iso and shadow_costs_by_hour:
                return sum(
                    (costs_by_hour_today.get(h, 0) or 0)
                    for h in shadow_costs_by_hour)
            return active_v or 0

        def _saved_for_day(iso_date, shadow_v, active_v):
            """Saved-vs-shadow for one day (shadow - active), or
            None without shadow data. For TODAY with a mid-day
            shadow-feed start, the active side only counts the
            hours that also have shadow data (covered hours) --
            comparing a partial shadow day against the full active
            day produced nonsense like -2.76 EUR (observed live
            2026-12-28, shadow feed began ~14:50)."""
            covered = _covered_for_day(iso_date, shadow_v, active_v)
            if covered is None:
                return None
            return (shadow_v or 0) - covered

        def _row_for(iso_date):
            charge_wh = battery_charge_by_day.get(iso_date, 0) or 0
            discharge_wh = battery_discharge_by_day.get(iso_date, 0) or 0
            cycles = (charge_wh / battery_capacity_wh) if battery_capacity_wh > 0 else 0
            # Round-trip efficiency only makes sense over completed
            # charge/discharge cycles. When discharge > charge in the
            # range (e.g. battery started high and was net-drained, or
            # the day hasn't seen a real charge yet), the ratio yields
            # nonsense like 155% -- the surplus is energy that was
            # already in the battery before the range started, not a
            # round-trip gain. Mark these as invalid (-1) so the UI
            # can render them as "--" instead of a misleading number.
            if charge_wh > 0 and discharge_wh <= charge_wh:
                rte = discharge_wh / charge_wh * 100.0
            else:
                rte = -1
            _shadow_v = shadow_costs_by_day.get(iso_date)
            if iso_date == today_iso and _shadow_today_full is not None:
                _shadow_v = _shadow_today_full
            # Covered-cost field: None when the retro full-day scope
            # already equals the full day (today) -- the tile then
            # shows the plain full-range Grid Cost, no sub-line.
            _covered_v = _covered_for_day(
                iso_date, _shadow_v,
                costs_by_day.get(iso_date, 0) or 0)
            if iso_date == today_iso and _shadow_today_full is not None:
                _covered_v = None
            # Full-scope flag: this day is completely shadow-covered
            # (sealed day with shadow data, or today via retro).
            _shadow_full = (
                _shadow_v is not None
                and (iso_date != today_iso
                     or _shadow_today_full is not None))
            return {
                "iso": iso_date,
                "consumption_wh": consumption_by_day.get(iso_date, 0),
                "grid_wh": grid_by_day.get(iso_date, 0),
                "grid_export_wh": grid_export_by_day.get(iso_date, 0),
                "pv_wh": pv_by_day.get(iso_date, 0),
                "pv_est_wh": pv_est_by_day.get(iso_date, 0) or 0,
                "battery_charge_wh": charge_wh,
                "battery_discharge_wh": discharge_wh,
                "cost_eur": costs_by_day.get(iso_date, 0),
                # Shadow-tariff twin of cost_eur (same imports at
                # shadow prices; None = no shadow data that day).
                # saved = shadow - active: positive = active cheaper.
                "shadow_cost_eur": _shadow_v,
                "saved_vs_shadow_eur": _saved_for_day(
                    iso_date, _shadow_v,
                    costs_by_day.get(iso_date, 0) or 0),
                "covered_cost_eur": _covered_v,
                "shadow_full": _shadow_full,
                # Battery benefit vs direct grid (cents; None until
                # benefit accounting has a day): avoided discharge
                # value minus grid-charging cost, losses included.
                "battery_benefit_eur": (
                    (batt_avoided_by_day.get(iso_date) or 0)
                    - (batt_grid_cost_by_day.get(iso_date, 0) or 0)
                    if batt_avoided_by_day.get(iso_date) is not None
                    else None),
                "battery_pv_charge_wh": round(
                    batt_pv_charge_by_day.get(iso_date, 0) or 0, 1),
                "battery_grid_charge_wh": round(
                    batt_grid_charge_by_day.get(iso_date, 0) or 0, 1),
                "cycles": round(cycles, 3),
                "rte_pct": round(rte, 1),
                "loss_wh": loss_by_day.get(iso_date, 0) or 0,
                "imbalance_wh": imbalance_by_day.get(iso_date, 0) or 0,
                "solar_skips": int(solar_skip_by_day.get(iso_date, 0)),
                "economic_skips": int(economic_skip_by_day.get(iso_date, 0)),
                "cheaper_cluster_skips": int(cheaper_cluster_skip_by_day.get(iso_date, 0)),
                "battery_expensive_phase_skips": int(battery_expensive_phase_skip_by_day.get(iso_date, 0)),
                "soc_target_skips": int(soc_target_skip_by_day.get(iso_date, 0)),
                "negative_price_skips": int(negative_price_skip_by_day.get(iso_date, 0)),
            }

        # ---- Aggregation helpers for multi-day tabs ----
        def _sum_range(d, start_iso, end_iso):
            """Sum dict values for ISO keys in [start_iso, end_iso] inclusive."""
            return sum(
                (v or 0) for k, v in (d or {}).items()
                if isinstance(k, str) and start_iso <= k <= end_iso
            )

        def _aggregate_range(start, end):
            """Build a stats row for a date range (start..end inclusive)."""
            start_iso = start.isoformat()
            end_iso = end.isoformat()
            charge_wh = _sum_range(battery_charge_by_day, start_iso, end_iso)
            discharge_wh = _sum_range(battery_discharge_by_day, start_iso, end_iso)
            cycles = (charge_wh / battery_capacity_wh) if battery_capacity_wh > 0 else 0
            # Same clamp as _row_for above: discharge > charge means we
            # are draining a pre-existing battery state, not closing a
            # round-trip cycle. Mark as invalid so the UI shows "--".
            if charge_wh > 0 and discharge_wh <= charge_wh:
                rte = discharge_wh / charge_wh * 100.0
            else:
                rte = -1
            # For skip counters in a range we sum across days.
            solar_skips = sum(
                (v or 0) for k, v in (solar_skip_by_day or {}).items()
                if isinstance(k, str) and start_iso <= k <= end_iso
            )
            economic_skips = sum(
                (v or 0) for k, v in (economic_skip_by_day or {}).items()
                if isinstance(k, str) and start_iso <= k <= end_iso
            )
            cheaper_cluster_skips = sum(
                (v or 0) for k, v in (cheaper_cluster_skip_by_day or {}).items()
                if isinstance(k, str) and start_iso <= k <= end_iso
            )
            battery_expensive_phase_skips = sum(
                (v or 0) for k, v in (battery_expensive_phase_skip_by_day or {}).items()
                if isinstance(k, str) and start_iso <= k <= end_iso
            )
            soc_target_skips = sum(
                (v or 0) for k, v in (soc_target_skip_by_day or {}).items()
                if isinstance(k, str) and start_iso <= k <= end_iso
            )
            negative_price_skips = sum(
                (v or 0) for k, v in (negative_price_skip_by_day or {}).items()
                if isinstance(k, str) and start_iso <= k <= end_iso
            )
            _shadow_keys = [
                k for k in (shadow_costs_by_day or {})
                if isinstance(k, str) and start_iso <= k <= end_iso]
            if _shadow_today_full is not None \
                    and start_iso <= today_iso <= end_iso \
                    and today_iso not in _shadow_keys:
                _shadow_keys = _shadow_keys + [today_iso]
            _cost_sum = _sum_range(costs_by_day, start_iso, end_iso)
            _shadow_sum = None
            if _shadow_keys:
                _shadow_sum = sum(
                    (shadow_costs_by_day.get(k, 0) or 0)
                    for k in _shadow_keys if k != today_iso)
                if today_iso in _shadow_keys:
                    _shadow_sum += (
                        _shadow_today_full
                        if _shadow_today_full is not None
                        else (shadow_costs_by_day.get(today_iso, 0) or 0))
            # Saved compares like with like: active cost only over
            # shadow-covered days (today: covered hours only, see
            # _saved_for_day) -- never full-range active vs partial
            # shadow sums.
            _saved_sum = None
            _covered_cost = None
            if _shadow_sum is not None:
                _covered_active = sum(
                    (costs_by_day.get(k, 0) or 0)
                    for k in _shadow_keys if k != today_iso)
                if today_iso in _shadow_keys:
                    if _shadow_today_full is not None:
                        # Retrocomputed full day-so-far scope.
                        _covered_active += (
                            costs_by_day.get(today_iso, 0) or 0)
                    elif shadow_costs_by_hour:
                        _covered_active += sum(
                            (costs_by_hour_today.get(h, 0) or 0)
                            for h in shadow_costs_by_hour)
                    else:
                        _covered_active += (
                            costs_by_day.get(today_iso, 0) or 0)
                _saved_sum = _shadow_sum - _covered_active
                _covered_cost = _covered_active
            _batt_keys = [
                k for k in (batt_avoided_by_day or {})
                if isinstance(k, str) and start_iso <= k <= end_iso]
            _benefit_sum = None
            if _batt_keys:
                _benefit_sum = (
                    sum((batt_avoided_by_day.get(k, 0) or 0)
                        for k in _batt_keys)
                    - sum((batt_grid_cost_by_day.get(k, 0) or 0)
                          for k in _batt_keys))
            _pv_charge_sum = sum(
                (batt_pv_charge_by_day.get(k, 0) or 0)
                for k in _batt_keys) if _batt_keys else 0
            _grid_charge_sum = sum(
                (batt_grid_charge_by_day.get(k, 0) or 0)
                for k in _batt_keys) if _batt_keys else 0
            # Full-scope flag for the range: every day with active
            # cost data in range also has shadow data (today counts
            # via the retro computation).
            _shadow_full_range = bool(_shadow_keys) and all(
                (k in shadow_costs_by_day
                 or (k == today_iso and _shadow_today_full is not None))
                for k in (costs_by_day or {})
                if isinstance(k, str) and start_iso <= k <= end_iso
                and (costs_by_day.get(k) or 0))
            return {
                "iso": f"{start_iso} \u2192 {end_iso}",
                "consumption_wh": _sum_range(consumption_by_day, start_iso, end_iso),
                "grid_wh": _sum_range(grid_by_day, start_iso, end_iso),
                "grid_export_wh": _sum_range(grid_export_by_day, start_iso, end_iso),
                "pv_wh": _sum_range(pv_by_day, start_iso, end_iso),
                "pv_est_wh": _sum_range(pv_est_by_day, start_iso, end_iso),
                "battery_charge_wh": charge_wh,
                "battery_discharge_wh": discharge_wh,
                "cost_eur": _cost_sum,
                "shadow_cost_eur": _shadow_sum,
                "saved_vs_shadow_eur": _saved_sum,
                "covered_cost_eur": _covered_cost,
                "shadow_full": _shadow_full_range,
                "battery_benefit_eur": _benefit_sum,
                "battery_pv_charge_wh": round(_pv_charge_sum, 1),
                "battery_grid_charge_wh": round(_grid_charge_sum, 1),
                "cycles": round(cycles, 3),
                "rte_pct": round(rte, 1),
                "loss_wh": _sum_range(loss_by_day, start_iso, end_iso),
                "imbalance_wh": _sum_range(imbalance_by_day, start_iso, end_iso),
                "solar_skips": int(solar_skips),
                "economic_skips": int(economic_skips),
                "cheaper_cluster_skips": int(cheaper_cluster_skips),
                "battery_expensive_phase_skips": int(battery_expensive_phase_skips),
                "soc_target_skips": int(soc_target_skips),
                "negative_price_skips": int(negative_price_skips),
            }

        today = date.today()
        # Last 7 days = today minus 6 .. today
        week_row = _aggregate_range(today - timedelta(days=6), today)
        # Current calendar month: month-start to today
        month_start = today.replace(day=1)
        month_row = _aggregate_range(month_start, today)
        # Current calendar year: Jan 1 to today
        year_start = today.replace(month=1, day=1)
        year_row = _aggregate_range(year_start, today)

        # ---- Chart series ----
        # Hourly arrays for the intraday chart. 24 slots in Wh; missing
        # slots default to 0.
        hourly_by_day = _get_dict("powerconsumption", "hourly_wh_by_day")
        hourly_today = hourly_by_day.get(today_iso) or [0] * 24
        if not isinstance(hourly_today, list) or len(hourly_today) != 24:
            hourly_today = [0] * 24
        # Defensive: zero out FUTURE hours in today's array. Without
        # this, if the hourly_wh_by_day dict still has yesterday's
        # 24-hour array under today's key (because the seed-on-rollover
        # added in this version hadn't run yet for the day this
        # process started in, or because save_hour() updated only one
        # slot leaving the others stale), the intraday chart would
        # show e.g. a "today 23:00" bar at 14:00 from leftover
        # yesterday data. After the next clean midnight rollover this
        # is moot, but we keep the filter so the chart is correct
        # immediately after a deploy / restart too.
        hourly_today = list(hourly_today)
        from datetime import datetime as _dt
        cur_hour = _dt.now().hour
        for h in range(cur_hour + 1, 24):
            hourly_today[h] = 0
        # The CURRENT hour is still running -- save_hour() only commits
        # the bucket value at hour rollover, so hourly_today[cur_hour]
        # is 0 until then. Patch in the live in-progress value from
        # `hourly_wh` (a [wh_so_far, hour_start_timestamp] pair) so the
        # chart shows a growing bar for the running hour instead of an
        # empty slot. Only override when we don't already have a real
        # commit -- a non-zero stored value means the hour rolled over
        # mid-update and the live counter is now zero / next-hour.
        try:
            live_pair = sm.get_data("powerconsumption", "hourly_wh")
            if isinstance(live_pair, (list, tuple)) and live_pair:
                live_wh = float(live_pair[0]) if live_pair[0] is not None else 0.0
                if live_wh > 0 and (
                    hourly_today[cur_hour] is None
                    or hourly_today[cur_hour] == 0
                ):
                    hourly_today[cur_hour] = round(live_wh, 2)
        except Exception:
            pass
        hourly_yesterday = hourly_by_day.get(yesterday_iso) or [0] * 24
        if not isinstance(hourly_yesterday, list) or len(hourly_yesterday) != 24:
            hourly_yesterday = [0] * 24

        # 30-day daily history series.
        history_days = []
        for offset in range(29, -1, -1):
            d = (today - timedelta(days=offset)).isoformat()
            history_days.append({
                "iso": d,
                "consumption_wh": consumption_by_day.get(d, 0) or 0,
                "grid_wh": grid_by_day.get(d, 0) or 0,
                "pv_wh": pv_by_day.get(d, 0) or 0,
                "pv_est_wh": pv_est_by_day.get(d, 0) or 0,
            })

        # SVG charts -- generated server-side so they work without
        # Chart.js (no internet at the VenusOS host).
        try:
            _est_today_live = sm.get_data(
                "powerconsumption", "daily_pv_estimated_wh") or 0
            if history_days and isinstance(_est_today_live, (int, float)) \
                    and _est_today_live > 0 \
                    and history_days[-1]["iso"] == today_iso \
                    and not history_days[-1]["pv_est_wh"]:
                history_days[-1]["pv_est_wh"] = round(float(_est_today_live), 2)
        except Exception:
            pass
        # Reference day the charge bridge check / discharge reserve use
        # (worst of the recent days), so the page shows what the control
        # actually budgets with.
        consumption_reference = None
        try:
            from core.conditions import Conditions
            ref_profile, ref_day, ref_total = (
                Conditions.reference_consumption_day(hourly_by_day))
            if ref_profile is not None:
                consumption_reference = {
                    "day": ref_day,
                    "wh": round(ref_total, 1),
                    "hourly": [round(float(v or 0), 1) for v in ref_profile],
                }
        except Exception as e:
            self.logger.log.debug(f"consumption reference unavailable: {e}")

        intraday_svg = self._render_intraday_svg(hourly_today, hourly_yesterday)
        history_svg = self._render_history_svg(history_days)
        # Solar forecast vs. actual chart -- one line for the morning
        # forecast openmeteo captured for each past day, one line for
        # the actual PV yield on that day. Lets the user see how well
        # the adjustment factor is tracking reality. We only feed
        # COMPLETED days (today excluded), so partial-day comparisons
        # don't muddy the picture.
        solar_forecast_by_day = sm.get_data(
            "solar", "forecast_pv_wh_by_day"
        ) or {}
        if not isinstance(solar_forecast_by_day, dict):
            solar_forecast_by_day = {}
        solar_history_svg = self._render_solar_history_svg(
            history_days, solar_forecast_by_day, today_iso
        )

        # Today's solar chart -- two cumulative curves over the day:
        # the morning forecast (frozen at openmeteo's first run today)
        # and the actual PV yield as it accumulates. Renders nothing
        # useful before sunrise / first forecast run, but starts
        # showing daylight as soon as either side has data.
        forecast_hourly_by_day = sm.get_data(
            "solar", "forecast_hourly_wh_by_day"
        ) or {}
        if not isinstance(forecast_hourly_by_day, dict):
            forecast_hourly_by_day = {}
        forecast_hourly_today = forecast_hourly_by_day.get(today_iso) or [0] * 24
        if not isinstance(forecast_hourly_today, list) or len(forecast_hourly_today) != 24:
            forecast_hourly_today = [0] * 24

        # Display-only smoothing of the frozen forecast curve: the
        # per-hour cloud-cover factors make it jump hour to hour.
        # 3-point moving average, rescaled to the original daily
        # total so the chart neither gains nor loses energy. Stored
        # forecast values and all control calculations are untouched.
        if any(forecast_hourly_today):
            _orig_total = sum(forecast_hourly_today)
            _smoothed = []
            for _i in range(24):
                _lo = max(0, _i - 1)
                _hi = min(23, _i + 1)
                _smoothed.append(
                    sum(forecast_hourly_today[_lo:_hi + 1]) / (_hi - _lo + 1))
            _sm_total = sum(_smoothed)
            if _sm_total > 0:
                _f = _orig_total / _sm_total
                forecast_hourly_today = [v * _f for v in _smoothed]

        pv_hour_today_dict = sm.get_data(
            "powerconsumption", "pv_wh_by_hour_today"
        ) or {}
        if not isinstance(pv_hour_today_dict, dict):
            pv_hour_today_dict = {}
        # Convert {"0": wh, "1": wh, ...} -> [24]
        actual_hourly_today = [0.0] * 24
        for hkey, v in pv_hour_today_dict.items():
            try:
                idx = int(hkey)
                if 0 <= idx < 24 and isinstance(v, (int, float)):
                    actual_hourly_today[idx] = float(v)
            except (ValueError, TypeError):
                pass

        # The current-hour bucket only commits at the hour rollover, so
        # while a sunny hour is still running the cumulative chart lags
        # by however much PV was just produced. Pull the live daily PV
        # total (which IS updated continuously, including the fix47
        # forward-counter override) and adopt the difference into the
        # current hour. Net effect: the chart matches the "PV today"
        # tile in real time instead of stair-stepping at hour boundaries.
        try:
            from datetime import datetime as _dt
            cur_h = _dt.now().hour
            daily_pv_total = sm.get_data("powerconsumption", "daily_pv_wh") or 0
            if isinstance(daily_pv_total, (int, float)) and daily_pv_total > 0:
                committed_sum = sum(actual_hourly_today[:cur_h])
                live_current_hour = max(
                    0.0, float(daily_pv_total) - committed_sum
                )
                # Only override if it's larger than the committed bucket;
                # we never want to shrink a known value.
                if live_current_hour > actual_hourly_today[cur_h]:
                    actual_hourly_today[cur_h] = live_current_hour
        except Exception:
            pass

        pv_est_hour_dict = sm.get_data(
            "powerconsumption", "pv_est_wh_by_hour_today"
        ) or {}
        if not isinstance(pv_est_hour_dict, dict):
            pv_est_hour_dict = {}
        est_hourly_today = [0.0] * 24
        for hkey, v in pv_est_hour_dict.items():
            try:
                idx = int(hkey)
                if 0 <= idx < 24 and isinstance(v, (int, float)):
                    est_hourly_today[idx] = float(v)
            except (ValueError, TypeError):
                pass
        today_solar_svg = self._render_today_solar_svg(
            forecast_hourly_today, actual_hourly_today
        , est_hourly_today)

        # Grid-demand snapshot for the peak section: live quarter /
        # gate state from the ess-state mirror, persisted month peak
        # from StatsManager as fallback.
        grid_demand_stats = {}
        try:
            grid_demand_stats = dict(
                (self._ess_state or {}).get("grid_demand") or {})
        except Exception:
            grid_demand_stats = {}
        if not grid_demand_stats:
            try:
                _mk = sm.get_data("griddemand", "month_key")
                grid_demand_stats = {
                    "month_peak_w": float(
                        sm.get_data("griddemand", "month_peak_w") or 0.0),
                    "month_key": (f"{int(_mk)//100:04d}-{int(_mk)%100:02d}"
                                  if isinstance(_mk, (int, float))
                                  and not isinstance(_mk, bool) else None),
                }
            except Exception:
                grid_demand_stats = {}

        stats_data = {
            "today": _row_for(today_iso),
            "yesterday": _row_for(yesterday_iso),
            "week": week_row,
            "month": month_row,
            "year": year_row,
            "history_days_available": len([
                k for k in consumption_by_day.keys()
                if isinstance(k, str) and k != today_iso
            ]),
            "battery_capacity_wh": battery_capacity_wh,
            "shadow_first_date": (
                min((k for k in shadow_costs_by_day
                     if isinstance(k, str)), default=None)),
            "solar_skip_total": int(solar_skip_total),
            "economic_skip_total": int(economic_skip_total),
            "cheaper_cluster_skip_total": int(cheaper_cluster_skip_total),
            "battery_expensive_phase_skip_total": int(battery_expensive_phase_skip_total),
            "soc_target_skip_total": int(soc_target_skip_total),
            "negative_price_skip_total": int(negative_price_skip_total),
            "grid_demand": grid_demand_stats,
            "intraday_svg": intraday_svg,
            "consumption_reference": consumption_reference,
            "history_svg": history_svg,
            "solar_history_svg": solar_history_svg,
            "today_solar_svg": today_solar_svg,
            # Solar forecast snapshot for the tile section. Two
            # values that don't pretend to be the same thing:
            #
            #   today_wh         = the morning forecast for today,
            #                      frozen at the first openmeteo run
            #                      of the day. Static for the rest
            #                      of the day -- this is "what we
            #                      expected this morning".
            #   measured_today_wh= cumulative PV yield since 00:00
            #                      (PowerConsumption.daily_pv_wh,
            #                      GX-bus integrated). Grows over
            #                      the day -- this is "what we
            #                      actually got so far".
            #
            # Previously the tile also showed a "Rest Today" derived
            # from `forecast_today_wh - measured_today_wh`, which
            # itself was the HYBRID `pv_measured_today_wh +
            # rest_today_final` rebuilt by openmeteo on every run.
            # That made "Forecast Today" converge to the actual
            # value over the day (rest_today_final shrinks as the
            # day passes), which is mathematically tidy but
            # destroys the tile's information value -- by 23:59 it
            # always equals "Measured Today" exactly, no matter how
            # off the morning forecast was. The frozen morning
            # forecast preserves that comparison.
            #
            # The frozen value lives in statsmanager('solar',
            # 'forecast_pv_wh_by_day') under today's ISO date,
            # written write-once by openmeteo on the first run of
            # the day. None until the first run completes.
            #
            # If the snapshot is 0 or missing (e.g. the morning's
            # primary provider failed and no fallback succeeded yet
            # to write the day's snapshot), fall back to the live
            # `forecast_today_wh` field, which the active provider
            # updates every evaluation cycle. A zero day-forecast is
            # physically implausible outside polar night, so treating
            # it as "snapshot not captured yet" is the right thing.
            "solar_forecast": (lambda: {
                "today_wh": (
                    (sm.get_data("solar", "forecast_pv_wh_by_day") or {})
                    .get(today_iso)
                    or sm.get_data("solar", "forecast_today_wh")
                ),
                "tomorrow_wh": sm.get_data("solar", "forecast_tomorrow_wh"),
                "measured_today_wh": pv_by_day.get(today_iso, 0) or 0,
                "adjustment_factor": (sm.get_data("solar", "adjustment_factor") or [None])[0],
                "efficiency_pct": (sm.get_data("solar", "efficiency") or [None])[0],
                # Cloud-cover averages from open-meteo for context.
                # GTI already factors clouds into yield, but exposing
                # the % helps the user see WHY a forecast is low on a
                # given day.
                "cloudcover_today_avg_pct": sm.get_data(
                    "solar", "cloudcover_today_avg_pct"
                ),
                "cloudcover_tomorrow_avg_pct": sm.get_data(
                    "solar", "cloudcover_tomorrow_avg_pct"
                ),
                # Currently active forecast provider -- set by the
                # base class each time a provider successfully runs.
                # We pre-format the age string here instead of in the
                # template, both to avoid an import inside the .tpl
                # and to keep "X min ago" / "Y h ago" in one place.
                "active_provider": (lambda ap=sm.get_data("solar", "active_provider"): {
                    "name": ap.get("name") if isinstance(ap, dict) else None,
                    "age_str": (
                        (lambda age_min: (
                            "just now" if age_min < 1
                            else f"{age_min} min ago" if age_min < 60
                            else f"{age_min // 60} h ago"
                        ))(int((time.time() - ap["ts"]) / 60))
                        if isinstance(ap, dict)
                            and isinstance(ap.get("ts"), (int, float))
                            and ap["ts"] > 0
                        else None
                    ),
                })(),
            })(),
            # Per-hour energy balance for today: list of 24 dicts with
            # hour, loss_wh, imbalance_wh. Hour slots without data show
            # 0 so the table always has 24 rows. Lets the user spot
            # WHEN during the day the balance went negative -- a steady
            # sensor offset shows up in every hour, while a bug tied to
            # a specific event (e.g. inverter standby at night) shows
            # up only in those hours.
            "hourly_balance": [
                {
                    "hour": h,
                    "loss_wh": float(loss_by_hour_today.get(str(h), 0) or 0),
                    "imbalance_wh": float(imbalance_by_hour_today.get(str(h), 0) or 0),
                }
                for h in range(24)
            ],
            # Battery sessions: continuous charge/discharge phases that
            # ignore midnight rollover. The `current` dict shows what's
            # happening right now (or empty if idle); `history` is the
            # last 7 days of finalised sessions. Lets the user see the
            # actual energy moved through the battery in one cycle
            # rather than chopped at midnight.
            "battery_sessions": (lambda: {
                "current": (
                    sm.get_data("powerconsumption", "battery_session_current")
                    if isinstance(
                        sm.get_data("powerconsumption", "battery_session_current"),
                        dict,
                    )
                    else {}
                ),
                "history": (
                    (sm.get_data("powerconsumption", "battery_session_history") or {}).get("items", [])
                    if isinstance(
                        sm.get_data("powerconsumption", "battery_session_history"),
                        dict,
                    )
                    else []
                ),
            })(),
        }

        return template('stats', stats=stats_data, base_path=self.base_path, instance_label=self._instance_info()[0], instance_mode=self._instance_info()[1],
                        version=version.__version__, root=self.view_path,
                        public_ws_port=_public_ws_port())

    # ------------------------------------------------------------------
    # SVG chart helpers for the stats page. Server-side rendering keeps
    # the page working in offline LAN setups (typical VenusOS).
    # ------------------------------------------------------------------

    # Shared chart width so the Intraday, History and Solar History
    # charts all line up vertically on the stats page. Internal layout
    # within each chart adapts to fit this width.
    STATS_CHART_W = 920

    @staticmethod
    def _render_intraday_svg(today_arr, yesterday_arr):
        """
        24-hour bar chart, today (blue) overlaid on yesterday (grey).
        Layout matches the price chart in style: SVG, border, fixed
        width per hour. Each hour's pair of bars is wrapped in a <g>
        with a <title> child so the user can hover for the exact
        Today/Yesterday Wh numbers -- otherwise yesterday's bar gets
        completely hidden when today's value is larger (today is fully
        opaque blue and is drawn on top of the same x-position as
        yesterday's grey bar).
        """
        # Width is allocated to the chart area uniformly across the
        # 24 hours; bar_w and gap_w adapt so the total matches
        # STATS_CHART_W. The +50 left/right margin is for the y-axis
        # tick labels (40px) and a small right padding (10px).
        chart_w = SEUSSWeb.STATS_CHART_W - 50
        bar_w_total = chart_w / 24.0
        gap_w = 8
        bar_w = max(8.0, bar_w_total - gap_w)
        chart_h = 200
        baseline_y = chart_h + 20  # leaves room for x-axis labels
        svg_h = baseline_y + 25

        max_v = max(max(today_arr or [0]), max(yesterday_arr or [0]), 1)
        scale = chart_h / max_v if max_v > 0 else 1.0

        parts = [
            f'<svg width="{SEUSSWeb.STATS_CHART_W}" height="{svg_h}" '
            f'xmlns="http://www.w3.org/2000/svg" '
            f'style="border:1px solid #ccc; background:#fff;">',
            # Y-axis grid: 4 horizontal reference lines + scale labels.
        ]
        for frac, label in [(0.0, "0"), (0.25, ""), (0.5, ""), (0.75, ""),
                            (1.0, f"{int(max_v)}")]:
            y = baseline_y - chart_h * frac
            parts.append(
                f'<line x1="40" y1="{y}" x2="{chart_w + 40}" y2="{y}" '
                f'stroke="#eee" stroke-width="1"/>'
            )
            if label:
                parts.append(
                    f'<text x="38" y="{y + 4}" font-size="10" '
                    f'text-anchor="end" fill="#666">{label}</text>'
                )

        # Bars: yesterday (grey) drawn first, today (blue) drawn second
        # so today wins overlap. Each pair shares its hour slot. We
        # wrap the pair in a <g> with a <title> so the user can hover
        # to see the actual Wh values -- without this, yesterday is
        # invisible whenever today >= yesterday.
        for h in range(24):
            x_base = 40 + h * bar_w_total
            y_h = today_arr[h] or 0
            y_h_y = yesterday_arr[h] or 0

            tooltip = (
                f"{h:02d}:00  Today: {y_h:.0f} Wh  Yesterday: {y_h_y:.0f} Wh"
            )
            tooltip = (tooltip
                       .replace("&", "&amp;")
                       .replace("<", "&lt;")
                       .replace(">", "&gt;"))

            group_parts = [f'<g><title>{tooltip}</title>']

            # Yesterday: full-width grey, behind
            if y_h_y > 0:
                bar_h = y_h_y * scale
                group_parts.append(
                    f'<rect x="{x_base}" y="{baseline_y - bar_h}" '
                    f'width="{bar_w}" height="{bar_h}" '
                    f'fill="#bbb" opacity="0.55"/>'
                )
            # Today: same full width, shifted a few px to the right
            # so the yesterday bar peeks out on the left side and
            # both values stay readable when today >= yesterday.
            if y_h > 0:
                bar_h = y_h * scale
                today_x = x_base + 4
                group_parts.append(
                    f'<rect x="{today_x}" y="{baseline_y - bar_h}" '
                    f'width="{bar_w}" height="{bar_h}" '
                    f'fill="#4285f4"/>'
                )
            # Invisible hover-target rectangle so the tooltip fires
            # over the entire hour slot, not just where bars exist.
            # Pointer-events:all + fill:transparent gives us a hit
            # target that doesn't paint anything visible.
            group_parts.append(
                f'<rect x="{x_base}" y="0" '
                f'width="{bar_w}" height="{baseline_y}" '
                f'fill="transparent" pointer-events="all"/>'
            )
            group_parts.append('</g>')
            parts.extend(group_parts)

            # Hour label below the bar (outside the <g> so the tooltip
            # of one hour doesn't trigger when hovering the label of
            # the neighbour).
            parts.append(
                f'<text x="{x_base + bar_w / 2}" y="{baseline_y + 14}" '
                f'font-size="10" text-anchor="middle" fill="#444">'
                f'{h:02d}</text>'
            )

        # Legend: bottom right
        legend_y = svg_h - 5
        parts.append(
            f'<rect x="{chart_w - 110}" y="{legend_y - 12}" '
            f'width="10" height="10" fill="#bbb" opacity="0.55"/>'
            f'<text x="{chart_w - 95}" y="{legend_y - 3}" font-size="10" '
            f'fill="#444">Yesterday</text>'
            f'<rect x="{chart_w - 40}" y="{legend_y - 12}" '
            f'width="10" height="10" fill="#4285f4"/>'
            f'<text x="{chart_w - 25}" y="{legend_y - 3}" font-size="10" '
            f'fill="#444">Today</text>'
        )
        # Y-axis title
        parts.append(
            f'<text x="10" y="20" font-size="11" fill="#666">Wh</text>'
        )
        parts.append('</svg>')
        return ''.join(parts)

    @staticmethod
    def _render_history_svg(history_days):
        """
        Multi-line chart over 30 days: consumption (blue), grid import
        (red), PV (green). Lines are polylines without smoothing for
        clarity.
        """
        if not history_days:
            return '<p style="color:#888;">No history data.</p>'

        chart_w = SEUSSWeb.STATS_CHART_W
        chart_h = 220
        margin_left = 50
        margin_right = 20
        margin_top = 20
        margin_bottom = 40
        plot_w = chart_w - margin_left - margin_right
        plot_h = chart_h - margin_top - margin_bottom

        consumption = [d["consumption_wh"] for d in history_days]
        grid = [d["grid_wh"] for d in history_days]
        pv = [d["pv_wh"] for d in history_days]
        # Measured + balance-reconstructed PV (feed-dropout days). Only
        # drawn when any day actually has a reconstructed share.
        pv_est = [d.get("pv_est_wh", 0) or 0 for d in history_days]
        pv_total = [p + e for p, e in zip(pv, pv_est)]
        have_est = any(e > 0 for e in pv_est)
        max_v = max(max(consumption + grid + pv_total), 1)

        n = len(history_days)
        x_step = plot_w / max(n - 1, 1)

        def _polyline(values, color, dash=None):
            pts = []
            for i, v in enumerate(values):
                x = margin_left + i * x_step
                y = margin_top + plot_h - (v / max_v) * plot_h
                pts.append(f"{x:.1f},{y:.1f}")
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ''
            return (
                f'<polyline points="{" ".join(pts)}" fill="none" '
                f'stroke="{color}" stroke-width="2"{dash_attr}/>'
            )

        parts = [
            f'<svg width="{chart_w}" height="{chart_h}" '
            f'xmlns="http://www.w3.org/2000/svg" '
            f'style="border:1px solid #ccc; background:#fff;">',
        ]
        # Y-axis grid + labels (5 levels)
        for frac in [0.0, 0.25, 0.5, 0.75, 1.0]:
            y = margin_top + plot_h - frac * plot_h
            parts.append(
                f'<line x1="{margin_left}" y1="{y}" '
                f'x2="{chart_w - margin_right}" y2="{y}" '
                f'stroke="#eee" stroke-width="1"/>'
            )
            label_v = int(frac * max_v)
            parts.append(
                f'<text x="{margin_left - 5}" y="{y + 4}" font-size="10" '
                f'text-anchor="end" fill="#666">{label_v}</text>'
            )
        # X-axis labels: every 5th day (MM-DD)
        for i, d in enumerate(history_days):
            if i % 5 == 0 or i == n - 1:
                x = margin_left + i * x_step
                parts.append(
                    f'<text x="{x}" y="{chart_h - margin_bottom + 14}" '
                    f'font-size="10" text-anchor="middle" fill="#444">'
                    f'{d["iso"][5:]}</text>'  # MM-DD
                )

        parts.append(_polyline(consumption, "#4285f4"))   # blue
        parts.append(_polyline(grid, "#d04040"))          # red
        parts.append(_polyline(pv, "#2a8a2a"))            # green
        if have_est:
            # Dashed green: measured + reconstructed -- the true
            # production on days where the PV feed was (partly) down.
            parts.append(_polyline(pv_total, "#2a8a2a", dash="5,4"))

        # Per-day hover targets. Each day gets a thin vertical strip
        # spanning the full plot height with a <title> showing all
        # three numbers. Without these, hovering the lines themselves
        # only fires on the exact pixels the polyline passes through,
        # which is fiddly. The strip is transparent, full-height, and
        # only catches the pointer when actually over it.
        strip_w = max(2.0, x_step)
        for i, d in enumerate(history_days):
            x_center = margin_left + i * x_step
            x_strip = x_center - strip_w / 2.0
            tooltip = (
                f'{d["iso"]}  '
                f'Consumption: {consumption[i]:.0f} Wh  '
                f'Grid: {grid[i]:.0f} Wh  '
                f'PV: {pv[i]:.0f} Wh'
            )
            if pv_est[i] > 0:
                tooltip += f'  (+{pv_est[i]:.0f} Wh rec.)' 
            tooltip = (tooltip
                       .replace("&", "&amp;")
                       .replace("<", "&lt;")
                       .replace(">", "&gt;"))
            parts.append(
                f'<g><title>{tooltip}</title>'
                f'<rect x="{x_strip}" y="{margin_top}" '
                f'width="{strip_w}" height="{plot_h}" '
                f'fill="transparent" pointer-events="all"/>'
                f'</g>'
            )

        # Legend top right
        lx = chart_w - margin_right - 220
        ly = margin_top + 5
        parts.append(
            f'<rect x="{lx}" y="{ly}" width="14" height="3" fill="#4285f4"/>'
            f'<text x="{lx + 18}" y="{ly + 5}" font-size="10" fill="#444">Consumption</text>'
            f'<rect x="{lx + 90}" y="{ly}" width="14" height="3" fill="#d04040"/>'
            f'<text x="{lx + 108}" y="{ly + 5}" font-size="10" fill="#444">Grid Import</text>'
            f'<rect x="{lx + 175}" y="{ly}" width="14" height="3" fill="#2a8a2a"/>'
            f'<text x="{lx + 193}" y="{ly + 5}" font-size="10" fill="#444">PV</text>'
        )
        if have_est:
            parts.append(
                f'<line x1="{lx + 210}" y1="{ly + 1}" x2="{lx + 224}" y2="{ly + 1}" '
                f'stroke="#2a8a2a" stroke-width="3" stroke-dasharray="4,3"/>'
                f'<text x="{lx + 228}" y="{ly + 5}" font-size="10" fill="#444">PV+rec</text>'
            )
        # Y-axis title
        parts.append(
            f'<text x="10" y="{margin_top + 5}" font-size="11" fill="#666">Wh / day</text>'
        )
        parts.append('</svg>')
        return ''.join(parts)

    @staticmethod
    def _render_solar_history_svg(history_days, forecast_by_day, today_iso):
        """
        Forecast vs. actual PV yield over the retention window. Two
        lines plotted on the same axes:

        * solid green: actual PV yield per day (`pv_wh_by_day`,
          captured at midnight rollover by powerconsumption.save_day)
        * dashed orange: morning forecast for that day
          (`forecast_pv_wh_by_day`, captured by openmeteo on the
          first forecast run of each day)

        Today IS included even though its actual is partial-day, so a
        fresh deployment shows life immediately on the chart instead
        of a "No history yet" placeholder for the whole first day.
        The rightmost point will appear "below forecast" until the
        day completes -- the per-day hover tooltip carries the exact
        numbers so it's easy to confirm.

        Each day gets a vertical hover strip with a <title> showing
        forecast + actual + delta, matching the style of the other
        history chart on this page.
        """
        # Build the aligned series by ISO date. We only plot days
        # where BOTH a forecast and an actual exist -- a day with
        # actual-but-no-forecast (e.g. forecasts disabled at the
        # time) would draw a phantom 0 on the dashed line, and a
        # day with forecast-but-no-actual would do the inverse.
        # Pulling from history_days preserves the same ordering
        # and date filtering as the main 30-day chart.
        #
        # Today IS included even though its actual is partial-day --
        # this trades a temporary visual "below forecast" on the
        # rightmost point for immediate feedback that the data
        # pipeline is alive (otherwise a fresh deployment would just
        # show "No history yet" for the whole first day, which is
        # disorienting). The hover tooltip carries the precise number
        # so anyone curious can confirm the day-in-progress effect.
        rows = []
        for d in history_days:
            iso = d.get("iso")
            if not iso:
                continue
            forecast_v = forecast_by_day.get(iso)
            actual_v = d.get("pv_wh")
            if forecast_v is None or actual_v is None:
                continue
            est_v = float(d.get("pv_est_wh", 0) or 0)
            rows.append((iso, float(forecast_v), float(actual_v), est_v))

        if not rows:
            return (
                '<p style="color:#888;">'
                'No solar forecast history yet. The chart will populate as '
                "the active provider's morning forecast accumulates day by day."
                '</p>'
            )

        chart_w = SEUSSWeb.STATS_CHART_W
        chart_h = 220
        margin_left = 50
        margin_right = 20
        margin_top = 20
        margin_bottom = 40
        plot_w = chart_w - margin_left - margin_right
        plot_h = chart_h - margin_top - margin_bottom

        forecast_vals = [r[1] for r in rows]
        actual_vals = [r[2] for r in rows]
        # Actual + balance-reconstructed share (PV-feed dropout days).
        est_vals = [r[3] for r in rows]
        total_vals = [a + e for a, e in zip(actual_vals, est_vals)]
        have_est = any(e > 0 for e in est_vals)
        max_v = max(max(forecast_vals + total_vals), 1)

        n = len(rows)
        x_step = plot_w / max(n - 1, 1)

        def _polyline(values, color, dash=None):
            """
            Render polyline AND circle markers at each data point.
            Polyline alone is invisible when there is only ONE
            datapoint (which is the normal case on day 1 of running
            this feature -- the user sees "no history" even though
            the data is there). Markers anchor the eye for the few-
            day case as well.
            """
            pts = []
            circles = []
            for i, v in enumerate(values):
                x = margin_left + i * x_step
                y = margin_top + plot_h - (v / max_v) * plot_h
                pts.append(f"{x:.1f},{y:.1f}")
                circles.append(
                    f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" '
                    f'fill="{color}"/>'
                )
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ''
            polyline = (
                f'<polyline points="{" ".join(pts)}" fill="none" '
                f'stroke="{color}" stroke-width="2"{dash_attr}/>'
            )
            return polyline + "".join(circles)

        parts = [
            f'<svg width="{chart_w}" height="{chart_h}" '
            f'xmlns="http://www.w3.org/2000/svg" '
            f'style="border:1px solid #ccc; background:#fff;">',
        ]
        # Y-axis grid + labels (5 levels)
        for frac in [0.0, 0.25, 0.5, 0.75, 1.0]:
            y = margin_top + plot_h - frac * plot_h
            parts.append(
                f'<line x1="{margin_left}" y1="{y}" '
                f'x2="{chart_w - margin_right}" y2="{y}" '
                f'stroke="#eee" stroke-width="1"/>'
            )
            label_v = int(frac * max_v)
            parts.append(
                f'<text x="{margin_left - 5}" y="{y + 4}" font-size="10" '
                f'text-anchor="end" fill="#666">{label_v}</text>'
            )
        # X-axis labels: every 5th day (MM-DD)
        for i, (iso, _f, _a, _e) in enumerate(rows):
            if i % 5 == 0 or i == n - 1:
                x = margin_left + i * x_step
                parts.append(
                    f'<text x="{x}" y="{chart_h - margin_bottom + 14}" '
                    f'font-size="10" text-anchor="middle" fill="#444">'
                    f'{iso[5:]}</text>'  # MM-DD
                )

        # Forecast: dashed orange.
        parts.append(_polyline(forecast_vals, "#e09020", dash="6,3"))
        # Actual: solid green (matching the PV colour used elsewhere).
        parts.append(_polyline(actual_vals, "#2a8a2a"))
        if have_est:
            # Dashed green: actual + reconstructed = true production on
            # days where the PV feed was (partly) blind.
            parts.append(_polyline(total_vals, "#2a8a2a", dash="5,4"))

        # Per-day hover strips with forecast / actual / delta tooltip.
        strip_w = max(2.0, x_step)
        for i, (iso, f_v, a_v, e_v) in enumerate(rows):
            x_center = margin_left + i * x_step
            x_strip = x_center - strip_w / 2.0
            total_v = a_v + e_v
            delta = total_v - f_v
            sign = "+" if delta >= 0 else ""
            tooltip = (
                f'{iso}  '
                f'Forecast: {f_v:.0f} Wh  '
                f'Actual: {a_v:.0f} Wh  '
            )
            if e_v > 0:
                tooltip += f'Reconstructed: +{e_v:.0f} Wh  '
            tooltip += f'Delta: {sign}{delta:.0f} Wh' 
            tooltip = (tooltip
                       .replace("&", "&amp;")
                       .replace("<", "&lt;")
                       .replace(">", "&gt;"))
            parts.append(
                f'<g><title>{tooltip}</title>'
                f'<rect x="{x_strip}" y="{margin_top}" '
                f'width="{strip_w}" height="{plot_h}" '
                f'fill="transparent" pointer-events="all"/>'
                f'</g>'
            )

        # Legend top right
        lx = chart_w - margin_right - 220
        ly = margin_top + 5
        parts.append(
            f'<rect x="{lx}" y="{ly}" width="14" height="3" fill="#e09020"/>'
            f'<text x="{lx + 18}" y="{ly + 5}" font-size="10" fill="#444">Forecast (morning)</text>'
            f'<rect x="{lx + 130}" y="{ly}" width="14" height="3" fill="#2a8a2a"/>'
            f'<text x="{lx + 148}" y="{ly + 5}" font-size="10" fill="#444">Actual</text>'
        )
        if have_est:
            parts.append(
                f'<line x1="{lx + 185}" y1="{ly + 1}" x2="{lx + 199}" y2="{ly + 1}" '
                f'stroke="#2a8a2a" stroke-width="3" stroke-dasharray="4,3"/>'
                f'<text x="{lx + 203}" y="{ly + 5}" font-size="10" fill="#444">+rec</text>'
            )
        # Y-axis title
        parts.append(
            f'<text x="10" y="{margin_top + 5}" font-size="11" fill="#666">Wh / day</text>'
        )
        parts.append('</svg>')
        return ''.join(parts)

    @staticmethod
    def _render_today_solar_svg(forecast_hourly, actual_hourly, est_hourly=None):
        """
        Today's PV: cumulative forecast curve vs cumulative actual
        curve over the 24 hours of the current day.

        Both inputs are 24-slot lists of per-hour Wh:

        * forecast_hourly: openmeteo's morning forecast for today,
          one bucket per hour-of-day. Frozen at the first forecast
          run of the day so the line stays put.
        * actual_hourly: PowerConsumption's pv_wh_by_hour_today,
          one bucket per hour-of-day. Grows as the day progresses;
          hours in the future are 0.

        We plot the CUMULATIVE sums rather than the per-hour values:
        two curves that climb from 0 at midnight up to the day's
        total at 23:00. This makes the "are we ahead of plan or
        behind?" question instantly readable as "is the green
        actual line above or below the orange forecast line?", and
        the right-end gap is the day's total miss in Wh.

        The actual curve only extends to the current hour (later
        hours haven't happened yet), while the forecast curve goes
        all the way through hour 23 -- the user can see both
        "where we should have been by now" and "where we'll end up
        if the morning forecast holds".

        Hover strip per hour shows the cumulative numbers + delta
        for that hour, matching the other charts on this page.
        """
        chart_w = SEUSSWeb.STATS_CHART_W
        chart_h = 220
        margin_left = 50
        margin_right = 20
        margin_top = 20
        margin_bottom = 40
        plot_w = chart_w - margin_left - margin_right
        plot_h = chart_h - margin_top - margin_bottom

        # Empty-state guard: if there's literally nothing on either
        # side (no forecast yet AND no actual yet, e.g. middle of the
        # night before the first forecast run), don't draw an empty
        # frame -- match the other empty states.
        if not any(forecast_hourly) and not any(actual_hourly):
            return (
                '<p style="color:#888;">'
                "Today's solar chart will populate after the first openmeteo "
                "forecast run of the day and the first PV measurements."
                '</p>'
            )

        # Cumulative curves. For the actual curve we stop at the
        # current hour -- past 23:00 hasn't happened yet so a
        # cumulative value there would just be a flat line at the
        # current total, misleadingly suggesting "yield finished".
        cum_forecast = []
        running = 0.0
        for v in forecast_hourly:
            running += float(v or 0)
            cum_forecast.append(running)

        from datetime import datetime as _dt
        cur_hour = _dt.now().hour
        cum_actual = []
        running = 0.0
        for h in range(24):
            running += float(actual_hourly[h] or 0)
            # Render the actual curve up to and including the
            # current hour; future hours get None which we handle
            # below (we just stop the polyline at cur_hour).
            cum_actual.append(running if h <= cur_hour else None)

        # Actual + balance-reconstructed share (PV-feed dropout):
        # cumulative measured+reconstructed. Only drawn when any
        # reconstruction happened today.
        est_hourly = est_hourly or [0.0] * 24
        have_est = any((v or 0) > 0 for v in est_hourly)
        cum_total = []
        running = 0.0
        for h in range(24):
            running += float(actual_hourly[h] or 0) + float(est_hourly[h] or 0)
            cum_total.append(running if h <= cur_hour else None)

        max_v = max(
            max(cum_forecast) if cum_forecast else 1,
            max((v for v in cum_actual if v is not None), default=1),
            max((v for v in cum_total if v is not None), default=1),
            1,
        )

        # 25 sample points for 24 hours -- start at midnight (h=0,
        # value=0) so the cumulative curve actually starts on the
        # baseline and the first hour's contribution is a visible
        # rise. Without this, hour 0 starts already above zero and
        # the curve looks like it begins mid-day. We do this by
        # prepending a zero to both series and giving them x-step
        # plot_w / 24.
        n_x = 25
        x_step = plot_w / (n_x - 1)

        def _cumulative_polyline(cum_values, color, dash=None,
                                 stop_at=None):
            """
            cum_values: 24 values (one per finished hour). We
            prepend a leading zero so the line starts at the
            baseline at midnight.
            stop_at: integer hour index (inclusive) past which to
            stop drawing -- used to truncate the actual curve at
            the current hour. None = draw all 24 hours.

            Returns the polyline plus a circle marker at the
            line's last point. The marker matters most for the
            actual curve early in the day: at e.g. 03:00 the line
            has only 4 points and is thin, hard to see; at 00:30
            the line has only 2 points (midnight and one
            in-progress hour) and the small segment alone is
            easily overlooked. The marker anchors the eye to
            "current state".
            """
            pts = [(margin_left, margin_top + plot_h)]  # midnight at 0 Wh
            for i, v in enumerate(cum_values):
                if v is None:
                    break
                if stop_at is not None and i > stop_at:
                    break
                x = margin_left + (i + 1) * x_step
                y = margin_top + plot_h - (v / max_v) * plot_h
                pts.append((x, y))
            if len(pts) < 2:
                return ""
            pts_str = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ''
            polyline = (
                f'<polyline points="{pts_str}" fill="none" '
                f'stroke="{color}" stroke-width="2"{dash_attr}/>'
            )
            last_x, last_y = pts[-1]
            marker = (
                f'<circle cx="{last_x:.1f}" cy="{last_y:.1f}" '
                f'r="3" fill="{color}"/>'
            )
            return polyline + marker

        parts = [
            f'<svg width="{chart_w}" height="{chart_h}" '
            f'xmlns="http://www.w3.org/2000/svg" '
            f'style="border:1px solid #ccc; background:#fff;">',
        ]
        # Y-axis grid + labels (5 levels)
        for frac in [0.0, 0.25, 0.5, 0.75, 1.0]:
            y = margin_top + plot_h - frac * plot_h
            parts.append(
                f'<line x1="{margin_left}" y1="{y}" '
                f'x2="{chart_w - margin_right}" y2="{y}" '
                f'stroke="#eee" stroke-width="1"/>'
            )
            label_v = int(frac * max_v)
            parts.append(
                f'<text x="{margin_left - 5}" y="{y + 4}" font-size="10" '
                f'text-anchor="end" fill="#666">{label_v}</text>'
            )
        # X-axis hour labels: every 3rd hour (0, 3, 6, ..., 21, 23).
        for h in [0, 3, 6, 9, 12, 15, 18, 21, 23]:
            x = margin_left + h * x_step
            parts.append(
                f'<text x="{x}" y="{chart_h - margin_bottom + 14}" '
                f'font-size="10" text-anchor="middle" fill="#444">'
                f'{h:02d}</text>'
            )

        # Forecast: dashed orange (full 24 hours).
        parts.append(_cumulative_polyline(cum_forecast, "#e09020", dash="6,3"))
        # Actual: solid green, truncated at current hour.
        parts.append(_cumulative_polyline(cum_actual, "#2a8a2a", stop_at=cur_hour))
        if have_est:
            # Dashed green: measured + reconstructed cumulative.
            parts.append(_cumulative_polyline(
                cum_total, "#2a8a2a", dash="5,4", stop_at=cur_hour))

        # Per-hour hover strips with cumulative forecast / actual /
        # delta. Hours past the current hour show "--" for actual.
        strip_w = max(2.0, x_step)
        for h in range(24):
            x_center = margin_left + (h + 1) * x_step
            x_strip = x_center - strip_w / 2.0
            f_v = cum_forecast[h] if h < len(cum_forecast) else 0
            a_v = cum_actual[h] if h < len(cum_actual) else None
            if a_v is None:
                tooltip = (
                    f'{h:02d}:00  '
                    f'Forecast (cum): {f_v:.0f} Wh  '
                    f'Actual: --'
                )
            else:
                delta = a_v - f_v
                sign = "+" if delta >= 0 else ""
                tooltip = (
                    f'{h:02d}:00  '
                    f'Forecast (cum): {f_v:.0f} Wh  '
                    f'Actual (cum): {a_v:.0f} Wh  '
                    f'Delta: {sign}{delta:.0f} Wh'
                )
                t_v = cum_total[h] if h < len(cum_total) else None
                if have_est and t_v is not None and t_v > a_v:
                    tooltip += f'  (+{t_v - a_v:.0f} Wh rec.)' 
            tooltip = (tooltip
                       .replace("&", "&amp;")
                       .replace("<", "&lt;")
                       .replace(">", "&gt;"))
            parts.append(
                f'<g><title>{tooltip}</title>'
                f'<rect x="{x_strip}" y="{margin_top}" '
                f'width="{strip_w}" height="{plot_h}" '
                f'fill="transparent" pointer-events="all"/>'
                f'</g>'
            )

        # Legend top right
        lx = chart_w - margin_right - 230
        ly = margin_top + 5
        parts.append(
            f'<rect x="{lx}" y="{ly}" width="14" height="3" fill="#e09020"/>'
            f'<text x="{lx + 18}" y="{ly + 5}" font-size="10" fill="#444">Forecast (cumulative)</text>'
            f'<rect x="{lx + 140}" y="{ly}" width="14" height="3" fill="#2a8a2a"/>'
            f'<text x="{lx + 158}" y="{ly + 5}" font-size="10" fill="#444">Actual (cumulative)</text>'
        )
        if have_est:
            parts.append(
                f'<line x1="{lx}" y1="{ly + 14}" x2="{lx + 14}" y2="{ly + 14}" '
                f'stroke="#2a8a2a" stroke-width="3" stroke-dasharray="4,3"/>'
                f'<text x="{lx + 18}" y="{ly + 18}" font-size="10" fill="#444">+ reconstructed</text>'
            )
        # Y-axis title
        parts.append(
            f'<text x="10" y="{margin_top + 5}" font-size="11" fill="#666">Wh</text>'
        )
        parts.append('</svg>')
        return ''.join(parts)

    def update_log(self):
        reader = LogReader()

        # The query key is 'hide_debug' (hide_debug=true -> debug lines
        # hidden); the reader parameter is show_debug -- same value,
        # honest names (audit 2026-12-30, behaviour unchanged).
        show_debug = request.query.get("hide_debug") != 'true'
        log_content = reader.get_log_data_for_frontend(show_debug)

        return log_content

    def download_log(self):
        directory_path = str(os.path.dirname(self.config.log_file_path))

        # Check if directory_path is empty or None
        if not directory_path:
            main_script_path = os.path.abspath(sys.argv[0])
            directory_path = str(os.path.dirname(main_script_path))

        file_name = os.path.basename(self.config.log_file_path)

        zip_files = glob.glob(os.path.join(directory_path, '*.zip'))

        for zip_file in zip_files:
            try:
                os.remove(zip_file)
            except Exception as e:
                pass

        # Dateien im Verzeichnis auflisten
        files = os.listdir(str(directory_path))
        logfiles = [file for file in files if file.startswith(file_name)]

        # Path of the temporary ZIP archive
        zip_file_name = 'logfiles_' + str(int(datetime.now().timestamp() / 1000)) + '.zip'
        zip_file_path = os.path.join(directory_path, zip_file_name)

        # Create the ZIP archive and add the files
        with zipfile.ZipFile(zip_file_path, 'w') as zip_file:
            for file in logfiles:
                file_path = os.path.join(directory_path, file)
                zip_file.write(file_path, file)

        # ZIP-Archiv zum Download anbieten
        response.headers['Content-Type'] = 'application/zip'
        response.headers['Content-Disposition'] = f'attachment; {zip_file_name}'
        return static_file(zip_file_name, root=directory_path, download=True)

    # Demand-limiter SOC boundaries: neither may ever sit below
    # the Venus ESS minimum (known live from the ess-state mirror).
    # The runtime already folds config+Venus together, but a value
    # below Venus entered in the editor would be silently dead --
    # so the setting itself is raised to the Venus minimum on save
    # and the editor shows a hint with the current Venus value.
    GRID_SOC_BOUNDARY_KEYS = (
        "grid_demand_peak_shaving_min_soc_percent",
        "grid_demand_peak_soft_shaving_min_soc_percent")

    def _venus_min_soc_percent(self):
        try:
            value = float((self._ess_state or {}).get("min_soc_percent"))
        except (TypeError, ValueError):
            return None
        return value if 0.0 <= value <= 100.0 else None

    def _clamp_grid_soc_boundaries(self, config):
        venus_min = self._venus_min_soc_percent()
        if venus_min is None or not isinstance(config, dict):
            return config
        for key in self.GRID_SOC_BOUNDARY_KEYS:
            try:
                value = float(config.get(key))
            except (TypeError, ValueError):
                continue
            if value < venus_min:
                config[key] = venus_min
                self.logger.log.warning(
                    f"grid SOC boundary {key}={value} is below the "
                    f"Venus minimum {venus_min} % -- raised to "
                    f"{venus_min} % (a boundary below the Venus "
                    f"minimum can never take effect).")
        return config

    def editor(self):
        tooltips = {}
        try:
            with open(os.path.join(self.main_script_directory, 'README.md'), 'r', encoding='utf-8') as file:
                markdown_text = file.read()
            tooltips = self._extract_table_values(markdown_text)

        except FileNotFoundError:
            pass

        names = {
            "awattar": "aWATTar",
            "entsoe": "ENTSO-e",
            "tibber": "Tibber",
            "zonetariff": "ZoneTariff (fixed zones)",
            "openmeteo": "Open-Meteo",
            "solcast": "Solcast",
        }

        config = self.config.config_data

        # Active charging strategy, resolved exactly like Config
        # (last prices entry wins, top-level fallback) -- freshly per
        # request, so a strategy flip in the editor takes effect on the
        # next page load. The template hides the cap-only switches
        # when the economic strategy is active (they are dormant
        # there: the marginal rule decides).
        economic_mode = False
        strategy = None
        for price_item in config.get("prices", []):
            if isinstance(price_item, dict) and \
                    "charging_strategy" in price_item:
                strategy = price_item.get("charging_strategy")
        if strategy is None:
            strategy = config.get("charging_strategy")
        if isinstance(strategy, str):
            strategy = strategy.strip().lower()
        economic_mode = strategy == "economic"

        unit_id = Config.get_unit_id(config)
        if not self._is_hex(unit_id):
            # Guard the empty ess_unit list (IndexError -> 500, audit
            # 2026-12-30) and never let the Venus probe kill the page.
            if not config.get('ess_unit'):
                config['ess_unit'] = [{}]
            try:
                config['ess_unit'][0]['unit_id'] = Config.find_venus_unique_id()
            except Exception as probe_exc:
                self.logger.log.debug(
                    f"find_venus_unique_id probe failed: {probe_exc}")
        config = Utils.decode_passwords_from_base64(config)
        json_object = json.dumps(config, indent=2)
        return template('editor', config=config, json_config=json_object, tooltips=tooltips, names=names, base_path=self.base_path, instance_label=self._instance_info()[0], instance_mode=self._instance_info()[1],
                        economic_mode=economic_mode,
                        venus_min_soc_percent=self._venus_min_soc_percent(),
                        root=self.view_path)

    def check_is_online(self):
        return "OK"

    # Fields that must always stay strings: they are pipe-separated
    # per-IP lists per README and must not be coerced to int/float by
    # the numeric conversion below (a bare "8" used to become int 8 and
    # then crashed every caller of .strip()).
    STRING_FIELDS = {"ips", "lowest_prices_per_ip", "block_minutes_per_ip",
                     # Time-of-use zone specs: "06:00-22:00=31.0" would
                     # never parse as a number, but keep them explicitly
                     # string-typed so a future spec change can't turn
                     # them into floats.
                     "zones_summer", "zones_winter"}

    def save_config_route(self):
        # Laden der aktuellen Konfiguration
        new_config = self.config.config_data

        # Iteration durch Formulardaten
        for key, value in request.forms.items():
            # Split the key to extract section, name and field
            split_key = key.split(':')
            if len(split_key) == 2:
                section = split_key[0]
                if section not in new_config:
                    new_config[section] = []

                # Empty/new section: skip instead of StopIteration ->
                # HTTP 500 on save (audit 2026-12-30).
                entry = next(iter(new_config[section]), None)
                if entry is None:
                    continue
                # Update the field value
                key = split_key[1]
                if self._is_numeric(value) and key not in self.STRING_FIELDS:
                    value = float(value) if '.' in value else int(value)

                value_mapping = {'on': True, 'off': False}
                value = value_mapping.get(value, value)

                entry[key] = value

            # Check if the key has enough elements
            elif len(split_key) >= 3:
                section = split_key[0]
                name = split_key[1]

                # Check if the section exists in the config
                if section not in new_config:
                    new_config[section] = []

                # Check if the name exists in the section
                entry = next((e for e in new_config[section] if e['name'] == name), None)
                if entry is None:
                    # Add the new entry if missing
                    entry = {'name': name}
                    new_config[section].append(entry)

                # Update the field value
                if self._is_numeric(value) and split_key[2] not in self.STRING_FIELDS:
                    value = float(value) if '.' in value else int(value)
                value_mapping = {'on': True, 'off': False}
                value = value_mapping.get(value, value)

                entry[split_key[2]] = value
            else:
                key = key.strip()
                if key in new_config:
                    # Update the field value
                    if self._is_numeric(value):
                        value = float(value) if '.' in value else int(value)
                    value_mapping = {'on': True, 'off': False}
                    value = value_mapping.get(value, value)

                    new_config[key] = value
                else:
                    self.logger.log.debug(f"Invalid key format - {key}")

        # Never below the Venus minimum: raise the demand-limiter
        # SOC boundaries on save (with a warning log line); the
        # editor shows the current Venus value as a hint.
        self._clamp_grid_soc_boundaries(new_config)

        self.logger.log.debug(new_config)

        delay_seconds = 1
        threading.Timer(delay_seconds, self.save_config, args=(new_config,)).start()

        # Back to the index page
        return new_config

    def generate_chart_svg(self, data, charge_blocks, discharge_blocks,
                           tomorrow=False):
        """
        Render the daily price chart. 24 hourly bars per day, but each
        bar is internally split into 4 quarter-width slices that can be
        coloured independently. This lets a 14:30-15:30 charge block
        visibly straddle the boundary between the 14h and 15h bars: the
        right half of bar 14 and the left half of bar 15 turn green.

        Bars without block membership use the standard gray ramp
        (already-passed -> dark gray, future -> light gray, tomorrow ->
        always light gray).
        """
        # First chart render after a restart must show the truth
        # immediately -- do not wait for the first /api/prices poll
        # to reconstruct today's observed quarters from the log.
        self._ensure_log_seeded()
        current_time = datetime.now()
        current_hour = current_time.hour
        width = 37
        factor = 10
        baseline_y = 380
        svg_height = 460

        # Empty fallback: draw 24 grey bars at zero height
        if not data:
            data = {hour: None for hour in range(24)}

        svg = (
            f'<svg width="{width * 24}" height="{svg_height}" '
            f'xmlns="http://www.w3.org/2000/svg" '
            f'style="border: 1px solid #ccc; margin: 25px;">'
        )

        # SNAP/WiNAP overlay is drawn AFTER the bars (on top of them) --
        # see the end of this method.

        # Average price line (magenta)
        average_price_today, average_price_tomorrow = (
            self.market_items.get_average_price_by_date(True)
        )
        avg_height = 12
        if tomorrow and average_price_tomorrow is not None:
            avg_height = (average_price_tomorrow + 1) * factor
        elif not tomorrow and average_price_today is not None:
            avg_height = (average_price_today + 1) * factor
        y_avg_line = baseline_y - avg_height
        svg += (
            f'<line x1="0" y1="{y_avg_line}" x2="{width * 24}" y2="{y_avg_line}" '
            f'stroke="magenta" stroke-width="2"/>'
        )

        # Charging-price-limit line (yellow)
        charge_limit_height = (abs(self.config.charging_price_limit) + 1) * factor
        svg += (
            f'<line x1="0" y1="{baseline_y - charge_limit_height}" '
            f'x2="{width * 24}" y2="{baseline_y - charge_limit_height}" '
            f'stroke="yellow" stroke-width="2"/>'
        )

        # Pre-compute which quarters are in charge / discharge spans, for
        # the day this chart represents. We work in localtime to match
        # the hourly bar indexing.
        target_date = self._target_date(tomorrow)
        charge_quarters = self._collect_quarter_keys(charge_blocks, target_date)
        discharge_quarters = self._collect_quarter_keys(
            discharge_blocks, target_date
        )
        # Map (hour, q) -> charge block average price. Used to check
        # the hard cap against the block average rather than the
        # individual quarter price.
        charge_block_avgs = self._collect_quarter_block_avgs(
            charge_blocks, target_date
        )
        # Map (hour, q) -> actual per-quarter price (cent/kWh). Used for
        # the hard cap check on quarters that are NOT part of any charge
        # cluster -- otherwise we'd compare against the hourly average,
        # which can be misleading when the quarters within an hour have
        # different real prices.
        quarter_prices = Itemlist.get_quarter_prices(
            self.market_items.get_current_list(), target_date
        )

        # Pre-compute hour-level membership: if any quarter of an hour
        # is in a charge/discharge block, the WHOLE hour visually
        # belongs to that block. This kills the "white sliver" effect
        # that used to appear when fill_gaps_with_short_clusters
        # produced 3-quarter blocks (e.g. 12:00-12:45 discharge): the
        # remaining 12:45 quarter used to fall through to gainsboro;
        # now it inherits the hour's block colour.
        charge_hours = {h for (h, _q) in charge_quarters}
        discharge_hours = {h for (h, _q) in discharge_quarters}
        frozen_day = self._frozen_hour_colors.setdefault(
            target_date.isoformat(), {})

        # Draw each hour as 4 stacked quarter-width slices.
        # Each hour bar is wrapped in a <g> element with a <title>
        # child -- browsers render this as a hover tooltip showing the
        # individual quarter prices, so the user can see what's behind
        # the hourly average.
        # Shadow tariff (comparison only): hourly averages drawn as
        # slim SOLID companion bars directly right of each main bar
        # (first version as dashed ghost outlines behind the bars
        # looked like thin spaghetti -- solid fills read clearly):
        # companion taller than the main bar = spot dearer that
        # hour, shorter = spot cheaper. While a shadow is active
        # the main bar shrinks to 26px to make room for its slim
        # (7px) companion -- wider companions crowd the price label.
        shadow_hour_avg, shadow_name = self._shadow_hour_averages(
            target_date)
        # Shadow daily average line (blue, like the primary's magenta
        # average): mean of this chart day's shadow hourly averages.
        if shadow_hour_avg:
            _shadow_avg = (
                sum(shadow_hour_avg.values()) / len(shadow_hour_avg))
            _sy_avg = baseline_y - (_shadow_avg + 1) * factor
            svg += (
                f'<line x1="0" y1="{_sy_avg}" x2="{width * 24}" '
                f'y2="{_sy_avg}" stroke="#4da3ff" stroke-width="2"/>'
            )
        main_bar_w = (width - 3) if not shadow_hour_avg else 26
        slice_width = main_bar_w / 4.0  # leave 3px gap between hour groups
        # SOC-target stop: when active this cycle (charge condition
        # "SOC target reached"), SEUSS cancels the day's remaining
        # planned charging quarters -- the chart must not keep showing
        # them green (observed 2026-10-04: 15:00 painted green although
        # the target stop had ended charging).
        _charge_condition = str((self._ess_state or {}).get(
            "charge_condition") or "")
        soc_stop = "SOC target" in _charge_condition
        # Hoisted per render (was rebuilt per quarter): the live
        # veto callable AND the per-quarter projection of the latest
        # evaluation cycle.
        veto_fn = self._charge_veto()
        proj_day = self._projection_day(target_date)
        for hour in range(24):
            price = data.get(hour)
            # If hourly aggregation lost this hour but per-quarter prices
            # exist for it (e.g. due to upstream item-list filtering),
            # rebuild the hourly average from the quarter prices we have.
            # This was the cause of the "white bar despite known cheap
            # price" symptom: data[hour] was None, so the inner branch
            # never ran and the bar fell through to gainsboro.
            if price is None:
                hour_q_prices = [
                    quarter_prices[(hour, qi)]
                    for qi in range(4)
                    if (hour, qi) in quarter_prices
                ]
                if hour_q_prices:
                    price = sum(hour_q_prices) / len(hour_q_prices)
            if price is not None:
                height = (abs(price) + 1) * factor
                y = baseline_y - height if price >= 0 else baseline_y
            else:
                height = factor
                y = baseline_y - height

            # Shadow companion bar for this hour: slim solid light-
            # blue bar right beside the main bar (fully visible over
            # its whole height -- height comparison at a glance).
            shadow_svg = ""
            if hour in shadow_hour_avg:
                _sp = shadow_hour_avg[hour]
                _sh = (abs(_sp) + 1) * factor
                _sy = baseline_y - _sh if _sp >= 0 else baseline_y
                shadow_svg = (
                    f'<rect x="{hour * width + main_bar_w + 2}" y="{_sy}" '
                    f'width="7" height="{_sh}" '
                    f'fill="rgba(77,163,255,0.45)" stroke="#4da3ff" '
                    f'stroke-width="1"/>'
                )

            # Track slice colors so we can pick a "dominant" colour for
            # the hour as a whole. The price label is rendered in that
            # colour, matching the old behaviour where the label took
            # the bar colour -- this keeps it visible on the dark theme.
            slice_colors = []
            slice_svg = ""

            hour_has_charge = hour in charge_hours
            hour_has_discharge = hour in discharge_hours

            for q in range(4):
                key = (hour, q)
                base_color = self._slice_base_color(
                    hour, current_hour, tomorrow
                )
                slice_color = base_color
                if price is not None:
                    in_charge = key in charge_quarters
                    in_discharge = key in discharge_quarters
                    # The per-quarter price -- falls back to the hourly
                    # average if the quarter is missing from the data.
                    q_price = quarter_prices.get(key, price)
                    # Cap and limit checks both apply to the per-quarter
                    # price. This means an expensive quarter inside an
                    # otherwise cheap charge cluster shows up as olive
                    # (would-charge-but-cap-blocks) rather than green --
                    # so the user sees that the cluster has a temporarily
                    # expensive quarter that the cap will skip.
                    below_limit = q_price < self.config.charging_price_limit
                    below_cap = q_price < self._effective_price_ceiling()
                    # Strategy veto: a charge quarter the strategy would
                    # NOT buy shows olive, matching the log's
                    # "Abort charge". Past hours keep their frozen
                    # observed truth; future hours (both days) carry the
                    # live veto projection.
                    base_veto = veto_fn(q_price)
                    # FUTURE quarters: prefer the per-quarter
                    # projection (a chronological simulation of the
                    # same math). The live marginal is only valid for
                    # the CURRENT quarter -- painted day-wide it
                    # vetoes EVERY hour when the pack covers the
                    # horizon now ("all olive", 2026-10-05: marginal
                    # 0.00 over a 90% pack). Observed and frozen PAST
                    # truth below still overrides for past hours.
                    if proj_day is not None:
                        proj_buy = proj_day.get("%d:%d" % (hour, q))
                        if proj_buy is not None:
                            base_veto = not proj_buy
                    observed_day = self._hour_state_observations.get(
                        target_date.isoformat(), {})
                    hour_obs = observed_day.get(hour) if not tomorrow else None
                    strategy_veto = base_veto
                    # Orange truth: this charge quarter was vetoed but
                    # the discharge fall-through let the battery SERVE
                    # the loads (discharge_fallthrough_on_charge_veto).
                    discharged = False
                    q_state = None
                    if tomorrow:
                        pass  # same live veto projection as today
                    elif hour_obs is not None and hour <= current_hour:
                        # Observed truth: this quarter's own recorded
                        # state (current hour), or the hour's charging
                        # history (past hours). Never the live veto.
                        q_state = hour_obs.get(q)
                        if q_state is not None:
                            strategy_veto = q_state != "charging"
                            discharged = q_state == "discharging"
                        else:
                            # No record for THIS quarter: never inherit
                            # "the hour charged somehow" -- that used to
                            # paint not-charged past quarters green
                            # (the rest of an hour after an abort).
                            # Fall back to the computed veto instead.
                            strategy_veto = base_veto or soc_stop
                    elif hour < current_hour and hour in frozen_day:
                        # Frozen truth may be orange (vetoed + drained).
                        strategy_veto = frozen_day[hour] in ("olive", "orange")
                        discharged = frozen_day[hour] == "orange"
                    else:
                        strategy_veto = base_veto or soc_stop
                        if (not tomorrow and hour < current_hour and in_charge
                                and q_price is not None):
                            frozen_day[hour] = (
                                "olive" if strategy_veto else "green")

                    if (in_charge or below_limit) and below_cap and not strategy_veto:
                        slice_color = self._green_color(hour, current_hour, tomorrow)
                    elif in_charge and discharged:
                        # Charge window vetoed + fall-through: the
                        # battery actually DISCHARGED here (FREE self-
                        # consumption, observed state "discharging").
                        # Orange, not olive -- olive reads as "held",
                        # which was a half-truth for these hours
                        # (2026-10-06: 02:00/04:00 charge blocks
                        # drained ~1 kWh each while painted olive).
                        slice_color = self._orange_color(hour, current_hour, tomorrow)
                    elif in_charge and (not below_cap or strategy_veto):
                        # Algorithm picked this quarter for charging, but
                        # the strategy refuses it (above hard cap, or the
                        # economic marginal rule says the need is already
                        # covered). Show in olive so the user can tell at
                        # a glance "cheap hour, but SEUSS won't charge
                        # here" rather than confusing it with an
                        # unrelated grey hour.
                        slice_color = self._olive_color(hour, current_hour, tomorrow)
                    elif in_discharge and not in_charge:
                        slice_color = self._red_color(hour, current_hour, tomorrow)
                    elif hour_has_charge and below_cap and not strategy_veto:
                        # This quarter is the leftover of a 3-quarter
                        # charge block (fill-gap result). Inherit the
                        # hour's charge colour so the bar looks solid.
                        slice_color = self._green_color(hour, current_hour, tomorrow)
                    elif hour_has_discharge:
                        # Leftover quarter inside an otherwise discharge
                        # hour. Inherit the discharge colour.
                        slice_color = self._red_color(hour, current_hour, tomorrow)

                slice_colors.append(slice_color)
                slice_x = hour * width + q * slice_width
                slice_svg += (
                    f'<rect x="{slice_x}" y="{y}" '
                    f'width="{slice_width}" height="{height}" '
                    f'fill="{slice_color}" stroke="none"/>'
                )

            # Hour-bar outline (drawn over the 4 slices)
            outline_svg = (
                f'<rect x="{hour * width}" y="{y}" '
                f'width="{main_bar_w}" height="{height}" '
                f'fill="none" stroke="#000" stroke-width="1"/>'
            )

            # Build the hover tooltip with per-quarter prices.
            # Format: "11:00 = 16.40 | 11:15 = 16.20 | 11:30 = 16.10 | 11:45 = 15.90 ct/kWh"
            # Falls back to "no price" when the quarter is missing.
            tooltip_parts = []
            for q in range(4):
                qprice = quarter_prices.get((hour, q))
                if qprice is None:
                    label = "n/a"
                elif float(qprice).is_integer():
                    label = f"{int(qprice)}"
                else:
                    label = f"{qprice:.2f}"
                tooltip_parts.append(f"{hour:02d}:{q*15:02d} = {label}")
            tooltip_text = " | ".join(tooltip_parts) + " ct/kWh"
            if hour in shadow_hour_avg:
                _sp = shadow_hour_avg[hour]
                if price is not None:
                    tooltip_text += (
                        f" || Shadow ({shadow_name}): {_sp:.2f} ct/kWh"
                        f" (delta {_sp - price:+.2f})")
                else:
                    tooltip_text += (
                        f" || Shadow ({shadow_name}): {_sp:.2f} ct/kWh")
            # XML-escape the tooltip just in case (no expected entities,
            # but better safe).
            tooltip_text = (tooltip_text
                            .replace("&", "&amp;")
                            .replace("<", "&lt;")
                            .replace(">", "&gt;"))

            # Wrap slices + outline in a group with a title for hover.
            svg += (
                f'<g><title>{tooltip_text}</title>'
                f'{shadow_svg}{slice_svg}{outline_svg}</g>'
            )

            # Hour label at baseline. Uses CSS class "chart-text" so the
            # styles.css can colour it appropriately for light vs. dark
            # mode (white on dark, dark on light).
            svg += (
                f'<text x="{hour * width + 15}" y="{baseline_y + 15}" '
                f'text-anchor="middle" font-size="10" '
                f'class="chart-text">{hour}</text>'
            )

            # Price label (inside bar if very tall, otherwise above).
            # Use the most common slice colour for the label. For grey
            # slices (unmarked / past) we fall back to the CSS class
            # "chart-text" so the colour adapts to light vs. dark mode.
            # For coloured slices (green / red / olive) the colour is
            # legible on either background, so we use it directly.
            if price is not None:
                # Format compactly: integers as int, otherwise 2 decimals.
                # Avoids "12.345678" because of float averaging.
                if float(price).is_integer():
                    label_price = f"{int(price)}"
                else:
                    label_price = f"{price:.2f}"
            else:
                label_price = ""

            dominant_color = max(set(slice_colors), key=slice_colors.count) \
                if slice_colors else None

            # Treat default/past greys as "use the theme text colour".
            grey_colors = {"gray", "gainsboro"}
            use_theme_text = dominant_color in grey_colors or dominant_color is None

            # The "tall bar -> label inside near the top" switch only
            # applies to positive bars. A positive bar tall enough that
            # `height + 15 > baseline_y` reaches close to y=0, and an
            # `y - 5` label would be cropped at the SVG top, so we
            # tuck it inside at y=15 instead.
            #
            # For NEGATIVE prices the bar grows DOWNWARD from
            # baseline_y. `height` can still be large (a -50 bar has
            # height=510 just like a +50 bar), so the same condition
            # fires -- but the label has not gone off-screen at the
            # top, it's just at the zero line where it belongs. The
            # old code applied the switch unconditionally and snapped
            # the negative-price label all the way up to y=15, far
            # away from the actual bar. The threshold where the switch
            # tripped was around -34 ct/kWh, which is where the user
            # noticed the label "jumping to the top".
            tall_positive = price is not None and price >= 0 and height + 15 > baseline_y
            if tall_positive:
                # Tall positive bar: label inside near the top. Use chart-text so
                # the colour matches the theme (visible on both modes).
                svg += (
                    f'<text x="{hour * width + main_bar_w / 2}" y="15" '
                    f'text-anchor="middle" font-size="10" '
                    f'style="paint-order:stroke;stroke:rgba(0,0,0,0.35);stroke-width:3;stroke-linejoin:round" '
                    f'class="chart-text">{label_price}</text>'
                )
            else:
                # Short positive bar OR any negative bar: label just
                # above the bar's TOP edge. For positives the top is
                # at `y` (= baseline_y - height); for negatives the
                # top edge is the baseline itself, which is also `y`
                # by construction. So `y - 5` is the right anchor in
                # both cases -- it puts the negative-price label at
                # the zero line, which matches what the user sees on
                # mild negative spikes and is what we want even for
                # deep ones.
                if use_theme_text:
                    svg += (
                        f'<text x="{hour * width + main_bar_w / 2}" y="{y - 5}" '
                        f'text-anchor="middle" font-size="10" '
                        f'style="paint-order:stroke;stroke:rgba(0,0,0,0.35);stroke-width:3;stroke-linejoin:round" '
                        f'class="chart-text">{label_price}</text>'
                    )
                else:
                    svg += (
                        f'<text x="{hour * width + main_bar_w / 2}" y="{y - 5}" '
                        f'text-anchor="middle" font-size="10" '
                        f'style="paint-order:stroke;stroke:rgba(0,0,0,0.35);stroke-width:3;stroke-linejoin:round" '
                        f'fill="{dominant_color}">{label_price}</text>'
                    )

        # SNAP/WiNAP overlay drawn ON TOP of the bars (see the helper).
        svg += self._zone_overlay_svg(target_date, width, baseline_y)

        # Hard-cap line (blue). In the "economic" strategy this is the
        # outlier ceiling -- the real decision threshold (marginal
        # displaced price) is dynamic and exposed via /api/battery.
        ceiling = self._effective_price_ceiling()
        charge_hard_cap_height = (
            abs(ceiling) + 1
        ) * factor
        svg += (
            f'<line x1="0" y1="{baseline_y - charge_hard_cap_height}" '
            f'x2="{width * 24}" y2="{baseline_y - charge_hard_cap_height}" '
            f'stroke="blue" stroke-width="2"/>'
        )

        formula_parts = [p.strip() for p in (self.fee or "").split("+") if p.strip()]
        grid_enabled = bool(getattr(self.config, "grid_tariff_enabled", False))
        try:
            grid_ct = float(getattr(self.config, "grid_work_price_ct", 0.0) or 0.0)
        except (TypeError, ValueError):
            grid_ct = 0.0
        try:
            vat = float(getattr(self.config, "vat_percent", 0.0) or 0.0)
        except (TypeError, ValueError):
            vat = 0.0
        # Only show the grid fee separately when it is actually auto-added
        # (i.e. not already placed via the {grid_fee} token in the fee).
        grid_auto = grid_enabled and grid_ct > 0 and "{grid_fee}" not in (self.fee or "")
        if formula_parts or grid_auto or vat > 0:
            if grid_auto:
                formula_parts.append(f"grid fee {grid_ct:g} (SNAP/WiNAP discounted)")
            formula = " + ".join(formula_parts) or "0"
            if vat > 0:
                tax_note = "Prices INCLUDE tax and fees."
                formula_expr = f"(Base price + {formula}) x {1 + vat / 100:.2f}"
            else:
                tax_note = "Prices exclude tax and include fees."
                formula_expr = f"Base price + {formula}"
            x_center = width * 12
            svg += (
                f'<text x="{x_center}" y="{svg_height - 15}" '
                f'text-anchor="middle" font-size="12" fill="yellow">'
                f'"{tax_note} Formula: Final price = {formula_expr}"</text>'
            )

        svg += "</svg>"
        return svg

    # ------------------------------------------------------------------
    # Chart helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _target_date(tomorrow):
        """
        Return today's or tomorrow's date in the configured timezone.
        Using datetime.today() would silently fall back to the system
        clock, which on Venus OS is often UTC -- giving an off-by-one
        date error when the user's configured timezone differs from UTC.
        """
        from core.timeutilities import TimeUtilities
        d = TimeUtilities.get_now().date()
        if tomorrow:
            d = d + timedelta(days=1)
        return d

    def _zone_hours(self, target_date):
        """
        Per-hour SNAP/WiNAP window for a local date: a list of 24
        entries, each None (no discount), "snap" or "winap". Gated on
        the grid-tariff master switch -- with the feature off there is
        no overlay and no zone info anywhere.
        """
        if not bool(getattr(self.config, "grid_tariff_enabled", False)):
            return [None] * 24
        snap = bool(getattr(self.config, "grid_zone_snap_enabled", True))
        winap = bool(getattr(self.config, "grid_zone_winap_enabled", True))
        from datetime import time as _time
        out = []
        for hour in range(24):
            d = datetime.combine(target_date, _time(hour=hour))
            if GridTariff.zone_active(d, snap_enabled=snap,
                                      winap_enabled=winap):
                out.append("winap" if d.month in GridTariff.WINTER_MONTHS
                           else "snap")
            else:
                out.append(None)
        return out

    def _zone_overlay_svg(self, target_date, width, baseline_y):
        """
        SNAP/WiNAP overlay drawn ON TOP of the bars: a translucent
        FILLED AREA spanning the plot height for every hour inside a
        discounted grid-fee window (WiNAP winter night, SNAP summer
        midday), plus a thin solid strip and a label at the start of
        each contiguous run.

        Uses fill="rgb(...)" + fill-opacity (NOT rgba() in the fill
        attribute, which some SVG renderers silently skip -- that made
        an earlier version show only the strip). Empty string when the
        grid tariff is off or no hour is in a window.
        """
        zone_hours = self._zone_hours(target_date)
        if not any(zone_hours):
            return ""
        area = {"winap": "rgb(125, 170, 255)", "snap": "rgb(255, 205, 110)"}
        strip = {"winap": "#7d9dff", "snap": "#ffc76e"}
        out = ""
        for hour, zone in enumerate(zone_hours):
            if not zone:
                continue
            x = hour * width
            out += (
                f'<rect x="{x}" y="0" width="{width}" '
                f'height="{baseline_y}" fill="{area[zone]}" '
                f'fill-opacity="0.25" stroke="none"/>'
            )
        for hour, zone in enumerate(zone_hours):
            if not zone:
                continue
            x = hour * width
            out += (
                f'<rect x="{x}" y="0" width="{width}" height="4" '
                f'fill="{strip[zone]}" stroke="none"/>'
            )
            if hour == 0 or zone_hours[hour - 1] != zone:
                out += (
                    f'<text x="{x + 3}" y="16" font-size="9" '
                    f'fill="{strip[zone]}">{zone.upper()}</text>'
                )
        return out

    @staticmethod
    def _collect_quarter_keys(blocks, target_date):
        """
        Build a set of (hour, quarter_index) keys covered by the given
        blocks for the target_date. quarter_index is 0..3 within the
        hour. Block items are quarter-resolution; we walk each block's
        items, convert their start time to local, and add (hour, q) for
        each item that falls on target_date.

        Defensive against TimeUtilities returning a string instead of
        a datetime (which can happen if the time_str argument default
        ever drifts).
        """
        from core.timeutilities import TimeUtilities
        from datetime import datetime as _dt
        from core.log import CustomLogger
        log = CustomLogger().log

        keys = set()
        skipped_wrong_date = 0
        skipped_no_local = 0
        for blk in blocks:
            for item in blk.get_items():
                local = TimeUtilities.convert_utc_to_local(
                    item.get_start_datetime(), False
                )
                if local is None:
                    skipped_no_local += 1
                    continue
                # Be tolerant about what convert_utc_to_local returns:
                # if it ever returns a "YYYY-MM-DD HH:MM" string, parse
                # it back to a datetime so .date() works either way.
                if isinstance(local, str):
                    try:
                        local = _dt.strptime(local, "%Y-%m-%d %H:%M")
                    except ValueError:
                        skipped_no_local += 1
                        continue
                if local.date() != target_date:
                    skipped_wrong_date += 1
                    continue
                hour = local.hour
                q = local.minute // 15
                keys.add((hour, q))

        log.debug(
            f"_collect_quarter_keys: target={target_date}, "
            f"blocks={len(blocks)}, kept_quarters={len(keys)}, "
            f"skipped_wrong_date={skipped_wrong_date}, "
            f"skipped_no_local={skipped_no_local}"
        )
        return keys

    @staticmethod
    def _collect_quarter_block_avgs(blocks, target_date):
        """
        Map (hour, quarter_index) -> block_avg_price (in cent/kWh as float)
        for the target_date. Used by the chart to check the hard cap
        against the BLOCK average rather than the individual quarter
        price -- so a single expensive quarter inside an otherwise cheap
        cluster doesn't get painted grey.
        """
        from core.timeutilities import TimeUtilities
        from datetime import datetime as _dt
        out = {}
        for blk in blocks:
            try:
                avg_cent = float(blk.get_avg_price(True))
            except (TypeError, ValueError):
                continue
            for item in blk.get_items():
                local = TimeUtilities.convert_utc_to_local(
                    item.get_start_datetime(), False
                )
                if local is None:
                    continue
                if isinstance(local, str):
                    try:
                        local = _dt.strptime(local, "%Y-%m-%d %H:%M")
                    except ValueError:
                        continue
                if local.date() != target_date:
                    continue
                out[(local.hour, local.minute // 15)] = avg_cent
        return out

    @staticmethod
    def _slice_base_color(hour, current_hour, tomorrow):
        if tomorrow:
            return "gainsboro"
        return "gray" if current_hour > hour else "gainsboro"

    @staticmethod
    def _green_color(hour, current_hour, tomorrow):
        if tomorrow:
            return "#32CD32"
        return "green" if current_hour > hour else "#32CD32"

    @staticmethod
    def _red_color(hour, current_hour, tomorrow):
        if tomorrow:
            return "red"
        return "darkred" if current_hour > hour else "red"

    @staticmethod
    def _olive_color(hour, current_hour, tomorrow):
        """
        Olive shade for "would-charge but blocked by hard cap".
        Past hours use the darker shade, future hours the brighter one,
        matching the green/red dimming convention.
        """
        if tomorrow:
            return "#9ACD32"        # yellowgreen, bright
        return "#556B2F" if current_hour > hour else "#9ACD32"  # darkolivegreen / yellowgreen

    @staticmethod
    def _orange_color(hour, current_hour, tomorrow):
        """
        Orange shade for "charge window vetoed, but the discharge
        fall-through let the battery SERVE the loads" (FREE self-
        consumption instead of import). Its own colour: olive reads
        as "held", which was a half-truth for those hours (observed
        2026-10-06: the 02:00/04:00 charge blocks drained ~1 kWh
        each while painted olive). Past hours darker, future
        brighter, matching the dimming convention.
        """
        if tomorrow:
            return "#FFA500"       # orange, bright
        return "#CD6600" if current_hour > hour else "#FFA500"  # darkorange3 / orange

    def generate_legend_svg(self):
        average_price_today, average_price_tomorrow = (
            self.market_items.get_average_price_by_date(True)
        )

        # Zone swatches reserve one row each when the grid tariff is on.
        zone_rows = sum(
            1 for enabled in (
                bool(getattr(self.config, "grid_tariff_enabled", False)
                     and getattr(self.config, "grid_zone_winap_enabled", True)),
                bool(getattr(self.config, "grid_tariff_enabled", False)
                     and getattr(self.config, "grid_zone_snap_enabled", True)),
            ) if enabled
        )
        # Shadow-tariff swatch row (comparison companion bars) plus
        # its daily-average rows (blue lines in the chart).
        _shadow_items = getattr(self, "shadow_market_items", None)
        _shadow_name = None
        shadow_rows = 0
        shadow_avg_today = shadow_avg_tomorrow = None
        try:
            if _shadow_items is not None and _shadow_items.get_current_list():
                shadow_rows = 1
                _shadow_name = (
                    getattr(_shadow_items, "current_market_name", None)
                    or str(getattr(self.config, "shadow_market", "") or ""))
                shadow_avg_today, shadow_avg_tomorrow = \
                    _shadow_items.get_average_price_by_date(True)
        except Exception:
            shadow_rows = 0
        shadow_avg_rows = sum(
            1 for _v in (shadow_avg_today, shadow_avg_tomorrow)
            if _v is not None)
        legend_height = (280 + 28 * zone_rows + 28 * shadow_rows
                         + 28 * shadow_avg_rows)

        # Legend dimensions: enough room for 7 entries + market line.
        legend_svg = (
            f'<svg width="280" height="{legend_height}" '
            'xmlns="http://www.w3.org/2000/svg" '
            'style="border: 1px solid #ccc; margin-top: 18px;">'
        )

        # Charging block (green)
        legend_svg += (
            '<rect x="10" y="10" width="20" height="20" '
            'fill="#32CD32" stroke="#000" stroke-width="1"/>'
            '<text x="40" y="25" font-size="12" class="chart-text">'
            'Charging</text>'
        )

        # Charging blocked by hard cap / economic rule (olive)
        blocked_label = (
            'Charging blocked (economic rule)'
            if getattr(self.config, "charging_strategy", "cap") == "economic"
            else 'Charging blocked by hard cap'
        )
        legend_svg += (
            '<rect x="10" y="40" width="20" height="20" '
            'fill="#9ACD32" stroke="#000" stroke-width="1"/>'
            '<text x="40" y="55" font-size="12" class="chart-text">'
            f'{blocked_label}</text>'
        )

        # Charge vetoed but the battery served the loads (orange)
        legend_svg += (
            '<rect x="10" y="70" width="20" height="20" '
            'fill="#FFA500" stroke="#000" stroke-width="1"/>'
            '<text x="40" y="85" font-size="12" class="chart-text">'
            'Vetoed + drained (fall-through)</text>'
        )

        # Discharging (red)
        legend_svg += (
            '<rect x="10" y="100" width="20" height="20" '
            'fill="red" stroke="#000" stroke-width="1"/>'
            '<text x="40" y="115" font-size="12" class="chart-text">'
            'Discharging</text>'
        )

        # Average today line (magenta)
        legend_svg += (
            '<rect x="10" y="135" width="20" height="4" '
            'fill="magenta" stroke="#000" stroke-width="1"/>'
            f'<text x="40" y="145" font-size="12" class="chart-text">'
            f'Average Today ({average_price_today})</text>'
        )

        # Average tomorrow line (magenta)
        legend_svg += (
            '<rect x="10" y="165" width="20" height="4" '
            'fill="magenta" stroke="#000" stroke-width="1"/>'
            f'<text x="40" y="175" font-size="12" class="chart-text">'
            f'Average Tomorrow ({average_price_tomorrow})</text>'
        )

        # Charging price limit line (yellow)
        legend_svg += (
            '<rect x="10" y="195" width="20" height="4" '
            'fill="yellow" stroke="#000" stroke-width="1"/>'
            f'<text x="40" y="205" font-size="12" class="chart-text">'
            f'Charging Price Limit ({self.config.charging_price_limit})</text>'
        )

        # Charging price hard cap / economic ceiling line (blue)
        ceiling_label = (
            'Economic Ceiling'
            if getattr(self.config, "charging_strategy", "cap") == "economic"
            else 'Charging Price Hard Cap'
        )
        legend_svg += (
            '<rect x="10" y="225" width="20" height="4" '
            'fill="blue" stroke="#000" stroke-width="1"/>'
            f'<text x="40" y="235" font-size="12" class="chart-text">'
            f'{ceiling_label} ({self._effective_price_ceiling()})</text>'
        )

        # Shadow average lines (blue, like magenta primary averages).
        if shadow_rows:
            _avg_row = 0
            for _label, _val in (
                    ("Shadow Average Today", shadow_avg_today),
                    ("Shadow Average Tomorrow", shadow_avg_tomorrow)):
                if _val is None:
                    continue
                _ay = 248 + 28 * _avg_row
                _avg_row += 1
                legend_svg += (
                    '<rect x="10" y="%d" width="20" height="4" '
                    'fill="#4da3ff" stroke="#000" stroke-width="1"/>'
                    '<text x="40" y="%d" font-size="12" class="chart-text">'
                    '%s (%s)</text>'
                    % (_ay, _ay + 10, _label, _val)
                )

        # SNAP/WiNAP zone swatches (only with the grid tariff on).
        # The label reuses the strip colours of the chart overlay.
        if getattr(self.config, "grid_tariff_enabled", False):
            zone_row = 0
            for name, color, label in (
                ("winap", "#7d9dff", "WiNAP (Oct-Mar, 23-05, from 2027)"),
                ("snap", "#ffc76e", "SNAP (Apr-Sep, 10-16)"),
            ):
                enabled = bool(getattr(
                    self.config,
                    "grid_zone_winap_enabled" if name == "winap"
                    else "grid_zone_snap_enabled", True))
                if not enabled:
                    continue
                y = 248 + 28 * shadow_avg_rows + 28 * zone_row
                zone_row += 1
                legend_svg += (
                    f'<rect x="10" y="{y}" width="20" height="4" '
                    f'fill="{color}" stroke="#000" stroke-width="1"/>'
                    f'<text x="40" y="{y + 12}" font-size="12" '
                    f'class="chart-text">{label}</text>'
                )

        # Shadow tariff swatch (solid slim companion bars right of
        # the main bars; comparison only, never steers).
        if shadow_rows:
            _sy = 248 + 28 * shadow_avg_rows + 28 * zone_rows
            legend_svg += (
                f'<rect x="10" y="{_sy}" width="20" height="14" '
                f'fill="rgba(77,163,255,0.45)" stroke="#4da3ff" '
                f'stroke-width="1"/>'
                f'<text x="40" y="{_sy + 12}" font-size="12" '
                f'class="chart-text">Shadow tariff ({_shadow_name}, '
                f'comparison only)</text>'
            )

        # Active market data source (RAM attributes of the itemlist --
        # shows which feed the chart data came from).
        try:
            market_line = (
                f"Data source: {self.market_items.current_market_name}"
                f" (failback: {self.market_items.failback_market_name})"
            )
        except Exception:
            market_line = None
        if market_line:
            legend_svg += (
                '<text x="10" y="%d" font-size="12" '
                f'class="chart-text">{market_line}</text>'
                % (258 + 28 * zone_rows + 28 * shadow_rows
                   + 28 * shadow_avg_rows)
            )

        legend_svg += "</svg>"
        return legend_svg

    def calculate_slider_percentages(self, current_soc, solar_expectation):
        # Normalize the SOC to a value between 0 and 100
        normalized_soc = min(100, max(0, current_soc))

        # When both SOC and solar expectation are high, adjust the sliders accordingly
        if normalized_soc > 80 and solar_expectation > 500:  # Define your own threshold values
            percentage1 = normalized_soc + 20
            percentage2 = normalized_soc / 2  # Adjust as needed
        else:
            # Default behavior
            percentage1 = normalized_soc
            percentage2 = normalized_soc * 2

        # Ensure that the calculated values are within the allowed range
        percentage1 = max(0, min(99, percentage1))
        percentage2 = max(100, min(200, percentage2))

        # Invert the values to achieve the desired behavior
        percentage1 = 99 - percentage1
        percentage2 = 200 - percentage2

        return percentage1, percentage2

    def run(self, host='0.0.0.0', port=5000, debug=False):

        if self.config.log_level == "DEBUG":
            debug = True
        bottle.TEMPLATE_PATH.insert(0, self.view_path)
        bottle.DEBUG = debug
        self.logger.log.info(f"start bottle host:{host}, port:{port}")

        # Bottle's default wsgiref-based dev server prints every HTTP
        # request to stderr ("127.0.0.1 - - [date] GET /stats 200 ..."),
        # which floods /tmp/seuss_error.log because service/run pipes
        # stderr there to capture real Python tracebacks. We patch the
        # wsgiref request handler globally to drop those access-log
        # lines. Real error output (tracebacks, sys.stderr writes,
        # bottle's log_error()) still goes through, so crashes are
        # still recorded in the error log.
        from wsgiref.simple_server import WSGIRequestHandler
        WSGIRequestHandler.log_message = lambda *a, **kw: None

        self.app.run(host=host, port=port, debug=debug)

    def stop(self):
        self.logger.log.debug(f"Bottle has stopped.")
        sys.stderr.close()
        self.app.close()

    def _is_numeric(self, value):
        try:
            float(value)
            return True
        except ValueError:
            return False

    def _extract_table_values(self, markdown_text):
        result_dict = {}

        # Find lines starting with "|" that are not headings
        splitlines = markdown_text.splitlines()
        lines = [line.strip() for line in splitlines if line.strip().startswith('|') and "Setting" not in line.split(' ', 1)[0] and "Meaning" not in line.split(' ', 1)[0] and "-------" not in line]
        for line in lines:
            # Teile die Zeile in Spalten auf
            # columns = [col.strip() for col in line.split('|') if col.strip()]
            columns = [col.strip() for col in re.split(r'(?<!\\)\|', line) if col.strip()]

            if len(columns) == 2:
                key, value = columns
                value = value.replace("<br/>", "\n")
                value = re.sub(r'\\\|', '|', value)
                key = key.replace("`", "")
                result_dict[key] = value

        return result_dict

    def _is_hex(self, string):
        try:
            if string == 0:
                return False
            int_value = int(str(string), 16)
            return True
        except (ValueError, TypeError):
            return False
