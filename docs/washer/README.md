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
- **Finish & Reminders**: HA automation `washer_finished` requires `>= 300 s` total ON time (updated from `900 s` per Lee Dec 21 13:56 UTC). **Important interaction**: ESPHome's `600 s` (`10 min`) `delayed_off` is already included in `binary_sensor.washing_machine_running` ON duration in normal mode, so any normal-mode ESP latch lasts `>= 600 s >= 300 s` and satisfies the HA guard (`< 300 s` only blocks shorter transitions such as test mode or early `unavailable` drops). False-positive prevention for normal-mode disturbances therefore rests on ESPHome's `start_score` latch. It stamps `washer_finished_at = now - 600` and keeps `1h/2h` (Lee) + `4h/8h/12h` (Lee + Audrey) notifications unchanged.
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
    deploy/home-assistant -- python3 - --gzip < docs/washer/export_recorder_trace.py \
    > .washer-private/washer_recorder_trace.csv.gz
  # Optional bounded UTC window (e.g. 2026-12-21 01:30..06:00Z):
  #   ... python3 - --gzip --start-utc 2026-12-21T01:30:00Z --end-utc 2026-12-21T06:00:00Z < docs/washer/export_recorder_trace.py
  .venv/bin/python docs/washer/replay_recorder.py \
    --input .washer-private/washer_recorder_trace.csv.gz \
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
  - Non-secret real-derived regression curves (Load 1, Load 2 continuous across HA restart, pre/post-OTA elevated idle/dryer, 1.32g idle bump): [washer_real_derived_cycles.json](../../tests/fixtures/washer_real_derived_cycles.json)
  - Ephemeral pod compile summary & scrubbed build log (`esphome compile` `2026.10.0`, `firmware.ota.bin` `962064` bytes, `sha256=f4f17a420ffffebbe375a8308f6e39b9d88219866aaf269c0789bd2aa5773c12`): [compile-summary.txt](verification/compile-summary.txt), [compile.log](verification/compile.log)

