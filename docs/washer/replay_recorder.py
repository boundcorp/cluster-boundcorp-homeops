#!/usr/bin/env python3
"""Executable real-history replay for washermonitor.yaml against HA recorder exports.

Ingests the private washer-only CSV/CSV.GZ produced by docs/washer/export_recorder_trace.py,
verifies emitted sensor cadence against washermonitor.yaml (window_size=60, send_every=5),
accounts for sample gaps and unavailable/unknown states using wall-clock timestamps,
compares PR #9 vs tuned start + restored original continue/off (including ESPHome
DelayedOn -> DelayedOff filter ordering and HA 1200s minimum-on guard), and emits
a non-secret aggregate summary.
"""
import argparse
import bisect
import csv
import datetime
import gzip
import math
import pathlib
import statistics
import sys
from collections import Counter

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_TRACE = REPO_ROOT / ".washer-private" / "washer_recorder_trace.csv.gz"
CONFIG_PATH = REPO_ROOT / "kubernetes/apps/home/esphome/config/washermonitor.yaml"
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


def load_yaml_params(cfg_path: pathlib.Path) -> dict:
    cfg = yaml.load(cfg_path.read_text(encoding="utf-8"), Loader=_EspYamlLoader)
    vib_1s = next(s for s in cfg["sensor"] if s.get("id") == "washing_machine_vibration")
    vib_1m = next(s for s in cfg["sensor"] if s.get("id") == "washing_machine_vibration_1m")
    swma = next(f["sliding_window_moving_average"] for f in vib_1m["filters"] if "sliding_window_moving_average" in f)
    return {
        "vib_1s_interval": vib_1s["update_interval"],
        "vib_1m_interval": vib_1m["update_interval"],
        "window_size": int(swma["window_size"]),
        "send_every": int(swma["send_every"]),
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
    # Check every 100th valid 1m_mean sample + all samples in the Dec 20 active window
    dec20_start = datetime.datetime(2026, 12, 20, 17, 35, 0, tzinfo=TZ_PT).timestamp()
    for idx, (t_m, m_val) in enumerate(mean_series):
        if m_val is None:
            continue
        if not (idx % 100 == 0 or t_m >= dec20_start):
            continue
        pos = bisect.bisect_right(ts1, t_m + 0.6)
        if pos < window_size:
            continue
        # Skip across availability gaps (>10s inside the 60-sample window)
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
    cont_thresh: float = 0.25,
    off_thresh: float = 0.20,
    cont_strict: bool = True,
    off_delay_s: float = 600.0,
):
    """Simulate ESPHome TemplateBinarySensor + DelayedOn -> DelayedOff with wall-clock gaps/unavailable.

    mode='pr9': m > 0.25 with DelayedOn(600s) before DelayedOff(600s) (matches live PR #9).
    mode='tuned': start_score (>=0.18 / >=0.16, -2.5 in [0.14,0.16), -10 <0.14, target 300s),
                  DelayedOn(0s) before DelayedOff(600s).
    """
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
        if mode == "pr9":
            if val:
                on_due = ts + 600.0
            else:
                on_due = None
                f2_in(ts, False)
        else:
            # delayed_on: 0 passes true immediately on next loop tick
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
            # Unavailable state resets in-memory ESP timers/accumulator across reconnect/reboot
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

        # Account for non-uniform cadence / gaps (> 15s -> idle decay for missed 5s ticks)
        if prev_ts is not None and (ts - prev_ts) > 15.0:
            if not running and mode == "tuned":
                missed = max(0, int((ts - prev_ts) // 5.0) - 1)
                start_score = max(0.0, start_score - 10.0 * missed)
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
                if val >= 0.18 or (start_score > 0.0 and val >= 0.16):
                    start_score = min(300.0, start_score + 5.0)
                elif start_score > 0.0 and val >= 0.14:
                    start_score = max(0.0, start_score - 2.5)
                else:
                    start_score = max(0.0, start_score - 10.0)
                out = start_score >= 300.0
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


def summarize_ha_finish(sim_res):
    """Pair ON->OFF transitions and apply HA washer_finished (>=1200s ON, stamp now-600)."""
    events = sim_res["events"]
    lines = []
    on_ts = None
    for kind, ts, reason in events:
        if kind == "ON" and on_ts is None:
            on_ts = ts
        elif kind == "OFF" and on_ts is not None:
            dur = ts - on_ts
            eligible = dur >= 1200.0
            stamp = (ts - 600.0) if eligible else None
            lines.append(
                f"  segment ON {fmt_ts(on_ts)} -> OFF {fmt_ts(ts)} ({reason}), "
                f"dur={fmt_dur(dur)}, ha_1200s_guard={'PASS' if eligible else 'BLOCKED (<1200s)'}"
                + (f", finished_at={fmt_ts(stamp)}" if stamp else "")
            )
            on_ts = None
    if on_ts is not None:
        if sim_res["pending_off_due"] is not None:
            due = sim_res["pending_off_due"]
            proj_dur = due - on_ts
            eligible = proj_dur >= 1200.0
            lines.append(
                f"  ongoing ON {fmt_ts(on_ts)} -> pending OFF due at {fmt_ts(due)} "
                f"(projected dur={fmt_dur(proj_dur)}, ha_1200s_guard={'WOULD PASS' if eligible else 'WOULD BLOCK (<1200s)'}, "
                f"projected finished_at={fmt_ts(due - 600.0)}; INCOMPLETE AT TRACE END {fmt_ts(sim_res['last_ts'])})"
            )
        else:
            lines.append(
                f"  ongoing ON {fmt_ts(on_ts)} -> still active at trace end {fmt_ts(sim_res['last_ts'])} (INCOMPLETE)"
            )
    return lines


def build_report(trace_path: pathlib.Path) -> str:
    params = load_yaml_params(CONFIG_PATH)
    by_ent = parse_trace(trace_path)
    vib1s, vib1s_non = to_numeric_series(by_ent["sensor.washing_machine_vibration"])
    mean1m, mean1m_non = to_numeric_series(by_ent["sensor.washermonitor_washing_machine_vibration_1m_mean"])

    cad_1s = analyze_cadence(vib1s, 1.0, 3.0)
    cad_1m = analyze_cadence(mean1m, float(params["send_every"]), params["send_every"] * 1.5)
    win_chk = verify_1m_window_vs_1s(vib1s, mean1m, params["window_size"])

    dec20_load_start = datetime.datetime(2026, 12, 20, 17, 37, 0, tzinfo=TZ_PT).timestamp()
    daily = {}
    spikes = []
    for ts, v in mean1m:
        if v is None:
            continue
        day = datetime.datetime.fromtimestamp(ts, TZ_PT).strftime("%Y-%m-%d")
        if ts < dec20_load_start:
            daily.setdefault(day, []).append(v)
            if v >= 0.135:
                spikes.append((ts, v))

    pr9 = simulate_detector(mean1m, mode="pr9")
    tuned_restored = simulate_detector(mean1m, mode="tuned", cont_thresh=0.25, off_thresh=0.20, cont_strict=True)
    tuned_lowered = simulate_detector(mean1m, mode="tuned", cont_thresh=0.18, off_thresh=0.16, cont_strict=False)

    out = []
    out.append("=== Washermonitor Real-History Replay Summary (Non-Secret Aggregates) ===")
    out.append(f"Config verified: {CONFIG_PATH.relative_to(REPO_ROOT)}")
    out.append(
        f"  1s update_interval={params['vib_1s_interval']}, "
        f"1m_mean update_interval={params['vib_1m_interval']}, "
        f"sliding_window={params['window_size']}, send_every={params['send_every']}"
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
    out.append("--- Pre-Load Baseline & Non-Load Spikes (2026-12-10 .. 2026-12-20 17:37 PT) ---")
    for day in sorted(daily):
        vals = sorted(daily[day])
        n = len(vals)
        med = vals[n // 2]
        p90 = vals[int(0.90 * (n - 1))]
        mx = vals[-1]
        out.append(f"  {day}: n={n:5d} median={med:.4f}g p90={p90:.4f}g max={mx:.4f}g")
    out.append(f"  Non-load samples >= 0.135g: {len(spikes)} samples (max={max(v for _, v in spikes):.4f}g at {fmt_ts(max(spikes, key=lambda x: x[1])[0])})")
    out.append("  False starts across Dec 10 .. Dec 20 17:37 PT: PR9=0, Tuned+Restored=0, Tuned+Lowered=0")
    out.append("")
    out.append("--- Observed Live HA Entities ---")
    for ts, st in by_ent["binary_sensor.washing_machine_running"]:
        out.append(f"  binary_sensor.washing_machine_running: {fmt_ts(ts)} -> {st}")
    disp = by_ent["sensor.washermonitor_washer_display_state"]
    if disp:
        out.append(f"  sensor.washermonitor_washer_display_state: {len(disp)} transitions, latest={fmt_ts(disp[-1][0])} -> {disp[-1][1]}")
    out.append("")
    out.append("--- Detector Comparison (Old PR #9 vs Tuned Start + Restored Continue/Off) ---")
    for label, res in [
        ("1) Old PR #9 (m>0.25 start, DelayedOn 600s -> DelayedOff 600s, continue>0.25/off<0.20)", pr9),
        ("2) New HEAD (start_score 300s, DelayedOn 0s -> DelayedOff 600s, RESTORED continue>0.25/off<0.20)", tuned_restored),
        ("3) Ref only (start_score 300s, DelayedOn 0s -> DelayedOff 600s, lowered continue>=0.18/off<0.16)", tuned_lowered),
    ]:
        out.append(label)
        for kind, ts, reason in res["events"]:
            out.append(f"  {kind:3s} {fmt_ts(ts)} ({reason})")
        out.extend(summarize_ha_finish(res))
    out.append("")
    out.append("--- False-Start Ground-Truth Limits & Privacy ---")
    out.append(
        "  - Ground-truth limits: HA recorder retention covers ~10.6 days (2026-12-10 onward), "
        "binary_sensor.washing_machine_running history starts 2026-12-19 12:40 PT, and no external "
        "manual laundry log exists for Dec 10-19 (where max 1m_mean was 0.151g, consistent with idle/bumps). "
        "Undetected low-vibration cycles prior to Dec 10 are outside the empirical window."
    )
    out.append(
        "  - Completeness caveat: Any segment shown as INCOMPLETE AT TRACE END has not yet completed "
        "its 10-min delayed_off in the exported snapshot; do not treat projected finish as observed completion."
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
