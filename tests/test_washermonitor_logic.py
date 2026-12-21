"""Unit and synthetic replay tests for washermonitor.yaml cycle detection and LCD state machine.

Note: All waveforms in WasherStartSyntheticTests are constructed/synthetic curves.
Real Home Assistant recorder replay lives in docs/washer/replay_recorder.py.

Run with PyYAML and Jinja2 installed: python -m unittest discover -s tests -v
"""
import math
import pathlib
import re
import unittest

import yaml

CONFIG_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / 'kubernetes/apps/home/esphome/config/washermonitor.yaml'
)


class _EspYamlLoader(yaml.SafeLoader):
    """SafeLoader that accepts ESPHome custom tags like !secret and !lambda."""


def _ignore_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return None


_EspYamlLoader.add_multi_constructor('!', _ignore_tag)


def _simulate_esphome_detector(
    points_5s,
    *,
    pr9=False,
    test_schedule=None,
    off_delay_s=600.0,
):
    """Mirror ESPHome TemplateBinarySensor + DelayedOn -> DelayedOff filter pipeline.

    Supports NaN samples (None or float('nan')) and optional test_schedule (dict t -> bool)
    to exercise washer_test_mode turn-on/turn-off and test_used reset behavior.
    """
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
            delay = 20.0 if test_used else off_delay_s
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
        if pr9 or test_mode:
            delay = 30.0 if test_mode else 600.0
            if val:
                on_due = ts + delay
            else:
                on_due = None
                f2_in(ts, False)
        else:
            if val:
                on_due = None
                f2_in(ts, True)
            else:
                on_due = None
                f2_in(ts, False)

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
        else:
            if not pr9:
                if m >= 0.18 or (start_score > 0.0 and m >= 0.16):
                    start_score = min(300.0, start_score + 5.0)
                elif start_score > 0.0 and m >= 0.14:
                    start_score = max(0.0, start_score - 2.5)
                else:
                    start_score = max(0.0, start_score - 10.0)

        if test_mode:
            out = True
        elif is_nan:
            out = None
        elif not running:
            out = (m > 0.25) if pr9 else (start_score >= 300.0)
        else:
            if m > 0.25:
                out = True
            elif m < 0.20:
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
    """Mirror washermonitor.yaml: dip-tolerant 300s start + restored continue > 0.25 / off < 0.20."""
    sched = {points_5s[0][0]: True} if (test_mode and points_5s) else None
    events, _ = _simulate_esphome_detector(points_5s, pr9=False, test_schedule=sched)
    return events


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

    def test_required_entities_and_hardware_preserved(self):
        # Display hardware: ST7735S 80x160 + AXP192
        disp = self.cfg['display'][0]
        self.assertEqual(disp['platform'], 'st7735')
        self.assertEqual(disp['device_width'], 80)
        self.assertEqual(disp['device_height'], 160)
        axp = next(s for s in self.cfg['sensor'] if s.get('platform') == 'axp192')
        self.assertEqual(axp['id'], 'axp')
        self.assertEqual(axp['model'], 'M5STICKC')

        # Binary sensors: running ID, button A clear (start_score updated on 5s 1m-mean sensor)
        vib_1m = next(s for s in self.cfg['sensor'] if s.get('id') == 'washing_machine_vibration_1m')
        self.assertIn('on_value', vib_1m)
        bs_by_id = {b['id']: b for b in self.cfg['binary_sensor']}
        running = bs_by_id['washing_machine_running']
        self.assertEqual(running['name'], 'Washing Machine Running')
        self.assertNotIn('update_interval', running)
        # Restored original continue (>0.25) / off (<0.20) hysteresis thresholds
        self.assertIn('if (m > 0.25f) return true;', running['lambda'])
        self.assertIn('if (m < 0.20f) return false;', running['lambda'])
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
    """Synthetic waveform tests for start_score, continue/off hysteresis, and edge guards."""

    def test_synthetic_dec20_shaped_load_curve_old_vs_new(self):
        # SYNTHETIC 5s curve shaped like observed Dec 20 load (real recorder replay is in replay_recorder.py):
        # 5m idle baseline (0.10g), 6m40s fill/soak (0.27g spike -> 0.164..0.20g),
        # 18m heavy agitation (1.10g), 5m pause (0.185g), 10m agitation/spin (0.90g), then idle.
        pts = []
        t = 0
        for _ in range(60):  # 5m idle
            pts.append((t, 0.10)); t += 5
        for m in [0.22, 0.25, 0.27, 0.26, 0.19, 0.18, 0.185, 0.192, 0.188, 0.178, 0.195, 0.185]:
            pts.append((t, m)); t += 5
        for i in range(68):  # remaining ~5m40s fill/soak oscillating 0.164..0.182
            m = 0.164 if i % 15 in (7, 8) else 0.182
            pts.append((t, m)); t += 5
        for _ in range(216):  # 18m agitation
            pts.append((t, 1.10)); t += 5
        for _ in range(60):  # 5m rinse/fill pause (< 0.20)
            pts.append((t, 0.185)); t += 5
        for _ in range(120):  # 10m second agitation + spin
            pts.append((t, 0.90)); t += 5
        for _ in range(180):  # 15m idle
            pts.append((t, 0.10)); t += 5

        old_ev = simulate_pr9(pts)
        new_ev = simulate_tuned(pts)
        # PR9 splits into two segments across the 5m pause because DelayedOn(600s) blocks DelayedOff reset!
        self.assertEqual([e[0] for e in old_ev], ['ON', 'OFF', 'ON', 'OFF'])
        # Tuned start + restored continue/off catches fill/soak and cancels DelayedOff when agitation resumes
        self.assertEqual([e[0] for e in new_ev], ['ON', 'OFF'])
        self.assertGreater(old_ev[0][1] - 300, 900)
        self.assertLessEqual(new_ev[0][1] - 300, 310)
        # Finish off-delay preserves identical final end-of-cycle timestamp (within 5s)
        self.assertAlmostEqual(old_ev[-1][1], new_ev[1][1], delta=5)

    def test_synthetic_lighter_fill_soak_and_short_agitation_caught_by_new_missed_by_old(self):
        # SYNTHETIC: 6m fill/soak (0.185g) + 9m agitation (0.70g) + 15m idle.
        # PR9 misses completely (agitation < 10m); new logic latches in 5m and stays ON >= 1200s.
        pts = [(t, 0.10) for t in range(0, 120, 5)]
        pts += [(t, 0.185) for t in range(120, 480, 5)]
        pts += [(t, 0.70) for t in range(480, 1020, 5)]
        pts += [(t, 0.10) for t in range(1020, 2000, 5)]

        self.assertEqual(simulate_pr9(pts), [])
        new_ev = simulate_tuned(pts)
        self.assertEqual([e[0] for e in new_ev], ['ON', 'OFF'])
        self.assertGreaterEqual(new_ev[1][1] - new_ev[0][1], 1200)

    def test_synthetic_brief_dip_tolerance_does_not_reset_start_progress(self):
        # SYNTHETIC: 6m fill/soak (0.185g) with 20s dips to 0.145g every 2 min, then 12m agitation (0.65g)
        pts = [(t, 0.10) for t in range(0, 60, 5)]
        for t in range(60, 480, 5):
            m = 0.145 if (t - 60) % 120 >= 100 else 0.185
            pts.append((t, m))
        pts += [(t, 0.65) for t in range(480, 1200, 5)]
        pts += [(t, 0.10) for t in range(1200, 2000, 5)]
        ev = simulate_tuned(pts)
        self.assertEqual([e[0] for e in ev], ['ON', 'OFF'])
        self.assertLess(ev[0][1], 480)

    def test_synthetic_quick_handling_bumps_tilt_and_baseline_drift_rejected(self):
        # SYNTHETIC: 1. Quick 2-sample 1.3g bump and 5s 2.0g bump on 0.11g baseline
        bump_pts = simulate_esp_pipeline(
            [(0, 0, 1.0)] * 120 + [(0, 0, 3.0)] * 5 + [(0, 0, 1.0)] * 400,
            baseline_noise=0.11,
        )
        self.assertEqual(simulate_tuned(bump_pts), [])

        # 2. Pickup for 20s and put back in original orientation
        pickup_pts = simulate_esp_pipeline(
            [(0, 0, 1.0)] * 120 + [(0.8, 0.6, 1.8)] * 20 + [(0, 0, 1.0)] * 400,
            baseline_noise=0.10,
        )
        self.assertEqual(simulate_tuned(pickup_pts), [])

        # 3. 30-degree permanent tilt EMA decay
        tilt_pts = simulate_esp_pipeline(
            [(0, 0, 1.0)] * 120 + [(0.8, 0.6, 1.8)] * 10 + [(0.5, 0.0, 0.866)] * 500,
            baseline_noise=0.10,
        )
        self.assertEqual(simulate_tuned(tilt_pts), [])

        # 4. Drifted idle baseline (0.145g) + repeated 30s bumps to 0.19g every 5 min
        drift_pts = [(t, 0.19 if (t % 300) < 30 else 0.145) for t in range(0, 7200, 5)]
        self.assertEqual(simulate_tuned(drift_pts), [])

    def test_synthetic_nan_resets_start_score_and_short_test_mode_clears_test_used(self):
        # NaN sample mid-accumulation resets start_score so start does not prematurely latch
        pts_nan = [(t, 0.19) for t in range(0, 290, 5)] + [(290, float('nan'))] + [(t, 0.19) for t in range(295, 500, 5)]
        ev, _ = _simulate_esphome_detector(pts_nan)
        self.assertEqual(ev, [])

        pts_nan2 = [(t, 0.19) for t in range(0, 290, 5)] + [(290, float('nan'))] + [(t, 0.19) for t in range(295, 700, 5)]
        ev2, _ = _simulate_esphome_detector(pts_nan2)
        self.assertEqual(ev2[0][0], 'ON')
        self.assertGreaterEqual(ev2[0][1], 590)

        # Short test_mode (<30s) turned off before latching clears test_used and start_score
        pts_tm = [(t, 0.10) for t in range(0, 120, 5)]
        ev_tm, st_tm = _simulate_esphome_detector(pts_tm, test_schedule={10: True, 25: False})
        self.assertEqual(ev_tm, [])
        self.assertFalse(st_tm['test_used'])
        self.assertEqual(st_tm['start_score'], 0.0)


