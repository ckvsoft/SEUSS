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

import time
import re
import json
import paho.mqtt.client as mqtt
from datetime import datetime
from core.log import CustomLogger
from core.utils import Utils
from core.timeutilities import TimeUtilities


class MqttResult:
    def __init__(self):
        self.received_topics = set()
        self.results = {}
        self.result = None

    def add_value(self, topic, value):
        self.result = value
        self.results[topic] = value

    def has_received_topic(self, topic):
        return topic in self.received_topics  # `received_values` ist eine Liste oder ein Set von Topics, die bereits eine Antwort erhalten haben


from core.statsmanager import StatsManager


class PvInverterResults(MqttResult):
    def __init__(self):
        super().__init__()
        self.logger = CustomLogger()
        self.results = {}
        self.inverters = {}
        # self.status = StatsManager()

    def add_value(self, topic, value):
        self.results[topic] = value
        self.add_pvinverter(topic, value)

    def add_pvinverter(self, topic, value):
        pattern = r'N/[^/]+/pvinverter/(\d+)/([^/]+)'

        # Use re.match to apply the regular expression to the string
        match = re.match(pattern, topic)

        if match:
            device_id = int(match.group(1))  # cast to int where applicable
            keyword = match.group(2)

            if device_id not in self.inverters:
                self.inverters[device_id] = {}

            index = topic.find(keyword)

            if index != -1:
                result = topic[index:]
                if result == 'ProductName':
                    if result.lower() == "opentpu" or result.lower == "ahoi":
                        self.inverters[device_id]['PI'] = '{"value": 1000}'
                    else:
                        self.inverters[device_id]['PI'] = '{"value": 1000}'

                self.inverters[device_id][result] = value

    def get_forward_kwh(self, device_id):
        pi = self.get_value(device_id, 'PI')
        forward = self.get_value(device_id, 'Ac/Energy/Forward')
        # Venus dbus-opendtu publishes {"value": null} whenever an
        # inverter is unreachable (radio rx_fail_nothing). get_value()
        # maps null to 0.0, so subtracting the persisted forward_start
        # from that fake zero produced ~-6.25 MWh "yield today" and
        # -1.47 Mio % solar hour performance (observed 28.12.2026).
        # Treat null / non-positive counters as "not available": return
        # 0.0 WITHOUT committing a new forward_start and WITHOUT
        # subtracting the old one. Authoritative PV stats come from the
        # GX-bus integration (PowerConsumption.daily_pv_wh) and are
        # unaffected by this guard.
        try:
            forward_num = float(forward) if forward is not None else None
        except (TypeError, ValueError):
            forward_num = None
        if forward_num is None or forward_num <= 0.0:
            self.logger.log.warning(
                f"PV/grid meter {device_id}: Ac/Energy/Forward unavailable "
                f"({forward}) -- skipping today's counter delta, keeping "
                f"persisted forward_start."
            )
            return 0.0

        custom_name = self.get_value(device_id, 'CustomName')
        if not isinstance(custom_name, str) or not custom_name.strip():
            custom_name = f"device_{device_id}"

        stats_manager_instance = StatsManager()

        # Race-condition guard: when SEUSS starts late in the day
        # (e.g. 10:55 after a maintenance window) and MQTT still
        # publishes the last value from before the restart -- which
        # is also the value persisted as forward_start from the
        # previous evening -- the daily-reset logic would commit
        # that stale value as TODAY'S forward_start. Result: today's
        # yield reads 0 Wh until OpenDTU sends a fresh tick, and
        # any production from before SEUSS started is lost
        # entirely.
        #
        # If the incoming MQTT value is identical to the persisted
        # forward_start, that's a strong signal we have a stale
        # cache value. Skip the daily-reset and return 0.0 for
        # this tick; the next tick will see a real updated value
        # and commit it correctly.
        prior_start = stats_manager_instance.get_data(
            "pvinverters", f"{custom_name}_forward_start"
        )
        if prior_start is not None and forward_num == prior_start:
            self.logger.log.debug(
                f"PV inverter {custom_name}: MQTT forward value "
                f"({forward_num}) matches persisted forward_start exactly "
                f"-- treating as stale tick, deferring daily reset."
            )
            return 0.0

        stats_manager_instance.insert_new_daily_status_data("pvinverters", f"{custom_name}_forward_start", forward_num)
        forward_start = stats_manager_instance.get_data("pvinverters", f"{custom_name}_forward_start")
        # Defensive: if insert_new_daily_status_data failed to commit
        # (e.g. value was invalid, or the pvinverters group got mangled),
        # forward_start can still be None. Without this guard the next
        # subtraction throws TypeError and the whole eval cycle aborts.
        # Fall back to the incoming value -> today's yield reads as 0
        # for this tick, which is the safest "lost the start marker"
        # behaviour.
        if forward_start is None:
            self.logger.log.warning(
                f"PV inverter {custom_name}: forward_start unavailable "
                f"after insert_new_daily_status_data -- falling back "
                f"to current MQTT value, today's yield will start "
                f"counting from now."
            )
            forward_start = forward_num
        if forward_num < forward_start:
            # Counter dropped below today's start: the inverter
            # counter was reset or changed semantics mid-day (e.g. a
            # virtual meter switching from a lifetime total to a
            # daily counter; observed 2026-12-30: 6255.702 -> 2.731
            # kWh read as "yield today: -6252971 Wh"). Re-baseline
            # with the current reading so today's yield restarts at
            # 0 instead of going negative -- the same guard the grid
            # meter path (GridMetersResults.get_forward_kwh) has
            # always had.
            stats_manager_instance.remove_data(
                "pvinverters", f"date_{custom_name}_forward_start")
            stats_manager_instance.remove_data(
                "pvinverters", f"{custom_name}_forward_start")
            stats_manager_instance.insert_new_daily_status_data(
                "pvinverters", f"{custom_name}_forward_start", forward_num)
            self.logger.log.info(
                f"PV inverter {custom_name}: forward counter dropped "
                f"below today's start ({forward_num} < {forward_start}) "
                "-- counter reset or semantics change; re-baselining, "
                "today's yield restarts at 0."
            )
            forward_start = forward_num
        return float((forward_num - forward_start) * pi)

    def get_value(self, device_id, key, default=0.0):
        if device_id in self.inverters and key in self.inverters[device_id]:
            value_str = self.inverters[device_id][key]

            if not isinstance(value_str, str) or not value_str.strip():
                self.logger.log.warning(f"Empty or non-string value for {device_id}/{key}. Returning default.")
                return default

            try:
                value = json.loads(value_str)['value']
                return value if value is not None else default
            except json.JSONDecodeError as e:
                self.logger.log.error(
                    f"JSONDecodeError for {device_id}/{key}. String: '{value_str[:50]}...' Error: {e}")
                return default
            except KeyError:
                self.logger.log.error(
                    f"KeyError: 'value' missing in JSON for {device_id}/{key}. String: '{value_str[:50]}...'")
                return default
        else:
            return default

