# -*- coding: utf-8 -*-
"""
Container entrypoint with an observation-mode start guard.

With SEUSS_OBSERVATION_ONLY=1 the mounted /app/config.json is
validated BEFORE anything runs: at least one ESS unit must be
enabled and EVERY enabled unit must carry only_observation: true.
Otherwise the container exits instead of ever talking write-capable
MQTT to a (possibly foreign) live system. This is the deployment
belt on top of the in-code observation hardening in
essunit/victron.py -- either layer alone stops writes, together
they stop a misconfigured container from starting at all.
"""
import json
import os
import sys


def main():
    if os.environ.get("SEUSS_OBSERVATION_ONLY") == "1":
        config_path = os.environ.get(
            "SEUSS_CONFIG_PATH", "/app/config.json")
        try:
            with open(config_path, "r", encoding="utf-8") as fh:
                config = json.load(fh)
        except Exception as exc:
            print(f"observation guard: cannot read {config_path}: {exc}",
                  file=sys.stderr)
            return 78
        units = config.get("ess_unit") or []
        enabled = [u for u in units if u.get("enabled")]
        if not enabled:
            print("observation guard: no enabled ESS unit in config -- "
                  "refusing to start.", file=sys.stderr)
            return 78
        offenders = [u.get("name", "?") for u in enabled
                     if u.get("only_observation") is not True]
        if offenders:
            print("observation guard: ESS unit(s) "
                  + ", ".join(offenders)
                  + " enabled WITHOUT only_observation -- "
                    "refusing to start.", file=sys.stderr)
            return 78
        print("observation guard: all enabled ESS units are "
              "only_observation -- starting read-only SEUSS.")
    os.chdir("/app")
    os.execv(sys.executable, [sys.executable, "/app/seuss.py"])


if __name__ == "__main__":
    sys.exit(main())
