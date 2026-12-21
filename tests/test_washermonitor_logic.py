"""Unit, C++ parity, and synthetic replay tests for washermonitor.yaml and washer.yaml.

All waveforms in WasherStartSyntheticTests and WasherCppParityTests are constructed/synthetic curves.
Real Home Assistant recorder replay lives in docs/washer/replay_recorder.py.

Run with PyYAML and Jinja2 installed: python -m unittest discover -s tests -v
"""
from datetime import datetime, timedelta, timezone
import json
import math
import pathlib
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

import yaml
from jinja2.nativetypes import NativeEnvironment

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from docs.washer.replay_recorder import (  # noqa: E402
    _EspYamlLoader,
    identify_ha_restart_transients,
    load_ha_params,
    load_yaml_params,
    simulate_detector as _replay_sim,
)

CONFIG_PATH = REPO_ROOT / 'kubernetes/apps/home/esphome/config/washermonitor.yaml'
HA_PACKAGE_PATH = REPO_ROOT / 'kubernetes/apps/home/home-assistant/app/packages/washer.yaml'
REAL_FIXTURES_PATH = REPO_ROOT / 'tests/fixtures/washer_real_derived_cycles.json'


def _simulate_esphome_detector(
    points_5s,
    *,
    pr9=False,
    yaml_params=None,
    test_schedule=None,
):
    """Mirror ESPHome TemplateBinarySensor + DelayedOn -> DelayedOff filter pipeline.

    Uses the actual parsed parameters from washermonitor.yaml when pr9=False.
    Supports NaN samples (None or float('nan')) and optional test_schedule (dict t -> bool).
    """
    params = yaml_params if yaml_params is not None else load_yaml_params(CONFIG_PATH)
    running = False
    start_score = 0.0
    test_mode = False
    test_used = False
    f1_dedup = None
    f2_dedup = None
    on_due = None
    off_due = None
    events = []

    def f2_in(ts, val):
        nonlocal f2_dedup, off_due, running, start_score, test_used
        if f2_dedup is val:
            return
        f2_dedup = val
        if not val:
            delay = params['test_off_delay_s'] if test_used else params['off_delay_s']
            off_due = ts + delay
        else:
            off_due = None
            if not running:
                running = True
                start_score = 0.0
                events.append(('ON', ts))

    def f1_in(ts, val):
        nonlocal f1_dedup, on_due
        if f1_dedup is val:
            return
        f1_dedup = val
        delay = 600.0 if pr9 else (params['test_on_delay_s'] if test_mode else params['on_delay_s'])
        if delay > 0.0:
            if val:
                on_due = ts + delay
            else:
                on_due = None
                f2_in(ts, False)
        else:
            on_due = None
            f2_in(ts, val)

    def advance_timers(until_ts):
        nonlocal on_due, off_due, running, start_score, test_used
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
                    test_used = False
                    events.append(('OFF', t))
            else:
                t = next_on
                on_due = None
                f2_in(t, True)

    for t, m in points_5s:
        advance_timers(t)
        if test_schedule and t in test_schedule:
            new_tm = test_schedule[t]
            if new_tm and not test_mode:
                test_used = True
                start_score = 0.0
            elif (not new_tm) and test_mode:
                if not running:
                    test_used = False
            test_mode = new_tm

        is_nan = m is None or (isinstance(m, float) and math.isnan(m))
        if test_mode or running or is_nan:
            start_score = 0.0
        elif not pr9:
            if m >= params['start_enter'] or (start_score > 0.0 and m >= params['start_hold']):
                start_score = min(params['start_target'], start_score + params['start_step_up'])
            elif start_score > 0.0 and m >= params['start_dip']:
                start_score = max(0.0, start_score - params['start_step_dip'])
            else:
                start_score = max(0.0, start_score - params['start_step_down'])

        if test_mode:
            out = True
        elif is_nan:
            out = None
        elif not running:
            out = (m > 0.25) if pr9 else (start_score >= params['start_target'])
        else:
            if (m > params['continue_thresh']) if (pr9 or params['continue_strict']) else (m >= params['continue_thresh']):
                out = True
            elif m < params['off_thresh']:
                out = False
            else:
                out = None

        if out is not None:
            f1_in(t, out)

    return events, {'start_score': start_score, 'test_used': test_used, 'running': running}


def simulate_pr9(points_5s):
    """PR #9 detector: m > 0.25 start (DelayedOn 600s before DelayedOff 600s), continue > 0.25, off < 0.20."""
    events, _ = _simulate_esphome_detector(points_5s, pr9=True)
    return events


def simulate_tuned(points_5s, test_mode=False):
    """Simulate actual washermonitor.yaml parameters extracted from YAML."""
    sched = {points_5s[0][0]: True} if (test_mode and points_5s) else None
    events, _ = _simulate_esphome_detector(points_5s, pr9=False, test_schedule=sched)
    return events


def simulate_ha_cycle(points_5s, *, test_mode=False, initial_needs_dryer=False):
    """Run ESPHome detector + actual HA washer_finished Jinja condition/actions end-to-end."""
    events = simulate_tuned(points_5s, test_mode=test_mode)
    pkg = yaml.safe_load(HA_PACKAGE_PATH.read_text(encoding='utf-8'))
    autos = {a['id']: a for a in pkg['automation']}
    wf = autos['washer_finished']
    guard_tpl = next(c['value_template'] for c in wf['conditions'] if 'value_template' in c)
    set_dt = next(a for a in wf['actions'] if a.get('action') == 'input_datetime.set_datetime')
    ts_tpl = set_dt['data']['timestamp']
    env = NativeEnvironment()

    base = datetime(2026, 12, 20, 18, 0, 0, tzinfo=timezone.utc)
    needs_dryer = initial_needs_dryer
    finished_at = None
    on_ts = None
    ha_transitions = []
    for kind, t in events:
        if kind == 'ON' and on_ts is None:
            on_ts = t
        elif kind == 'OFF' and on_ts is not None:
            now_dt = base + timedelta(seconds=t)
            from_dt = base + timedelta(seconds=on_ts)
            trig = SimpleNamespace(from_state=SimpleNamespace(last_changed=from_dt))
            guard_ok = bool(env.from_string(guard_tpl).render(now=lambda d=now_dt: d, trigger=trig))
            if (not needs_dryer) and guard_ok:
                needs_dryer = True
                finished_at = int(env.from_string(ts_tpl).render(now=lambda d=now_dt: d))
                ha_transitions.append(('NEEDS_DRYER_ON', on_ts, t, t - on_ts, finished_at - int(base.timestamp())))
            else:
                ha_transitions.append(('BLOCKED', on_ts, t, t - on_ts, None))
            on_ts = None
    return {
        'esp_events': events,
        'needs_dryer': needs_dryer,
        'finished_at_rel': (finished_at - int(base.timestamp())) if finished_at is not None else None,
        'ha_transitions': ha_transitions,
    }