class GridMetersResults(MqttResult):
    def __init__(self):
        super().__init__()
        self.results = {}
        self.gridmeters = {}

    def add_value(self, topic, value):
        self.results[topic] = value
        self.add_gridmeters(topic, value)

    def add_gridmeters(self, topic, value):
        pattern = r'N/[^/]+/grid/(\d+)/([^/]+)'

        # Use re.match to apply the regular expression to the string
        match = re.match(pattern, topic)

        if match:
            id = int(match.group(1))  # cast to int where applicable
            keyword = match.group(2)

            if id not in self.gridmeters:
                self.gridmeters[id] = {}

            index = topic.find(keyword)

            if index != -1:
                result = topic[index:]
                self.gridmeters[id][result] = value

    def get_forward_kwh(self, device_id):
        pi = 1000
        # raw = current meter reading
        forward_raw = self.get_value(device_id, 'Ac/Energy/Forward')
        if forward_raw is None:
            return 0.0

        stats_manager_instance = StatsManager()
        stats_manager_instance.insert_new_daily_status_data("gridmeters", "forward_start", forward_raw)
        forward_start = stats_manager_instance.get_data("gridmeters", "forward_start")
        if forward_start is None:
            return 0.0

        forward = forward_raw - forward_start
        if forward < 0.0:
            # Meter counter was reset -- re-baseline with the raw reading.
            stats_manager_instance.remove_data("gridmeters", "date_forward_start")
            stats_manager_instance.remove_data("gridmeters", "forward_start")
            stats_manager_instance.insert_new_daily_status_data("gridmeters", "forward_start", forward_raw)
            return self.get_forward_kwh(device_id)

        return float(forward * pi)

    def get_hourly_kwh(self, device_id):
        forward = self.get_forward_kwh(device_id)
        now = TimeUtilities.get_now()

        # Midnight in the CONFIGURED zone (audit 2026-12-30): the old
        # naive datetime(...).astimezone() converted from SYSTEM-local
        # time (UTC on the Venus), shifting "hours since midnight" by
        # the zone offset. Build it from the zone-aware now instead.
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        time_since_midnight = now - midnight

        # Umwandlung der vergangenen Zeit in Stunden -- mit einem
        # Mindestwert, sonst dividiert der erste Tick nach Mitternacht
        # durch ~0 (Stundenlauf der Marktdaten läuft auf minute==0).
        hours_since_midnight = max(
            0.25, time_since_midnight.total_seconds() / 3600)
        return forward / hours_since_midnight

    def get_value(self, device_id, key):
        if device_id in self.gridmeters and key in self.gridmeters[device_id]:
            value_str = self.gridmeters[device_id][key]
            return json.loads(value_str)['value']
        else:
            return None


