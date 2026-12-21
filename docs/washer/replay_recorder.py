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
    start_enter: float = 0.18,
    start_hold: float = 0.16,
    start_dip: float = 0.14,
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

    cad_1s = analyze_cadence(vib1s, 1.0, 3.0)
    cad_1m = analyze_cadence(mean1m, float(params["send_every"]), params["send_every"] * 1.5)
    win_chk = verify_1m_window_vs_1s(vib1s, mean1m, params["window_size"])

    dec20_load_start = datetime.datetime(2026, 12, 20, 17, 37, 0, tzinfo=TZ_PT).timestamp()
    pre_load_mean = [(ts, v) for ts, v in mean1m if ts < dec20_load_start]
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

    pr9 = simulate_detector(mean1m, mode="pr9")
    pr16 = _run_from_params(mean1m, target_override=300.0)
    curr = _run_from_params(mean1m)

    curr_lines, curr_segs = summarize_ha_finish(
        curr, min_run_s=ha_params["min_run_s"], finish_offset_s=ha_params["finish_offset_s"]
    )
    dec20_load1_end = datetime.datetime(2026, 12, 20, 18, 40, 0, tzinfo=TZ_PT).timestamp()
    load1_segs = [s for s in curr_segs if s["on"] < dec20_load1_end]
    if len(load1_segs) != 1 or not load1_segs[0]["eligible"]:
        raise AssertionError(f"Expected 1 clean eligible Dec 20 Load 1 cycle under current YAML, got: {load1_segs}")

    ota_ts = datetime.datetime(2026, 12, 21, 3, 48, 42, tzinfo=datetime.timezone.utc).timestamp()
    has_post_ota = bool(mean1m) and mean1m[-1][0] >= ota_ts
    post_ota_report = []
    if has_post_ota:
        post_mean_raw = [(ts, v) for ts, v in mean1m if ts >= ota_ts]
        post_mean_vals = [v for _, v in post_mean_raw if v is not None]
        post_vib1s_vals = [(ts, v) for ts, v in vib1s if ts >= ota_ts and v is not None]
        post_curr = _run_from_params(post_mean_raw)
        if post_curr["events"] or post_curr["running_at_end"]:
            raise AssertionError(f"Expected 0 post-OTA detections under current YAML, got: {post_curr}")

        # Trace exact start_score peak post-OTA
        score = 0.0
        max_score = 0.0
        for _, v in post_mean_raw:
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

        post_cad_1m = analyze_cadence(post_mean_raw, float(params["send_every"]), params["send_every"] * 1.5)
        post_non_num = [(ts, v) for ts, v in post_mean_raw if v is None]
        sorted_pm = sorted(post_mean_vals)
        peak_ts, peak_val = max(((ts, v) for ts, v in post_mean_raw if v is not None), key=lambda x: x[1])

        post_ota_report.append("")
        post_ota_report.append(
            f"--- Post-OTA Overnight Audit ({fmt_ts(ota_ts)} .. {fmt_ts(mean1m[-1][0])}) ---"
        )
        post_ota_report.append(
            f"Post-OTA 1m_mean: {len(post_mean_raw)} rows ({len(post_mean_vals)} numeric, "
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
        for thr in (0.12, 0.13, 0.14, 0.15, 0.16, 0.18):
            cnt = sum(1 for v in post_mean_vals if v >= thr)
            thr_parts.append(f">={thr:.2f}g:{cnt*params['send_every']}s")
        post_ota_report.append("  Time above 1m_mean thresholds: " + ", ".join(thr_parts))
        post_ota_report.append(
            f"  Current YAML detector post-OTA: max_start_score={max_score:.1f}s/<{int(params['start_target'])}s, "
            f"latched_runs=0, ha_guard_triggered=0 (never latched ON, so HA {int(ha_params['min_run_s'])}s guard was never reached)"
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

        post_ota_report.append("  Overlapping elevated-amplitude & baseline windows (unconfirmed ground-truth labels):")
        for lbl, a_pt, b_pt in (
            ("Dec20_daytime_idle", (2026, 12, 20, 12, 0, 0), (2026, 12, 20, 15, 0, 0)),
            ("Gap_1_to_2", (2026, 12, 20, 18, 22, 0), (2026, 12, 20, 18, 43, 30)),
            ("Post_Load2_preOTA", (2026, 12, 20, 19, 27, 0), (2026, 12, 20, 19, 48, 30)),
            ("Post_OTA_Candidate_W1", (2026, 12, 20, 19, 49, 11), (2026, 12, 20, 20, 11, 21)),
            ("Post_OTA_Candidate_W2", (2026, 12, 20, 20, 11, 30), (2026, 12, 20, 20, 45, 0)),
            ("Post_OTA_W3", (2026, 12, 20, 20, 45, 0), (2026, 12, 20, 22, 45, 0)),
            ("Post_OTA_overnight", (2026, 12, 21, 0, 0, 0), (2026, 12, 21, 5, 52, 29)),
        ):
            post_ota_report.append(_win_stats(lbl, a_pt, b_pt))

    out = []
    out.append("=== Washermonitor Real-History Replay Summary (Non-Secret Aggregates) ===")
    out.append(f"Configs verified: {CONFIG_PATH.relative_to(REPO_ROOT)}, {HA_PACKAGE_PATH.relative_to(REPO_ROOT)}")
    out.append(
        f"  ESP YAML: 1s={params['vib_1s_interval']}, 1m_mean={params['vib_1m_interval']}, "
        f"window={params['window_size']}, send_every={params['send_every']}, "
        f"start_score={int(params['start_target'])}s (enter>={params['start_enter']:.2f}, hold>={params['start_hold']:.2f}, dip>={params['start_dip']:.2f}), "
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
    out.append("")
    out.append("--- Observed Live HA Entities ---")
    for ts, st in by_ent["binary_sensor.washing_machine_running"]:
        out.append(f"  binary_sensor.washing_machine_running: {fmt_ts(ts)} -> {st}")
    disp = by_ent["sensor.washermonitor_washer_display_state"]
    if disp:
        out.append(f"  sensor.washermonitor_washer_display_state: {len(disp)} transitions, latest={fmt_ts(disp[-1][0])} -> {disp[-1][1]}")
    out.append("")
    out.append("--- Detector Comparison (Historical PR #9 & PR #16 vs Actual Revised YAML) ---")
    comparisons = [
        ("1) Old PR #9 (m>0.25 start, DelayedOn 600s -> DelayedOff 600s, HA guard 1200s)", pr9, 1200.0, 600.0),
        ("2) Prior PR #16 (start_score 300s, DelayedOn 0s -> DelayedOff 600s, HA guard 1200s)", pr16, 1200.0, 600.0),
        (
            f"3) Current Revised YAML (start_score {int(params['start_target'])}s, "
            f"DelayedOn {int(params['on_delay_s'])}s -> DelayedOff {int(params['off_delay_s'])}s, "
            f"continue{'>' if params['continue_strict'] else '>='}{params['continue_thresh']:.2f}/off<{params['off_thresh']:.2f}, "
            f"HA guard {int(ha_params['min_run_s'])}s)",
            curr,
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
        "  - Ground-truth limits: HA recorder retention covers ~10.6 days (2026-12-10/11 onward), "
        "binary_sensor.washing_machine_running history starts 2026-12-19 12:40 PT, and no external "
        "manual laundry log or per-axis raw acceleration exists in HA recorder (raw_accel_* are internal: true). "
        "Post-OTA elevated windows (e.g. W1 19:49:11-20:11:21 PT, max 0.1551g) overlap in amplitude and 1s CV/kurtosis "
        "with pre-OTA Gap_1_to_2 (18:22-18:43:30 PT, max 0.1567g) and Post_Load2_preOTA (19:27-19:48:30 PT, max 0.1688g); "
        "do not assign delicates vs adjacent-dryer labels without user timing confirmation."
    )
    out.append(
        f"  - Guard/off-delay caveat: HA washer_finished guard is {int(ha_params['min_run_s'])}s total ON duration, "
        f"which includes ESPHome's {int(params['off_delay_s'])}s delayed_off in normal mode; any normal-mode ESP latch "
        "satisfies HA >= 300s, so false-positive gating rests on ESPHome's start_score latch."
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
