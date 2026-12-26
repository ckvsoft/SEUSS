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

## 3. Config (owner-only step — do not do this over chat)

Preferred: copy the existing observation config host-to-host from
the current server (it already contains the friend's VRM login and
the tuned market/grid settings):

```bash
mkdir -p docker-test/logs docker-test/state
chmod 700 docker-test
# from the machine that can reach both hosts (owner does this):
#   scp -P 19022 chris@10.1.1.254:~/seuss-observation/src/docker-test/config.json ./docker-test/config.json
chmod 600 docker-test/config.json
```

Fresh-create fallback (only if no copy is possible): create
`docker-test/config.json` on the QNAP with at least:

- `ess_unit[0]`: `name: Victron`, `use_vrm: true`,
  `unit_id: REDACTED_PORTAL_ID`, `ip_address: venus.local` (ignored under
  VRM), `user`/`password`: friend's VRM portal credentials
  (entered on the device by the owner), `only_observation: true`,
  `device_type: vebus`, `enabled: true`,
  `max_discharge_power: -1`
- `log_file_path: /app/logs/seuss.log` (container path, important)
- One primary market enabled (the running instance uses Awattar AT)
- `grid_tariff_enabled`/`grid_*` as in the copied instance

The entrypoint guard will refuse to start if any enabled unit
lacks `only_observation: true` — that is intentional, fix the
config, never the guard.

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
- Browser: `http://<QNAP-LAN-IP>:5001` shows live values fluctuating
  (websocket port mapping must match `SEUSS_WS_HOST_PORT`)
- `docker logs seuss-observation` shows **no** write attempts and
  the guard passing; the friend's ESS in VRM runs unchanged

## 7. Operate / update / rollback

```bash
docker compose -f docker-compose.observation.yml ps
docker compose -f docker-compose.observation.yml restart seuss-observation
docker compose -f docker-compose.observation.yml logs -f seuss-observation
# update: re-download the zip (step 2), keep docker-test/ untouched, then:
docker compose -f docker-compose.observation.yml up -d --build
# rollback: docker compose -f docker-compose.observation.yml down
```

Persistent data lives in `docker-test/` (`config.json`, `state/`
status+profile history, `logs/` incl. `decisions.jsonl`) and
survives container recreation. Back up `docker-test/` before
updates. The old instance on the server can be stopped once the
QNAP journal/API verified — never run two *controlling* instances;
both are observation-only here, but stop the old one anyway to
avoid duplicate collectors.