def simulate_esp_pipeline(raw_xyz, baseline_noise=0.0):
    """Mirror washermonitor.yaml EMA low-pass (alpha=0.01, send_every=30) + 60s sliding mean."""
    lp = list(raw_xyz[0])
    lp_pub = list(lp)
    win = []
    out = []
    for t, raw in enumerate(raw_xyz):
        for i in range(3):
            lp[i] = 0.01 * raw[i] + 0.99 * lp[i]
        if (t + 1) % 30 == 0:
            lp_pub = list(lp)
        dx, dy, dz = raw[0] - lp_pub[0], raw[1] - lp_pub[1], raw[2] - lp_pub[2]
        vib = math.sqrt(dx * dx + dy * dy + dz * dz) + baseline_noise
        win.append(vib)
        if len(win) > 60:
            win.pop(0)
        if (t + 1) % 5 == 0:
            out.append((t, sum(win) / len(win)))
    return out


def parse_finished_timestamp(ts_str):
    """Mirror washermonitor.yaml full-string finite float parse (> 1e9)."""
    if not ts_str or ts_str in ("unknown", "unavailable"):
        return None
    if 'x' in ts_str or 'X' in ts_str:
        return None
    stripped = ts_str.strip()
    if not stripped:
        return None
    try:
        parsed = float(stripped)
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed <= 1e9:
        return None
    return parsed


def fmt_elapsed(seconds):
    s = max(0, int(seconds))
    if s >= 3600:
        return f"{s // 3600}h {(s % 3600) // 60:02d}m"
    return f"{s // 60}m"


def evaluate_ui(
    *,
    running=False,
    needs_dryer_known=True,
    needs_dryer=False,
    now_valid=True,
    now_ts=1_797_820_000,
    finished_ts_str="",
    post_finish_hours=12.0,
    washing_since=0,
    wake_until_ms=0,
    millis_ms=100_000,
):
    """Mirror washermonitor.yaml update_ui priority, DONE window, and brightness rules."""
    fin = parse_finished_timestamp(finished_ts_str)
    has_fin = fin is not None

    st = 0
    el = ""
    if running:
        st = 1
        if now_valid and washing_since <= 0:
            washing_since = now_ts
        if now_valid and washing_since > 0:
            wash_el = float(now_ts) - float(washing_since)
            if -60.0 <= wash_el < 2147483647.0:
                el = fmt_elapsed(int(wash_el))
    elif needs_dryer_known and needs_dryer:
        st = 2
        if now_valid and has_fin:
            age_d = float(now_ts) - fin
            if -60.0 <= age_d < 2147483647.0:
                el = fmt_elapsed(int(age_d))
    elif needs_dryer_known and (not needs_dryer) and now_valid and has_fin:
        if washing_since <= 0 or fin >= float(washing_since):
            hours = 12.0 if (post_finish_hours is None or not math.isfinite(post_finish_hours)) else post_finish_hours
            limit_s = round(hours * 3600.0) if hours > 0.0 else 0
            age_d = float(now_ts) - fin
            if limit_s > 0 and -60.0 <= age_d < float(limit_s):
                st = 3
                el = fmt_elapsed(int(age_d))

    names = ("IDLE", "WASHING", "NEEDS DRYER", "DONE")
    desc = names[st] + (f" {el}" if el else "")
    woke = (wake_until_ms - millis_ms) > 0
    brightness = 0.0
    if st in (1, 2) or woke:
        brightness = 1.0
    elif st == 3:
        brightness = 0.4
    return {"ui_state": st, "elapsed": el, "desc": desc, "brightness": brightness, "washing_since": washing_since}


class WasherMonitorConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw_text = CONFIG_PATH.read_text()
        cls.cfg = yaml.load(cls.raw_text, Loader=_EspYamlLoader)
        cls.esp_params = load_yaml_params(CONFIG_PATH)
        cls.ha_params = load_ha_params(HA_PACKAGE_PATH)

    def test_required_entities_and_hardware_preserved(self):
        # Display hardware: ST7735S 80x160 + AXP192
        disp = self.cfg['display'][0]
        self.assertEqual(disp['platform'], 'st7735')
        self.assertEqual(disp['device_width'], 80)
        self.assertEqual(disp['device_height'], 160)
        axp = next(s for s in self.cfg['sensor'] if s.get('platform') == 'axp192')
        self.assertEqual(axp['id'], 'axp')
        self.assertEqual(axp['model'], 'M5STICKC')

        # Revised YAML parameters match expected 2-min start / 10-min off / 300s HA guard
        self.assertEqual(self.esp_params['start_target'], 120.0)
        self.assertEqual(self.esp_params['on_delay_s'], 0.0)
        self.assertEqual(self.esp_params['off_delay_s'], 600.0)
        self.assertEqual(self.esp_params['continue_thresh'], 0.25)
        self.assertEqual(self.esp_params['off_thresh'], 0.20)
        self.assertEqual(self.ha_params['min_run_s'], 300.0)
        self.assertEqual(self.ha_params['finish_offset_s'], 600.0)

        # Binary sensors: running ID, button A clear (start_score updated on 5s 1m-mean sensor)
        vib_1m = next(s for s in self.cfg['sensor'] if s.get('id') == 'washing_machine_vibration_1m')
        self.assertIn('on_value', vib_1m)
        bs_by_id = {b['id']: b for b in self.cfg['binary_sensor']}
        running = bs_by_id['washing_machine_running']
        self.assertEqual(running['name'], 'Washing Machine Running')
        self.assertNotIn('update_interval', running)
        self.assertIn('if (m > 0.25f) return true;', running['lambda'])
        self.assertIn('if (m < 0.20f) return false;', running['lambda'])
        self.assertIn('id(start_score) >= 120.0f', running['lambda'])
        btn_a = bs_by_id['button_a']
        self.assertEqual(btn_a['pin']['number'], 'GPIO37')
        self.assertIn({'script.execute': 'clear_needs_dryer'}, btn_a['on_press'])

        # Test mode resets test_used if turned off before latching
        sw_by_id = {s['id']: s for s in self.cfg['switch']}
        test_sw = sw_by_id['washer_test_mode']
        self.assertIn('turn_off_action', test_sw)
        self.assertIn('test_used', test_sw['turn_off_action'][0]['lambda'])

        # Full timestamp parse & finite hours checks present in update_ui C++ lambda
        scripts_by_id = {s['id']: s for s in self.cfg['script']}
        ui_lambda = scripts_by_id['update_ui']['then'][0]['lambda']
        self.assertIn("*end == '\\0'", ui_lambda)
        self.assertIn('std::isspace', ui_lambda)
        self.assertIn('std::isfinite(id(washer_post_finish_hours).state)', ui_lambda)

        # Configurable post-finish LCD hours number entity (persisted, default 12h)
        nums = {n['id']: n for n in self.cfg['number']}
        hours = nums['washer_post_finish_hours']
        self.assertEqual(hours['platform'], 'template')
        self.assertEqual(hours['unit_of_measurement'], 'h')
        self.assertEqual(hours['initial_value'], 12)
        self.assertTrue(hours['restore_value'])
        self.assertTrue(hours['optimistic'])
        self.assertEqual(hours['min_value'], 0)
        self.assertGreaterEqual(hours['max_value'], 24)

        # No Flux envsubst ${...} placeholders in ConfigMap YAML
        self.assertNotIn('${', self.raw_text)


