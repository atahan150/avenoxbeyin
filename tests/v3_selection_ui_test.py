"""Run each browser contract against the shipped /app.js in Node."""
import importlib
from pathlib import Path
import shutil
import subprocess
import unittest

from v3_selection_helpers import SelectionCase


NODE = shutil.which('node')


@unittest.skipUnless(NODE, 'Node.js is only needed for these browser-side checks')
class SelectionUITest(SelectionCase):
    def run_browser_case(self, case):
        web = importlib.import_module('beyin_v3_web')
        _, script = web.STATIC['/app.js']
        completed = subprocess.run(
            [NODE, str(Path(__file__).with_suffix('.js')), case],
            input=script, encoding='utf-8', capture_output=True, timeout=15, env=self.env,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        for title in ('Hafıza Önerileri', 'Seçici kayıt ayarları'):
            self.assertIn(title, web.ui.index_page('test-csrf', False),
                          'Selection section is missing from the shipped page')

    def test_ui_actions(self):
        self.run_browser_case('actions')

    def test_ui_timeout(self):
        self.run_browser_case('timeout')

    def test_ui_transport(self):
        self.run_browser_case('transport')

    def test_ui_settings_focus_after_conflict(self):
        self.run_browser_case('settingsFocus')
