# SEUSS Observation on a QNAP (friend's NAS) — install instructions

For the session/agent working **on the QNAP itself** (SSH as QNAP
admin). Goal: move the read-only observation instance (currently on
`10.1.1.254`) to the friend's QNAP. SEUSS reads the friend's Victron
via VRM and **never writes** to his ESS — the container entrypoint
guard (`SEUSS_OBSERVATION_ONLY=1`) refuses to start unless every
enabled ESS unit has `only_observation: true`, and the in-code
observation hardening blocks all charge/discharge writers as a
second layer.

Target system (already known, do not re-derive):
- VRM portal id `REDACTED_PORTAL_ID` (REDACTED_LOCATION), ESS unit in config:
  `use_vrm: true`, `only_observation: true`, `device_type: vebus`
- Services: `seuss-observation` (web UI + API) and
  `seuss-decision-collector` (JSONL decision journal)

## 0. Hard rules

- **Never** ask for, print, commit, or paste the VRM password or
  `docker-test/config.json` contents in chat/tickets. The config
  file is created/copied host-to-host on the QNAP only (chmod 600).
- Do not port-forward the containers to the internet. LAN only.
- Do not switch the friend's instance to live control as part of
  this move — observation only, exactly like the current server
  instance.

## 1. Prerequisites on the QNAP

- Container Station installed (provides the `docker` CLI over SSH).
- SSH enabled for the admin user (Control Panel → Terminal & SNMP).
- Outbound internet from the QNAP (VRM MQTT to
  `mqtt47.victronenergy.com:8883` is derived from the portal id by
  SEUSS itself; price APIs likewise).

Check first (stop and report if anything is missing):

```bash
uname -m                      # x86_64 or aarch64 are both fine
docker --version
docker compose version || docker-compose --version
df -h /share | head -3
```

Pick two free TCP ports on the QNAP (web UI + websocket), e.g.
5001 and 8765 — verify with `netstat -tlnp 2>/dev/null | grep -E '5001|8765'`
or `ss -tlnp`. QNAP apps often occupy 5000.

## 2. Get the code

```bash
mkdir -p /share/Container/seuss-observation
cd /share/Container/seuss-observation
wget -O seuss-dev.zip https://github.com/ckvsoft/SEUSS/archive/refs/heads/dev.zip
python3 -m zipfile -e seuss-dev.zip ./   # or: unzip seuss-dev.zip
# move the inner SEUSS-dev/ contents up one level, then remove the zip
```

You need `docker-compose.observation.yml`, `Dockerfile`, `core/`, …
in this directory (not in a subfolder).

## 3. Config: build it from the friend's Venus, not from the old observation

The old server observation was only a measuring/simulation
instance. Do **not** copy its `config.json` wholesale: parts of it
(grid work price, 9,800 W demand limit, placeholder supplier fee)
were copied from a different system and are not authoritative for
the friend's installation.

Create `docker-test/config.json` fresh on the QNAP (owner-only
step — credentials are entered on the device, never via chat):

- `ess_unit[0]`: `name: Victron`, `use_vrm: true`,
  `unit_id: REDACTED_PORTAL_ID`, `ip_address: venus.local` (ignored under
  VRM), `user`/`password`: friend's VRM portal credentials,
  `only_observation: true`, `device_type: vebus`, `enabled: true`,
  `max_discharge_power: -1`
- `log_file_path: /app/logs/seuss.log` (container path, important)
- Simulation inputs from the **friend's actual system**: his real
  PV panels (name, kWp, area, orientation/angle, location),
  his actual supplier/market and fee formula, his actual grid
  work price and demand-charge limit, and the charging strategy
  he actually wants simulated (the running observation used
  Awattar AT primary, economic strategy, 8 charge / 8 discharge
  blocks — use those only after confirming they match his tariff
  and installation). Physical GX/ESS values such as minimum SOC,
  battery limits and Hub4Mode are read live from the Venus via
  VRM by SEUSS; do not hard-code copies of them.
- If a value is not yet known (e.g. the friend's exact supplier
  fee), leave the SEUSS template default, mark it TODO in the
  handover note, and correct it with the friend — do not silently
  inherit the old observation's copied values.

The entrypoint guard will refuse to start if any enabled unit
lacks `only_observation: true` — that is intentional, fix the
config, never the guard.

## 3a. Migrate only the collected data from the old observation

