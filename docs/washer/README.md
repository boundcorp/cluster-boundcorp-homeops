# Washer needs-dryer (Washermonitor + Home Assistant)

Where things live (homelab, namespace `home`; HA and ESPHome config are PVC-backed, so git is
made the source of truth with ConfigMaps mounted over the PVC):

| What | Git path | Reaches the cluster as |
|---|---|---|
| ESPHome device config | `kubernetes/apps/home/esphome/config/washermonitor.yaml` | ConfigMap `esphome-washermonitor`, subPath-mounted at `/config/washermonitor.yaml` |
| Previous YAML (flashed Jan 2025) | `kubernetes/apps/home/esphome/config/washermonitor.yaml.bak-20261125` | backup only; also `/config/washermonitor.yaml.bak-20261125` on the ESPHome PVC |
| HA package (helpers, automations, scripts) | `kubernetes/apps/home/home-assistant/app/packages/washer.yaml` | ConfigMap `ha-packages` mounted at `/config/packages` |

One-time manual steps that are NOT in git (live only on the HA PVC `.storage`/config):
- `configuration.yaml`: `homeassistant: packages: !include_dir_named packages` (backup `configuration.yaml.bak-20261125-washer`)
- ESPHome integration option "Allow the device to perform Home Assistant actions" enabled for
  `washermonitor` (backup `.storage/core.config_entries.bak-20261125-washer`). UI path: Settings > Devices & services > ESPHome > Washermonitor > Configure.

