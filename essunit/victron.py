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

import json
import os
import socket
import sys
import time
from typing import Tuple

from core.log import CustomLogger
from core.mqttclient import MqttClient, MqttResult, Subscribers, PvInverterResults, GridMetersResults
from essunit.abstract_classes.essunit import ESSUnit, ESSStatus
from essunit.setpointkeeper import get_keeper, peek_keeper
from core.config import Config


class Victron(ESSUnit):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.logger = CustomLogger()
        self.use_vrm = kwargs.get("use_vrm", False)
        self.unit_id = kwargs.get("unit_id", Config.find_venus_unique_id())
        self.ip_address = kwargs.get("ip_address", "venus.local")
        self.user = kwargs.get("user", "")
        self.password = kwargs.get("password", "")
        # Discharge gate value (SD MaxDischargePower) restored when
        # discharge is granted; -1 = unlimited (GUI "AUS").
        self.max_discharge_power = kwargs.get("max_discharge_power", -1)
        # Observation runs (e.g. SEUSS in Docker against a foreign
        # live system) must be unable to write ANY register: every
        # setter, the keeper bridge and the low-level publish
        # helpers check this flag. Tracked here AND refreshed from
        # the live config in handle_config_update, so an editor
        # toggle takes effect without a restart.
        self.only_observation = bool(kwargs.get("only_observation", False))
        # Device family: "vebus" (MultiPlus/Quattro hub4 keeper) or
        # "multi_rs" (Multi RS Solar / RS via the acsystem Ess
        # setpoint -- same keeper logic, different write topic).
        _dt = str(kwargs.get("device_type", "vebus")).strip().lower()
        self.device_type = _dt if _dt in ("vebus", "multi_rs") else "vebus"
        self.mqtt_port = 1883
        self.subsribers = Subscribers()
        self.inverters = PvInverterResults()
        self.gridmeters = GridMetersResults()

        self.config.converter_efficiency = self.get_converter_efficiency()

        current_directory = os.path.dirname(os.path.realpath(sys.argv[0]))
        certificate_path = os.path.join(current_directory, 'certificate')
        self.certificate = os.path.join(certificate_path, "venus-ca.crt")
        if self.unit_id and self.use_vrm:
            self.ip_address = self._get_vrm_broker_url()
            self._is_resolvable(self.ip_address)
            self.logger.log.info(f"ESS Unit {self._name}: Use VRM MQTT Server.")
            self.mqtt_port = 8883
        elif self.unit_id and self.ip_address and self._is_resolvable(self.ip_address):
            self.logger.log.info(f"ESS Unit {self._name}: Use local MQTT Server, valid local ipaddress found.")
        else:
            self.use_vrm = False

        self.mqtt_config = {
            "ip_adresse": self.ip_address,
            "user": self.user,
            "password": self.password,
            "certificate": self.certificate,
            "mqtt_port": self.mqtt_port,
            "unit_id": self.unit_id
        }
        # System pack voltage detection cache. Once detected, sticks
        # for the lifetime of the process so we don't relog on every
        # essunit cycle and don't flip if the pack briefly droops below
        # a band threshold under load. None = not yet detected.
        self._detected_pack_full_voltage = None

        # SetpointKeeper: prozessweites Singleton (lazily via
        # self._keeper()); start/stopp durch set_charge/set_discharge.
        self._hub4_available = None      # None = not probed yet
        self._get_data()

        # self.mqtt = MqttClient(self.mqtt_config)

    def handle_config_update(self, config_data):
        victron_ess_unit = next((ess for ess in config_data.get('ess_unit', []) if ess.get('name') == self._name), None)
        enabled_value = victron_ess_unit.get('enabled') if victron_ess_unit else False
        only_observation_value = victron_ess_unit.get('only_observation') if victron_ess_unit else False

        self.only_observation = bool(only_observation_value)
        _dt = str(
            (victron_ess_unit or {}).get("device_type", "vebus")
        ).strip().lower()
        self.device_type = _dt if _dt in ("vebus", "multi_rs") else "vebus"
        if only_observation_value:
            # Observation locks only the charge/discharge writers
            # (see _observation_blocked call sites): the classic
            # reset path (set_charge('off') + set_discharge('on'))
            # must not publish scheduler/discharge registers, but an
            # existing grid-setpoint regulation (demand limiter /
            # manual overlay) is left untouched -- it deactivates
            # itself via its own inactive state (e.g. feed-in -1).
            self.logger.log.debug(f"ESS Unit {self._name} handle configuration change.")
            self.logger.log.info(
                f"ESS Unit {self._name} is in observation mode: "
                f"charge/discharge writes locked.")
        elif not enabled_value:
            self.logger.log.debug(f"ESS Unit {self._name} handle configuration change.")
            self.logger.log.info(f"ESS Unit {self._name} has been disabled.")
            self.logger.log.info(f"Charging mode is deactivated.")
            self.logger.log.info(f"Discharge mode is activated.")
            # No control authority: silence an existing keeper
            # (peek only -- never creates one); SD settings stay
            # untouched. The classic SD-toggle backend was removed
            # with the Venus >= 3.50 requirement.
            self.set_hands_off()

    _system_name_cache = {}  # unit_id -> (name|None, monotonic ts)

    def get_system_name(self):
        """Venus system name (Settings/SystemSetup/SystemName).

        Fast path: the keeper's live store (peek only -- never spawns
        a keeper from a read-only path). Fallback for runs without a
        keeper (observation/hands-off): a throttled one-shot read
        via the regular subscribe_multiple flow (the same flush the
        main subscription uses; a lone subscribe + R request gets
        no answer via VRM). Cached 10 min per unit, including empty
        results, so an unset name costs one slow read per 10 min
        instead of one per cycle."""
        try:
            keeper = peek_keeper(
                self.unit_id, getattr(self, "device_type", "vebus"))
            if keeper is not None and hasattr(keeper, "get_system_name"):
                name = keeper.get_system_name()
                if name:
                    return name
        except Exception:
            pass
        uid = getattr(self, "unit_id", None)
        if not uid:
            return None
        _now = time.monotonic()
        _cached = self._system_name_cache.get(uid)
        if _cached is not None and (_now - _cached[1]) < 600.0:
            return _cached[0]
        name = None
        try:
            subs = Subscribers()
            topic = (f"System:N/{uid}/settings/0/Settings/SystemSetup/"
                     f"SystemName")
            with MqttClient(self.mqtt_config) as mqtt:
                if mqtt.subscribe_multiple(subs, [topic]) == 0:
                    raw = subs.get('System', 'SystemName')
                    value = self._process_result(raw)
                    if isinstance(value, str) and value.strip():
                        name = value.strip()
        except Exception:
            name = None
        self._system_name_cache[uid] = (name, _now)
        return name

    def get_max_discharge_power_config(self):
        """The configured restore value for the SD discharge gate
        (ess_unit max_discharge_power; -1 = unlimited)."""
        try:
            return float(self.max_discharge_power)
        except (TypeError, ValueError):
            return None

    def get_max_discharge_power_register(self):
        """Current SD setting MaxDischargePower (GX ESS 'Limit
        inverter power'): -1 = unlimited/off, 0 = discharge blocked,
        >0 = watt cap. None when no value has been received yet."""
        try:
            value = self._process_result(
                self.subsribers.get('DisCharge', 'MaxDischargePower'))
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def get_battery_current_voltage(self):
        try:
            currentvoltage = self._process_result(self.subsribers.get('Battery', 'Voltage'))
            currentvoltage = round(float(currentvoltage), 2)
            self.logger.log.info(f"{self._name} Batterie Voltage: {currentvoltage} V")
            return currentvoltage
        except (TypeError, ValueError) as e:
            self.logger.log.warning(f"Error converting currentvoltage: {e}")
            currentvoltage = 0.0  # Setze einen Standardwert
            return currentvoltage

    def _detect_pack_full_voltage(self):
        """
        Auto-detect pack-full voltage (V) from the battery's current
        voltage. We classify into 12V / 24V / 48V LiFePO4 systems and
        return the corresponding "full" voltage (cell_count * 3.45V):

            48V (16S):  full = 55.20V   -> voltage in [35.0, ...]
            24V  (8S):  full = 27.60V   -> voltage in [17.5, 35.0)
            12V  (4S):  full =  13.80V  -> voltage in [ 8.0, 17.5)
            below 8V or no reading      -> 0.0  (don't guess)

        The Wh figures (cycles, RTE display, capacity tiles) want a
        STABLE pack voltage so they don't flip back and forth as the
        battery cycles between empty and full. We therefore detect
        once on first valid reading, log it, and cache the result for
        the lifetime of the process. If a later voltage falls into a
        different band (e.g. 48V system briefly droops to 39V under
        load -- still in "48V band" by our threshold; safe), the
        cache still wins.
        """
        if self._detected_pack_full_voltage is not None:
            return self._detected_pack_full_voltage

        v = self.get_battery_current_voltage() or 0
        if v >= 35.0:
            full = 55.20
            label = "48V"
        elif v >= 17.5:
            full = 27.60
            label = "24V"
        elif v >= 8.0:
            full = 13.80
            label = "12V"
        else:
            # No usable reading yet; return 0 but DON'T cache -- so
            # later calls retry until DBus delivers something useful.
            return 0.0

        self._detected_pack_full_voltage = full
        self.logger.log.info(
            f"{self._name} Detected {label} LiFePO4 system "
            f"(current voltage {v}V); using {full}V as pack-full "
            f"voltage for Wh calculations."
        )
        return full

    def get_battery_current_wh(self):
        soc = self.get_soc() or 0
        full_capacity = (self.get_battery_capacity() / soc) * 100 if soc > 0 else 0.0
        battery_capacity_wh = full_capacity * self._detect_pack_full_voltage()
        battery_current_wh = ((soc or 0) / 100) * battery_capacity_wh
        self.logger.log.debug(f"{self._name} Batterie Current wh: {battery_current_wh}Wh")
        return battery_current_wh

    def get_battery_full_wh(self):
        soc = self.get_soc() or 0
        full_capacity = (self.get_battery_capacity() / soc) * 100 if soc > 0 else 0.0
        battery_capacity_wh = full_capacity * self._detect_pack_full_voltage()
        self.logger.log.debug(f"{self._name} Batterie Full wh: {battery_capacity_wh}Wh")
        return battery_capacity_wh

    def get_battery_min_wh(self):
        min_soc_limit = self.get_battery_minimum_soc_limit() or 0
        battery_capacity_wh = self.get_battery_full_wh()
        return min_soc_limit / 100 * battery_capacity_wh

    def get_battery_minimum_soc_limit(self):
        minimumsoclimit = self._process_result(self.subsribers.get('Battery', 'MinimumSocLimit'))
        self.logger.log.debug(f"{self._name} Batterie MinimumSocLimit: {minimumsoclimit}%")
        return minimumsoclimit

    def get_battery_capacity(self):
        capacity = self._process_result(self.subsribers.get('Battery', 'Capacity'))

        if capacity is None:
            self.logger.log.warning(f"{self._name} Battery capacity not available")
            return 0.0  # or raise a controlled exception

        try:
            self.logger.log.debug(f"{self._name} Batterie capacity: {capacity} Ah")
            return float(capacity)
        except (TypeError, ValueError):
            self.logger.log.error(f"{self._name} Invalid battery capacity: {capacity}")
            return 0.0

    def get_battery_installed_capacity(self):
        installed_capacity = self._process_result(self.subsribers.get('Battery', 'InstalledCapacity'))
        self.logger.log.debug(f"{self._name} Batterie installed capacity: {installed_capacity} Ah")
        return installed_capacity

    def get_soc(self):
        soc = self._process_result(self.subsribers.get('Battery', 'Soc'))
        self.logger.log.debug(f"{self._name} SOC: {soc}%")
        return soc

    def get_active_soc_limit(self):
        soc = self._process_result(self.subsribers.get('Control', 'ActiveSocLimit'))
        self.logger.log.debug(f"{self._name} ActiveSocLimit: {soc}%")
        return soc

    def get_scheduler_soc(self):
        soc = self._process_result(self.subsribers.get('Schedule', 'Soc'))
        self.logger.log.info(f"{self._name} Scheduler SOC: {soc}%")
        return soc

    def set_active_soc_limit(self, value):
        if self._observation_blocked("set active SOC limit"):
            return
        try:
            current_value = self._process_result(self.subsribers.get('Control', 'ActiveSocLimit'))
            if value == current_value: return
            self._publish(f"/{self.unit_id}/settings/0/Settings/CGwacs/BatteryLife/MinimumSocLimit", value)
        except (TypeError, ValueError) as e:
            self.logger.log.error(f"Error: {e}")

    # ------------------------------------------------------------------
    # SetpointKeeper bridge: on hub4 firmware charging AND the
    # discharge-grant run through the RAM grid setpoint; the SD
    # settings (MaxDischargePower, scheduler Day/Duration/Soc) and
    # the ForceCharge override are no control channels.
    # ------------------------------------------------------------------

    def _observation_blocked(self, action):
        """
        True (and logged) when this unit runs in observation mode.
        Scope is deliberately narrow: only the Victron
        charge/discharge writers (set_charge, set_discharge, active
        SOC limit and the classic register publishes behind them)
        are locked. Grid-setpoint regulation (manual feed-in overlay
        and the demand limiter, both keeper-based) is NOT locked --
        it deactivates itself via its own inactive state (feed-in
        slider at -1), and smart switches are independent actuators
        that follow their own decisions in every mode.
        """
        if getattr(self, "only_observation", False):
            self.logger.log.warning(
                f"{self._name}: observation mode -- blocked {action} "
                f"(no writes to the device).")
            return True
        return False

    def _keeper(self):
        """Process singleton (essunit objects are rebuilt per cycle)."""
        return get_keeper(
            self.mqtt_config, self.unit_id,
            logger=self.logger,
            device_type=getattr(self, "device_type", "vebus"))

    def _keeper_charge_power_w(self):
        """
        Charge COMMAND side: a deliberately HIGH target -- the ESS
        loop self-regulates at the physical ceiling; commanding more
        than possible simply caps (user-verified live 2026-10-06: a
        32000 W setpoint charged at the system's full rate, and the
        old "measured 2628 W" was never a hardware limit, just the
        stored echo of our own earlier command). No measured/
        capability resolution here: a stored measured value is
        CIRCULAR on the command side -- it can only ratchet down,
        never up. The measured value stays on the PLANNING side
        (conditions._resolve_charge_power_w), where it measures the
        self-capped reality.
        """
        return 32000.0

    def set_manual_feedin(self, watts):
        """
        Manual grid overlay (the UI slider): -1 deactivates, 0 holds the
        grid neutral, > 0 feeds that many watts into the grid. hub4
        setpoint path only: the classic register backend has no such
        channel. Returns True when the command reached the keeper.
        """
        if self._hub4_decision():
            self._keeper().set_manual_feedin(watts)
            return True
        self.logger.log.warning(
            "Manual grid overlay needs the ESS setpoint path "
            "(hub4 keeper on VE.Bus, acsystem Ess on Multi RS).")
        return False

    def get_manual_feedin(self):
        """(active, watts) of the manual grid feed-in. Read-only: this
        must NEVER create a keeper (an observation run would otherwise
        spawn one that sits in HOLD and publishes a grid setpoint)."""
        keeper = peek_keeper(
            self.unit_id, getattr(self, "device_type", "vebus"))
        if keeper is not None:
            try:
                return keeper.get_manual_feedin()
            except Exception:
                pass
        return (False, 0.0)

    def update_manual_guard(self, allowed, reason=""):
        """Cycle-side guard refresh for an active manual feed-in.
        Read-only: only touches an already existing keeper."""
        keeper = peek_keeper(
            self.unit_id, getattr(self, "device_type", "vebus"))
        if keeper is not None:
            try:
                keeper.update_manual_guard(allowed, reason)
            except Exception:
                pass

    def set_hands_off(self):
        """
        No control authority (observation / disabled): silence an
        existing keeper. Uses peek -- it does NOT create a keeper, so a
        pure observation run never spawns one/thread and never writes.
        """
        keeper = peek_keeper(self.unit_id, getattr(self, "device_type", "vebus"))
        if keeper is not None:
            keeper.set_hands_off()

    def set_demand_control(self, hard_limit_w=0.0, charge_target_w=0.0,
                           shaving=False, shaving_cap_w=0.0,
                           gate_open=False, gate_enforced=None,
                           charge_block=False):
        """
        Grid demand limiter (demand charge) -> SetpointKeeper. hub4
        setpoint path only: the classic register backend does not own the
        grid import setpoint, so the demand cap cannot be enforced there.
        Returns True when the values reached the keeper.
        """
        if getattr(self, "only_observation", False) and not (
                hard_limit_w or charge_target_w or shaving
                or shaving_cap_w):
            # Pure reset (all zero/off) in observation mode: never
            # create the keeper just to tell it "off" -- creating it
            # would start its thread in HOLD and begin publishing
            # grid setpoints. An ACTIVE limiter (hard > 0 etc.) is
            # setpoint regulation and remains allowed (see
            # _observation_blocked scope note).
            return True
        if self._hub4_decision():
            # SD gate exists only on VE.Bus; Multi RS (keeper-only)
            # keeps the protective HOLD publishing (enforced=False).
            if gate_enforced is None:
                gate_enforced = (
                    getattr(self, "device_type", "vebus") != "multi_rs")
            self._keeper().set_demand_control(
                hard_limit_w, charge_target_w, shaving, shaving_cap_w,
                gate_open=gate_open, gate_enforced=gate_enforced,
                charge_block=charge_block)
            return True
        return False

    def get_demand_control(self):
        """(hard_limit_w, charge_target_w, shaving, shaving_cap_w) from
        the keeper. Read-only: never creates a keeper."""
        keeper = peek_keeper(
            self.unit_id, getattr(self, "device_type", "vebus"))
        if keeper is not None:
            try:
                return keeper.get_demand_control()
            except Exception:
                pass
        return (0.0, 0.0, False, 0.0)

    def _rs_probe_available(self):
        """One-shot read of the acsystem Ess setpoint path: True when
        the RS aggregate service answers with a value."""
        try:
            with MqttClient(self.mqtt_config) as mqtt:
                result = MqttResult()
                rc = mqtt.subscribe(
                    result,
                    f"N/{self.unit_id}/acsystem/0/Ess/AcPowerSetpoint")
                return rc == 0 and result.result is not None
        except Exception:
            return False

    def _hub4_decision(self, timeout_s=3.0):
        """
        Tri-state hub4 probe for the charge/discharge writers:
        True (hub4 present), False (definitively old firmware --
        only from a previously completed probe) or None (still
        unknown after waiting). The writers must NOT fall back to
        classic SD writes while the probe is merely slow: at
        startup that race wrote MaxDischargePower=0 into the SD
        register (discharge blocked forever, guard heal aside) on
        hub4 systems whose ProductName reply simply had not landed
        yet. Unknown -> defer this cycle, decide next cycle.
        A still-unknown result is cached for 30 s so old-firmware
        systems do not pay the wait on every setter call.
        """
        known = getattr(self, "_hub4_available", None)
        if known is not None:
            return bool(known)
        if time.time() < getattr(self, "_hub4_probe_after", 0.0):
            return None
        if getattr(self, "device_type", "vebus") == "multi_rs":
            # RS family: probe the acsystem aggregate service's Ess
            # setpoint path instead of the VE.Bus hub4 ProductName.
            if self._rs_probe_available():
                self._hub4_available = True
                return True
            self._hub4_probe_after = time.time() + 30.0
            return None
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                name = self._process_result(
                    self.subsribers.get('Hub4', 'ProductName'))
            except (TypeError, ValueError):
                name = None
            if name is not None:
                self._hub4_available = True
                return True
            time.sleep(0.1)
        self._hub4_probe_after = time.time() + 30.0
        return None

    def set_discharge(self, status):
        if self._observation_blocked("set discharge"):
            return
        try:
            status_enum = ESSStatus(status.lower())
            hub4 = self._hub4_decision()
            if hub4 is None:
                self.logger.log.debug(
                    "set_discharge deferred: hub4 probe pending")
                return
            if hub4:
                # Keeper discharge grant only (FREE/HOLD setpoint
                # modes). The physical SD gate lives in
                # set_discharge_gate() so the caller can OR it with
                # peak-shaving demand without double writes.
                self._keeper().set_discharge(status_enum == ESSStatus.ON)
                return
            self.logger.log.error(
                "set_discharge: hub4 ESS control not available -- "
                "VenusOS >= 3.50 is required for control; no "
                "classic SD fallback write performed.")

        except (TypeError, ValueError) as e:
            self.logger.log.error(f"Error: {e}")

    def set_discharge_gate(self, open_wanted):
        """Physical SD discharge gate (MaxDischargePower), VE.Bus only.

        Restored 2026-12-25: RAM-only HOLD left the pack steadily
        discharging ~100 W because the keeper's house-PV estimate
        misses AC-in-side flows/losses the ESS loop then covers from
        the pack. The caller ORs the economic discharge grant with
        peak-shaving demand, so the gate opens for planned discharge
        or when a 15-min block average heads for the demand limit.
        Edge-triggered: write only on deviation (closed -> 0 W block,
        open -> configured user value verbatim). Multi RS keeps the
        keeper-only path (gate unproven there); probe-pending defers
        like the other writers."""
        if self._observation_blocked("set discharge gate"):
            return
        if str(getattr(self, "device_type", "vebus") or "vebus"
               ).strip().lower() != "vebus":
            return
        try:
            if self._hub4_decision() is not True:
                return
            subsribers = getattr(self, "subsribers", None)
            if subsribers is None:
                return
            desired = (getattr(self, "max_discharge_power", -1)
                       if open_wanted else 0)
            try:
                desired_f = float(desired)
            except (TypeError, ValueError):
                desired_f = -1.0
            current = self._process_result(
                subsribers.get('DisCharge', 'MaxDischargePower'))
            try:
                current_f = float(current)
            except (TypeError, ValueError):
                current_f = None
            if current_f != desired_f:
                self.logger.log.info(
                    f"{getattr(self, '_name', 'Victron')} SD "
                    f"discharge gate -> {desired} W (was {current}).")
                self._publish(
                    f"/{self.unit_id}/settings/0/Settings/CGwacs/"
                    f"MaxDischargePower", desired)
        except Exception as e:
            self.logger.log.error(f"Error: {e}")

    def set_charge(self, status):
        if self._observation_blocked("set charge"):
            return
        try:
            status_enum = ESSStatus(status.lower())
            hub4 = self._hub4_decision()
            if hub4 is None:
                self.logger.log.debug(
                    "set_charge deferred: hub4 probe pending")
                return
            if not hub4:
                self.logger.log.error(
                    "set_charge: hub4 ESS control not available -- "
                    "VenusOS >= 3.50 is required for control; no "
                    "classic SD fallback write performed.")
                return
            if status_enum == ESSStatus.ON:
                self._keeper().set_charge(True, self._keeper_charge_power_w())
            elif status_enum == ESSStatus.OFF:
                self._keeper().set_charge(False)

        except (TypeError, ValueError) as e:
            self.logger.log.error(f"Error: {e}")

    def hub4_available(self):
        """
        True when the hub4 ESS control service answered (RAM override
        registers /Overrides/* available). Probed via the subscribed
        ProductName item; retried until it answers either way, so slow
        brokers are not misdetected as "old firmware".
        """
        if self._hub4_available is None:
            name = self._process_result(self.subsribers.get('Hub4', 'ProductName'))
            if name is not None:
                self._hub4_available = True
        return bool(self._hub4_available)

    def _publish_many(self, topic_values):
        """
        Batch publish through ONE mqtt connection. _publish() opens a
        fresh MqttClient per value -- use this when several registers
        must be written at once.
        """
        if not topic_values:
            return
        if self._observation_blocked("publish batch"):
            return
        with MqttClient(self.mqtt_config) as mqtt:
            for topic, value in topic_values:
                data = {"value": value}
                try:
                    rc = mqtt.publish(f"W{topic}", json.dumps(data))
                    self.logger.log.debug(
                        f"{self._name} publish rc={rc} {topic}"
                    )
                except Exception as e:
                    self.logger.log.error(
                        f"{self._name} publish failed {topic}: {e}"
                    )


    def get_grid_meters(self):
        meters = self.gridmeters
        return meters

    def get_solar_energy(self):
        inverters = self.inverters
        return inverters

    def get_max_charge_capability_w(self):
        """
        Charge power (W) the system can currently achieve, derived from
        live GX/BMS values: min(MaxChargeCurrent setting, BMS CCL) x
        pack voltage. Follows every setting or hardware change
        automatically (e.g. raising the charge current for a 3-phase
        retrofit) without any manual configuration. Returns None when
        nothing readable is available.
        """
        amps = []
        try:
            setting = self._process_result(
                self.subsribers.get('ChargeCap', 'MaxChargeCurrent'))
            if isinstance(setting, (int, float)) and setting > 0:
                amps.append(float(setting))
        except (TypeError, ValueError):
            pass
        try:
            ccl = self._process_result(
                self.subsribers.get('CCL', 'MaxChargeCurrent'))
            if isinstance(ccl, (int, float)) and ccl > 0:
                amps.append(float(ccl))
        except (TypeError, ValueError):
            pass
        try:
            voltage = float(self.get_battery_current_voltage() or 0)
        except (TypeError, ValueError):
            voltage = 0.0
        if not amps or voltage <= 0:
            return None
        return round(min(amps) * voltage, 1)

    def get_version(self):
        version = self._process_result(self.subsribers.get('Firmware', 'Version'))
        return version

    def _gridmeters(self, mqtt):
        base_topic = f'N/{self.unit_id}/grid'
        discovery_topic = f"{base_topic}/#"
        mqtt.subscribe(self.gridmeters, discovery_topic)

    def _inverters(self, mqtt):
        base_topic = f'N/{self.unit_id}/pvinverter'
        discovery_topic = f"{base_topic}/#"
        mqtt.subscribe(self.inverters, discovery_topic)

    def _get_battery_instance(self, mqtt):
        try:
            mqtt_result = MqttResult()
            rc = mqtt.subscribe(mqtt_result, f"N/{self.unit_id}/system/0/Batteries")
            if rc == 0:
                # Extrahieren des Werts
                batteries = self._process_result(mqtt_result.result)

                # Schleife durch die Batterien und finde die aktive Batterie
                for battery in batteries:
                    if battery.get('active_battery_service'):
                        instance = battery.get('instance')
                        return instance

                # Falls keine aktive Batterie gefunden wurde
                return None
        except (TypeError, json.JSONDecodeError) as e:
            self.logger.log.error(f"Error decoding JSON: {e}")
            return None

    def _publish(self, topic, value, retain=False):
        if self._observation_blocked("publish"):
            return
        name = topic.split("/")[-1]
        data = {"value": value}
        with MqttClient(self.mqtt_config) as mqtt:
            mqtt_result = MqttResult()
            rc = mqtt.publish(f"W{topic}", json.dumps(data), retain=retain)
            self.logger.log.debug(f"{self._name} {name}: rc={rc}")
            if rc == 0:
                if mqtt.subscribe(mqtt_result, f"N{topic}") == 0:
                    value = self._process_result(mqtt_result.result)
                    self.logger.log.debug(f"{self._name}: {name} {value}")

    def _process_result(self, result):
        if result is None: return None
        parsed_result = json.loads(result)
        value = parsed_result.get('value')
        return value

    def _is_resolvable(self, ip_address):
        try:
            socket.gethostbyname(ip_address)
            return True
        except (socket.error, socket.gaierror) as e:
            self.logger.log.error(f"Error in name resolution: {e}")
            self.logger.log.error("Please check your network connection and Mqtt broker configuration.")
            raise ValueError("Error creating Victron instance: Unable to resolve IP address.")

    def _get_vrm_broker_url(self):
        sum = 0
        for character in self.unit_id.lower().strip():
            sum += ord(character)
        broker_index = sum % 128
        return "mqtt{}.victronenergy.com".format(broker_index)

    def _get_data(self):
        # NOTE (audit 2026-12-30, reverted same day): merging these
        # into ONE connection breaks the read protocol -- MqttClient
        # .subscribe() waits for the FIRST message of ANY active
        # subscription, so with grid/# still subscribed the battery
        # instance read consumed a grid power payload. Three separate
        # connections is the contract; the churn is a known cost
        # (proper fix: a persistent client with topic-routed waits).
        with MqttClient(
                self.mqtt_config) as mqtt:
            self._gridmeters(mqtt)
        with MqttClient(
                self.mqtt_config) as mqtt:
            self._inverters(mqtt)

        with MqttClient(
                self.mqtt_config) as mqtt:

            instance = self._get_battery_instance(mqtt)
            if instance is None:
                # No active battery on the bus: subscribing the
                # literal 'battery/None/...' topics silently zeroed
                # every voltage/capacity read and with it all Wh math
                # (audit 2026-12-30) -- skip them loudly instead.
                self.logger.log.warning(
                    "No battery instance on the bus -- skipping the "
                    "battery voltage/capacity topics this cycle.")
                battery_topics = []
            else:
                battery_topics = [
                    f"Battery:N/{self.unit_id}/battery/{instance}/Dc/0/Voltage",
                    f"Battery:N/{self.unit_id}/battery/{instance}/Capacity",
                    f"Battery:N/{self.unit_id}/battery/{instance}/InstalledCapacity",
                    f"CCL:N/{self.unit_id}/battery/{instance}/Info/MaxChargeCurrent",
                ]
            topics_to_subscribe = [
                f"Schedule:N/{self.unit_id}/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/0/Day",
                f"Schedule:N/{self.unit_id}/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/0/Duration",
                f"Schedule:N/{self.unit_id}/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/0/Soc",
                f"Schedule:N/{self.unit_id}/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/0/Start",
                f"Battery:N/{self.unit_id}/system/0/Dc/Battery/Soc",
                f"Control:N/{self.unit_id}/system/0/Control/ActiveSocLimit",
                f"DisCharge:N/{self.unit_id}/settings/0/Settings/CGwacs/MaxDischargePower",
                f"Hub4:N/{self.unit_id}/hub4/0/ProductName",
                f"Battery:N/{self.unit_id}/settings/0/Settings/CGwacs/BatteryLife/MinimumSocLimit",
                f"ChargeCap:N/{self.unit_id}/settings/0/Settings/SystemSetup/MaxChargeCurrent",
                f"Firmware:N/{self.unit_id}/platform/0/Firmware/Installed/Version"
            ] + battery_topics

            rc = mqtt.subscribe_multiple(self.subsribers, topics_to_subscribe)
            if rc == 0:
                if self.subsribers.count_topics(self.subsribers.subscribesValues) != self.subsribers.count_values(
                        self.subsribers.subscribesValues):
                    self.logger.log.error(f"Error: Not all required values were provided. Check your ESS settings.")
                    return

