# SEUSS Live (production) on the friend's QNAP — install instructions

For the session/agent working **on the friend's QNAP itself**.
This installs the friend's **live, controlling** SEUSS for his
REDACTED_LOCATION ESS (portal `REDACTED_PORTAL_ID`) as a single production
Docker container. One live controller per ESS: this QNAP instance
is the only writer.

## 0. Hard rules

- Production compose (`docker-compose.yml`), **one** service
  (`seuss`), **no** extra collector container.
- Config (`data/config.json`) is created on the QNAP by the owner.
  Credentials (only needed for the VRM fallback) are entered on
  the device — never via chat, never committed (path is gitignored).
- Do not port-forward the UI to the internet. LAN only.
- Rollback knowledge (step 7) must be read before starting: while
  this SEUSS controls the ESS, its SD discharge gate will toggle
  the GX "Limit inverter power" setting between `0` and the
  configured value. That is intended (see step 3).

## 1. Prerequisites (verify, stop and report if unmet)

- QNAP with Container Station; SSH admin access.
- Friend's Venus GX reachable from the QNAP (same LAN preferred):
  `nc -z <GX-LAN-IP> 1883` or a test `mosquitto_pub` succeeds.
  Give GX and QNAP static IPs / DHCP reservations.
- Venus OS **>= 3.50** on the GX, ESS **Hub4Mode = 1** (Optimized /
  external setpoint control), Dynamic ESS **off** (mode 0). Do not
  change Hub4Mode to 3 — SEUSS live control is Mode 2 (RAM grid
  setpoint keeper). If Hub4Mode is not 1, stop and hand back.
- Outbound internet from the QNAP (price APIs) unless the fallback
  VRM connection is used (then VRM MQTT too).

## 2. Get the code and data dirs

```bash
uname -m; docker --version; docker compose version || docker-compose --version
mkdir -p /share/Container/seuss-live/data/logs /share/Container/seuss-live/data/state
cd /share/Container/seuss-live
wget -O seuss-dev.zip https://github.com/ckvsoft/SEUSS/archive/refs/heads/dev.zip
python3 -m zipfile -e seuss-dev.zip ./   # or: unzip seuss-dev.zip
# move the inner SEUSS-dev/ contents up one level, remove the zip.
# Keep data/ (created above) intact.
```

Pick two free TCP ports on the QNAP (UI + websocket), e.g. 5001
and 8765, and write `.env` next to `docker-compose.yml`:

```ini
SEUSS_BIND_IP=<QNAP LAN IP>
SEUSS_HOST_PORT=5001
SEUSS_WS_HOST_PORT=8765
TZ=Europe/Vienna
```

Optional friend-specific container name: change only
`container_name: seuss` to e.g. `seuss-nickelsdorf` before first
start. Keep the service key `seuss` unchanged.

## 3. Config: from the friend's actual system (owner-only step)

Preferred source is the friend's **old SEUSS** — he knows what it
does and what he configured there. If its `config.json` (and
`status.json` for history) still exists (e.g. on his Venus under
`/data/seuss/` or wherever the old instance ran), copy those two
files host-to-host to the QNAP `data/` directory and adapt only
the connection fields (step 3, first bullet) plus
`log_file_path: /app/logs/seuss.log`. His old settings (markets,
panels, tariffs, strategy) are authoritative — do not overwrite
them with values from other installations.

Only if no old-SEUSS config is available: create `data/config.json`
fresh on the QNAP (chmod 600) from the SEUSS template defaults
plus the friend's real values:

- `ess_unit[0]` (the one enabled unit):
  - **Preferred local connection** (QNAP and GX on the same LAN):
    `use_vrm: false`, `ip_address: <GX LAN IP>`,
    `user`/`password`: empty (unless MQTT auth is enabled on that
    GX), `unit_id: REDACTED_PORTAL_ID`, `device_type: vebus`,
    `enabled: true`, `only_observation: false`
  - **Fallback VRM connection** (only if local MQTT is impossible):
    `use_vrm: true`, `unit_id: REDACTED_PORTAL_ID`, friend's VRM
    credentials entered on the device. Note: live control then
    depends on internet/VRM availability (keeper decays to the
    persisted GX setpoint after ~180 s without writes — safe, but
    uncontrolled).
  - `max_discharge_power`: the friend's normal discharge limit
    (`-1` = unlimited). This is the SD gate restore value: SEUSS
    writes `0` while discharge is off / not shaving, and this
    value when discharge is granted or peak shaving needs the pack.