class WasherStartSyntheticTests(unittest.TestCase):
    """Synthetic waveform tests for 2-min start_score, pause bridging, HA 900s guard, and rejections."""

    def test_synthetic_normal_15_pause_5_10_cycle_and_needs_dryer_end_to_end(self):
        # SYNTHETIC NORMAL load: 2m idle (0.10g), 15m busy (0.85g), 5m brief pause (0.18g), 10m busy (0.95g), 15m idle
        pts = [(t, 0.10) for t in range(0, 120, 5)]
        pts += [(t, 0.85) for t in range(120, 1020, 5)]
        pts += [(t, 0.18) for t in range(1020, 1320, 5)]
        pts += [(t, 0.95) for t in range(1320, 1920, 5)]
        pts += [(t, 0.10) for t in range(1920, 2900, 5)]

        res = simulate_ha_cycle(pts)
        # Latches quickly in 2m (t=235s, 115s after busy starts at t=120s), bridges 5m pause, single clean cycle!
        self.assertEqual([e[0] for e in res['esp_events']], ['ON', 'OFF'])
        self.assertLessEqual(res['esp_events'][0][1] - 120, 120)
        # Off at 1920 + 600 = 2520s; total ON = 2285s >= 900s -> needs_dryer ON, finished_at = 1920s
        self.assertTrue(res['needs_dryer'])
        self.assertEqual(res['finished_at_rel'], 1920)
        self.assertEqual(len(res['ha_transitions']), 1)
        self.assertEqual(res['ha_transitions'][0][0], 'NEEDS_DRYER_ON')
        self.assertGreaterEqual(res['ha_transitions'][0][3], 900)

    def test_synthetic_normal_with_fill_soak_and_8m_pause_bridged(self):
        # SYNTHETIC: 1m idle, 2m fill (0.19g), 13m busy (0.80g), 8m pause (0.12g), 10m spin (1.05g), 15m idle
        pts = [(t, 0.10) for t in range(0, 60, 5)]
        pts += [(t, 0.19) for t in range(60, 180, 5)]
        pts += [(t, 0.80) for t in range(180, 960, 5)]
        pts += [(t, 0.12) for t in range(960, 1440, 5)]
        pts += [(t, 1.05) for t in range(1440, 2040, 5)]
        pts += [(t, 0.10) for t in range(2040, 3000, 5)]

        res = simulate_ha_cycle(pts)
        self.assertEqual([e[0] for e in res['esp_events']], ['ON', 'OFF'])
        self.assertLessEqual(res['esp_events'][0][1] - 60, 120)
        self.assertTrue(res['needs_dryer'])
        self.assertEqual(res['finished_at_rel'], 2040)

    def test_synthetic_10_to_15m_phases_pass_revised_ha_guard(self):
        # SYNTHETIC: 10m busy phase and 15m busy phase (each preceded by 1m idle)
        for busy_min in (10, 12, 15):
            with self.subTest(busy_min=busy_min):
                end_busy = 60 + busy_min * 60
                pts = [(t, 0.10) for t in range(0, 60, 5)]
                pts += [(t, 0.70) for t in range(60, end_busy, 5)]
                pts += [(t, 0.10) for t in range(end_busy, end_busy + 900, 5)]
                res = simulate_ha_cycle(pts)
                self.assertEqual([e[0] for e in res['esp_events']], ['ON', 'OFF'])
                self.assertTrue(res['needs_dryer'])
                self.assertEqual(res['finished_at_rel'], end_busy)

        # Even 5m fill (0.185g) + 7m agitation (0.70g) = 12m total passes cleanly (while PR9 missed completely)
        pts_light = [(t, 0.10) for t in range(0, 60, 5)]
        pts_light += [(t, 0.185) for t in range(60, 360, 5)]
        pts_light += [(t, 0.70) for t in range(360, 780, 5)]
        pts_light += [(t, 0.10) for t in range(780, 1700, 5)]
        self.assertEqual(simulate_pr9(pts_light), [])
        res_light = simulate_ha_cycle(pts_light)
        self.assertEqual([e[0] for e in res_light['esp_events']], ['ON', 'OFF'])
        self.assertTrue(res_light['needs_dryer'])

    def test_synthetic_300s_ha_guard_boundary_and_off_delay_caveat(self):
        # With 600s normal delayed_off included in total ON duration, any normal ESPHome latch
        # runs >= 600s >= 300s and passes the HA guard (even a brief 2m10s vibration -> 610s ON).
        pts_short_latch = [(t, 0.10) for t in range(0, 60, 5)]
        pts_short_latch += [(t, 0.70) for t in range(60, 190, 5)]  # latch @ 175s, drop @ 190s -> OFF @ 790s (615s ON)
        pts_short_latch += [(t, 0.10) for t in range(190, 1000, 5)]
        res_short = simulate_ha_cycle(pts_short_latch)
        self.assertEqual([e[0] for e in res_short['esp_events']], ['ON', 'OFF'])
        self.assertGreaterEqual(res_short['esp_events'][1][1] - res_short['esp_events'][0][1], 600)
        self.assertTrue(res_short['needs_dryer'])

        # Exact 300s HA Jinja guard boundary still blocks < 300s (e.g. test-mode 20s off-delay or early drop)
        pkg = yaml.safe_load(HA_PACKAGE_PATH.read_text(encoding='utf-8'))
        wf = next(a for a in pkg['automation'] if a['id'] == 'washer_finished')
        guard_tpl = next(c['value_template'] for c in wf['conditions'] if 'value_template' in c)
        env = NativeEnvironment()
        now = datetime(2026, 12, 21, 0, 0, 0, tzinfo=timezone.utc)
        for dur_s, expected in ((299, False), (300, True), (600, True)):
            trig = SimpleNamespace(from_state=SimpleNamespace(last_changed=now - timedelta(seconds=dur_s)))
            self.assertEqual(bool(env.from_string(guard_tpl).render(now=lambda d=now: d, trigger=trig)), expected)

    def test_synthetic_dec20_shaped_load_curve_old_vs_new(self):
        # SYNTHETIC 5s curve shaped like observed Dec 20 load:
        # 5m idle (0.10g), 6m40s fill/soak (0.27g -> 0.164..0.20g), 18m agitation (1.10g),
        # 5m pause (0.185g), 10m agitation/spin (0.90g), then idle.
        pts = []
        t = 0
        for _ in range(60):
            pts.append((t, 0.10)); t += 5
        for m in [0.22, 0.25, 0.27, 0.26, 0.19, 0.18, 0.185, 0.192, 0.188, 0.178, 0.195, 0.185]:
            pts.append((t, m)); t += 5
        for i in range(68):
            m = 0.164 if i % 15 in (7, 8) else 0.182
            pts.append((t, m)); t += 5
        for _ in range(216):
            pts.append((t, 1.10)); t += 5
        for _ in range(60):
            pts.append((t, 0.185)); t += 5
        for _ in range(120):
            pts.append((t, 0.90)); t += 5
        for _ in range(180):
            pts.append((t, 0.10)); t += 5

        old_ev = simulate_pr9(pts)
        res = simulate_ha_cycle(pts)
        new_ev = res['esp_events']
        self.assertEqual([e[0] for e in old_ev], ['ON', 'OFF', 'ON', 'OFF'])
        self.assertEqual([e[0] for e in new_ev], ['ON', 'OFF'])
        # Latches in ~2m (<= 120s after fill begins at t=300)
        self.assertLessEqual(new_ev[0][1] - 300, 120)
        self.assertAlmostEqual(old_ev[-1][1], new_ev[1][1], delta=5)
        self.assertTrue(res['needs_dryer'])

    def test_synthetic_brief_dip_tolerance_does_not_reset_start_progress(self):
        # SYNTHETIC: 5m fill/soak (0.185g) with a 15s dip to 0.145g, then 10m agitation (0.65g)
        pts = [(t, 0.10) for t in range(0, 60, 5)]
        for t in range(60, 360, 5):
            m = 0.145 if 110 <= t < 125 else 0.185
            pts.append((t, m))
        pts += [(t, 0.65) for t in range(360, 960, 5)]
        pts += [(t, 0.10) for t in range(960, 1800, 5)]
        res = simulate_ha_cycle(pts)
        self.assertEqual([e[0] for e in res['esp_events']], ['ON', 'OFF'])
        self.assertLess(res['esp_events'][0][1], 240)
        self.assertTrue(res['needs_dryer'])

    def test_synthetic_quick_handling_bumps_tilt_and_baseline_drift_rejected(self):
        # 1. Quick 5s 2.0g bump on 0.11g baseline -> rejected by ESP start_score (<120s)
        bump_pts = simulate_esp_pipeline(
            [(0, 0, 1.0)] * 120 + [(0, 0, 3.0)] * 5 + [(0, 0, 1.0)] * 400,
            baseline_noise=0.11,
        )
        self.assertEqual(simulate_tuned(bump_pts), [])

        # 2. Gentle 15s stick handling on 0.10g baseline -> rejected by ESP start_score (<120s)
        gentle_pts = simulate_esp_pipeline(
            [(0, 0, 1.0)] * 120 + [(0.5, 0.3, 1.3)] * 15 + [(0, 0, 1.0)] * 400,
            baseline_noise=0.10,
        )
        self.assertEqual(simulate_tuned(gentle_pts), [])

        # 3. Drifted idle baseline (0.145g) + repeated 30s bumps to 0.19g every 5 min -> rejected by ESP
        drift_pts = [(t, 0.19 if (t % 300) < 30 else 0.145) for t in range(0, 7200, 5)]
        self.assertEqual(simulate_tuned(drift_pts), [])

        # 4. Prolonged 20s 2g pickup and 30-degree permanent tilt (EMA decay):
        # These latch on ESPHome (~635-690s ON). With HA guard lowered to >= 300s (which includes
        # ESPHome's 600s delayed_off), any normal-mode ESPHome latch passes HA; false-positive
        # prevention for shorter/weaker disturbances rests on ESPHome's start_score latch.
        pickup_pts = simulate_esp_pipeline(
            [(0, 0, 1.0)] * 120 + [(0.8, 0.6, 1.8)] * 20 + [(0, 0, 1.0)] * 1200,
            baseline_noise=0.10,
        )
        res_pickup = simulate_ha_cycle(pickup_pts)
        self.assertEqual([e[0] for e in res_pickup['esp_events']], ['ON', 'OFF'])
        self.assertLess(res_pickup['esp_events'][1][1] - res_pickup['esp_events'][0][1], 900)
        self.assertTrue(res_pickup['needs_dryer'])

        tilt_pts = simulate_esp_pipeline(
            [(0, 0, 1.0)] * 120 + [(0.8, 0.6, 1.8)] * 10 + [(0.5, 0.0, 0.866)] * 1200,
            baseline_noise=0.10,
        )
        res_tilt = simulate_ha_cycle(tilt_pts)
        self.assertEqual([e[0] for e in res_tilt['esp_events']], ['ON', 'OFF'])
        self.assertLess(res_tilt['esp_events'][1][1] - res_tilt['esp_events'][0][1], 900)
        self.assertTrue(res_tilt['needs_dryer'])

        # 5. Brief 3-min burst/drain test -> total ON 665s >= 300s HA guard -> needs_dryer turns ON
        burst_pts = [(t, 0.10) for t in range(0, 60, 5)]
        burst_pts += [(t, 0.60) for t in range(60, 240, 5)]
        burst_pts += [(t, 0.10) for t in range(240, 1200, 5)]
        res_burst = simulate_ha_cycle(burst_pts)
        self.assertEqual([e[0] for e in res_burst['esp_events']], ['ON', 'OFF'])
        self.assertEqual(res_burst['esp_events'][1][1] - res_burst['esp_events'][0][1], 665)
        self.assertTrue(res_burst['needs_dryer'])

    def test_synthetic_post_ota_0155g_idle_dryer_not_detected_under_300s_guard(self):
        # SYNTHETIC idle/dryer waveform matching observed post-OTA 03:49-04:11 UTC elevated window
        # (0.126g median, 0.1551g peak on 0.105g daytime baseline — idle/dryer noise after Load 2
        # finished at ~03:25 UTC): never reaches 0.16g/0.18g, so start_score remains 0.0.
        pts = [(t, 0.105) for t in range(0, 300, 5)]
        pts += [(t, 0.1551 if 360 <= t < 390 else (0.1461 if 720 <= t < 810 else 0.1264)) for t in range(300, 1620, 5)]
        pts += [(t, 0.105) for t in range(1620, 2400, 5)]
        res = simulate_ha_cycle(pts)
        self.assertEqual(res['esp_events'], [])
        self.assertFalse(res['needs_dryer'])

    def test_synthetic_nan_resets_start_score_and_short_test_mode_clears_test_used(self):
        # NaN sample mid-accumulation resets start_score so start does not prematurely latch
        pts_nan = [(t, 0.19) for t in range(0, 110, 5)] + [(110, float('nan'))] + [(t, 0.19) for t in range(115, 220, 5)]
        ev, _ = _simulate_esphome_detector(pts_nan)
        self.assertEqual(ev, [])

        pts_nan2 = [(t, 0.19) for t in range(0, 110, 5)] + [(110, float('nan'))] + [(t, 0.19) for t in range(115, 400, 5)]
        ev2, _ = _simulate_esphome_detector(pts_nan2)
        self.assertEqual(ev2[0][0], 'ON')
        self.assertGreaterEqual(ev2[0][1], 230)

        # Short test_mode (<30s) turned off before latching clears test_used and start_score
        pts_tm = [(t, 0.10) for t in range(0, 120, 5)]
        ev_tm, st_tm = _simulate_esphome_detector(pts_tm, test_schedule={10: True, 25: False})
        self.assertEqual(ev_tm, [])
        self.assertFalse(st_tm['test_used'])
        self.assertEqual(st_tm['start_score'], 0.0)