#                # Extrahieren des Werts
#                self.logger.log.info(f"{self._name} Schedule Charge: {self._process_result(self.subsribers.get('Schedule', 'Day'))}")
#                self.logger.log.info(f"{self._name} DisCharge: {self._process_result(self.subsribers.get('DisCharge', 'MaxDischargePower'))}")
#                self.logger.log.info(f"{self._name} Battery Voltage: {self._process_result(self.subsribers.get('Battery', 'Voltage'))}")
#                self.logger.log.info(f"{self._name} Battery Capacity: {self._process_result(self.subsribers.get('Battery', 'Capacity'))}")
#                self.logger.log.info(f"{self._name} Battery/SOC: {self._process_result(self.subsribers.get('Battery', 'Soc'))}%")
#                self.logger.log.info(f"{self._name} Schedule/Duration: {self._process_result(self.subsribers.get('Schedule', 'Duration'))}")
#                self.logger.log.info(f"{self._name} Schedule/Soc: {self._process_result(self.subsribers.get('Schedule', 'Soc'))}")
#                self.logger.log.info(f"{self._name} Battery/MinimumSocLimit: {self._process_result(self.subsribers.get('Battery', 'MinimumSocLimit'))}")
    def get_converter_efficiency(self) -> Tuple[float, float]:
        return 0.84, 0.90

    def get_config(self):
        mqtt_config = self.mqtt_config
        mqtt_config["type"] = "mqtt"
        mqtt_config["interval_duration"] = 5
        mqtt_config["unit_id"] = self.unit_id
        mqtt_config["keep_alive_topic"] = f"R/{self.unit_id}/keepalive"
        mqtt_config["topics"] = {
            "P_AC_consumption_L1": f"N/{self.unit_id}/system/0/Ac/Consumption/L1/Power",
            "P_AC_consumption_L2": f"N/{self.unit_id}/system/0/Ac/Consumption/L2/Power",
            "P_AC_consumption_L3": f"N/{self.unit_id}/system/0/Ac/Consumption/L3/Power",
            "number_of_phases": f"N/{self.unit_id}/system/0/Ac/Consumption/NumberOfPhases",
            "G_AC_consumption_L1": f"N/{self.unit_id}/system/0/Ac/Grid/L1/Power",
            "G_AC_consumption_L2": f"N/{self.unit_id}/system/0/Ac/Grid/L2/Power",
            "G_AC_consumption_L3": f"N/{self.unit_id}/system/0/Ac/Grid/L3/Power",
            "number_of_grid_phases": f"N/{self.unit_id}/system/0/Ac/Grid/NumberOfPhases",
            "P_DC_consumption_Battery":f"N/{self.unit_id}/system/0/Dc/Battery/Power",
            "PV_AC_OUT_L1":f"N/{self.unit_id}/system/0/Ac/PvOnOutput/L1/Power",
            "PV_AC_OUT_L2":f"N/{self.unit_id}/system/0/Ac/PvOnOutput/L2/Power",
            "PV_AC_OUT_L3":f"N/{self.unit_id}/system/0/Ac/PvOnOutput/L3/Power",
            "PV_AC_GRID_L1": f"N/{self.unit_id}/system/0/Ac/PvOnGrid/L1/Power",
            "PV_AC_GRID_L2": f"N/{self.unit_id}/system/0/Ac/PvOnGrid/L2/Power",
            "PV_AC_GRID_L3": f"N/{self.unit_id}/system/0/Ac/PvOnGrid/L3/Power",
            "PV_AC_GENSET_L1": f"N/{self.unit_id}/system/0/Ac/PvOnGenset/L1/Power",
            "PV_AC_GENSET_L2": f"N/{self.unit_id}/system/0/Ac/PvOnGenset/L2/Power",
            "PV_AC_GENSET_L3": f"N/{self.unit_id}/system/0/Ac/PvOnGenset/L3/Power",
            "PV_DC": f"N/{self.unit_id}/system/0/Dc/Pv/Power",
            "SOC": f"N/{self.unit_id}/system/0/Dc/Battery/Soc"
        }
        return mqtt_config