## Detection (on the ESP)
1-minute mean (60 x 1 s samples, emitted every 5 s via `send_every: 5`) of `Washing Machine Vibration`:
- **Start (dip-tolerant 2-min accumulator)**: advances `+5 s` per 5 s tick when `>= 0.18 g` (or `>= 0.16 g` once started), decays `-2.5 s` in `[0.14, 0.16)` so brief fill/soak dips do not reset progress, decays `-10 s` below `0.14 g` (and resets to `0` on `NaN` or test mode), and latches ON at `120 s` (2 min) with `delayed_on: 0` in normal mode. This rejects quick handling bumps (`<= 5 s` 2g bumps, `<= 15 s` gentle handling, `0.145 g` drifted idle + periodic `30 s` bumps), while catching `NORMAL` (`15 min` busy -> brief pause -> `10 min` busy) and `10–15 min` short phases cleanly.
- **Continue / Off (restored original thresholds)**: holds running while `> 0.25 g`, hysteresis band `[0.20, 0.25]`, and counts `10 min` (`600 s`) `delayed_off` when `< 0.20 g` (bridging 5–8 min in-load pauses). Because `delayed_on` is `0` in normal mode, resuming `> 0.25 g` after a mid-cycle pause immediately passes `true` to `delayed_off` and cancels the off timer (fixing the PR #9 bug where `delayed_on: 600s` sat ahead of `delayed_off: 600s` and blocked `true` from cancelling `delayed_off`).
- **Finish & Reminders**: HA automation `washer_finished` requires `>= 900 s` (15 min) total ON time (`>= 5 min` active after the 2-min latch + `10 min` off delay), rejecting brief bursts, `20 s` pickups, and `30 deg` tilts (`~635–690 s < 900 s`) while allowing `10–15 min` cycles/phases (`1080–1380 s`) and `NORMAL` (`~2280 s`) to pass. It stamps `washer_finished_at = now - 600` and keeps `1h/2h` (Lee) + `4h/8h/12h` (Lee + Audrey) notifications unchanged.
- **Display & Backlight**: `100%` on `WASHING` (blue) and `NEEDS DRYER` (orange). Once `input_boolean.needs_dryer` clears (Button A, HA UI, or notification action), the screen dims to `40%` showing green `DONE Xh Ym ago` until `number.washermonitor_washer_post_finish_lcd_hours` (default `12 h`, persisted in NVS flash) elapses past `washer_finished_at` (full-string finite timestamp parse), then turns off (`IDLE`, `0%`). Button B wakes for `15 s` at `100%`. Hardware remains original M5StickC (`ST7735S` 80x160 + `AXP192` LCD rails).

## Verification & Reproducible Commands
- **Unit & synthetic tests** (isolated `.venv`, ignored by git):
  ```bash
  python3 -m venv .venv
  .venv/bin/pip install PyYAML Jinja2
  .venv/bin/python -m unittest discover -s tests -v
  ```
- **Private washer-only recorder export & replay** (`docs/washer/export_recorder_trace.py`, `docs/washer/replay_recorder.py`; raw trace stored in gitignored `.washer-private/`):
  ```bash
  mkdir -p .washer-private
  KUBECONFIG="$HOME/.kube/clusters/home" kubectl --context home -n home exec -i \
    home-assistant-6d8b9cd4cd-ptdvn -- python3 - --gzip < docs/washer/export_recorder_trace.py \
    > .washer-private/washer_recorder_trace.csv.gz
  .venv/bin/python docs/washer/replay_recorder.py \
    --output docs/washer/verification/replay-summary.txt
  ```
- **Sanitized read-only live HA state check** (`docs/washer/check_live_ha_states.py`):
  ```bash
  .venv/bin/python docs/washer/check_live_ha_states.py
  # Or with HA Bearer token via env/stdin (never pass secrets in CLI args):
  # HA_TOKEN=... .venv/bin/python docs/washer/check_live_ha_states.py
  ```
- **Committed non-secret verification artifacts**:
  - Real replay aggregate summary: [replay-summary.txt](verification/replay-summary.txt)
  - Ephemeral pod compile summary & scrubbed build log (`esphome compile` `2026.10.0`, `firmware.ota.bin` `962064` bytes, `sha256=f4f17a420ffffebbe375a8308f6e39b9d88219866aaf269c0789bd2aa5773c12`): [compile-summary.txt](verification/compile-summary.txt), [compile.log](verification/compile.log)

## Replay of recorder history
### 2026-12-10 .. 2026-12-20 (10.59 days, HA recorder)
Bounded export of washer-only entities (`911,025` 1 s `sensor.washing_machine_vibration` rows and `183,014` 5 s `sensor.washermonitor_washing_machine_vibration_1m_mean` rows from `2026-12-10 04:12 PT` to `2026-12-20 18:25 PT`, `99.997%` at `5 s` cadence matching `send_every: 5`, including the `2026-12-19 12:40:28 PT` `unavailable` gap):
- **Baseline drift**: idle 1-min median rose from `0.045–0.049 g` (Dec 10–16) to `0.048 g` (`p90=0.068 g`) on Dec 17, `0.071 g` on Dec 18, `0.089 g` on Dec 19, and `0.097 g` (`p90 = 0.111 g`, non-bump max `0.131 g`) on Dec 20.
- **Non-load spikes**: `2026-12-20 06:47:22 PT` (`0.1506 g`) and `2026-12-19 12:41:15 PT` (`0.1387 g`). Both old (PR #9) and new detectors produced **0 false starts** prior to `17:37 PT` on Dec 20.
- **2026-12-20 real load (start, mid-cycle pause, and finish timing comparison)**:
  - Load started at `17:37:44 PT` (`0.164–0.270 g` fill/soak for 6m40s, agitation from `17:44:32 PT`, mid-cycle pause `18:03:22–18:08:22 PT` at `0.177–0.217 g`, second agitation/spin `18:08:27–18:21:12 PT`, returning `< 0.20 g` at `18:21:17 PT`).
  - **PR #9 (live)**: latched ON `17:54:32 PT` (`+16m48s`), falsely turned OFF mid-agitation at `18:13:22 PT` (`18m50s < 1200 s` HA guard, blocked!) because `delayed_on: 600 s` ahead of `delayed_off: 600 s` prevented `18:08:27 PT` (`0.2973 g > 0.25`) from cancelling `delayed_off`, then re-latched ON at `18:18:27 PT` (with pending OFF projected `18:31:17 PT`, `12m50s < 1200 s` HA guard).
  - **New HEAD (tuned start + restored continue `> 0.25` / off `< 0.20`)**: latched ON `17:42:42 PT` (`11m50s` earlier), cancelled `delayed_off` across the `18:03–18:08` pause when agitation resumed at `18:08:27 PT`, and projected `delayed_off` expiry at `18:31:17 PT` (`48m35s >= 1200 s` HA guard, projected `washer_finished_at = 18:21:17 PT` — only `5 s` earlier than lowered `< 0.16 g`, while keeping wider drift margin above `0.097–0.151 g` idle/bump levels; note load was still in `delayed_off` at trace export `18:25:42 PT`).
- **Empirical coverage / uncertainty**: HA recorder retention was ~10.6 days (`2026-12-10` onward), `binary_sensor.washing_machine_running` history began `2026-12-19 12:40 PT`, and no user-annotated laundry log exists for Dec 10–19 (where max `1m_mean` was `0.151 g`); undetected lighter loads prior to Dec 10 are outside the empirical window.

### 2026-11-14 .. 2026-11-25 (scripts: `export_vib_1m.py`, `replay.py`)
Raw 1 s vibration states 2026-11-14 .. 2026-11-25, 1-min means, same thresholds and 10 min delay:
last 72 h (from Sun 11-22 18:04): old logic = 22 ON transitions; new logic = 13 runs, 9 of them
>= 10 min (flag set), 4 short bursts (3-7 min, no flag). See the task report for the list.

## Safe OTA & Rollback Procedure
1. Merge PR to `main` and confirm Flux reconciles ConfigMap `esphome-washermonitor` (`flux reconcile ks ...` / check `esphome` pod `/config/washermonitor.yaml`).
2. **Pre-OTA safety gate**: confirm in HA that `binary_sensor.washing_machine_running` is `off` and `input_boolean.needs_dryer` is `off` (or wait until active laundry finishes and clothes are moved so no `washer_finished` transition or `needs_dryer` notification is missed across reboot).
3. Compile and upload OTA from the `esphome` pod (`esphome run /config/washermonitor.yaml --device 10.20.30.43` or ESPHome UI).
4. Post-OTA check: confirm `binary_sensor.washing_machine_running` publishes `off`, `number.washermonitor_washer_post_finish_lcd_hours` defaults to `12`, and `sensor.washermonitor_washer_display_state` tracks `IDLE`/`DONE`/`WASHING`/`NEEDS DRYER`.
5. **Rollback**: `git revert <commit>` and push to `main`, wait for Flux ConfigMap reload (or restart `home/esphome` pod if needed for subPath mount update), then re-run OTA from `/config/washermonitor.yaml`.

### Completed Dec 20 load verification (02:36 UTC export)
Exact 17:35–18:35 PT trace is included in the washer-only export. New detector gives one ON segment 17:42:42–18:31:17 PT (2915 s), passing the unchanged HA 1200 s guard, with finished_at 18:21:17 PT. Live old firmware produced two blocked segments (1130 s and 770 s). The 18:03:22–18:08:27 pause was ~5 minutes, not over 10; old delayed_on prevented timely cancellation of delayed_off. Live helpers confirmed the missed finish (needs_dryer off, finish timestamp stale). Replaying the corrected detector passes the finish conditions; it does not retroactively restore live HA state.