@unittest.skipUnless(shutil.which('g++'), 'g++ not available')
class WasherCppParityTests(unittest.TestCase):
    """Compile and run the actual C++ lambdas extracted from washermonitor.yaml against Python parity."""

    @classmethod
    def setUpClass(cls):
        cls.cfg = yaml.load(CONFIG_PATH.read_text(encoding='utf-8'), Loader=_EspYamlLoader)
        vib_1m = next(s for s in cls.cfg['sensor'] if s.get('id') == 'washing_machine_vibration_1m')
        running = next(b for b in cls.cfg['binary_sensor'] if b.get('id') == 'washing_machine_running')
        on_value_cpp = vib_1m['on_value'][0]['lambda']
        running_cpp = running['lambda']
        delayed_on_cpp = next(f['delayed_on'] for f in running['filters'] if 'delayed_on' in f)
        delayed_off_cpp = next(f['delayed_off'] for f in running['filters'] if 'delayed_off' in f)
        on_press_cpp = running['on_press'][0]['lambda']
        on_release_cpp = running['on_release'][0]['lambda']

        cls.tmpdir = tempfile.TemporaryDirectory()
        cpp_path = pathlib.Path(cls.tmpdir.name) / 'harness.cpp'
        bin_path = pathlib.Path(cls.tmpdir.name) / 'harness'

        cpp_source = f"""
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <optional>
#include <sstream>
#include <string>

struct TimeObj {{
  bool valid = true;
  long timestamp = 1797800000;
  bool is_valid() const {{ return valid; }}
}};
struct HaTime {{
  TimeObj now() const {{ return TimeObj{{}}; }}
}} g_ha_time;

struct FloatState {{ float state = NAN; }};
struct BoolState {{
  bool state = false;
  bool has_st = true;
  bool has_state() const {{ return has_st; }}
}};

FloatState g_vib_1m;
BoolState g_running;
BoolState g_test_mode;
float g_start_score = 0.0f;
bool g_test_used = false;
uint32_t g_wake_until = 0;
long g_washing_since = 0;
uint32_t g_millis = 0;

uint32_t millis() {{ return g_millis; }}

#define id(x) _id_##x()
inline FloatState& _id_washing_machine_vibration_1m() {{ return g_vib_1m; }}
inline BoolState& _id_washing_machine_running() {{ return g_running; }}
inline BoolState& _id_washer_test_mode() {{ return g_test_mode; }}
inline float& _id_start_score() {{ return g_start_score; }}
inline bool& _id_test_used() {{ return g_test_used; }}
inline uint32_t& _id_wake_until() {{ return g_wake_until; }}
inline long& _id_washing_since() {{ return g_washing_since; }}
inline HaTime& _id_ha_time() {{ return g_ha_time; }}

void run_on_value(float x) {{
{on_value_cpp}
}}

std::optional<bool> run_running_lambda() {{
{running_cpp}
}}

uint32_t run_delayed_on() {{
{delayed_on_cpp}
}}

uint32_t run_delayed_off() {{
{delayed_off_cpp}
}}

void run_on_press() {{
{on_press_cpp}
}}

void run_on_release() {{
{on_release_cpp}
}}

int main() {{
  g_running.has_st = false;
  if (run_delayed_off() != 0) return 2;
  g_running.has_st = true;

  bool has_f1 = false, f1_dedup = false;
  bool has_f2 = false, f2_dedup = false;
  bool has_on_due = false;
  double on_due = 0.0;
  bool has_off_due = false;
  double off_due = 0.0;

  auto f2_in = [&](double ts, bool val) {{
    if (has_f2 && f2_dedup == val) return;
    has_f2 = true;
    f2_dedup = val;
    if (!val) {{
      off_due = ts + (double)run_delayed_off() / 1000.0;
      has_off_due = true;
    }} else {{
      has_off_due = false;
      if (!g_running.state) {{
        g_running.state = true;
        run_on_press();
        std::printf("ON %.0f\\n", ts);
      }}
    }}
  }};

  auto f1_in = [&](double ts, bool val) {{
    if (has_f1 && f1_dedup == val) return;
    has_f1 = true;
    f1_dedup = val;
    uint32_t d_on = run_delayed_on();
    if (d_on > 0) {{
      if (val) {{
        on_due = ts + (double)d_on / 1000.0;
        has_on_due = true;
      }} else {{
        has_on_due = false;
        f2_in(ts, false);
      }}
    }} else {{
      has_on_due = false;
      f2_in(ts, val);
    }}
  }};

  auto advance_timers = [&](double until_ts) {{
    while (true) {{
      bool on_r = has_on_due && on_due <= until_ts;
      bool off_r = has_off_due && off_due <= until_ts;
      if (!on_r && !off_r) break;
      if (off_r && (!on_r || off_due <= on_due)) {{
        double t = off_due;
        has_off_due = false;
        if (g_running.state) {{
          g_running.state = false;
          run_on_release();
          std::printf("OFF %.0f\\n", t);
        }}
      }} else {{
        double t = on_due;
        has_on_due = false;
        f2_in(t, true);
      }}
    }}
  }};

  std::string line;
  while (std::getline(std::cin, line)) {{
    if (line.empty()) continue;
    std::istringstream iss(line);
    double ts;
    std::string val_s;
    int tm_flag = -1;
    if (!(iss >> ts >> val_s)) continue;
    iss >> tm_flag;
    g_millis = (uint32_t)(ts * 1000.0);
    advance_timers(ts);
    if (tm_flag == 1 && !g_test_mode.state) {{
      g_test_used = true;
      g_start_score = 0.0f;
      g_test_mode.state = true;
    }} else if (tm_flag == 0 && g_test_mode.state) {{
      g_test_mode.state = false;
      if (!g_running.state) g_test_used = false;
    }}
    float m = (val_s == "nan") ? NAN : std::strtof(val_s.c_str(), nullptr);
    g_vib_1m.state = m;
    run_on_value(m);
    auto out = run_running_lambda();
    if (out.has_value()) f1_in(ts, *out);
  }}
  return 0;
}}
"""
        cpp_path.write_text(cpp_source, encoding='utf-8')
        subprocess.run(['g++', '-std=c++17', '-O2', str(cpp_path), '-o', str(bin_path)], check=True)
        cls.bin_path = str(bin_path)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def _run_cpp(self, points_5s, test_schedule=None):
        lines = []
        for t, m in points_5s:
            val_s = 'nan' if (m is None or (isinstance(m, float) and math.isnan(m))) else f'{m:.6f}'
            if test_schedule and t in test_schedule:
                lines.append(f'{t} {val_s} {1 if test_schedule[t] else 0}')
            else:
                lines.append(f'{t} {val_s}')
        res = subprocess.run([self.bin_path], input='\n'.join(lines) + '\n', text=True, capture_output=True, check=True)
        out = []
        for ln in res.stdout.strip().splitlines():
            kind, ts_s = ln.split()
            out.append((kind, int(ts_s)))
        return out

    def test_cpp_matches_python_across_all_synthetic_profiles(self):
        profiles = {
            'normal_15_5_10': (
                [(t, 0.10) for t in range(0, 120, 5)]
                + [(t, 0.85) for t in range(120, 1020, 5)]
                + [(t, 0.18) for t in range(1020, 1320, 5)]
                + [(t, 0.95) for t in range(1320, 1920, 5)]
                + [(t, 0.10) for t in range(1920, 2900, 5)],
                None,
            ),
            'short_10m_phase': (
                [(t, 0.10) for t in range(0, 60, 5)]
                + [(t, 0.70) for t in range(60, 660, 5)]
                + [(t, 0.10) for t in range(660, 1600, 5)],
                None,
            ),
            '5s_2g_bump': (
                simulate_esp_pipeline([(0, 0, 1.0)] * 120 + [(0, 0, 3.0)] * 5 + [(0, 0, 1.0)] * 400, baseline_noise=0.11),
                None,
            ),
            '20s_pickup': (
                simulate_esp_pipeline([(0, 0, 1.0)] * 120 + [(0.8, 0.6, 1.8)] * 20 + [(0, 0, 1.0)] * 1200, baseline_noise=0.10),
                None,
            ),
            'nan_reset': (
                [(t, 0.19) for t in range(0, 110, 5)] + [(110, float('nan'))] + [(t, 0.19) for t in range(115, 400, 5)] + [(t, 0.10) for t in range(400, 1200, 5)],
                None,
            ),
            'test_mode_latch_and_20s_off': (
                [(t, 0.10) for t in range(0, 200, 5)],
                {10: True, 50: False},
            ),
        }
        fixtures = json.loads(REAL_FIXTURES_PATH.read_text(encoding='utf-8'))
        for key in (
            'load1_normal',
            'load2_delicates_continuous',
            'elevated_idle_or_dryer_pre_ota',
            'elevated_idle_or_dryer_post_ota',
            'real_bump_132g_idle',
        ):
            profiles[f'real_{key}'] = ([(int(t), float(v)) for t, v in fixtures[key]['points_5s']], None)
        for name, (pts, sched) in profiles.items():
            with self.subTest(profile=name):
                cpp_ev = self._run_cpp(pts, test_schedule=sched)
                py_ev, _ = _simulate_esphome_detector(pts, test_schedule=sched)
                self.assertEqual(cpp_ev, py_ev)
                # Also verify replay_recorder.simulate_detector matches when test_schedule is None
                if sched is None:
                    params = load_yaml_params(CONFIG_PATH)
                    rep_res = _replay_sim(
                        [(float(t), None if (m is None or math.isnan(m)) else float(m)) for t, m in pts],
                        mode='tuned',
                        start_enter=params['start_enter'],
                        start_hold=params['start_hold'],
                        start_dip=params['start_dip'],
                        start_target=params['start_target'],
                        start_step_up=params['start_step_up'],
                        start_step_dip=params['start_step_dip'],
                        start_step_down=params['start_step_down'],
                        cont_thresh=params['continue_thresh'],
                        off_thresh=params['off_thresh'],
                        cont_strict=params['continue_strict'],
                        on_delay_s=params['on_delay_s'],
                        off_delay_s=params['off_delay_s'],
                        send_every_s=float(params['send_every']),
                    )
                    self.assertEqual([(k, int(ts)) for k, ts, _ in rep_res['events']], cpp_ev)


