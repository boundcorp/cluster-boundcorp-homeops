#!/usr/bin/env python3
"""Executable real-history replay for washermonitor.yaml and washer.yaml against HA recorder exports.

Ingests the private washer-only CSV/CSV.GZ produced by docs/washer/export_recorder_trace.py,
extracts actual detector and HA guard parameters directly from washermonitor.yaml and washer.yaml,
verifies emitted sensor cadence (window_size=60, send_every=5), accounts for sample gaps and
unavailable/unknown states using wall-clock timestamps, compares historical PR #9 and PR #16
against the current revised YAML parameters, and emits a non-secret aggregate summary.
"""
import argparse
import bisect
import csv
import datetime
import gzip
import math
import pathlib
import re
import statistics
import sys
from collections import Counter

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_TRACE = REPO_ROOT / ".washer-private" / "washer_recorder_trace.csv.gz"
CONFIG_PATH = REPO_ROOT / "kubernetes/apps/home/esphome/config/washermonitor.yaml"
HA_PACKAGE_PATH = REPO_ROOT / "kubernetes/apps/home/home-assistant/app/packages/washer.yaml"
TZ_PT = datetime.timezone(datetime.timedelta(hours=-8))


class _EspYamlLoader(yaml.SafeLoader):
    """SafeLoader accepting ESPHome !secret / !lambda tags."""


def _ignore_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return None


_EspYamlLoader.add_multi_constructor("!", _ignore_tag)


def fmt_ts(ts: float) -> str:
    dt_pt = datetime.datetime.fromtimestamp(ts, TZ_PT)
    dt_utc = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return f"{dt_pt.strftime('%Y-%m-%d %H:%M:%S PT')} ({dt_utc.strftime('%H:%M:%SZ')})"


def fmt_dur(sec: float) -> str:
    s = int(round(sec))
    m, r = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m:02d}m{r:02d}s ({s}s)"
    return f"{m}m{r:02d}s ({s}s)"


def _require_match(pattern: str, text: str, desc: str) -> re.Match:
    m = re.search(pattern, text)
    if not m:
        raise ValueError(f"Failed to extract {desc} from YAML (pattern={pattern!r})")
    return m


def load_yaml_params(cfg_path: pathlib.Path) -> dict:
    """Extract actual ESPHome vibration, start_score, hysteresis, and delay parameters from YAML."""
    cfg = yaml.load(cfg_path.read_text(encoding="utf-8"), Loader=_EspYamlLoader)
    vib_1s = next(s for s in cfg["sensor"] if s.get("id") == "washing_machine_vibration")
    vib_1m = next(s for s in cfg["sensor"] if s.get("id") == "washing_machine_vibration_1m")
    swma = next(f["sliding_window_moving_average"] for f in vib_1m["filters"] if "sliding_window_moving_average" in f)
    score_lambda = vib_1m["on_value"][0]["lambda"]

    running = next(b for b in cfg["binary_sensor"] if b.get("id") == "washing_machine_running")
    run_lambda = running["lambda"]
    delayed_on_lambda = next(f["delayed_on"] for f in running["filters"] if "delayed_on" in f)
    delayed_off_lambda = next(f["delayed_off"] for f in running["filters"] if "delayed_off" in f)

    enter_m = _require_match(r"x\s*>=\s*([0-9.]+)f\s*\|\|\s*\(s\s*>\s*0\.0f\s*&&\s*x\s*>=\s*([0-9.]+)f\)", score_lambda, "start enter/hold")
    up_m = _require_match(r"std::min\(\s*([0-9.]+)f\s*,\s*s\s*\+\s*([0-9.]+)f\)", score_lambda, "start target/step_up")
    dip_m = _require_match(r"x\s*>=\s*([0-9.]+)f\)\s*\{\s*s\s*=\s*std::max\(\s*0\.0f\s*,\s*s\s*-\s*([0-9.]+)f\)", score_lambda, "start dip/step_dip")
    down_m = _require_match(r"else\s*\{\s*s\s*=\s*std::max\(\s*0\.0f\s*,\s*s\s*-\s*([0-9.]+)f\)", score_lambda, "start step_down")

    latch_m = _require_match(r"id\(start_score\)\s*>=\s*([0-9.]+)f", run_lambda, "running start_score latch")
    cont_m = _require_match(r"if\s*\(m\s*(>|>=)\s*([0-9.]+)f\)\s*return\s+true;", run_lambda, "continue threshold")
    off_m = _require_match(r"if\s*\(m\s*<\s*([0-9.]+)f\)\s*return\s+false;", run_lambda, "off threshold")
    on_del_m = _require_match(r"id\(washer_test_mode\)\.state\s*\?\s*([0-9]+)\s*:\s*([0-9]+)", delayed_on_lambda, "delayed_on")
    off_del_m = _require_match(r"id\(test_used\)\s*\?\s*([0-9]+)\s*:\s*([0-9]+)", delayed_off_lambda, "delayed_off")
    scripts_by_id = {s["id"]: s for s in cfg["script"]}
    clear_lambda = scripts_by_id["clear_needs_dryer"]["then"][0]["lambda"]
    cooldown_m = _require_match(r"id\(start_cooldown_until\)\s*=\s*millis\(\)\s*\+\s*([0-9]+)U?;", clear_lambda, "post-Button-A cooldown")

    start_target = float(up_m.group(1))
    latch_target = float(latch_m.group(1))
    if abs(start_target - latch_target) > 1e-6:
        raise ValueError(f"Mismatch between start_score cap ({start_target}) and latch ({latch_target})")

    return {
        "vib_1s_interval": vib_1s["update_interval"],
        "vib_1m_interval": vib_1m["update_interval"],
        "window_size": int(swma["window_size"]),
        "send_every": int(swma["send_every"]),
        "start_enter": float(enter_m.group(1)),
        "start_hold": float(enter_m.group(2)),
        "start_dip": float(dip_m.group(1)),
        "start_target": start_target,
        "start_step_up": float(up_m.group(2)),
        "start_step_dip": float(dip_m.group(2)),
        "start_step_down": float(down_m.group(1)),
        "cooldown_s": float(cooldown_m.group(1)) / 1000.0,
        "continue_strict": cont_m.group(1) == ">",
        "continue_thresh": float(cont_m.group(2)),
        "off_thresh": float(off_m.group(1)),
        "on_delay_s": float(on_del_m.group(2)) / 1000.0,
        "off_delay_s": float(off_del_m.group(2)) / 1000.0,
        "test_on_delay_s": float(on_del_m.group(1)) / 1000.0,
        "test_off_delay_s": float(off_del_m.group(1)) / 1000.0,
    }