From the old server instance (host-to-host, owner does the copy):

```bash
# on the QNAP, after the fresh config above exists:
mkdir -p docker-test/logs docker-test/state
chmod 700 docker-test
#   scp -P 19022 chris@10.1.1.254:~/seuss-observation/src/docker-test/state/status.json ./docker-test/state/status.json
#   scp -P 19022 chris@10.1.1.254:~/seuss-observation/src/docker-test/logs/decisions.jsonl ./docker-test/logs/decisions.jsonl
chmod 600 docker-test/config.json
```

`state/status.json` carries the consumption/profile history and
statistics continuity; `logs/decisions.jsonl` is the decision
journal collected so far. Stop the old server collector after the
copy so only one journal writer remains. Do not copy the old
observation `config.json` itself (see above) — fresh config first,
data second.

## 4. Port/env file

Create `.env` next to the compose file:

```ini
SEUSS_BIND_IP=<QNAP LAN IP>        # e.g. 192.168.1.50 — not 127.0.0.1 if the UI should be LAN-reachable
SEUSS_HOST_PORT=5001               # must match the free port from step 1
SEUSS_WS_HOST_PORT=8765            # must match, pairs with the UI websocket
TZ=Europe/Vienna
EBUSD_MQTT_HOST=<host of the ebusd MQTT broker on the friend LAN>
EBUSD_MQTT_PORT=1883
```

`EBUSD_MQTT_HOST` default in the compose file (`10.1.1.254`) is the
*old server* — wrong on the QNAP. Point it at the friend's ebusd
broker (often a host on his LAN). If none is reachable yet, the
collector simply retries in its loop (heat-pump values stay empty,
journal keeps writing).

## 5. Start

Optional, nicer QNAP names for the friend's live system: before the
first start you may change only the two `container_name` values in
`docker-compose.observation.yml` to e.g. `seuss-nickelsdorf` and
`seuss-nickelsdorf-collector`. Do **not** rename the service keys
(`seuss-observation` / `seuss-decision-collector`) — the collector's
internal URLs and `depends_on` use those names. With renamed
containers, use the new names in `docker ps` / `docker logs` below.

```bash
docker compose -f docker-compose.observation.yml up -d --build
docker ps | grep seuss
docker logs seuss-observation | tail -20
```

First build on ARM QNAPs can take several minutes. Expected log
line: observation guard passes / read-only SEUSS announcement.

Container Station UI alternative: Applications → Create → import
the compose file from this directory (volumes already relative;
if the UI insists on absolute paths use
`/share/Container/seuss-observation/docker-test/...`). CLI is the
reference path — prefer it.

## 6. Verify (all must hold before declaring done)

```bash
curl -s http://<QNAP-LAN-IP>:5001/api/battery | python3 -c \
  "import json,sys; d=json.load(sys.stdin); print(d.get('timestamp'), d.get('soc_percent'), d.get('state'))"
tail -f docker-test/logs/decisions.jsonl   # new JSONL records appear
```

- API timestamp fresh (within ~5 min), SOC/state plausible vs VRM
- Migrated history took effect: `/api/battery` economic block shows
  the consumption profile from the copied `state/status.json`
  (e.g. `hourly-median` with profile days > 0, not flat-average)
- Browser: `http://<QNAP-LAN-IP>:5001` shows live values fluctuating
  (websocket port mapping must match `SEUSS_WS_HOST_PORT`)
- `docker logs seuss-observation` shows **no** write attempts and
  the guard passing; the friend's ESS in VRM runs unchanged

## 7. Operate / update / rollback

```bash
docker compose -f docker-compose.observation.yml ps
docker compose -f docker-compose.observation.yml restart seuss-observation
docker compose -f docker-compose.observation.yml logs -f seuss-observation
# update (no manual file copying - the script backs up config+status
# to ./backups/<timestamp>/, downloads the branch, preserves
# docker-test/, rebuilds and health-checks):
./scripts/seuss_docker_update.sh observation
# rollback: docker compose -f docker-compose.observation.yml down
```

Persistent data lives in `docker-test/` (`config.json`, `state/`
status+profile history, `logs/` incl. `decisions.jsonl`) and
survives container recreation; the update script never touches it.
The old instance on the server can be stopped once the
QNAP journal/API verified — never run two *controlling* instances;
both are observation-only here, but stop the old one anyway to
avoid duplicate collectors.
