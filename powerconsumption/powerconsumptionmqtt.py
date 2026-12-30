
import socket
import time
import threading
import paho.mqtt.client as mqtt
import json

from core.utils import Utils
from powerconsumption.abstract_classes.powerconsumption import PowerConsumptionBase

class PowerConsumptionMQTT(PowerConsumptionBase):
    def __init__(self, interval_duration=5, mqtt_config=None):
        super().__init__(interval_duration)
        self.keep_alive_running = False

        # MQTT configuration
        self.broker = None
        self.port = None
        self.unit_id = None
        self.keep_alive_topic = None
        self.data_topics = {}
        self.mqtt_config = mqtt_config

        # MQTT client
        self.client = None
        self._loop_running = False

        self.update_config(mqtt_config)

    def update_config(self, mqtt_config=None):
        """Sets the MQTT configuration, reconnects the client, and updates the topics."""
        broker = mqtt_config.get("ip_adresse", "localhost")
        port = mqtt_config.get("mqtt_port", 1883)
        user = mqtt_config.get('user', "")
        password = mqtt_config.get('password', "")
        certificate = mqtt_config.get('certificate', None)
        unit_id = mqtt_config.get('unit_id', "")

        if self.client:
            # If a client exists, compare the current and new configuration
            if broker == self.broker and port == self.port and unit_id == self.unit_id:
                self.logger.log.debug("MQTT config unchanged. No reconnection needed.")
                return

            self.logger.log.debug("MQTT config changed. Reconnecting client...")
            self.client.disconnect()
            self.client = None

        # Save new configuration
        if not broker:
            return

        self.broker = broker
        self.port = port
        self.unit_id = unit_id

        # Set topics based on the new unit_id
        self.keep_alive_topic = mqtt_config.get("keep_alive_topic", "")
        self.data_topics = mqtt_config.get("topics")

        # Initialize MQTT client
        self.client = mqtt.Client(client_id=f"seuss-power-consumption-{Utils.generate_random_hex(8)}",
                                  protocol=mqtt.MQTTv5,
                                  callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_message = self.on_message
        self.client.on_disconnect = self.on_disconnect
        self.client.on_connect = self._on_connect

        if port == 8883:
            ssl_context = Utils.create_ssl_context(certificate)
            if ssl_context:
                self.client.tls_set_context(ssl_context)

        try:
            if user:
                plain_password = Utils.decode_from_base64(password)
                self.client.username_pw_set(user, password=plain_password)

            self.client.connect(self.broker, self.port, keepalive=60)
            self.logger.log.debug("Connected to MQTT broker.")
            if self._loop_running:
                for topic in (self.data_topics or {}).values():
                    self.client.subscribe(topic)
                # One loop thread, ever: a config change used to spawn
                # ANOTHER loop_forever thread while the old one had
                # not yet noticed the disconnect -- two threads on one
                # socket (audit 2026-12-30).
                if (getattr(self, "_loop_thread", None) is not None
                        and self._loop_thread.is_alive()):
                    self.logger.log.warning(
                        "MQTT loop thread already running -- "
                        "not starting a second one.")
                else:
                    self._loop_thread = threading.Thread(
                        target=self.mqtt_loop, daemon=True)
                    self._loop_thread.start()
        except socket.gaierror as e:
            self.logger.log.error(f"Network error: {e}. Broker hostname could not be resolved.")
        except ConnectionRefusedError as e:
            self.logger.log.error(f"Connection refused: {e}. Is the broker online?")
        except Exception as e:
            self.logger.log.error(f"Unexpected error: {e}")

    def on_message(self, client, userdata, msg):
        """Callback for incoming MQTT messages"""
        topic = msg.topic
        try:
            payload = json.loads(msg.payload.decode())
        except json.JSONDecodeError:
            self.logger.log.error(f"JSON decoding error for payload: {msg.payload}")
            return

        if topic in self.data_topics.values():
            topic_key = next((k for k, v in self.data_topics.items() if v == topic), None)
            try:
                self.handler.update_values(topic_key, payload)
            except Exception as e:
                # One bad payload must never kill the paho loop
                # thread (that froze all live power + grid-demand
                # data at zero). Log and drop this message.
                self.logger.log.error(
                    f"Power update_values failed for {topic}: {e}",
                    exc_info=True)
                return

            if self.handler.all_required_data_complete() and self.handler.check_for_data():
                self.current_power = self.handler.get_power("AC_POWER")
                self.current_grid_power = self.handler.get_power("AC_GRID_POWER")
                self.P_DC_consumption_Battery = self.handler.get_power("BATTERY_POWER")
                # PV is optional in the user's MQTT setup -- get_power
                # returns 0 if the topic isn't mapped, which is fine.
                pv = self.handler.get_power("PV_POWER") or 0
                timestamp = time.time()
                try:
                    self.update(self.current_power, self.current_grid_power,
                                self.P_DC_consumption_Battery, timestamp,
                                pv_power=pv)
                except Exception as e:
                    # A single bad update (e.g. a None price or a broken
                    # dispatcher read that escaped its own guards) must
                    # never kill the MQTT loop thread. Log and continue.
                    self.logger.log.error(f"Power update failed: {e}", exc_info=True)

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        """(Re)subscribe all data topics on every (re)connect.

        loop_forever reconnects the transport by itself, but with a
        clean session the broker has dropped the subscriptions --
        without this, a single broker/GX restart (e.g. the weekend
        config re-import) silently starves every realtime value
        while the emit loop keeps sending zeros (verified live
        2026-12-28)."""
        if rc != 0:
            return
        for topic in (self.data_topics or {}).values():
            try:
                client.subscribe(topic)
            except Exception as e:
                self.logger.log.debug(
                    f"resubscribe failed for {topic}: {e}")

    def on_disconnect(self, client, userdata, *args):
        """Universal disconnect callback compatible with all Paho versions"""
        self.logger.log.debug(f"Disconnected from MQTT broker. Args: {args}")

    def send_keep_alive(self):
        """Send periodic keep-alive messages to the broker"""
        while self.keep_alive_running:
            time.sleep(self.interval_duration)
            if self.client and self.keep_alive_running:
                if self.client.is_connected():
                    cost = self.energy_costs_by_hour.get(str(self.current_hour), 0.0)
                    total_cost = sum(self.energy_costs_by_hour.values())
                    # Use ISO-date keys (consistent with update() and
                    # save_day()). Was str(tm_yday) -- a legacy bug
                    # that silently overwrote last year's same-yday
                    # entry every January.
                    self.energy_costs_by_day[self._today_iso()] = total_cost
                    # Shadow twin (comparison only): mirror today's
                    # running shadow total like the active cost above.
                    partial_shadow_total = (
                        sum(self.energy_costs_shadow_by_hour.values())
                        if self.energy_costs_shadow_by_hour else None)
                    # Active cost over the shadow-covered hours only
                    # (first shadow day starts mid-day): the honest
                    # counterpart for the saved-vs-shadow tile.
                    shadow_covered_active = (
                        sum(self.energy_costs_by_hour.get(h, 0) or 0
                            for h in self.energy_costs_shadow_by_hour)
                        if self.energy_costs_shadow_by_hour else None)
                    if partial_shadow_total is not None:
                        self.energy_costs_shadow_by_day[
                            self._today_iso()] = partial_shadow_total
                    # Today-so-far FULL shadow cost, retrocomputed
                    # over all hours with active cost data (both
                    # price curves for today are known): this is the
                    # "what would today-so-far have cost at the shadow
                    # tariff" number, comparable to Grid Cost today.
                    retro_shadow_total = (
                        self.retro_shadow_cost_today_cents())
                    shadow_total = (
                        retro_shadow_total
                        if retro_shadow_total is not None
                        else partial_shadow_total)

                    pv = self.handler.get_power("PV_POWER") or 0

                    # --- PV feed dropout fallback (display) ---
                    # Detection via the ENERGY BALANCE, not message
                    # staleness: with the DTU down the GX keeps
                    # publishing PV topics with value 0, so timestamps
                    # never age. If reported PV is ~0 but the measured
                    # flows leave a hole > 200 W, that hole IS the
                    # panels -- show it as the reconstructed PV value
                    # and use it in the live loss/efficiency balance so
                    # those don't degenerate to 0 W / 100 %.
                    _house = self.current_power or 0
                    _grid = self.current_grid_power or 0
                    _batt = self.P_DC_consumption_Battery or 0
                    pv_stale = False
                    pv_estimate = 0.0
                    try:
                        _hole = (
                            _house
                            + max(_batt, 0)
                            + max(-_grid, 0)
                            - max(_grid, 0)
                            - max(-_batt, 0)
                            - max(pv, 0)
                        )
                        if (pv or 0) < 50 and _hole > 200:
                            pv_stale = True
                            pv_estimate = round(_hole, 1)
                    except Exception:
                        pass

                    # Realtime loss & efficiency from integrated
                    # energy over rolling windows (15/60 min) instead
                    # of the instantaneous frame ratio: components
                    # arrive with skew, so the per-frame % jittered
                    # between 0-100 at low power. Buckets use reported
                    # PV (same definition as the daily loss); the
                    # reconstructed PV above stays a display-only
                    # fallback for the pv tile.
                    try:
                        _roll15 = self.get_rolling_loss_efficiency(15)
                    except Exception:
                        _roll15 = {}
                    try:
                        _roll60 = self.get_rolling_loss_efficiency(60)
                    except Exception:
                        _roll60 = {}
                    loss = _roll15.get("loss_w")
                    efficiency = _roll15.get("efficiency_pct")

                    self.soc = self.handler.get_power("SOC")
                    self.logger.log.debug(f"SOC received: {self.soc}")

                    average_list = self.statsmanager.get_data("powerconsumption", "hourly_watt_average")
                    value = 0.0
                    if average_list:
                        value, count = average_list
                        value *= count
                        count += 1
                        value = (value + self.get_hourly_average()) / count

                    consumption_ref = "-"
                    try:
                        from core.conditions import Conditions
                        _p, _d, _t = Conditions.reference_consumption_day(
                            self.statsmanager.get_data(
                                "powerconsumption", "hourly_wh_by_day"))
                        if _p is not None:
                            consumption_ref = (f"{_d}, "
                                               f"{_t / 1000:.1f} kWh")
                    except Exception:
                        pass

                    if self.ws_server:
                        self.ws_server.emit_ws({
                            'averageWh': value,
                            'consumptionRef': consumption_ref,
                            'averageWhD': self.get_daily_average(),
                            'power': self.current_power,
                            'grid_power': self.current_grid_power,
                            'battery_power': self.P_DC_consumption_Battery,
                            'costs': cost,
                            'total_costs_today': total_cost,
                            'total_shadow_costs_today': shadow_total,
                            'battery_benefit_today': round(
                                (getattr(self, 'daily_battery_avoided_cost', 0.0) or 0.0)
                                - (getattr(self, 'daily_battery_grid_charge_cost', 0.0) or 0.0), 4),
                            'shadow_today_retro': retro_shadow_total is not None,
                            'active_costs_shadow_hours_today': shadow_covered_active,
                            'pv': pv,
                            'pv_stale': pv_stale,
                            'pv_estimate': pv_estimate,
                            'loss': loss,
                            'efficiency': efficiency,
                            'loss60m_w': _roll60.get("loss_w"),
                            'efficiency60m_pct': _roll60.get("efficiency_pct"),
                            'imbalance15m_wh': _roll15.get("imbalance_wh"),
                            'consumptionD': self.get_daily_wh(),
                            'gridD': self.get_daily_grid_wh(),
                            'gridExportD': self.get_daily_grid_export_wh(),
                            'gridH': self.get_hour_grid_wh(),
                            'pvD': self.get_daily_pv_wh(),
                            'pvD_est': round(getattr(self, 'daily_pv_estimated_wh', 0) or 0, 1),
                            'batteryChargeD': self.get_daily_battery_charge_wh(),
                            'batteryDischargeD': self.get_daily_battery_discharge_wh(),
                            'batteryPvChargeD': round(getattr(self, 'daily_battery_pv_charge_wh', 0.0) or 0, 1),
                            'batteryGridChargeD': round(getattr(self, 'daily_battery_grid_charge_wh', 0.0) or 0, 1),
                            'lossD': self.get_daily_loss_wh(),
                            'imbalanceD': self.get_daily_imbalance_wh(),
                            'soc' : self.soc
                        })

                    try:
                        self.client.publish(self.keep_alive_topic, payload="1", qos=1)
                    except Exception as e:
                        self.logger.log.error(f"Error sending keep-alive: {e}")
                else:
                    # loop_forever reconnects the existing client by
                    # itself; no client rebuild (the old one was orphaned
                    # with its stuck loop thread, and the rebuilt one had
                    # no loop serving it).
                    self.logger.log.debug("MQTT connection lost. Waiting for reconnect.")

    def stop(self):
        self.keep_alive_running = False
        super().stop()

    def run(self):
        """Main thread logic"""
        # update_config() can leave the client unconnected (its
        # connect failed, exception path) -- guard instead of raising
        # AttributeError/NetworkRuntimeError on a dead socket (audit
        # 2026-12-30).
        if not self.client or not self.client.is_connected():
            self.logger.log.error(
                "MQTT client not connected in run() -- subscriptions "
                "skipped.")
            return
        self.client.unsubscribe("#")
        for topic in self.data_topics.values():
            self.logger.log.debug(f"Subscribing to topic: {topic}")
            self.client.subscribe(topic)

        self.keep_alive_running = True
        threading.Thread(target=self.send_keep_alive, daemon=True).start()

        # Start MQTT loop in a separate thread -- exactly one
        # (see update_config).
        self._loop_running = True
        if (getattr(self, "_loop_thread", None) is not None
                and self._loop_thread.is_alive()):
            self.logger.log.warning(
                "MQTT loop thread already running -- not starting a second one.")
        else:
            self._loop_thread = threading.Thread(
                target=self.mqtt_loop, daemon=True)
            self._loop_thread.start()

        # Wait until stop_event is set
        self.stop_event.wait()

        # Cleanup
        if self.client:
            self.client.disconnect()
        self.save_data()

    def mqtt_loop(self):
        """Non-blocking MQTT loop to handle incoming messages"""
        try:
            self.client.loop_forever()
        except KeyboardInterrupt:
            print("Exiting MQTT loop...")