class WasherLcdStateTests(unittest.TestCase):
    FIN = 1_797_800_000

    def test_washing_and_needs_dryer_full_brightness_and_priority(self):
        res = evaluate_ui(
            running=True,
            needs_dryer=True,
            now_ts=self.FIN + 3600,
            finished_ts_str=str(self.FIN),
            washing_since=self.FIN + 3000,
        )
        self.assertEqual(res['ui_state'], 1)
        self.assertEqual(res['desc'], 'WASHING 10m')
        self.assertEqual(res['brightness'], 1.0)

        res = evaluate_ui(
            running=False,
            needs_dryer=True,
            now_ts=self.FIN + 3900,
            finished_ts_str=str(self.FIN),
        )
        self.assertEqual(res['ui_state'], 2)
        self.assertEqual(res['desc'], 'NEEDS DRYER 1h 05m')
        self.assertEqual(res['brightness'], 1.0)

    def test_cleared_needs_dryer_dims_to_40_pct_until_configured_hours(self):
        res = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 900,
            finished_ts_str=str(self.FIN),
            wake_until_ms=0,
            millis_ms=100_000,
        )
        self.assertEqual(res['ui_state'], 3)
        self.assertEqual(res['desc'], 'DONE 15m')
        self.assertEqual(res['brightness'], 0.4)

        res = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 12 * 3600 - 1,
            finished_ts_str=str(self.FIN),
        )
        self.assertEqual(res['ui_state'], 3)
        self.assertEqual(res['desc'], 'DONE 11h 59m')
        self.assertEqual(res['brightness'], 0.4)

        res = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 12 * 3600,
            finished_ts_str=str(self.FIN),
        )
        self.assertEqual(res['ui_state'], 0)
        self.assertEqual(res['desc'], 'IDLE')
        self.assertEqual(res['brightness'], 0.0)

    def test_configurable_hours_boundaries_and_zero_disable(self):
        res = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 60,
            finished_ts_str=str(self.FIN),
            post_finish_hours=0.0,
        )
        self.assertEqual(res['ui_state'], 0)
        self.assertEqual(res['brightness'], 0.0)

        res_on = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 1740,
            finished_ts_str=str(self.FIN),
            post_finish_hours=0.5,
        )
        self.assertEqual(res_on['ui_state'], 3)
        self.assertEqual(res_on['desc'], 'DONE 29m')
        self.assertEqual(res_on['brightness'], 0.4)

        res_off = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 1800,
            finished_ts_str=str(self.FIN),
            post_finish_hours=0.5,
        )
        self.assertEqual(res_off['ui_state'], 0)
        self.assertEqual(res_off['brightness'], 0.0)

        res_24 = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 15 * 3600,
            finished_ts_str=str(self.FIN),
            post_finish_hours=24.0,
        )
        self.assertEqual(res_24['ui_state'], 3)
        self.assertEqual(res_24['desc'], 'DONE 15h 00m')
        self.assertEqual(res_24['brightness'], 0.4)

        for bad_h in (float('nan'), float('inf'), float('-inf')):
            res_bad_h = evaluate_ui(
                needs_dryer=False,
                now_ts=self.FIN + 3600,
                finished_ts_str=str(self.FIN),
                post_finish_hours=bad_h,
            )
            self.assertEqual(res_bad_h['ui_state'], 3)

    def test_timestamp_full_parse_and_invalid_time_edges(self):
        for good_ts, expected_desc in (
            (str(self.FIN), 'DONE 2m'),
            (f' {self.FIN}.0 ', 'DONE 2m'),
            (f'{self.FIN}.75\n', 'DONE 1m'),
        ):
            with self.subTest(good_ts=good_ts):
                res = evaluate_ui(needs_dryer=False, now_ts=self.FIN + 120, finished_ts_str=good_ts)
                self.assertEqual(res['ui_state'], 3)
                self.assertEqual(res['desc'], expected_desc)

        for bad_ts in (
            '',
            '   ',
            'unknown',
            'unavailable',
            'not-a-number',
            f'{self.FIN}abc',
            f'{self.FIN} 123',
            f'{self.FIN}.5xyz',
            '0x1.ac0000p30',
            'nan',
            'inf',
            '1e400',
            '12345',
            str(self.FIN + 5000),
            '99999999999',
        ):
            with self.subTest(bad_ts=bad_ts):
                res = evaluate_ui(needs_dryer=False, now_ts=self.FIN + 60, finished_ts_str=bad_ts)
                self.assertEqual(res['ui_state'], 0)
                self.assertEqual(res['brightness'], 0.0)

        self.assertEqual(
            evaluate_ui(needs_dryer=False, now_valid=False, finished_ts_str=str(self.FIN))['ui_state'],
            0,
        )
        nd = evaluate_ui(needs_dryer=True, now_valid=False, finished_ts_str=str(self.FIN))
        self.assertEqual((nd['ui_state'], nd['desc'], nd['brightness']), (2, 'NEEDS DRYER', 1.0))

        boot = evaluate_ui(
            needs_dryer_known=False,
            now_ts=self.FIN + 60,
            finished_ts_str=str(self.FIN),
            wake_until_ms=20_000,
            millis_ms=5_000,
        )
        self.assertEqual((boot['ui_state'], boot['brightness']), (0, 1.0))

        res_sub = evaluate_ui(
            running=False,
            needs_dryer=False,
            now_ts=self.FIN + 7200,
            finished_ts_str=str(self.FIN),
            washing_since=self.FIN + 3600,
        )
        self.assertEqual(res_sub['ui_state'], 0)

        woke_done = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 3600,
            finished_ts_str=str(self.FIN),
            wake_until_ms=115_000,
            millis_ms=105_000,
        )
        self.assertEqual((woke_done['ui_state'], woke_done['brightness']), (3, 1.0))