- `log_file_path: /app/logs/seuss.log` (container path, important)
- Markets/tariff from the friend's **actual** supplier contract
  (name, fee formula, grid work price, demand-charge limit and
  soft target). Do not copy values from other installations
  (e.g. 9,800 W / 6.98 ct were another system's). If a value is
  unknown, leave `grid_tariff_enabled: false` until the friend
  provides it — shaving with a copied limit is worse than none.
- PV panels from the friend's actual arrays (name, kWp, area,
  azimuth/tilt, location), verified against the real installation
  and the PV inverters visible on the Venus/VRM.
- **Charging target lives in the GX, not here:** SEUSS reads the
  scheduler SOC target live from the Venus. Agree the target with
  the friend and set it in the GX ESS settings; do not hard-code a
  copy.
- Minimum SOC (friend: 50 % reserve) is also read live from the
  GX (BatteryLife minimum). Do not copy it into SEUSS config.

### No-grid-charging decision (agree explicitly with the friend)

The friend's stated wish is **no grid charging** (PV surplus to
battery, yes; buying energy to charge, no). With the economic
strategy that is governed by `economic_price_ceiling` (ct/kWh):
charging is aborted above it, regardless of marginal math
(survival/bridge logic inside the marginal rule may still charge
to bridge a deficit — agree whether that emergency exception is
wanted). Options to confirm with him:

- Strict: `economic_price_ceiling: 0` — effectively no grid
  charging at any positive price (PV-surplus charging via the GX
  internal loop still works).
- Price-capped: a low ceiling (e.g. only negative/near-zero hours).

Do not silently pick one — this is the friend's operating policy.

Fresh start (no old status) has no consumption history: the
economic forecast uses the flat average until >=3 complete days
exist, then the hourly median profile. If the old SEUSS
`status.json` was copied above, the profile/statistics continue
seamlessly. Start the live instance only from his old SEUSS
config/status — never seed it with data from any other system.

## 4. Start

```bash
docker compose up -d --build
docker ps | grep seuss
docker logs seuss | tail -30
```

Expected: keeper connects to the GX and the first evaluation
cycle runs.

## 5. Verify live control (all must hold)

```bash
curl -s http://<QNAP-LAN-IP>:5001/api/battery | python3 -c \
  "import json,sys; d=json.load(sys.stdin); print(d.get('timestamp'), d.get('soc_percent'), d.get('state')); print('SD gate reg/cfg:', d.get('max_discharge_power_register'), '/', d.get('max_discharge_power_config'))"
```

- API timestamp fresh, SOC/state plausible vs VRM Remote Console
- In VRM/GX: hub4 override setpoint (`Overrides/Setpoint`) is being
  written by SEUSS (values change with keeper ticks); no GX errors
- SD gate: while discharge is off, GX "Limit inverter power"
  shows 0 W; when discharge grants, it returns to the configured
  value (watch one transition or check the log line
  `SD discharge gate -> ...`)
- Browser UI at `http://<QNAP-LAN-IP>:5001` shows live values
  fluctuating (websocket port must match `SEUSS_WS_HOST_PORT`)

## 6. Operate / update

```bash
docker compose ps
docker compose logs -f seuss
docker compose restart seuss
# update (no manual file copying - the script backs up config+status
# to ./backups/<timestamp>/, downloads the branch, preserves data/,
# rebuilds and health-checks):
./scripts/seuss_docker_update.sh main   # stable; use dev only for tests
```

Automatic updates are possible the same way: the script exits
immediately when the branch tree is unchanged, so it is safe to
run daily from a timer/cron (Linux examples in
`extras/docker-autoupdate/`). On the QNAP, verify any cron entry
survives a reboot before relying on it; keep auto-updates on
`main` for this live system. The web UI's update button needs the
5-minute watcher (`./scripts/seuss_update_watcher.sh` from cron --
see the header of `extras/docker-autoupdate/seuss-update-request.service`);
without it the button's request file is never picked up.

Persistent data in `data/` (`config.json`, `state/status.json`,
`logs/`) survives recreation and is never touched by the update
script.

## 7. Rollback (read before first start)

```bash
docker compose down
```

Stopping the container: the keeper writes one final 0 setpoint on
shutdown, then decays to the persisted GX setpoint (~180 s) and
the GX ESS algorithm resumes self-consumption. **One leftover to
handle manually:** if the SD gate was closed (0 W) when SEUSS
stops, the GX "Limit inverter power" stays at 0 W and the battery
stays blocked from discharging. After `down`, set that GX setting
back to the friend's normal value (or off/unlimited) in the GX ESS
settings. Verify in the GX GUI before declaring rollback complete.
