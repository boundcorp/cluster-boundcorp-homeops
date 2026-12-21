"""Unit and replay tests for washermonitor.yaml cycle detection and LCD state machine.

Run with PyYAML and Jinja2 installed: python -m unittest discover -s tests -v
"""
import math
import pathlib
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


def simulate_pr9(points_5s):
    """PR #9 detector: m > 0.25 continuously for 600 s; continue >= 0.20, off < 0.20 for 600 s."""
    running = False
    start_s = 0.0
    off_s = 0.0
    events = []
    for t, m in points_5s:
        if not running:
            start_s = start_s + 5.0 if m > 0.25 else 0.0
            if start_s >= 600.0:
                running = True
                start_s = 0.0
                off_s = 0.0
                events.append(('ON', t))
        else:
            if m > 0.25:
                off_s = 0.0
            elif m < 0.20:
                off_s += 5.0
                if off_s >= 600.0:
                    running = False
                    off_s = 0.0
                    events.append(('OFF', t))
    return events


def simulate_tuned(points_5s, test_mode=False):
    """Mirror washermonitor.yaml binary_sensor.washing_machine_running at 5s steps."""
    running = False
    start_score = 0.0
    off_s = 0.0
    test_delay_s = 0.0
    events = []
    for t, m in points_5s:
        if test_mode:
            start_score = 0.0
            if not running:
                test_delay_s += 5.0
                if test_delay_s >= 30.0:
                    running = True
                    events.append(('ON', t))
            continue

        if not running:
            if m >= 0.18 or (start_score > 0.0 and m >= 0.16):
                start_score = min(300.0, start_score + 5.0)
            elif start_score > 0.0 and m >= 0.14:
                start_score = max(0.0, start_score - 2.5)
            else:
                start_score = max(0.0, start_score - 10.0)
            if start_score >= 300.0:
                running = True
                start_score = 0.0
                off_s = 0.0
                events.append(('ON', t))
        else:
            start_score = 0.0
            if m >= 0.18:
                off_s = 0.0
            elif m < 0.16:
                off_s += 5.0
                if off_s >= 600.0:
                    running = False
                    off_s = 0.0
                    events.append(('OFF', t))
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
    fin = 0.0
    has_fin = False
    if finished_ts_str and finished_ts_str not in ("unknown", "unavailable"):
        try:
            parsed = float(finished_ts_str)
            if math.isfinite(parsed) and parsed > 1e9:
                fin = parsed
                has_fin = True
        except ValueError:
            pass

    st = 0
    el = ""
    if running:
        st = 1
        if now_valid and washing_since <= 0:
            washing_since = now_ts
        if now_valid and washing_since > 0:
            el = fmt_elapsed(int(now_ts - washing_since))
    elif needs_dryer_known and needs_dryer:
        st = 2
        if now_valid and has_fin:
            age = int(now_ts - fin)
            if age >= -60:
                el = fmt_elapsed(age)
    elif needs_dryer_known and (not needs_dryer) and now_valid and has_fin:
        if washing_since <= 0 or fin >= washing_since:
            hours = 12.0 if (post_finish_hours is None or math.isnan(post_finish_hours)) else post_finish_hours
            limit_s = round(hours * 3600.0) if hours > 0.0 else 0
            age = int(now_ts - fin)
            if limit_s > 0 and -60 <= age < limit_s:
                st = 3
                el = fmt_elapsed(age)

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
        btn_a = bs_by_id['button_a']
        self.assertEqual(btn_a['pin']['number'], 'GPIO37')
        self.assertIn({'script.execute': 'clear_needs_dryer'}, btn_a['on_press'])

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