class WasherToolingSanitizationTests(unittest.TestCase):
    def test_live_ha_state_sanitizer_strips_unlisted_entities_and_redacts_tokens(self):
        from docs.washer.check_live_ha_states import sanitize_output

        raw = {
            'mode': 'rest',
            'entities': {
                'input_boolean.needs_dryer': {
                    'source': 'rest',
                    'state': 'off',
                    'last_changed': '2026-12-21T02:00:00Z',
                    'last_updated': '2026-12-21T02:00:00Z',
                    'attributes': {
                        'friendly_name': 'Needs Dryer Bearer secret_tok_123',
                        'access_token': 'should_be_stripped',
                        'entity_picture': '/local/secret?token=abc',
                    },
                },
                'sensor.unrelated_secret_entity': {
                    'source': 'rest',
                    'state': 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig',
                },
                'binary_sensor.washing_machine_running': {
                    'source': 'rest',
                    'error': 'HTTP 401 eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig',
                },
            },
        }
        clean = sanitize_output(raw)
        self.assertNotIn('sensor.unrelated_secret_entity', clean['entities'])
        nd = clean['entities']['input_boolean.needs_dryer']
        self.assertEqual(nd['state'], 'off')
        self.assertEqual(nd['attributes'], {'friendly_name': 'Needs Dryer [REDACTED]'})
        self.assertNotIn('access_token', nd['attributes'])
        self.assertNotIn('entity_picture', nd['attributes'])
        self.assertEqual(clean['entities']['binary_sensor.washing_machine_running']['error'], 'HTTP 401 [REDACTED]')


