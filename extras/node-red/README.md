# SEUSS Mode-3 Watchdog (Node-RED, Venus GX)

Fallback/takeover guard for a future SEUSS ESS **Mode 3** (external
control) deployment. In Mode 3 the GX ESS algorithm is off; without
fresh setpoints the Multi falls into passthru after ~60 s and stays
forever (Hub4Mode remains 3) until somebody switches it back. This
flow closes exactly that gap — no extra daemon on the Venus.

## Behavior

- Subscribes to the SEUSS keeper heartbeat `R/<portal-id>/keepalive`
  (published every `setpoint_refresh_seconds`, default 30 s).
- **Mode 3 + heartbeat stale > 180 s** → writes `Hub4Mode=1`
  (back to Mode 2; the GX ESS algorithm resumes).
- **Mode 1 + heartbeat stable** (≥4 ticks since the mode change)
  → writes `Hub4Mode=3` (SEUSS takes over again).
- Minimum dwell 300 s between switches (anti-flap).

## Safety phases

1. **Dry-run (default):** `armed=false` — the flow only logs to the
   debug sidebar what it *would* write. Import, deploy, watch the
   heartbeat age/mode/action lines for a while (also test by stopping
   SEUSS: after >180 s an action `DRY-RUN would write Hub4Mode=1`
   must appear).
2. **Armed:** press the `ARM` inject button in the editor. Only then
   does the mqtt-out node publish Hub4Mode writes. `DISARM` returns
   to log-only. The flag is flow-context only — a Node-RED restart
   resets it to dry-run (fail-safe direction).

## Prerequisites / install

1. Venus OS **Large** image with Node-RED enabled
   (Remote Console → Settings → Integrations → Venus OS Large
   Features → Node-RED). Editor: `https://venus.local:1881`.
2. Import `seuss-mode3-watchdog.flow.json` (menu → Import), Deploy.
3. Adjust the portal id in the topics if this GX is not
   `REDACTED_PORTAL_ID` (mqtt-in topics + the function node's write topic).
4. Broker is the GX-local one (`127.0.0.1:1883`) — Node-RED runs on
   the GX itself, so no LAN round-trip.

## Notes

- Switching Hub4Mode is a Settings (SD) write, but only on actual
  transitions (≥5 min apart), so localsettings' debounced saves keep
  this negligible.
- The flow does **not** implement Mode 3 control itself — it only
  guards the mode. SEUSS still needs its Mode 3 writer branch
  (per-phase vebus setpoints + DisableCharge/DisableFeedIn) before
  Hub4Mode=3 may be armed for real.
- Rollback at any time: press DISARM, or delete the flow tab and
  Deploy; set Hub4Mode back to 1 in the GUI if needed.