## Replay of recorder history
### 2026-12-11 .. 2026-12-21 (10.14 days, HA recorder)
Bounded export of all 17 washer entities (`864,357` 1 s `sensor.washing_machine_vibration` rows and `175,130` 5 s `sensor.washermonitor_washing_machine_vibration_1m_mean` rows from `2026-12-11 04:12 PT` / `12:12Z` to `2026-12-21 07:29 PT` / `15:29Z`, `99.981%` at `5 s` cadence matching `send_every: 5`):
- **Baseline drift & non-load spikes**: idle `1m_mean` median rose from `0.045–0.048 g` (Dec 11–17) to `0.071 g` (Dec 18), `0.089 g` (Dec 19), and `0.097 g` (Dec 20, max `0.1506 g` at `06:47:22 PT` from a 2 s `1.321 g` bump). Across all `173,463` clean non-load 5 s windows (`>= 130 s` outside Load 1/2/3), PR #17 ESP produced **0 false starts**.
- **Corrected Dec 21 UTC timeline (Lee Dec 21 15:03 UTC)** — why both missed loads ran on OLD PR #9 firmware, not PR #17:
  1. **Load 1 (normal, `01:40–02:20Z` / `17:40–18:20 PT` Dec 20)**: raw spikes up to `4.65 g`, mid-cycle pause `~02:04–02:08Z`. Live PR #9 firmware split it into `01:54:32Z -> 02:13:22Z` (`1130 s`) and `02:18:27Z -> 02:31:17Z` (`770 s`), both blocked by HA's then-live `1200 s` guard.
  2. **Load 2 (delicates, `02:45–03:25Z` / `18:45–19:25 PT` Dec 20)**: raw 1 s peaks `2.0–3.4 g` (`3.408 g` max) with brief pause `~03:09–03:12Z`. **Also ran on OLD PR #9 firmware** (`ON 03:00:17Z`, HA restart `unavailable` at `03:06:22Z`, `ON 03:06:22Z -> OFF 03:19:37Z` `795 s`, `ON 03:23:32Z -> OFF 03:36:17Z` `765 s`, both blocked by HA's `900 s` guard loaded at `03:06Z`). Note `sensor.washermonitor_washer_display_state` advanced `WASHING 5m -> WASHING 6m` across `03:06:22Z`, proving the ESP stayed running continuously during HA's restart.
  3. **PR #17 OTA (`03:48:34–03:48:42Z` / `19:48–19:49 PT` Dec 20)**: occurred ~23 min *after* Load 2 finished (`03:25Z`). The earlier audit misattributed post-OTA `03:49–04:11Z` (`1m_mean` max `0.1551 g` at `03:52:11Z`) as delicates; it was actually idle/adjacent-dryer noise (`120s_max = 0.343 g`, `0` 1 s samples `> 0.50 g`).
  4. **Load 3 (Dec 21 morning, live PR #17 firmware + `300 s` HA guard)**: `ON 14:02:21Z -> OFF 14:49:56Z` (`47m35s` / `2855 s`), `finished_at = 14:39:56Z`, `input_boolean.needs_dryer = on` confirmed live. Post-Load 3 idle (`14:41Z+`) peaked at `1m_mean = 0.1734 g` (`14:50:56Z`) with `0` false starts.
- **PR #17 ESP + `300 s` HA replay (and explicit `900 s` check)**:
  - **Load 1**: `ON 01:39:42Z -> OFF 02:31:17Z` (`3095 s`, `finished_at = 02:21:17Z`) — **PASS** under `300 s` AND **PASS** under `900 s`.
  - **Load 2 (continuous ESP across `03:06:22Z` HA restart; `25.17 s` HA-restart gap `03:05:57Z -> 03:06:22Z` annotated separately)**: `ON 02:46:22Z -> OFF 03:36:17Z` (`2995 s`, `finished_at = 03:26:17Z`) — **PASS** under `300 s` AND **PASS** under `900 s`. (Even if split naively at `03:06:22Z`, `1200 s` + `1680 s` both pass `300 s` and `900 s`.)
  - **Load 3**: `ON 14:02:21Z -> OFF 14:49:56Z` (`2855 s`, `finished_at = 14:39:56Z`) — **PASS** under `300 s` AND **PASS** under `900 s`.
  - **Full idle/bump/dryer history (`173,463` clean 5 s windows)**: **0 false starts**.

### 120 s Rolling Raw 1 s Metrics vs Current `1m_mean` (`start_score 120 s`)
Evaluated at `5 s` cadence over trailing `[t-119.5s, t+0.5s]` valid 1 Hz samples (`173,463` clean non-load windows `>= 130 s` outside loads, plus Load 1/2/3 agitation and quiet gaps):

| Metric / Rule | Clean non-load max (10.1d) | Load 1 / 2 / 3 agitation med | Quiet-gap behavior | Load 1 / 2 / 3 ON latency (rel. to 1st `>0.45g`) | Non-load FP |
|---|---|---|---|---|---|
| **Current `1m_mean` (`start_score 120s`, `>=0.18`/`0.16`/`0.14g`)** | `0.1734 g` (`14:50:56Z`) | `0.971` / `0.945` / `0.878 g` | `0.174–0.214 g` med (bridged by `600s` off-delay) | `+118 s` (`01:39:42Z`) / `+117 s` (`02:46:22Z`) / `+543 s` (`14:02:21Z`) | **0** |
| **`120s_p95 >= 0.40 g` (30 s / 6 ticks)** | `0.2790 g` (`14:52:01Z`) | `1.698` / `1.748` / `1.522 g` | `0.311–0.383 g` med | `+433 s` (`01:44:57Z`) / `+32 s` (`02:44:57Z`) / `+538 s` (`14:02:16Z`) | **0** |
| **`120s_p90 >= 0.35 g` (30 s / 6 ticks)** | `0.2559 g` (`03:51:41Z`) | `1.563` / `1.594` / `1.357 g` | `0.275–0.347 g` med | `+433 s` (`01:44:57Z`) / `+37 s` (`02:45:02Z`) / `+538 s` (`14:02:16Z`) | **0** |
| **`120s_cnt(>0.50 g) >= 10` (30 s / 6 ticks)** | `2` (`14:46:57Z` 2s `1.32g` bump; `0` in dryer/drift) | `84` / `75` / `83` | `0` med (drops to 0 inside pauses; bridged by `600s`) | `+438 s` (`01:45:02Z`) / `+72 s` (`02:45:37Z`) / `+538 s` (`14:02:16Z`) | **0** |
| **`120s_max >= 1.50 g` (30 s / 6 ticks)** | `1.3210 g` (`14:46:57Z`) | `2.458` / `2.110` / `2.426 g` | Decays over 120s | `+28 s` / `+37 s` / `+28 s` (latches on single door slam) | **0** (fragile) |

- **Recommendation**: **Leave `washermonitor.yaml` unchanged in PR #18** and preserve the **`300 s` HA guard** (`washer.yaml`). Current PR #17 ESPHome already achieves **3/3 load recall** (Load 1, Load 2 delicates, Load 3) and **0 observed false starts** across 10.1 days without requiring a new firmware compile/OTA. Note that `120s_max` with short (`<= 120 s`) persistence is unsuitable because any single 1 s bump creates a 120 s rolling plateau. By contrast, `120s_p95 >= 0.40 g` and `120s_cnt(>0.50 g) >= 10` provide much wider headroom over dryer/drift (`0.1734 g` `1m_mean` came within `0.0066 g` of `0.18 g` while staying at `120s_p95 <= 0.279 g` and `cnt(>0.50 g) = 0`), making `120s_cnt(>0.50 g)` or `120s_p95` a strong follow-up option if drifted idle/dryer ever triggers a false start. Do not overfit unconfirmed dryer labels or claim universal zero FP outside observed history.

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
