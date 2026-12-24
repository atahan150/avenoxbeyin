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

    def installed_entry(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location('installed_beyin_entry', self.vault / 'beyin.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_access_error_on_a_half_is_not_proof_of_an_unused_vault(self):
        # An access error is not absence. With the other half lost, an unreadable half
        # must still refuse: an aliased spelling must not reopen the old writer.
        from unittest.mock import patch

        self.enable()
        marker_folder = self.vault / '.beyin-note-write'
        halves = (('marker-folder', marker_folder, self.state / 'selective'),
                  ('state', self.state, marker_folder / 'selective.json'))

        def lose(path):
            moved = self.root / ('lost-' + path.name)
            path.rename(moved)
            return lambda: moved.rename(path)

        for label, folder, other in halves:
            with self.subTest(simulated=label):
                restore = lose(other)
                real_lstat, real_stat = os.lstat, os.stat

                def refused(real):
                    def call(path, *args, **kwargs):
                        if os.path.normpath(os.fspath(path)).startswith(os.fspath(folder) + os.sep):
                            raise PermissionError(13, 'Permission denied', os.fspath(path))
                        return real(path, *args, **kwargs)
                    return call
                try:
                    with patch.object(os, 'lstat', refused(real_lstat)), patch.object(os, 'stat', refused(real_stat)):
                        self.assertFalse(self.selection.never_configured(self.alias_vault, self.state))
                finally:
                    restore()
        if os.name != 'posix' or os.geteuid() == 0:
            self.skipTest('a mode-000 folder refuses access only on POSIX and only for a non-root user')
        for label, folder, other in halves:
            with self.subTest(mode_000=label):
                restore = lose(other)
                folder.chmod(0)
                try:
                    self.assertFalse(self.selection.never_configured(self.alias_vault, self.state))
                    local = self.alias_vault / '.beyin-note-write'
                    self.assertFalse(self.installed_entry()._unused_installation(
                        self.alias_vault, self.alias_vault / '.claude/scripts', local, local / 'selective.json'))
                    trees = snapshot(self.vault)
                    for name, script, args, cwd in self.spellings():
                        if not name.endswith('dotdot'):
                            continue
                        result = run_python(script, args, cwd, self.env, PAYLOAD)
                        self.assertEqual(result.returncode, 1, (name, result.stderr))
                        self.assertEqual(json.loads(result.stdout)['reason'], 'config_error', name)
                        self.assertEqual(snapshot(self.vault), trees, name)
                finally:
                    folder.chmod(0o700)
                    restore()

    def legacy_views(self):
        """Old writers' own mode checks and the queue API through every unused-root spelling."""
        import importlib

        mutation = importlib.import_module('beyin_v3_mutation')
        dotdot_state = self.state.parent / '..' / self.state.parent.name / self.state.name
        rows = [('vault-dotdot', self.alias_vault, self.state), ('state-dotdot', self.vault, dotdot_state),
                ('state-only-dotdot', None, dotdot_state)]
        if self.alias_state:
            rows += [('state-link', self.vault, self.alias_state), ('state-only-link', None, self.alias_state)]
        for label, vault, state in rows:
            listed = mutation.status(state, vault=vault)
            yield (label, self.selection.legacy_allowed(vault, state), mutation._queue_context(state, vault)[1],
                   listed.get('reason') if isinstance(listed, dict) else None)

    def test_unused_aliased_roots_keep_old_writers_and_queue(self):
        # First without an index (a state-only writer has no bound vault), then with one.
        for indexed in (False, True):
            if indexed:
                synced = run_python(self.vault / 'beyin.py', ['sync'], self.vault, self.env)
                self.assertEqual(synced.returncode, 0, synced.stderr)
            self.assertEqual((self.state / 'memory.sqlite3').is_file(), indexed)
            trees = snapshot(self.vault), snapshot(self.state)
            for label, allowed, queue_mode, refusal in self.legacy_views():
                with self.subTest(label, indexed=indexed):
                    self.assertTrue(allowed)
                    self.assertEqual(queue_mode, 'legacy')
                    self.assertIsNone(refusal)
            self.assertEqual((snapshot(self.vault), snapshot(self.state)), trees)

    def test_used_aliased_roots_still_refuse_old_writers_and_queue(self):
        self.enable()
        marker = self.vault / '.beyin-note-write/selective.json'
        config = self.state / 'selective/config.json'
        saved = {path: path.read_bytes() for path in (marker, config)}
        for lost in (None, marker, config):
            with self.subTest(lost=lost and lost.name):
                if lost:
                    os.unlink(lost)
                try:
                    for label, allowed, queue_mode, refusal in self.legacy_views():
                        self.assertFalse(allowed, label)
                        self.assertEqual(queue_mode, 'config_error', label)
                        self.assertEqual(refusal, 'config_error', label)
                finally:
                    if lost:
                        lost.write_bytes(saved[lost])

    def test_unreadable_half_with_aliased_roots_still_refuses_old_writers(self):
        if os.name != 'posix' or os.geteuid() == 0:
            self.skipTest('a mode-000 folder refuses access only on POSIX and only for a non-root user')
        self.enable()
        marker_folder = self.vault / '.beyin-note-write'
        (self.state / 'selective/config.json').unlink()
        marker_folder.chmod(0)
        try:
            for label, allowed, queue_mode, refusal in self.legacy_views():
                with self.subTest(label):
                    self.assertFalse(allowed)
                    self.assertEqual(queue_mode, 'config_error')
                    self.assertEqual(refusal, 'config_error')
        finally:
            marker_folder.chmod(0o700)