class WasherStartReplayTests(unittest.TestCase):
    def test_observed_dec20_load_curve_old_vs_new(self):
        # Anonymized/representative 5s curve matching observed Dec 20 load:
        # 5m idle baseline (0.10g), 6m40s fill/soak (0.27g spike -> 0.164..0.20g),
        # 18m heavy agitation (0.30..1.40g), 4m rinse fill (0.18..0.21g), 5m spin (0.60g), then idle.
        pts = []
        t = 0
        for _ in range(60):  # 5m idle
            pts.append((t, 0.10)); t += 5
        for m in [0.22, 0.25, 0.27, 0.26, 0.19, 0.18, 0.185, 0.192, 0.188, 0.178, 0.195, 0.185]:
            pts.append((t, m)); t += 5
        for i in range(68):  # remaining ~5m40s fill/soak oscillating 0.164..0.196
            m = 0.164 if i % 15 in (7, 8) else 0.182
            pts.append((t, m)); t += 5
        for _ in range(216):  # 18m agitation
            pts.append((t, 1.10)); t += 5
        for _ in range(48):  # 4m rinse fill
            pts.append((t, 0.19)); t += 5
        for _ in range(60):  # 5m spin
            pts.append((t, 0.65)); t += 5
        for _ in range(180):  # 15m idle
            pts.append((t, 0.10)); t += 5

        old_ev = simulate_pr9(pts)
        new_ev = simulate_tuned(pts)
        self.assertEqual([e[0] for e in old_ev], ['ON', 'OFF'])
        self.assertEqual([e[0] for e in new_ev], ['ON', 'OFF'])
        # Fill began at t=300s, agitation at t=700s. PR9 latches ~1000s after fill start; new latches ~300s after fill start.
        self.assertGreater(old_ev[0][1] - 300, 900)
        self.assertLessEqual(new_ev[0][1] - 300, 310)
        # Finish off-delay preserves identical end-of-cycle timestamp (within 5s)
        self.assertAlmostEqual(old_ev[1][1], new_ev[1][1], delta=5)

    def test_lighter_fill_soak_and_short_agitation_caught_by_new_missed_by_old(self):
        # 6m fill/soak (0.185g) + 9m agitation (0.70g) + 15m idle: PR9 misses completely (agitation < 10m),
        # while new logic latches in 5m and stays ON >= 1200s (10m active + 10m off delay).
        pts = [(t, 0.10) for t in range(0, 120, 5)]
        pts += [(t, 0.185) for t in range(120, 480, 5)]
        pts += [(t, 0.70) for t in range(480, 1020, 5)]
        pts += [(t, 0.10) for t in range(1020, 2000, 5)]

        self.assertEqual(simulate_pr9(pts), [])
        new_ev = simulate_tuned(pts)
        self.assertEqual([e[0] for e in new_ev], ['ON', 'OFF'])
        self.assertGreaterEqual(new_ev[1][1] - new_ev[0][1], 1200)

    def test_brief_dip_tolerance_does_not_reset_start_progress(self):
        # 0.185g load with 20s dips to 0.145g every 2 min
        pts = [(t, 0.10) for t in range(0, 60, 5)]
        for t in range(60, 1020, 5):
            m = 0.145 if (t - 60) % 120 >= 100 else 0.185
            pts.append((t, m))
        pts += [(t, 0.10) for t in range(1020, 1800, 5)]
        ev = simulate_tuned(pts)
        self.assertEqual([e[0] for e in ev], ['ON', 'OFF'])

    def test_quick_handling_bumps_tilt_and_baseline_drift_rejected(self):
        # 1. Quick 2-sample 1.3g bump and 5s 2.0g bump on 0.11g baseline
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

        # NaN number state falls back to 12h default
        res_nan = evaluate_ui(
            needs_dryer=False,
            now_ts=self.FIN + 3600,
            finished_ts_str=str(self.FIN),
            post_finish_hours=float('nan'),
        )
        self.assertEqual(res_nan['ui_state'], 3)

    def test_invalid_time_boot_stale_and_subsequent_wash_edges(self):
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

        # Invalid / unknown / unavailable / pre-2001 / future > 60s timestamps -> IDLE
        for bad_ts in ('', 'unknown', 'unavailable', 'not-a-number', '12345', str(self.FIN + 5000)):
            with self.subTest(bad_ts=bad_ts):
                res = evaluate_ui(needs_dryer=False, now_ts=self.FIN + 60, finished_ts_str=bad_ts)
                self.assertEqual(res['ui_state'], 0)
                self.assertEqual(res['brightness'], 0.0)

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