class Subscribers(MqttResult):
    def __init__(self):
        super().__init__()
        self.subscribesValues = {}
        self.subscribesTopics = {}
        self.logger = CustomLogger()

    def add_value(self, topic, value):
        group = self.find_group_by_topic(topic)
        if not group:
            return

        if group not in self.subscribesValues:
            self.subscribesValues[group] = {}

        key = topic.split("/")[-1]

        self.subscribesValues[group][key] = {'value': value, 'topic': topic}

    def find_group_by_topic(self, target_topic):
        for group, topics in self.subscribesValues.items():
            for key, data in topics.items():
                if data['topic'] == target_topic:
                    return group
        return None

    def remove_topic(self, group, key):
        """
        Deletes a topic with all its values from the dictionary.
        """
        if group in self.subscribesValues and key in self.subscribesValues[group]:
            del self.subscribesValues[group][key]

    def update_extract_group_topic(self, full_topic):
        parts = full_topic.split(':')
        group = parts[0]
        topic = parts[1]
        key = topic.split("/")[-1]

        # Entferne vorhandenes Thema mit allen Werten
        self.remove_topic(group, key)

        # Add the topic to the subscribers
        if group not in self.subscribesValues:
            self.subscribesValues[group] = {}

        self.subscribesValues[group][key] = {'topic': topic}

        return group, topic

    def get(self, group, key):
        try:
            if group in self.subscribesValues and key in self.subscribesValues[group]:
                return self.subscribesValues[group][key]['value']
        except KeyError:
            self.logger.log.error(f"KeyError: The key {key} was not found.")
        return None

    def get_topic(self, full_key):
        group, key = full_key.split('/')
        if group in self.subscribesValues and key in self.subscribesValues[group]:
            return self.subscribesValues[group][key]['topic']
        return None

    def count_topics(self, data):
        topic_count = 0

        for key, value in data.items():
            if isinstance(value, dict):
                # Rekursiver Aufruf bei verschachtelten Dictionnaries
                if 'topic' in value:
                    topic_count += 1
                # Weiter in die Tiefe des Dictionaries gehen
                topic_count += self.count_topics(value)

        return topic_count

    def count_values(self, data):
        values_count = 0

        for key, value in data.items():
            if isinstance(value, dict):
                nested_values_count = self.count_values(value)
                values_count += nested_values_count
            elif 'value' in value:
                values_count += 1

        return values_count


