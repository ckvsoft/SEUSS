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

from datetime import datetime
import json
import os, sys
import threading
import time

from design_patterns.singleton import Singleton


class StatsManager(Singleton):
    max_entries = 24 * 3
    download_times = []
    power_events = {'on': [], 'off': []}
    main_script_path = os.path.abspath(sys.argv[0])
    main_script_directory = os.path.dirname(main_script_path)
    # SEUSS_STATUS_PATH overrides the location (Docker test runs mount
    # a persistent volume there; a single-file bind mount cannot be
    # used because save_data persists via atomic rename). Unset on
    # VenusOS -- the historical <script dir>/status.json applies.
    file_path = os.environ.get("SEUSS_STATUS_PATH") or os.path.join(
        main_script_directory, 'status.json')
    # Flush debounce: updates land in the RAM cache immediately; the
    # file is rewritten at most every 5 minutes (the cadence the
    # periodic save in PowerConsumption.update already uses, i.e.
    # the pre-debounce behaviour of ~288 writes/day). The 6 h
    # debounce tried in Oct 2026 (27bba34) proved too lossy: every
    # restart discarded up to 6 h of unflushed day state (observed
    # 2026-12-28: morning hours and a whole day seal lost across
    # repeated deploys). Hour/day boundaries force-flush on top.
    min_save_interval = 300  # seconds
    _last_save = 0.0
    _lock = threading.Lock()

    data = {}

    def __new__(cls):
        return super().__new__(cls)

    def __init__(self):
        super().__init__()
        # Load only on the first instantiation -- later ones must NOT
        # reload from disk, or they would wipe RAM updates that the
        # flush debounce has not written yet.
        if not StatsManager.data:
            self.load_data()

    @classmethod
    def load_data(cls):
        if cls.data:
            return  # RAM cache wins over the lagging disk copy
        from core.log import CustomLogger
        try:
            with open(cls.file_path, 'r') as file:
                loaded = json.load(file)
            if not isinstance(loaded, dict):
                raise ValueError("status.json content is not a JSON object")
            cls.data = loaded
        except FileNotFoundError:
            cls.data = {}
        except (json.JSONDecodeError, ValueError) as e:
            backup_path = f"{cls.file_path}.{int(time.time())}.corrupt"
            try:
                with open(cls.file_path, 'rb') as src, open(backup_path, 'wb') as dst:
                    dst.write(src.read())
                CustomLogger().log.error(
                    f"status.json is corrupt ({e}). Backed up to {backup_path}.")
            except OSError:
                CustomLogger().log.error(f"status.json is corrupt ({e}).")
            cls.data = {}

    @classmethod
    def save_data(cls, force=False):
        now = time.time()
        if not force and (now - cls._last_save) < cls.min_save_interval:
            return
        cls._last_save = now
        from core.log import CustomLogger
        try:
            with cls._lock:
                payload = json.dumps(cls.data, indent=2, sort_keys=True)
            os.makedirs(os.path.dirname(os.path.abspath(cls.file_path)),
                        exist_ok=True)
            with open(f"{cls.file_path}.tmp", 'w') as file:
                file.write(payload)
            os.replace(f"{cls.file_path}.tmp", cls.file_path)
        except (OSError, TypeError, ValueError) as e:
            CustomLogger().log.error(f"Failed to persist status.json: {e}")

    @classmethod
    def insert_new_daily_status_data(cls, group, key, value, save_data=True):
        # cls.cleanup_old_entries(group)  # Clean up old entries before inserting new data

        date_key = f"date_{key}"
        today = datetime.now().strftime('%Y-%m-%d')

        if group not in StatsManager.data:
            cls.data[group] = {}

        if date_key not in cls.data[group] or cls.data[group][date_key] != today:
            # If the date key doesn't exist or is not today, update the entry
            current_value = cls.data[group].get(key)
            if current_value is not None:
                if value > current_value:
                    current_value = value - current_value
                    cls.update_percent_status_data(group, 'average', current_value, 30)

            cls.data[group][date_key] = today
            cls.data[group][key] = value
            cls.save_data() if save_data else None

    @classmethod
    def insert_new_status_data(cls, group, key, value, save_data=True):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return

        date_key = f"date_{key}"
        today = datetime.now().strftime('%Y-%m-%d')

        if group not in StatsManager.data:
            cls.data[group] = {}

        if date_key not in cls.data[group]:
            # If the date key doesn't exist or is not today, update the entry
            cls.data[group][date_key] = today
            cls.data[group][key] = value
            cls.save_data() if save_data else None

    @classmethod
    def set_status_data(cls, group, key, value, save_data=True):
        if not isinstance(value, (int, float, tuple, dict)) or isinstance(value, bool):
            return

        date_key = f"date_{key}"
        today = datetime.now().strftime('%Y-%m-%d')

        if group not in StatsManager.data:
            cls.data[group] = {}

        cls.data[group][date_key] = today
        cls.data[group][key] = value
        cls.save_data() if save_data else None

    @classmethod
    def insert_peek_data(cls, key, value, save_data=True):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return

        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        if 'peek' not in cls.data:
            cls.data['peek'] = {}

        if key in cls.data['peek']:
            existing_value = cls.data['peek'][key]['value']
            if existing_value < value:
                cls.data['peek'][key] = {'value': value, 'timestamp': now}
            else:
                return round(existing_value, 2), cls.data['peek'][key]['timestamp']
        else:
            cls.data['peek'][key] = {'value': value, 'timestamp': now}

        cls.save_data() if save_data else None

        return round(value, 2), now

    @classmethod
    def update_percent_status_data(cls, group, key, new_value, max_count=1000, save_data=True):
        if not isinstance(new_value, (int, float)) or isinstance(new_value, bool):
            return None

        date_key = f"date_{key}"
        today = datetime.now().strftime('%Y-%m-%d')

        if group not in cls.data:
            cls.insert_new_status_data(group, key, new_value, save_data=False)

        cls.data[group][date_key] = today
        value = new_value

        if key in cls.data[group]:
            if isinstance(cls.data[group][key], list):
                value, count = cls.data[group][key]
                if count >= max_count:
                    e_value = value * count
                    e_value = (e_value - value)
                    count -= 1
                    value = e_value / count
            else:
                count = 1

            value = (count * value + new_value) / (count + 1)
            count += 1
            cls.data[group][key] = (value, count)
        else:
            cls.data[group][key] = (new_value, 1)

        cls.save_data() if save_data else None

        return round(value, 2)

    @classmethod
    def calculate_factor(cls, value1, value2):
        if value1 == 0:
            return None
        return value2 / value1

    @classmethod
    def cleanup_old_entries(cls, group_to_cleanup, save_data=True):
        today = datetime.now().strftime('%Y-%m-%d')

        if group_to_cleanup in cls.data:
            entries_to_delete = []

            for key, entry in cls.data[group_to_cleanup].items():
                if key.startswith('date_'):
                    entry_date = entry
                    if entry_date != today:
                        entries_to_delete.append(key.replace('date_', ''))
                        entries_to_delete.append(key)

            for entry_key in entries_to_delete:
                del cls.data[group_to_cleanup][entry_key]

            cls.save_data() if save_data else None

    @classmethod
    def remove_data(cls, group, key, save_data=True):
        if group in cls.data and key in cls.data[group]:
            del cls.data[group][key]
            cls.save_data() if save_data else None

    @classmethod
    def remove_unused_datagroups(cls):
        # List of keys to keep
        cls.remove_data("powerconsumption","date_daily_wh_average", save_data=False)
        cls.remove_data("powerconsumption","daily_wh_average", save_data=False)
        keep_groups = {"energy", "powerconsumption", "gridmeters", "pvinverters", "market", "solar", "ess_unit", "griddemand"}
        # Filter the dictionary
        filtered_data = {key: value for key, value in cls.data.items() if key in keep_groups}
        cls.data = filtered_data
        cls.save_data()
        return filtered_data

    @classmethod
    def get_data(cls, group, key):
        group_data = cls.data.get(group, {})
        return group_data.get(key, None)

    @classmethod
    def track_download_time(cls, download_time):
        if len(cls.download_times) >= cls.max_entries:
            oldest_key = next(iter(cls.download_times))
            del cls.download_times[oldest_key]
        cls.download_times.append({'timestamp': datetime.now(), 'time': download_time})

    @classmethod
    def track_power_event(cls, event_type, price):
        if event_type in cls.power_events:
            if len(cls.power_events[event_type]) >= cls.max_entries:
                cls.power_events[event_type].pop(0)
            cls.power_events[event_type].append({'timestamp': datetime.now(), 'price': price})

    @classmethod
    def get_total_download_time(cls):
        return sum(entry['time'] for entry in cls.download_times)

    @classmethod
    def get_power_events(cls, event_type):
        return cls.power_events.get(event_type, [])