def load_ha_params(ha_path: pathlib.Path) -> dict:
    """Extract actual HA washer_finished minimum run guard and finish timestamp offset."""
    pkg = yaml.safe_load(ha_path.read_text(encoding="utf-8"))
    autos = {a["id"]: a for a in pkg["automation"]}
    wf = autos["washer_finished"]
    tpl_cond = next(c["value_template"] for c in wf["conditions"] if "value_template" in c)
    guard_m = _require_match(r"total_seconds\(\)\s*>=\s*([0-9]+)", tpl_cond, "HA min_run_s guard")
    set_dt = next(a for a in wf["actions"] if a.get("action") == "input_datetime.set_datetime")
    off_m = _require_match(r"now\(\)\.timestamp\(\)\s*-\s*([0-9]+)", set_dt["data"]["timestamp"], "HA finish offset")
    return {
        "min_run_s": float(guard_m.group(1)),
        "finish_offset_s": float(off_m.group(1)),
    }


def open_trace(path: pathlib.Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open("rt", encoding="utf-8")


def parse_trace(path: pathlib.Path) -> dict:
    by_entity = {
        "sensor.washing_machine_vibration": [],
        "sensor.washermonitor_washing_machine_vibration_1m_mean": [],
        "binary_sensor.washing_machine_running": [],
        "sensor.washermonitor_washer_display_state": [],
        "input_boolean.needs_dryer": [],
        "input_datetime.washer_finished_at": [],
        "number.washermonitor_washer_post_finish_lcd_hours": [],
        "automation.washer_finished_needs_dryer": [],
    }
    with open_trace(path) as f:
        reader = csv.reader(f)
        header = next(reader)
        if header[:3] != ["entity_id", "ts", "state"]:
            raise ValueError(f"Unexpected CSV header: {header}")
        for eid, ts_s, state in reader:
            if eid in by_entity:
                by_entity[eid].append((float(ts_s), state))
    return by_entity


def to_numeric_series(rows):
    out = []
    non_num = []
    for ts, st in rows:
        try:
            v = float(st)
            if math.isfinite(v):
                out.append((ts, v))
            else:
                non_num.append((ts, st))
                out.append((ts, None))
        except ValueError:
            non_num.append((ts, st))
            out.append((ts, None))
    return out, non_num


def analyze_cadence(rows, expected_s: float, gap_thresh_s: float):
    dts = [rows[i][0] - rows[i - 1][0] for i in range(1, len(rows))]
    rounded = Counter(round(dt) for dt in dts)
    gaps = [
        (rows[i - 1][0], rows[i][0], rows[i][0] - rows[i - 1][0])
        for i in range(1, len(rows))
        if (rows[i][0] - rows[i - 1][0]) > gap_thresh_s or (rows[i][0] - rows[i - 1][0]) < 0
    ]
    exact_matches = rounded.get(round(expected_s), 0)
    return {
        "count": len(rows),
        "expected_s": expected_s,
        "exact_rounded_pct": (100.0 * exact_matches / len(dts)) if dts else 0.0,
        "top_dt_rounded": rounded.most_common(6),
        "median_dt": statistics.median(dts) if dts else 0.0,
        "gaps": gaps,
    }


def verify_1m_window_vs_1s(vib1s_series, mean_series, window_size: int):
    """Spot-check emitted 1m_mean values against trailing 60 valid 1s samples."""
    ts1 = [t for t, v in vib1s_series if v is not None]
    v1 = [v for t, v in vib1s_series if v is not None]
    diffs = []
    dec20_start = datetime.datetime(2026, 12, 20, 17, 35, 0, tzinfo=TZ_PT).timestamp()
    for idx, (t_m, m_val) in enumerate(mean_series):
        if m_val is None:
            continue
        if not (idx % 100 == 0 or t_m >= dec20_start):
            continue
        pos = bisect.bisect_right(ts1, t_m + 0.6)
        if pos < window_size:
            continue
        if ts1[pos - 1] - ts1[pos - window_size] > window_size * 1.5:
            continue
        calc = sum(v1[pos - window_size : pos]) / window_size
        diffs.append(abs(calc - m_val))
    return {
        "checked": len(diffs),
        "median_abs_diff": statistics.median(diffs) if diffs else 0.0,
        "p95_abs_diff": sorted(diffs)[int(0.95 * len(diffs))] if diffs else 0.0,
        "max_abs_diff": max(diffs) if diffs else 0.0,
    }


def simulate_detector(
    samples,
    *,
    mode: str,
    start_enter: float = 0.22,
    start_hold: float = 0.20,
    start_dip: float = 0.18,
    start_target: float = 120.0,
    start_step_up: float = 5.0,
    start_step_dip: float = 2.5,
    start_step_down: float = 10.0,
    cont_thresh: float = 0.25,
    off_thresh: float = 0.20,
    cont_strict: bool = True,
    on_delay_s: float = 0.0,
    off_delay_s: float = 600.0,
    send_every_s: float = 5.0,
    cooldown_s: float = 300.0,
    button_a_timestamps: tuple = (),
):
    """Simulate ESPHome TemplateBinarySensor + DelayedOn -> DelayedOff with wall-clock gaps/unavailable."""
    running = False
    start_score = 0.0
    f1_dedup = None
    f2_dedup = None
    on_due = None
    off_due = None
    events = []
    prev_ts = None
    cooldown_until = None
    btn_idx = 0
    sorted_btns = sorted(button_a_timestamps)

    def f2_in(ts: float, val: bool):
        nonlocal f2_dedup, off_due, running, start_score
        if f2_dedup is val:
            return
        f2_dedup = val
        if not val:
            off_due = ts + off_delay_s
        else:
            off_due = None
            if not running:
                running = True
                start_score = 0.0
                events.append(("ON", ts, "latched"))

    def f1_in(ts: float, val: bool):
        nonlocal f1_dedup, on_due
        if f1_dedup is val:
            return
        f1_dedup = val
        eff_on_delay = 600.0 if mode == "pr9" else on_delay_s
        if eff_on_delay > 0.0:
            if val:
                on_due = ts + eff_on_delay
            else:
                on_due = None
                f2_in(ts, False)
        else:
            on_due = None
            f2_in(ts, val)

    def advance_timers(until_ts: float):
        nonlocal on_due, off_due, running, start_score
        while True:
            next_on = on_due if on_due is not None and on_due <= until_ts else None
            next_off = off_due if off_due is not None and off_due <= until_ts else None
            if next_on is None and next_off is None:
                break
            if next_off is not None and (next_on is None or next_off <= next_on):
                t = next_off
                off_due = None
                if running:
                    running = False
                    start_score = 0.0
                    events.append(("OFF", t, "delayed_off_expired"))
            else:
                t = next_on
                on_due = None
                f2_in(t, True)

    for ts, val in samples:
        advance_timers(ts)
        while btn_idx < len(sorted_btns) and sorted_btns[btn_idx] <= ts:
            start_score = 0.0
            cooldown_until = sorted_btns[btn_idx] + cooldown_s
            btn_idx += 1
        if val is None:
            start_score = 0.0
            f1_dedup = None
            f2_dedup = None
            on_due = None
            off_due = None
            if running:
                running = False
                events.append(("OFF", ts, "unavailable"))
            prev_ts = ts
            continue

        if prev_ts is not None and (ts - prev_ts) > send_every_s * 3.0:
            if not running and mode == "tuned":
                missed = max(0, int((ts - prev_ts) // send_every_s) - 1)
                start_score = max(0.0, start_score - start_step_down * missed)
            if mode == "pr9" and on_due is not None and (ts - prev_ts) > 30.0:
                on_due = None
                f1_dedup = None
        prev_ts = ts

        if mode == "pr9":
            if not running:
                out = val > 0.25
            else:
                if val > 0.25:
                    out = True
                elif val < 0.20:
                    out = False
                else:
                    out = None
        else:
            if not running:
                if cooldown_until is not None and ts < cooldown_until:
                    start_score = 0.0
                    out = False
                else:
                    if cooldown_until is not None and ts >= cooldown_until:
                        cooldown_until = None
                    if val >= start_enter or (start_score > 0.0 and val >= start_hold):
                        start_score = min(start_target, start_score + start_step_up)
                    elif start_score > 0.0 and val >= start_dip:
                        start_score = max(0.0, start_score - start_step_dip)
                    else:
                        start_score = max(0.0, start_score - start_step_down)
                    out = start_score >= start_target
            else:
                start_score = 0.0
                if (val > cont_thresh) if cont_strict else (val >= cont_thresh):
                    out = True
                elif val < off_thresh:
                    out = False
                else:
                    out = None

        if out is not None:
            f1_in(ts, out)

    last_ts = samples[-1][0] if samples else 0.0
    return {
        "events": events,
        "running_at_end": running,
        "pending_on_due": on_due,
        "pending_off_due": off_due,
        "last_ts": last_ts,
    }


def summarize_ha_finish(sim_res, *, min_run_s: float, finish_offset_s: float):
    """Pair ON->OFF transitions and apply HA washer_finished guard and finish stamp offset."""
    events = sim_res["events"]
    lines = []
    segments = []
    on_ts = None
    guard_label = f"ha_{int(min_run_s)}s_guard"
    for kind, ts, reason in events:
        if kind == "ON" and on_ts is None:
            on_ts = ts
        elif kind == "OFF" and on_ts is not None:
            dur = ts - on_ts
            eligible = dur >= min_run_s
            stamp = (ts - finish_offset_s) if eligible else None
            segments.append({"on": on_ts, "off": ts, "dur": dur, "eligible": eligible, "finished_at": stamp})
            lines.append(
                f"  segment ON {fmt_ts(on_ts)} -> OFF {fmt_ts(ts)} ({reason}), "
                f"dur={fmt_dur(dur)}, {guard_label}={'PASS' if eligible else f'BLOCKED (<{int(min_run_s)}s)'}"
                + (f", finished_at={fmt_ts(stamp)}" if stamp else "")
            )
            on_ts = None
    if on_ts is not None:
        if sim_res["pending_off_due"] is not None:
            due = sim_res["pending_off_due"]
            proj_dur = due - on_ts
            eligible = proj_dur >= min_run_s
            lines.append(
                f"  ongoing ON {fmt_ts(on_ts)} -> pending OFF due at {fmt_ts(due)} "
                f"(projected dur={fmt_dur(proj_dur)}, {guard_label}={'WOULD PASS' if eligible else f'WOULD BLOCK (<{int(min_run_s)}s)'}, "
                f"projected finished_at={fmt_ts(due - finish_offset_s)}; INCOMPLETE AT TRACE END {fmt_ts(sim_res['last_ts'])})"
            )
        else:
            lines.append(
                f"  ongoing ON {fmt_ts(on_ts)} -> still active at trace end {fmt_ts(sim_res['last_ts'])} (INCOMPLETE)"
            )
    return lines, segments


def identify_ha_restart_transients(mean1m, running_rows, display_rows):
    """Identify HA-only restart 'unavailable' samples on 1m_mean where the ESP stayed running.

    At 2026-12-21 03:06:22Z, HA restarted while Load 2 was active: HA logged 'unavailable'
    for <1s before immediately receiving running='on' and display='WASHING 6m' (after 'WASHING 5m').
    Omitting these HA-only transients yields the physically continuous ESP sensor stream.
    """
    ha_restart_ts = []
    for i in range(1, len(running_rows)):
        t_prev, st_prev = running_rows[i - 1]
        t_curr, st_curr = running_rows[i]
        if st_prev == "unavailable" and st_curr == "on" and 0.0 <= (t_curr - t_prev) <= 2.0:
            disp_after = [st for ts, st in display_rows if t_prev <= ts <= t_curr + 2.0 and st.startswith("WASHING ")]
            if disp_after:
                ha_restart_ts.append((t_prev, disp_after[0]))

    filtered = []
    annotated = []
    for ts, v in mean1m:
        matched = next((disp for t_r, disp in ha_restart_ts if abs(ts - t_r) <= 2.0), None)
        if v is None and matched is not None:
            annotated.append((ts, matched))
        else:
            filtered.append((ts, v))
    return filtered, annotated


def evaluate_120s_rolling(vib1s, mean1m_cont, params):
    """Compare 120s rolling raw-1s p90/p95/max/count(>T) vs current 1m_mean across loads and idle."""
    utc = datetime.timezone.utc

    def _ts(y, m, d, H, M, S):
        return datetime.datetime(y, m, d, H, M, S, tzinfo=utc).timestamp()

    v1_ts = [ts for ts, v in vib1s if v is not None]
    v1_val = [v for ts, v in vib1s if v is not None]
    n1 = len(v1_ts)
    lo = hi = 0
    rows = []
    for ts, m1m in mean1m_cont:
        if m1m is None:
            continue
        while hi < n1 and v1_ts[hi] <= ts + 0.5:
            hi += 1
        while lo < hi and v1_ts[lo] < ts - 119.5:
            lo += 1
        win = v1_val[lo:hi]
        if len(win) < 10:
            continue
        sw = sorted(win)
        nw = len(sw)
        rows.append(
            {
                "ts": ts,
                "m1m": m1m,
                "p90": sw[int(0.90 * (nw - 1))],
                "p95": sw[int(0.95 * (nw - 1))],
                "max": sw[-1],
                "c035": sum(1 for x in win if x > 0.35),
                "c040": sum(1 for x in win if x > 0.40),
                "c050": sum(1 for x in win if x > 0.50),
                "c075": sum(1 for x in win if x > 0.75),
                "c100": sum(1 for x in win if x > 1.00),
            }
        )

    l1_a, l1_b = _ts(2026, 12, 21, 1, 37, 0), _ts(2026, 12, 21, 2, 21, 20)
    l2_a, l2_b = _ts(2026, 12, 21, 2, 43, 40), _ts(2026, 12, 21, 3, 25, 30)
    l3_a, l3_b = _ts(2026, 12, 21, 13, 53, 10), _ts(2026, 12, 21, 14, 39, 0)
    has_l3 = bool(rows) and rows[-1]["ts"] >= l3_b

    def is_clean_nonload(ts):
        if ts < l1_a:
            return True
        if l1_b + 130 <= ts < l2_a:
            return True
        if l2_b + 130 <= ts < l3_a:
            return True
        if has_l3 and ts >= l3_b + 130:
            return True
        return False

    clean_idle = [r for r in rows if is_clean_nonload(r["ts"])]
    lines = ["", "--- 120s Rolling Raw 1s Metrics vs Current 1m Mean ---"]
    lines.append(
        "  Metric definitions (evaluated at 5s cadence on trailing [t-119.5s, t+0.5s] valid 1Hz samples): "
        "120s_p90 / 120s_p95 / 120s_max = empirical quantiles/max; cnt(>T) = count of 1Hz samples > T g."
    )
    if clean_idle:
        lines.append(f"  Clean non-load baseline/bumps/dryer (n={len(clean_idle)} 5s windows, >=130s post-load clearance):")
        for key, label in (
            ("m1m", "1m_mean"),
            ("p90", "120s_p90"),
            ("p95", "120s_p95"),
            ("max", "120s_max"),
            ("c035", "cnt(>0.35g)"),
            ("c040", "cnt(>0.40g)"),
            ("c050", "cnt(>0.50g)"),
            ("c075", "cnt(>0.75g)"),
            ("c100", "cnt(>1.00g)"),
        ):
            vals = sorted(r[key] for r in clean_idle)
            top = max(clean_idle, key=lambda r: r[key])
            lines.append(
                f"    {label:11s}: med={vals[len(vals)//2]:.4f} p95={vals[int(0.95*(len(vals)-1))]:.4f} "
                f"p99={vals[int(0.99*(len(vals)-1))]:.4f} max={vals[-1]:.4f} at {fmt_ts(top['ts'])}"
            )

    load_windows = [
        ("Load1_agitation", _ts(2026, 12, 21, 1, 44, 40), _ts(2026, 12, 21, 2, 2, 0)),
        ("Load1_quiet_gap", _ts(2026, 12, 21, 2, 4, 0), _ts(2026, 12, 21, 2, 8, 0)),
        ("Load2_agitation", _ts(2026, 12, 21, 2, 45, 0), _ts(2026, 12, 21, 3, 7, 30)),
        ("Load2_quiet_gap", _ts(2026, 12, 21, 3, 9, 30), _ts(2026, 12, 21, 3, 12, 0)),
    ]
    if has_l3:
        load_windows.extend(
            [
                ("Load3_agitation", _ts(2026, 12, 21, 14, 1, 30), _ts(2026, 12, 21, 14, 19, 30)),
                ("Load3_quiet_gap", _ts(2026, 12, 21, 14, 21, 0), _ts(2026, 12, 21, 14, 24, 0)),
            ]
        )
    lines.append("  Load agitation & quiet-gap distributions:")
    for lbl, ta, tb in load_windows:
        sub = [r for r in rows if ta <= r["ts"] <= tb]
        if not sub:
            continue
        p95s = sorted(r["p95"] for r in sub)
        p90s = sorted(r["p90"] for r in sub)
        m1ms = sorted(r["m1m"] for r in sub)
        c50s = sorted(r["c050"] for r in sub)
        lines.append(
            f"    {lbl:16s} (n={len(sub):3d}): 1m(min={m1ms[0]:.3f} med={m1ms[len(m1ms)//2]:.3f}) | "
            f"120s_p90(min={p90s[0]:.3f} med={p90s[len(p90s)//2]:.3f}) | "
            f"120s_p95(min={p95s[0]:.3f} med={p95s[len(p95s)//2]:.3f} max={p95s[-1]:.3f}) | "
            f"cnt>0.5(min={c50s[0]} med={c50s[len(c50s)//2]} max={c50s[-1]})"
        )

    def _sim_candidate(start_fn, sustain_ticks, cont_fn, off_fn):
        consec = 0
        running = False
        off_due = None
        events = []
        for r in rows:
            ts = r["ts"]
            if off_due is not None and ts >= off_due:
                off_due = None
                if running:
                    running = False
                    events.append(("OFF", ts))
            if not running:
                consec = (consec + 1) if start_fn(r) else 0
                if consec >= sustain_ticks:
                    running = True
                    consec = 0
                    events.append(("ON", ts))
            else:
                if cont_fn(r):
                    off_due = None
                elif off_fn(r) and off_due is None:
                    off_due = ts + params["off_delay_s"]
        return events

    lines.append("  Thresholded start-rule comparison (paired with current continue>0.25/off<0.20 + 600s delayed_off):")
    candidates = [
        ("120s_p95 >= 0.40g (30s / 6 ticks)", lambda r: r["p95"] >= 0.40, 6),
        ("120s_p90 >= 0.35g (30s / 6 ticks)", lambda r: r["p90"] >= 0.35, 6),
        ("120s_cnt(>0.50g) >= 10 (30s / 6 ticks)", lambda r: r["c050"] >= 10, 6),
        ("120s_max >= 1.50g (30s / 6 ticks)", lambda r: r["max"] >= 1.50, 6),
    ]
    for cname, sfn, stick in candidates:
        evs = _sim_candidate(sfn, stick, lambda r: r["m1m"] > 0.25, lambda r: r["m1m"] < 0.20)
        ons = [ts for k, ts in evs if k == "ON"]
        fps = [ts for ts in ons if is_clean_nonload(ts)]
        l1_ons = [fmt_ts(ts) for ts in ons if l1_a <= ts <= l1_b + 600]
        l2_ons = [fmt_ts(ts) for ts in ons if l2_a <= ts <= l2_b + 600]
        l3_ons = [fmt_ts(ts) for ts in ons if l3_a <= ts <= l3_b + 600] if has_l3 else []
        l3_str = f", L3={l3_ons}" if has_l3 else ""
        lines.append(f"    {cname}: FP_nonload={len(fps)}, L1={l1_ons}, L2={l2_ons}{l3_str}")
    lines.append(
        "  Note on 120s_max: a single 1s physical bump holds a 120s rolling max elevated for 120 full seconds "
        "(e.g., Dec 20 06:46:56 PT 1.321g bump), so short persistence (<=120s) on 120s_max does not reject 1s bumps."
    )
    return lines


def build_report(trace_path: pathlib.Path) -> str:
    params = load_yaml_params(CONFIG_PATH)
    ha_params = load_ha_params(HA_PACKAGE_PATH)
    if abs(params["off_delay_s"] - ha_params["finish_offset_s"]) > 1e-6:
        raise ValueError(
            f"Mismatch between ESP off_delay_s ({params['off_delay_s']}) and HA finish_offset_s ({ha_params['finish_offset_s']})"
        )

    by_ent = parse_trace(trace_path)
    vib1s, vib1s_non = to_numeric_series(by_ent["sensor.washing_machine_vibration"])
    mean1m, mean1m_non = to_numeric_series(by_ent["sensor.washermonitor_washing_machine_vibration_1m_mean"])
    mean1m_esp_cont, ha_restart_transients = identify_ha_restart_transients(
        mean1m,
        by_ent["binary_sensor.washing_machine_running"],
        by_ent["sensor.washermonitor_washer_display_state"],
    )

    cad_1s = analyze_cadence(vib1s, 1.0, 3.0)
    cad_1m = analyze_cadence(mean1m, float(params["send_every"]), params["send_every"] * 1.5)
    win_chk = verify_1m_window_vs_1s(vib1s, mean1m, params["window_size"])

    dec20_load_start = datetime.datetime(2026, 12, 20, 17, 37, 0, tzinfo=TZ_PT).timestamp()
    pre_load_mean = [(ts, v) for ts, v in mean1m_esp_cont if ts < dec20_load_start]
    daily = {}
    spikes = []
    for ts, v in pre_load_mean:
        if v is None:
            continue
        day = datetime.datetime.fromtimestamp(ts, TZ_PT).strftime("%Y-%m-%d")
        daily.setdefault(day, []).append(v)
        if v >= 0.135:
            spikes.append((ts, v))

    def _run_from_params(series, *, target_override=None):
        return simulate_detector(
            series,
            mode="tuned",
            start_enter=params["start_enter"],
            start_hold=params["start_hold"],
            start_dip=params["start_dip"],
            start_target=params["start_target"] if target_override is None else target_override,
            start_step_up=params["start_step_up"],
            start_step_dip=params["start_step_dip"],
            start_step_down=params["start_step_down"],
            cont_thresh=params["continue_thresh"],
            off_thresh=params["off_thresh"],
            cont_strict=params["continue_strict"],
            on_delay_s=params["on_delay_s"],
            off_delay_s=params["off_delay_s"],
            send_every_s=float(params["send_every"]),
        )

    pre_pr9 = simulate_detector(pre_load_mean, mode="pr9")
    pre_pr16 = _run_from_params(pre_load_mean, target_override=300.0)
    pre_curr = _run_from_params(pre_load_mean)
    if pre_pr9["events"] or pre_pr16["events"] or pre_curr["events"]:
        raise AssertionError(
            f"Unexpected pre-load false starts: pr9={pre_pr9['events']} pr16={pre_pr16['events']} curr={pre_curr['events']}"
        )

    pr9_raw = simulate_detector(mean1m, mode="pr9")
    pr16 = _run_from_params(mean1m_esp_cont, target_override=300.0)
    curr = _run_from_params(mean1m_esp_cont)
    curr_raw = _run_from_params(mean1m)

    curr_lines, curr_segs = summarize_ha_finish(
        curr, min_run_s=ha_params["min_run_s"], finish_offset_s=ha_params["finish_offset_s"]
    )
    dec20_load1_end = datetime.datetime(2026, 12, 20, 18, 40, 0, tzinfo=TZ_PT).timestamp()
    dec20_load2_end = datetime.datetime(2026, 12, 20, 19, 45, 0, tzinfo=TZ_PT).timestamp()
    load1_segs = [s for s in curr_segs if s["on"] < dec20_load1_end]
    load2_segs = [s for s in curr_segs if dec20_load1_end <= s["on"] < dec20_load2_end]
    if len(load1_segs) != 1 or not load1_segs[0]["eligible"]:
        raise AssertionError(f"Expected 1 clean eligible Dec 20 Load 1 cycle under current YAML, got: {load1_segs}")
    if len(load2_segs) != 1 or not load2_segs[0]["eligible"]:
        raise AssertionError(f"Expected 1 clean eligible Dec 20 Load 2 cycle (continuous ESP across HA restart), got: {load2_segs}")

    ota_ts = datetime.datetime(2026, 12, 21, 3, 48, 42, tzinfo=datetime.timezone.utc).timestamp()
    load3_onset_ts = datetime.datetime(2026, 12, 21, 13, 52, 0, tzinfo=datetime.timezone.utc).timestamp()
    has_post_ota = bool(mean1m) and mean1m[-1][0] >= ota_ts
    post_ota_report = []
    if has_post_ota:
        post_idle_raw = [(ts, v) for ts, v in mean1m_esp_cont if ota_ts <= ts < load3_onset_ts]
        post_idle_vals = [v for _, v in post_idle_raw if v is not None]
        post_vib1s_vals = [(ts, v) for ts, v in vib1s if ota_ts <= ts < load3_onset_ts and v is not None]
        post_curr = _run_from_params(post_idle_raw)
        if post_curr["events"] or post_curr["running_at_end"]:
            raise AssertionError(f"Expected 0 post-OTA idle detections under current YAML, got: {post_curr}")

        # Also assert 0 false starts after Load 3 finishes (14:50Z onward) if present
        load3_off_ts = datetime.datetime(2026, 12, 21, 14, 50, 0, tzinfo=datetime.timezone.utc).timestamp()
        post_l3_raw = [(ts, v) for ts, v in mean1m_esp_cont if ts >= load3_off_ts]
        if post_l3_raw:
            post_l3_curr = _run_from_params(post_l3_raw)
            if post_l3_curr["events"] or post_l3_curr["running_at_end"]:
                raise AssertionError(f"Expected 0 post-Load3 idle detections, got: {post_l3_curr}")

        # Trace exact start_score peak post-OTA idle
        score = 0.0
        max_score = 0.0
        for _, v in post_idle_raw:
            if v is None:
                score = 0.0
            elif v >= params["start_enter"] or (score > 0.0 and v >= params["start_hold"]):
                score = min(params["start_target"], score + params["start_step_up"])
            elif score > 0.0 and v >= params["start_dip"]:
                score = max(0.0, score - params["start_step_dip"])
            else:
                score = max(0.0, score - params["start_step_down"])
            if score > max_score:
                max_score = score

        post_cad_1m = analyze_cadence(post_idle_raw, float(params["send_every"]), params["send_every"] * 1.5)
        post_non_num = [(ts, v) for ts, v in post_idle_raw if v is None]
        sorted_pm = sorted(post_idle_vals)
        peak_ts, peak_val = max(((ts, v) for ts, v in post_idle_raw if v is not None), key=lambda x: x[1])

        post_ota_report.append("")
        post_ota_report.append(
            f"--- Post-OTA Idle/Dryer Audit ({fmt_ts(ota_ts)} .. {fmt_ts(post_idle_raw[-1][0])}) ---"
        )
        post_ota_report.append(
            "Note: Per Lee Dec 21 15:03 UTC timeline, Load 1 (01:40-02:20Z) and Load 2 delicates (02:45-03:25Z) "
            "both ran BEFORE the 03:48:34-03:48:42Z OTA under old PR #9 firmware; post-OTA 03:49Z+ (0.1551g peak) was idle/dryer noise."
        )
        post_ota_report.append(
            f"Post-OTA idle 1m_mean: {len(post_idle_raw)} rows ({len(post_idle_vals)} numeric, "
            f"non_numeric={len(post_non_num)}, gaps(>{params['send_every']*1.5:.1f}s)={len(post_cad_1m['gaps'])}), "
            f"1s numeric={len(post_vib1s_vals)}"
        )
        for a, b, dt in post_cad_1m["gaps"]:
            post_ota_report.append(f"  post-OTA 1m_mean gap: {fmt_ts(a)} -> {fmt_ts(b)} (dt={dt:.2f}s)")
        post_ota_report.append(
            f"  1m_mean quantiles: p50={sorted_pm[len(sorted_pm)//2]:.4f}g, "
            f"p90={sorted_pm[int(0.90*(len(sorted_pm)-1))]:.4f}g, "
            f"p95={sorted_pm[int(0.95*(len(sorted_pm)-1))]:.4f}g, "
            f"max={peak_val:.4f}g at {fmt_ts(peak_ts)}"
        )
        thr_parts = []
        for thr in (0.12, 0.13, 0.14, 0.15, 0.16, 0.18, 0.20, 0.22):
            cnt = sum(1 for v in post_idle_vals if v >= thr)
            thr_parts.append(f">={thr:.2f}g:{cnt*params['send_every']}s")
        post_ota_report.append("  Time above 1m_mean thresholds: " + ", ".join(thr_parts))
        post_ota_report.append(
            f"  Current YAML detector post-OTA idle: max_start_score={max_score:.1f}s/<{int(params['start_target'])}s, "
            f"latched_runs=0, ha_guard_triggered=0"
        )

        def _win_stats(label: str, start_pt: tuple, end_pt: tuple) -> str:
            ta = datetime.datetime(*start_pt, tzinfo=TZ_PT).timestamp()
            tb = datetime.datetime(*end_pt, tzinfo=TZ_PT).timestamp()
            m_vals = sorted(v for ts, v in mean1m if v is not None and ta <= ts < tb)
            s_vals = [v for ts, v in vib1s if v is not None and ta <= ts < tb]
            if not m_vals or not s_vals:
                return f"  {label}: missing samples"
            mu = sum(s_vals) / len(s_vals)
            sd = statistics.stdev(s_vals) if len(s_vals) > 1 else 0.0
            cv = sd / mu if mu > 0 else 0.0
            w15 = [sum(s_vals[i : i + 15]) / 15.0 for i in range(0, max(1, len(s_vals) - 14))]
            return (
                f"  {label} [{fmt_ts(ta)} .. {fmt_ts(tb)}]: "
                f"1m(med={m_vals[len(m_vals)//2]:.4f}g p90={m_vals[int(0.90*(len(m_vals)-1))]:.4f}g max={m_vals[-1]:.4f}g), "
                f"1s(mean={mu:.4f}g cv={cv:.3f} w15_max={max(w15):.4f}g max={max(s_vals):.4f}g)"
            )

        post_ota_report.append("  Non-load elevated-amplitude & baseline windows (exact dryer timing unconfirmed):")
        for lbl, a_pt, b_pt in (
            ("Dec20_daytime_idle", (2026, 12, 20, 12, 0, 0), (2026, 12, 20, 15, 0, 0)),
            ("Gap_1_to_2", (2026, 12, 20, 18, 22, 0), (2026, 12, 20, 18, 43, 30)),
            ("Post_Load2_preOTA", (2026, 12, 20, 19, 27, 0), (2026, 12, 20, 19, 48, 30)),
            ("Post_OTA_0349_0411_idle_or_dryer", (2026, 12, 20, 19, 49, 11), (2026, 12, 20, 20, 11, 21)),
            ("Post_OTA_0411_0445_idle_or_dryer", (2026, 12, 20, 20, 11, 30), (2026, 12, 20, 20, 45, 0)),
            ("Post_OTA_0445_0645_idle", (2026, 12, 20, 20, 45, 0), (2026, 12, 20, 22, 45, 0)),
            ("Post_OTA_overnight_idle", (2026, 12, 21, 0, 0, 0), (2026, 12, 21, 5, 52, 0)),
        ):
            post_ota_report.append(_win_stats(lbl, a_pt, b_pt))

    rolling_120s_report = evaluate_120s_rolling(vib1s, mean1m_esp_cont, params)

    out = []
    out.append("=== Washermonitor Real-History Replay Summary (Non-Secret Aggregates) ===")
    out.append(f"Configs verified: {CONFIG_PATH.relative_to(REPO_ROOT)}, {HA_PACKAGE_PATH.relative_to(REPO_ROOT)}")
    out.append(
        f"  ESP YAML: 1s={params['vib_1s_interval']}, 1m_mean={params['vib_1m_interval']}, "
        f"window={params['window_size']}, send_every={params['send_every']}, "
        f"start_score={int(params['start_target'])}s (enter>={params['start_enter']:.2f}, hold>={params['start_hold']:.2f}, dip>={params['start_dip']:.2f}, cooldown={int(params['cooldown_s'])}s), "
        f"continue{'>' if params['continue_strict'] else '>='}{params['continue_thresh']:.2f}, off<{params['off_thresh']:.2f}, "
        f"delayed_on={int(params['on_delay_s'])}s, delayed_off={int(params['off_delay_s'])}s"
    )
    out.append(
        f"  HA YAML:  min_run_guard>={int(ha_params['min_run_s'])}s (note: includes ESP {int(params['off_delay_s'])}s delayed_off in normal mode), "
        f"finish_offset=-{int(ha_params['finish_offset_s'])}s"
    )
    out.append(
        f"Trace span (1m_mean): {fmt_ts(mean1m[0][0])} .. {fmt_ts(mean1m[-1][0])} "
        f"({(mean1m[-1][0] - mean1m[0][0]) / 86400:.2f} days, {len(mean1m)} samples)"
    )
    out.append("")
    out.append("--- Emitted Sample Cadence & Gap/Unavailable Audit ---")
    out.append(
        f"sensor.washing_machine_vibration: {cad_1s['count']} rows, "
        f"dt~1s ({cad_1s['exact_rounded_pct']:.3f}% rounded 1s, median={cad_1s['median_dt']:.3f}s), "
        f"top_dt={cad_1s['top_dt_rounded']}, non_numeric={len(vib1s_non)}, gaps(>3s)={len(cad_1s['gaps'])}"
    )
    out.append(
        f"sensor.washermonitor_washing_machine_vibration_1m_mean: {cad_1m['count']} rows, "
        f"dt~{params['send_every']}s ({cad_1m['exact_rounded_pct']:.3f}% rounded {params['send_every']}s, "
        f"median={cad_1m['median_dt']:.3f}s), top_dt={cad_1m['top_dt_rounded']}, "
        f"non_numeric={len(mean1m_non)}, gaps(>{params['send_every']*1.5:.1f}s)={len(cad_1m['gaps'])}"
    )
    for ts, st in mean1m_non:
        out.append(f"  unavailable/non-numeric sample: {fmt_ts(ts)} -> {st!r}")
    for ts_r, disp in ha_restart_transients:
        out.append(
            f"  HA-only restart transient annotated (ESP stayed running continuously): {fmt_ts(ts_r)} "
            f"(resumed {disp!r} immediately on HA reconnect)"
        )
    for a, b, dt in cad_1m["gaps"]:
        out.append(f"  1m_mean gap: {fmt_ts(a)} -> {fmt_ts(b)} (dt={dt:.2f}s)")
    out.append(
        f"Window cross-check (trailing {params['window_size']}x1s vs 1m_mean, n={win_chk['checked']}): "
        f"median_diff={win_chk['median_abs_diff']:.5f}g, p95={win_chk['p95_abs_diff']:.5f}g, max={win_chk['max_abs_diff']:.5f}g"
    )
    out.append("")
    out.append(f"--- Pre-Load Baseline & Non-Load Spikes ({fmt_ts(mean1m[0][0])} .. 2026-12-20 17:37 PT) ---")
    for day in sorted(daily):
        vals = sorted(daily[day])
        n = len(vals)
        med = vals[n // 2]
        p90 = vals[int(0.90 * (n - 1))]
        mx = vals[-1]
        out.append(f"  {day}: n={n:5d} median={med:.4f}g p90={p90:.4f}g max={mx:.4f}g")
    out.append(
        f"  Non-load samples >= 0.135g: {len(spikes)} samples "
        f"(max={max(v for _, v in spikes):.4f}g at {fmt_ts(max(spikes, key=lambda x: x[1])[0])})"
    )
    out.append(
        f"  False starts across {fmt_ts(mean1m[0][0])} .. Dec 20 17:37 PT: "
        f"PR9={len(pre_pr9['events'])}, PR16_300s={len(pre_pr16['events'])}, CurrentYAML_{int(params['start_target'])}s={len(pre_curr['events'])}"
    )
    out.extend(post_ota_report)
    out.extend(rolling_120s_report)
    out.append("")
    out.append("--- Observed Live HA Entities ---")
    for ts, st in by_ent["binary_sensor.washing_machine_running"]:
        out.append(f"  binary_sensor.washing_machine_running: {fmt_ts(ts)} -> {st}")
    for eid in ("input_boolean.needs_dryer", "input_datetime.washer_finished_at", "number.washermonitor_washer_post_finish_lcd_hours"):
        for ts, st in by_ent.get(eid, []):
            out.append(f"  {eid}: {fmt_ts(ts)} -> {st}")
    disp = by_ent["sensor.washermonitor_washer_display_state"]
    if disp:
        out.append(f"  sensor.washermonitor_washer_display_state: {len(disp)} transitions, latest={fmt_ts(disp[-1][0])} -> {disp[-1][1]}")
    out.append("")
    out.append("--- Detector Comparison (Historical PR #9 & PR #16 vs Current YAML) ---")
    comparisons = [
        ("1) Old PR #9 (raw HA trace; m>0.25 start, DelayedOn 600s -> DelayedOff 600s, live HA guard was 1200s)", pr9_raw, 1200.0, 600.0),
        ("2) Prior PR #16 (continuous ESP across HA restart; start_score 300s, DelayedOn 0s -> DelayedOff 600s, HA guard 1200s)", pr16, 1200.0, 600.0),
        (
            f"3) Current YAML (continuous ESP across HA restart; start_score {int(params['start_target'])}s, "
            f"enter>={params['start_enter']:.2f}/hold>={params['start_hold']:.2f}/dip>={params['start_dip']:.2f}, "
            f"DelayedOn {int(params['on_delay_s'])}s -> DelayedOff {int(params['off_delay_s'])}s, "
            f"continue{'>' if params['continue_strict'] else '>='}{params['continue_thresh']:.2f}/off<{params['off_thresh']:.2f}, "
            f"HA guard {int(ha_params['min_run_s'])}s)",
            curr,
            ha_params["min_run_s"],
            ha_params["finish_offset_s"],
        ),
        (
            "4) Current ESP + 900s HA guard comparison (continuous ESP across HA restart; explicit 900s check)",
            curr,
            900.0,
            ha_params["finish_offset_s"],
        ),
        (
            f"5) Current YAML (naive raw-recorder mode where 03:06:22Z HA restart unavailable resets ESP, HA guard {int(ha_params['min_run_s'])}s)",
            curr_raw,
            ha_params["min_run_s"],
            ha_params["finish_offset_s"],
        ),
    ]
    for label, res, guard_s, offset_s in comparisons:
        out.append(label)
        for kind, ts, reason in res["events"]:
            out.append(f"  {kind:3s} {fmt_ts(ts)} ({reason})")
        lines, _ = summarize_ha_finish(res, min_run_s=guard_s, finish_offset_s=offset_s)
        out.extend(lines)
    out.append("")
    out.append("--- False-Start Ground-Truth Limits & Privacy ---")
    out.append(
        "  - Ground-truth limits: HA recorder retention covers ~10.1 days (2026-12-11 onward), "
        "binary_sensor.washing_machine_running history starts 2026-12-19 12:40 PT, and no per-axis raw acceleration "
        "exists in HA recorder (raw_accel_* are internal: true). Do not overfit unconfirmed idle/dryer window labels "
        "or claim universal zero false positives beyond the observed empirical trace."
    )
    out.append(
        f"  - Guard/off-delay caveat: HA washer_finished guard is {int(ha_params['min_run_s'])}s total ON duration, "
        f"which includes ESPHome's {int(params['off_delay_s'])}s delayed_off in normal mode; "
        f"anything shorter than {int(ha_params['min_run_s'] - params['off_delay_s'])}s of active washing after latch is blocked by HA."
    )
    out.append("  - Privacy: Raw trace resides only in gitignored .washer-private/; no secrets or unrelated entities are stored.")
    return "\n".join(out) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay washermonitor detectors on exported HA recorder trace.")
    parser.add_argument("--input", type=pathlib.Path, default=DEFAULT_TRACE, help="Path to exported CSV or CSV.GZ")
    parser.add_argument("--output", type=pathlib.Path, default=None, help="Optional path to save non-secret summary")
    args = parser.parse_args()

    if not args.input.exists():
        print(f"Missing private trace: {args.input}", file=sys.stderr)
        sys.exit(1)

    report = build_report(args.input)
    sys.stdout.write(report)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