class WasherLcdStateTests(unittest.TestCase):
    FIN = 1_797_800_000

    def test_washing_and_needs_dryer_full_brightness_and_priority(self):
        # WASHING overrides both NEEDS DRYER and DONE, at 100%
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

        # NEEDS DRYER is 100% with elapsed ago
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
        # Immediately after Button A clears needs_dryer (wake_until reset to 0)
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

        # 11h 59m 59s -> still DONE at 40%
        res = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 12 * 3600 - 1,
            finished_ts_str=str(self.FIN),
        )
        self.assertEqual(res['ui_state'], 3)
        self.assertEqual(res['desc'], 'DONE 11h 59m')
        self.assertEqual(res['brightness'], 0.4)

        # Exact boundary 12h 00m 00s -> IDLE at 0%
        res = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 12 * 3600,
            finished_ts_str=str(self.FIN),
        )
        self.assertEqual(res['ui_state'], 0)
        self.assertEqual(res['desc'], 'IDLE')
        self.assertEqual(res['brightness'], 0.0)

    def test_configurable_hours_boundaries_and_zero_disable(self):
        # 0 hours disables DONE state immediately
        res = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 60,
            finished_ts_str=str(self.FIN),
            post_finish_hours=0.0,
        )
        self.assertEqual(res['ui_state'], 0)
        self.assertEqual(res['brightness'], 0.0)

        # 0.5 hours (30 min) active at 29m, off at 30m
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

        # 24h keeps DONE active at 15h
        res_24 = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 15 * 3600,
            finished_ts_str=str(self.FIN),
            post_finish_hours=24.0,
        )
        self.assertEqual(res_24['ui_state'], 3)
        self.assertEqual(res_24['desc'], 'DONE 15h 00m')
        self.assertEqual(res_24['brightness'], 0.4)

        # NaN or Inf number state falls back to 12h default
        for bad_h in (float('nan'), float('inf'), float('-inf')):
            res_bad_h = evaluate_ui(
                needs_dryer=False,
                now_ts=self.FIN + 3600,
                finished_ts_str=str(self.FIN),
                post_finish_hours=bad_h,
            )
            self.assertEqual(res_bad_h['ui_state'], 3)

    def test_timestamp_full_parse_and_invalid_time_edges(self):
        # Valid timestamp with surrounding whitespace or decimal fraction parses cleanly
        for good_ts, expected_desc in (
            (str(self.FIN), 'DONE 2m'),
            (f' {self.FIN}.0 ', 'DONE 2m'),
            (f'{self.FIN}.75\n', 'DONE 1m'),
        ):
            with self.subTest(good_ts=good_ts):
                res = evaluate_ui(needs_dryer=False, now_ts=self.FIN + 120, finished_ts_str=good_ts)
                self.assertEqual(res['ui_state'], 3)
                self.assertEqual(res['desc'], expected_desc)

        # Trailing junk, hex floats, whitespace-only, non-finite, pre-2001, future >60s, and huge timestamps -> IDLE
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

        # Invalid ha_time -> IDLE (not DONE), NEEDS DRYER still 100% without elapsed
        self.assertEqual(
            evaluate_ui(needs_dryer=False, now_valid=False, finished_ts_str=str(self.FIN))['ui_state'],
            0,
        )
        nd = evaluate_ui(needs_dryer=True, now_valid=False, finished_ts_str=str(self.FIN))
        self.assertEqual((nd['ui_state'], nd['desc'], nd['brightness']), (2, 'NEEDS DRYER', 1.0))

        # Boot before HA reports needs_dryer -> IDLE (100% during boot wake_until)
        boot = evaluate_ui(
            needs_dryer_known=False,
            now_ts=self.FIN + 60,
            finished_ts_str=str(self.FIN),
            wake_until_ms=20_000,
            millis_ms=5_000,
        )
        self.assertEqual((boot['ui_state'], boot['brightness']), (0, 1.0))

        # Subsequent wash started after FIN suppresses stale DONE before HA updates finished_ts
        res_sub = evaluate_ui(
            running=False,
            needs_dryer=False,
            now_ts=self.FIN + 7200,
            finished_ts_str=str(self.FIN),
            washing_since=self.FIN + 3600,
        )
        self.assertEqual(res_sub['ui_state'], 0)

        # Button B wake raises DONE (0.4 -> 1.0) or IDLE (0.0 -> 1.0) for 15s
        woke_done = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 3600,
            finished_ts_str=str(self.FIN),
            wake_until_ms=115_000,
            millis_ms=105_000,
        )
        self.assertEqual((woke_done['ui_state'], woke_done['brightness']), (3, 1.0))


if __name__ == '__main__':
    unittest.main()
