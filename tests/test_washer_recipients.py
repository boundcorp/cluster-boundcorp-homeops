"""Exercise washer YAML's routing, exact minimum run guard, and clearing without sending notifications.

Run with PyYAML and Jinja2 installed: python -m unittest discover -s tests
"""
import pathlib
from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import yaml
from jinja2.nativetypes import NativeEnvironment

PACKAGE = pathlib.Path(__file__).resolve().parents[1] / 'kubernetes/apps/home/home-assistant/app/packages/washer.yaml'
LEE = 'notify.mobile_app_leeward_pixel_9_pro_xl'
AUDREY = 'notify.mobile_app_aud_pixel'


class WasherRecipients(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package = yaml.safe_load(PACKAGE.read_text())
        cls.automations = {a['id']: a for a in cls.package['automation']}
        cls.env = NativeEnvironment()

    def render(self, value, variables):
        if isinstance(value, str):
            return self.env.from_string(value).render(**variables)
        if isinstance(value, dict):
            return {k: self.render(v, variables) for k, v in value.items()}
        if isinstance(value, list):
            return [self.render(v, variables) for v in value]
        return value

    def run_actions(self, actions, variables, notify):
        for action in actions:
            if 'if' in action:
                if all(self.render(c['value_template'], variables) for c in action['if']):
                    self.run_actions(action['then'], variables, notify)
            elif action.get('action') == 'script.washer_notify':
                values = self.render(action['data'], variables)
                self.run_actions(self.package['script']['washer_notify']['sequence'], values, notify)
            elif action.get('action', '').startswith('notify.'):
                notify(action['action'], self.render(action['data'], variables))

    def test_all_reminder_stages(self):
        actions = self.automations['washer_reminders']['actions']
        self.assertEqual(actions[0]['variables']['stages'], [1, 2, 4, 8, 12])
        for stage, hour in enumerate([1, 2, 4, 8, 12], 1):
            with self.subTest(hour=hour):
                notify = Mock()
                self.run_actions(actions, {'stage': stage, 'stages': [1, 2, 4, 8, 12]}, notify)
                self.assertEqual([c.args[0] for c in notify.call_args_list], [LEE] + ([AUDREY] if hour >= 4 else []))
                for call in notify.call_args_list:
                    self.assertEqual(call.args[1]['data']['tag'], 'washer_needs_dryer')
                    self.assertEqual(call.args[1]['data']['actions'][0]['action'], 'WASHER_MOVED_TO_DRYER')

    def test_pending_load_cannot_be_restamped_by_another_run(self):
        conditions = self.automations['washer_finished']['conditions']
        self.assertIn({'condition': 'state', 'entity_id': 'input_boolean.needs_dryer', 'state': 'off'}, conditions)

    def test_minimum_run_guard_1200s_and_off_delay_interaction(self):
        condition = self.automations['washer_finished']['conditions'][1]['value_template']
        self.assertIn('>= 1200', condition)
        now = datetime(2026, 1, 1, 12, 0, 0)
        # 1200 s total ON includes ESPHome's 600 s delayed_off in normal mode, requiring >= 600 s
        # of active washing after the start_score latch; rejects brief false latches (e.g. 820 s
        # from handling/transfer spikes), short washer_test_mode toggles, and unavailable drops.
        for seconds, expected in [
            (0, False),
            (40, False),
            (299, False),
            (300, False),
            (600, False),
            (820, False),
            (1199, False),
            (1200, True),
            (1800, True),
            (2925, True),
        ]:
            trigger = SimpleNamespace(from_state=SimpleNamespace(last_changed=now - timedelta(seconds=seconds)))
            with self.subTest(seconds=seconds):
                self.assertEqual(self.render(condition, {'now': lambda: now, 'trigger': trigger}), expected)

    def test_washer_finished_actions_stamp_minus_600_and_enable_needs_dryer(self):
        actions = self.automations['washer_finished']['actions']
        now = datetime(2026, 1, 1, 12, 30, 0)
        rendered = self.render(actions, {'now': lambda: now})
        self.assertEqual(rendered[0]['action'], 'input_number.set_value')
        self.assertEqual(rendered[0]['target']['entity_id'], 'input_number.washer_reminders_sent')
        self.assertEqual(rendered[0]['data']['value'], 0)
        self.assertEqual(rendered[1]['action'], 'input_datetime.set_datetime')
        self.assertEqual(rendered[1]['target']['entity_id'], 'input_datetime.washer_finished_at')
        self.assertEqual(rendered[1]['data']['timestamp'], int(now.timestamp()) - 600)
        self.assertEqual(rendered[2]['action'], 'input_boolean.turn_on')
        self.assertEqual(rendered[2]['target']['entity_id'], 'input_boolean.needs_dryer')

    def test_clearing_both_tags_on_both_phones(self):
        for automation, tag in [('washer_cleared', 'washer_needs_dryer'), ('washer_notification_action', 'washer_needs_dryer_test')]:
            with self.subTest(automation=automation):
                notify = Mock()
                actions = self.automations[automation]['actions']
                self.run_actions(actions, {}, notify)
                self.assertEqual([c.args[0] for c in notify.call_args_list], [LEE, AUDREY])
                for call in notify.call_args_list:
                    self.assertEqual(call.args[1], {'message': 'clear_notification', 'data': {'tag': tag}})
        self.assertEqual(self.automations['washer_notification_action']['actions'][0]['action'], 'input_boolean.turn_off')
        self.assertEqual(self.automations['washer_notification_action']['actions'][0]['target']['entity_id'], 'input_boolean.needs_dryer')


if __name__ == '__main__':
    unittest.main()