class WasherRealDerivedRegressionTests(unittest.TestCase):
    """Regression tests on non-secret real-derived Load 1, Load 2 delicates, idle/dryer, and 1.32g bump curves."""

    @classmethod
    def setUpClass(cls):
        cls.fixtures = json.loads(REAL_FIXTURES_PATH.read_text(encoding='utf-8'))

    def test_real_derived_load1_normal_and_load2_delicates_pass_300s_and_900s(self):
        for key, min_dur in (('load1_normal', 3000), ('load2_delicates_continuous', 2900)):
            with self.subTest(cycle=key):
                pts = [(int(t), float(v)) for t, v in self.fixtures[key]['points_5s']]
                pr9_ev = simulate_pr9(pts)
                self.assertEqual([e[0] for e in pr9_ev], ['ON', 'OFF', 'ON', 'OFF'])

                res = simulate_ha_cycle(pts)
                self.assertEqual([e[0] for e in res['esp_events']], ['ON', 'OFF'])
                dur = res['esp_events'][1][1] - res['esp_events'][0][1]
                self.assertGreaterEqual(dur, min_dur)
                self.assertGreaterEqual(dur, 900)
                self.assertTrue(res['needs_dryer'])

    def test_real_derived_elevated_idle_dryer_and_132g_bump_rejected(self):
        for key in ('elevated_idle_or_dryer_pre_ota', 'elevated_idle_or_dryer_post_ota', 'real_bump_132g_idle'):
            with self.subTest(window=key):
                pts = [(int(t), float(v)) for t, v in self.fixtures[key]['points_5s']]
                res = simulate_ha_cycle(pts)
                self.assertEqual(res['esp_events'], [])
                self.assertFalse(res['needs_dryer'])

    def test_identify_ha_restart_transients_preserves_esp_continuity(self):
        mean1m = [(100.0, 0.68), (125.0, None), (125.5, 0.60), (200.0, None), (208.0, None), (235.0, 0.11)]
        running = [
            (90.0, 'on'),
            (125.0, 'unavailable'),
            (125.2, 'on'),
            (200.0, 'unavailable'),
            (208.0, 'unknown'),
            (235.0, 'off'),
        ]
        display = [
            (60.0, 'WASHING 5m'),
            (125.0, 'unavailable'),
            (125.2, 'WASHING 6m'),
            (200.0, 'unavailable'),
            (208.0, 'IDLE'),
        ]
        filtered, annotated = identify_ha_restart_transients(mean1m, running, display)
        self.assertEqual(annotated, [(125.0, 'WASHING 6m')])
        self.assertEqual(filtered, [(100.0, 0.68), (125.5, 0.60), (200.0, None), (208.0, None), (235.0, 0.11)])


if __name__ == '__main__':
    unittest.main()
