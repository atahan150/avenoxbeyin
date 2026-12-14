"""Path spellings without selective identity: old writers only for an unused vault."""
import json
import os

from v3_package_helpers import ROOT, install, run_python, snapshot
from v3_selection_helpers import SelectionCase

PAYLOAD = {'event_id': 'spelling-receipt', 'summary': 'Synthetic spelling result',
           'refs': ['notes/a.md']}


class SelectionSpellingTest(SelectionCase):
    def setUp(self):
        super().setUp()
        self.env['BEYIN_UPDATES_OFF'] = '1'
        installed = install(self.vault, self.state, self.env)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        (self.vault / 'notes').mkdir()
        (self.vault / 'notes/a.md').write_text('# Synthetic source\n', encoding='utf-8')
        self.alias_vault = self.vault / '..' / self.vault.name
        self.alias_state = self.root / 'state-alias'
        try:
            self.alias_state.symlink_to(self.state, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.alias_state = None
        self.state_file = self.root / 'state-file'
        self.state_file.write_bytes(b'not a directory')

    def enable(self):
        view = self.selection.set_mode(self.ctx, self.selection.inspect_state(self.ctx), 'on')
        self.assertEqual(view['mode'], 'on')

    def spellings(self):
        """Installed entry through `..`, and the source CLI with aliased or unusable states."""
        rows = [('entry-dotdot', self.alias_vault / 'beyin.py', ['receipt', '--harness', 'claude'],
                 self.alias_vault)]
        source = ROOT / 'scripts/beyin_v3.py'
        states = [self.state_file] + ([self.alias_state] if self.alias_state else [])
        for state in states:
            rows.append(('source-' + state.name, source,
                         ['--vault', self.vault, '--state', state, 'receipt', '--harness', 'claude'],
                         self.vault))
        rows.append(('source-dotdot', source,
                     ['--vault', self.alias_vault, '--state', self.state, 'receipt', '--harness', 'claude'],
                     self.vault))
        return rows

    def assert_refused(self, unusable_state_error=None):
        trees = snapshot(self.vault), snapshot(self.state)
        for label, script, args, cwd in self.spellings():
            with self.subTest(label):
                result = run_python(script, args, cwd, self.env, PAYLOAD)
                self.assertEqual(result.returncode, 1, result.stderr)
                if label == 'source-state-file' and unusable_state_error:
                    # Without the vault marker, a file cannot hold settings. The old
                    # writer then fails on that state path before any write.
                    self.assertEqual(json.loads(result.stderr)['error'], unusable_state_error)
                else:
                    self.assertEqual(json.loads(result.stdout)['reason'], 'config_error')
                self.assertEqual((snapshot(self.vault), snapshot(self.state)), trees)
                self.assertEqual(self.state_file.read_bytes(), b'not a directory')

    def test_unused_vault_keeps_old_writer_through_dotdot_spelling(self):
        result = run_python(self.alias_vault / 'beyin.py', ['receipt', '--harness', 'claude'],
                            self.alias_vault, self.env, PAYLOAD)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'succeeded')

    def test_configured_vault_refuses_every_spelling(self):
        self.enable()
        self.assert_refused()

    def test_one_sided_loss_refuses_every_spelling(self):
        self.enable()
        marker = self.vault / '.beyin-note-write/selective.json'
        config = self.state / 'selective/config.json'
        saved = {path: path.read_bytes() for path in (marker, config)}
        for lost in (marker, config):
            with self.subTest(lost=lost.name):
                os.unlink(lost)
                try:
                    self.assert_refused('FileExistsError' if lost == marker else None)
                finally:
                    lost.write_bytes(saved[lost])

    def test_selective_command_refuses_unused_dotdot_spelling(self):
        result = run_python(self.alias_vault / 'beyin.py', ['selective-write'], self.alias_vault,
                            self.env, {})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['reason'], 'config_error')