class MqttClient:
    def __init__(self, mqtt_config):
        self.logger = CustomLogger()
        self.client = mqtt.Client(client_id=f"seuss-{Utils.generate_random_hex(8)}", protocol=mqtt.MQTTv5, callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_log = self.on_log
        self.client.on_disconnect = self.on_disconnect
        self.flag_connected = False
        self.timeout = 15

        self.mqtt_broker = mqtt_config.get('ip_adresse', "")
        self.mqtt_port = mqtt_config.get('mqtt_port', 1883)
        self.user = mqtt_config.get('user', "")
        self.password = mqtt_config.get('password', "")
        self.certificate = mqtt_config.get('certificate', None)
        self.unit_id = mqtt_config.get('unit_id', "")

        self.response_topic = None
        self.response_payload = None
        self.subscribers_instance = Subscribers()

        if self.mqtt_port == 8883:
            self.ssl_context = None
            if self.mqtt_port == 8883:
                self.ssl_context = Utils.create_ssl_context(self.certificate)

            if self.ssl_context:
                self.client.tls_set_context(self.ssl_context)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.disconnect()

    def on_connect(self, client, userdata, flags, rc, properties):
        if rc == 0:
            self.logger.log.debug(f"Connected with result code {rc}")
            query_message = ""
            query_topic = f"R/{self.unit_id}/system/0/Serial"
            self.client.publish(query_topic, query_message)
            self.logger.log.debug(f"on_connect query: {query_topic}")
            self.flag_connected = True
            self.subscribers_instance.flag_connected = True
        else:
            self.logger.log.error(f"Connection failed with code {rc}")

    def on_message(self, client, userdata, msg):
        topic = msg.topic
        payload = msg.payload.decode('utf-8')
        self.subscribers_instance.received_topics.add(topic)
        self.logger.log.debug(f"Received message on topic {topic}: {payload}")
        self.subscribers_instance.add_value(topic, payload)
        self.response_payload = payload

    def on_log(self, client, userdata, level, buf):
        self.logger.log.debug(buf)

    def on_disconnect(self, client, userdata, reason_code, properties, packet_from_broker):
        self.logger.log.debug(
            f"Client disconnected (reason_code={reason_code}, from_broker={packet_from_broker})"
        )
        self.flag_connected = False

    def subscribe_multiple(self, subscribers_instance, query_topics):
        self.subscribers_instance = subscribers_instance
        self.subscribers_instance.flag_connected = False

        try:
            # MQTT-Broker-Verbindung und Authentifizierung einrichten
            if self.user:
                self.logger.log.debug(f"user: {self.user}, password: {self.password}")
                plain_password = Utils.decode_from_base64(self.password)
                self.client.username_pw_set(self.user, password=plain_password)

            if not self.connect():
                self.logger.log.error("Failed to connect to the MQTT broker.")
                return 1

            # self.client.loop_start()

            # Set up subscriptions for the given topics
            for query_topic in query_topics:
                group, actual_topic = subscribers_instance.update_extract_group_topic(query_topic)
                self.logger.log.debug(f"Subscribing to: {actual_topic}")
                self.client.subscribe(actual_topic)

            self.client.publish(f"R/{self.unit_id}/keepalive", "")

            start_time = time.time()

            result = 0
            # Warte auf das Empfangen aller Themen
            while not all(
                    'value' in subtopic_data and subtopic_data['value']
                    for topic, subtopics in subscribers_instance.subscribesValues.items()
                    for subtopic, subtopic_data in subtopics.items()
            ):
                if time.time() - start_time > self.timeout:
                    # Timeout reached, log missing or invalid values
                    missing_topics = [
                        f"{topic}/{subtopic}" for topic, subtopics in subscribers_instance.subscribesValues.items()
                        for subtopic, subtopic_data in subtopics.items()
                        if 'value' not in subtopic_data or not subtopic_data['value']
                    ]
                    self.logger.log.debug(f"Current subscribesValues: {subscribers_instance.subscribesValues}")
                    count = len(missing_topics)
                    self.logger.log.debug(f"Missing or Invalid Topics ({count}): {missing_topics}")
                    self.logger.log.warning("Timeout during the MQTT subscription process.")
                    result = 1
                    break

                time.sleep(1)

        except Exception as e:
            # Fehlerbehandlung
            self.logger.log.error(f"Exception during subscription: {str(e)}")
            result = 1

        finally:
            self.logger.log.debug("Finish subcribe ...")
            # Ressourcen freigeben
            self.client.unsubscribe("#")
            # self.client.loop_stop()
            # self.disconnect()

        return result

    def subscribe(self, mqtt_result, query_topic):
        self.subscribers_instance = mqtt_result
        self.subscribers_instance.flag_connected = False
        self.logger.log.debug(f"query_topic: {query_topic}")
        try:
            if self.user:
                self.logger.log.debug(f"user: {self.user}, password: {self.password}")
                plain_password = Utils.decode_from_base64(self.password)
                self.client.username_pw_set(self.user, password=plain_password)

            if not self.connect():
                return 1

            # self.client.loop_start()

            start_time = time.time()
            while not self.flag_connected:
                time.sleep(1)

                if time.time() - start_time > self.timeout:
                    self.logger.log.error("Timeout: Connection could not be established.")
                    raise TimeoutError

            self.logger.log.debug(f"subscribe: {query_topic}")
            self.client.subscribe(f"{query_topic}")
            self.client.publish(f"R/{self.unit_id}/keepalive", "")

            # Warten auf den Payload
            start_time = time.time()
            while self.response_payload is None:
                if time.time() - start_time > self.timeout:
                    raise TimeoutError
                time.sleep(1)

            time.sleep(1)
            payload = self.response_payload
            mqtt_result.result = payload
            self.logger.log.debug(f"result {payload}")
            result = 0

        except TimeoutError:
            self.logger.log.warning("Timeout during the MQTT publish process.")
            self.logger.log.debug(f"Timeout MQTT Topic: {query_topic}.")
            result = 1

        finally:
            self.logger.log.debug("Finish subcribe ...")
            self.client.unsubscribe("#")
            # self.client.loop_stop()
            # self.disconnect()

        return result

    def publish(self, query_topic, query_message, retain=False):
        self.logger.log.debug(f"query_topic: {query_topic} {query_message}")
        try:
            if self.user:
                self.logger.log.debug(f"user: {self.user}, password: {self.password}")
                plain_password = Utils.decode_from_base64(self.password)
                self.client.username_pw_set(self.user, password=plain_password)

            if not self.connect():
                return 1

            # self.client.loop_start()

            start_time = time.time()

            while not self.flag_connected:
                time.sleep(1)

                if time.time() - start_time > self.timeout:
                    self.logger.log.error("Timeout: Connection could not be established.")
                    raise TimeoutError

            self.logger.log.debug(f"publish: {query_topic} message: {query_message}")
            result = self.client.publish(query_topic, query_message, retain=retain)
            self.logger.log.debug(f"result rc: {result.rc}")
            result = result.rc

        except TimeoutError:
            self.logger.log.warning("Timeout during the MQTT publish process.")
            self.logger.log.debug(f"Timeout MQTT Topic: {query_topic}.")
            result = 1

        finally:
            self.logger.log.debug("Finish subcribe ...")
            # self.client.loop_stop()
            # self.disconnect()

        return result

    def connect(self):
        try:
            self.logger.log.debug(f"connect to: {self.mqtt_broker}:{self.mqtt_port}")
            if self.client.is_connected(): return True
            self.client.connect(self.mqtt_broker, self.mqtt_port, 60)
            self.client.loop_start()
            return True
        except ConnectionRefusedError:
            self.logger.log.error(
                "Error: The connection to the MQTT broker was denied. Check the broker configuration.")
        except Exception as e:
            self.logger.log.error(f"Error: {e}")

        return False

    def disconnect(self):
        if self.client:
            self.client.loop_stop()
            self.client.disconnect()