"""The paired setting is fail-closed even between individual replacements."""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from v3_package_helpers import ROOT, install, run_python
from v3_selection_helpers import SelectionCase, tree_bytes


class SelectionStateTest(SelectionCase):
    def setUp(self):
        super().setUp()
        self.inspect = self.selection.inspect_state
        self.change = self.selection.set_mode
        self.config = self.state / 'selective/config.json'
        self.marker = self.vault / '.beyin-note-write/selective.json'

    def enable(self):
        view = self.change(self.ctx, self.inspect(self.ctx), 'on')
        self.assertEqual(view['mode'], 'on')
        self.assertEqual(self.inspect(self.ctx), view)
        return view

    def test_pair_loss_and_transition(self):
        prefs = self.vault / '.beyin-preferences.json'
        original = b'{  }\n'
        prefs.write_bytes(original)
        before = set(self.root.rglob('*'))
        view = self.inspect(self.ctx)
        new_files = list(set(self.root.rglob('*')) - before)
        self.assertEqual(new_files, [])
        self.assertEqual(self.change(self.ctx, view, 'off')['code'], 409)
        states, generations, identities = [view['mode']], [], set()
        for mode in ('on', 'off', 'on'):
            view = self.change(self.ctx, view, mode)
            self.assertEqual(view, self.inspect(self.ctx))
            states.append(view['mode'])
            generations.append(view['generation'])
            identities.add((view['vault_id'], view['config_id']))
            self.assertTrue(self.marker.is_file())
            marker = json.loads(self.marker.read_bytes())
            self.assertRegex(marker['state_root_digest'], r'^[0-9a-f]{64}$')
            self.assertEqual(marker['config_digest'], hashlib.sha256(self.config.read_bytes()).hexdigest())
            self.assertNotIn(str(self.state), str(marker))
            data = json.loads(self.config.read_bytes())
            self.assertEqual(set(data), {'schema', 'vault_id', 'config_id', 'generation', 'mode'})
            self.assertEqual(data['schema'], 1)
        self.assertEqual(states, ['legacy', 'on', 'off', 'on'])
        self.assertEqual(generations, [1, 2, 3])
        self.assertEqual(len(identities), 1)
        self.assertEqual(prefs.read_bytes(), original)
        for path in (self.config, self.marker):
            saved = path.read_bytes()
            path.unlink()
            broken = self.inspect(self.ctx)
            self.assertEqual(broken['mode'], 'config_error')
            self.assertEqual(self.change(self.ctx, broken, 'off')['code'], 409)
            path.write_bytes(saved)
        self.config.unlink()
        self.marker.unlink()
        self.assertEqual(self.inspect(self.ctx)['mode'], 'config_error')
        self.assertEqual(self.change(self.ctx, self.inspect(self.ctx), 'on', recover=True)['code'], 503)

    def test_interrupted_replacements(self):
        real_replace = os.replace
        for step in (1, 2, 3):
            with self.subTest(step=step):
                ctx = self.context(str(step))
                writes = []

                def interrupt(source, target):
                    self.assertEqual(Path(source).parent, Path(target).parent)
                    real_replace(source, target)
                    writes.append(Path(target).name)
                    if len(writes) == step:
                        raise InterruptedError

                with patch.object(os, 'replace', interrupt):
                    self.assertEqual(self.change(ctx, self.inspect(ctx), 'on')['code'], 503)
                self.assertEqual(writes, ['selective.json', 'config.json', 'selective.json'][:step])
                current = self.inspect(ctx)
                self.assertEqual(current['mode'], 'config_error' if step < 3 else 'on')
                if step < 3:
                    recovered = self.change(ctx, current, 'off', recover=True)
                    self.assertEqual(recovered['generation'], 2)
                    self.assertEqual(recovered['mode'], 'off')

    @unittest.skipIf(os.name == 'nt', 'POSIX symlink')
    def test_redirect_after_transition_does_not_receive_config(self):
        real_replace = os.replace
        outside = self.root / 'outside'
        outside.mkdir()

        def redirect(source, target):
            real_replace(source, target)
            if Path(target) == self.marker and not self.state.is_symlink():
                self.state.rename(self.root / 'previous')
                self.state.symlink_to(outside)

        with patch.object(os, 'replace', redirect):
            result = self.change(self.ctx, self.inspect(self.ctx), 'on')
        self.assertEqual(result['code'], 503)
        self.assertEqual(list(outside.iterdir()), [])

    def test_first_sync_failure_leaves_legacy_retryable(self):
        view = self.inspect(self.ctx)
        with patch.object(os, 'fsync', side_effect=OSError):
            self.assertEqual(self.change(self.ctx, view, 'on')['code'], 503)
        self.assertEqual(self.inspect(self.ctx), view)
        self.assertEqual(list(self.root.rglob('.selective-*')), [])
        self.enable()

    def test_locked_recheck(self):
        self.enable()
        self.config.unlink()
        shown = self.inspect(self.ctx)
        lock = self.selection.notes.vault_locked

        @contextmanager
        def change_before_acquisition(vault):
            with lock(vault) as local:
                self.config.write_bytes(b'changed')
                yield local

        with patch.object(self.selection.notes, 'vault_locked', change_before_acquisition):
            result = self.change(self.ctx, shown, 'on', recover=True)
        self.assertEqual(result['code'], 409)
        self.assertEqual(self.config.read_bytes(), b'changed')

    def test_missing_state_paths_are_distinct(self):
        first = replace(self.ctx, state=self.root / 'first')
        second = replace(self.ctx, state=self.root / 'second')
        view = self.inspect(first)
        self.assertEqual(view['mode'], 'legacy')
        self.assertEqual(self.change(second, view, 'on').get('code'), 409)
        self.assertEqual(self.change(first, view, 'on')['mode'], 'on')

    def test_lstat_denial_is_not_absence(self):
        self.enable()
        original = Path.lstat

        def denied(path):
            if path == self.config:
                raise PermissionError
            return original(path)

        with patch.object(Path, 'lstat', denied):
            view = self.inspect(self.ctx)
            self.assertEqual(view['mode'], 'config_error')
            self.assertIsNone(view['config']['exists'])
            self.assertTrue(view['marker']['readable'])
            self.assertEqual(self.change(self.ctx, view, 'off', recover=True)['code'], 503)

    def test_invalid_pair(self):
        self.enable()
        marker = self.marker.read_bytes()

        def write_invalid(path, content):
            path.write_bytes(content)
            if path == self.config:
                # Exercise the schema even with a matching byte digest.
                self.marker.write_text(json.dumps(dict(json.loads(marker),
                                                       config_digest=hashlib.sha256(content).hexdigest())))
            self.assertEqual(self.inspect(self.ctx)['mode'], 'config_error')

        for path in (self.config, self.marker):
            raw = path.read_bytes()
            valid = json.loads(raw)
            for key, value in (('schema', 2), ('schema', True), ('generation', False),
                               ('generation', 1.0), ('generation', 0), ('generation', 2),
                               ('vault_id', '0' * len(valid['vault_id'])), ('config_id', '1' * 32),
                               ('extra', 1), ('mode', 'other')):
                with self.subTest(path=path.name, key=key, value=value):
                    write_invalid(path, json.dumps({**valid, key: value}).encode())
            for invalid in (b'{"schema":1,' + raw.lstrip()[1:], b'[]', b'\xff', b'{'):
                write_invalid(path, invalid)
            path.write_bytes(raw)
            self.marker.write_bytes(marker)
        self.config.write_bytes(self.config.read_bytes() + b' ')
        self.assertEqual(self.inspect(self.ctx)['mode'], 'config_error')

    def test_foreign_roots_and_replacements(self):
        self.enable()
        other = self.context('other')
        for root in ('vault', 'state'):
            src, dst = getattr(self.ctx, root), getattr(other, root)
            shutil.copytree(src, dst, dirs_exist_ok=True)
            changed = replace(self.ctx, **{root: dst})
            view = self.inspect(changed)
            self.assertEqual(view['mode'], 'config_error')
            self.assertEqual(self.change(changed, view, 'on', recover=True)['code'], 503)
        self.assertEqual(self.inspect(other)['mode'], 'config_error')
        self.state.rename(self.root / 'old')
        shutil.copytree(self.root / 'old', self.state)
        self.assertEqual(self.inspect(self.ctx)['mode'], 'config_error')

    @unittest.skipIf(os.name == 'nt', 'POSIX symlinks and permissions')
    def test_links_and_denied_access(self):
        self.enable()
        for path in (self.config, self.marker, self.config.parent, self.marker.parent, self.state):
            with self.subTest(name=path.name):
                saved = path.with_suffix('.saved')
                path.rename(saved)
                path.symlink_to(saved)
                view = self.inspect(self.ctx)
                self.assertEqual(view['mode'], 'config_error')
                self.assertEqual(self.change(self.ctx, view, 'on', recover=True)['code'], 503)
                path.unlink()
                saved.rename(path)
        for path in (self.config, self.marker):
            link = self.root / 'link'
            os.link(path, link)
            self.assertEqual(self.inspect(self.ctx)['mode'], 'config_error')
            link.unlink()
            path.chmod(0)
            self.assertEqual(self.inspect(self.ctx)['mode'], 'config_error')
            path.chmod(0o600)
        self.assertEqual(self.inspect(self.ctx)['mode'], 'on')

    def test_recovery_snapshot(self):
        old = self.enable()
        self.config.write_bytes(b'broken')
        for path in (self.config, self.marker):
            with self.subTest(name=path.name):
                view = self.inspect(self.ctx)
                self.assertEqual(view['mode'], 'config_error')
                copy = path.with_suffix('.copy')
                shutil.copy2(path, copy)
                os.replace(copy, path)
                result = self.change(self.ctx, view, 'on', recover=True)
                self.assertEqual(result['code'], 409)
        view = self.inspect(self.ctx)
        info = self.config.stat()
        self.config.write_bytes(b'BROKEN')
        os.utime(self.config, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(self.change(self.ctx, view, 'on', recover=True)['code'], 409)
        self.assertEqual(self.change(self.ctx, old, 'off')['code'], 409)

    def test_recovery_identity_and_generation(self):
        original = self.enable()
        blocked = self.config.parent / 'blocked'
        blocked.write_bytes(b'kept')
        for path in (self.config, self.marker):
            path.unlink()
            new = self.change(self.ctx, self.inspect(self.ctx), 'on', recover=True)
            self.assertEqual(new['vault_id'], original['vault_id'])
            self.assertNotEqual(new['config_id'], original['config_id'])
            self.assertEqual(new['generation'], original['generation'] + 1)
            self.assertEqual(blocked.read_bytes(), b'kept')
            self.assertEqual(self.change(self.ctx, original, 'off')['code'], 409)
            original = new
        self.config.write_text(json.dumps(dict(json.loads(self.config.read_bytes()), generation=7)))
        restored = self.change(self.ctx, self.inspect(self.ctx), 'off', recover=True)
        self.assertEqual(restored['generation'], 8)
        for path in (self.config, self.marker):
            path.write_text(json.dumps(dict(json.loads(path.read_bytes()), generation=None)))
        restarted = self.change(self.ctx, self.inspect(self.ctx), 'on', recover=True)
        self.assertEqual(restarted['generation'], 1)
        self.assertEqual(restarted['vault_id'], original['vault_id'])
        self.assertNotEqual(restarted['config_id'], restored['config_id'])

    def test_owner_preferences_stay_independent_while_on(self):
        """§1/§12: reading, budget, interval and auto-sync stay the owner's while selection is on."""
        result = install(self.vault, self.state, self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.enable()
        entries = (('installed', self.vault / 'beyin.py', []),
                   ('source', ROOT / 'scripts/beyin_v3.py', ['--vault', self.vault, '--state', self.state]))

        def run(entry, *args):
            _, script, roots = entry
            return run_python(script, [*roots, '--json', 'preferences', *args], self.vault, self.env)

        def changed(before):
            after = tree_bytes(self.vault), tree_bytes(self.state)
            return sorted({name for tree, old in zip(after, before) for name in tree.keys() | old.keys()
                           if tree.get(name, b'') != old.get(name, b'')})

        def allowed(source):
            # Each entry sets values of its own, so every change is visible in the trees.
            return ((('--context-chars', '7000' if source else '6000'), 'context_chars', 7000 if source else 6000,
                     '.beyin-preferences.json'),
                    (('--context-mode=' + ('off' if source else 'session'),), 'context_mode',
                     'off' if source else 'session', '.beyin-preferences.json'),
                    (('--interval-minutes', '45' if source else '30'), 'interval_minutes', 45 if source else 30,
                     '.beyin-preferences.json'),
                    (('--auto-sync', 'on' if source else 'off'), 'auto_sync', source, '.beyin-preferences.json'),
                    (('--companion-context-chars', '5000' if source else '4000'), None, None,
                     'companion-context.json'))
        refused = (('--profile', 'manual'), ('--secret-filter', 'off'), ('--note-language', 'en'),
                   ('--exclude-component', 'skills/beyin'), ('--context-fill', 'on'),
                   ('--context-chars', '6000', '--context-chars', '7000'), ('--context-chars',), ('--unknown',))
        for entry in entries:
            with self.subTest(entry[0], case='read'):
                before = tree_bytes(self.vault), tree_bytes(self.state)
                read = run(entry)
                self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
                self.assertEqual(json.loads(read.stdout)['status'], 'current')
                self.assertEqual(changed(before), [])
            for args, key, value, name in allowed(entry[0] == 'source'):
                with self.subTest(entry[0], case=args):
                    before = tree_bytes(self.vault), tree_bytes(self.state)
                    saved = run(entry, *args)
                    self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
                    output = json.loads(saved.stdout)
                    self.assertEqual(output['status'], 'saved')
                    if key:
                        self.assertEqual(output['preferences'][key], value)
                    self.assertEqual([path.rpartition('/')[2] for path in changed(before)], [name])
            for args in refused:
                with self.subTest(entry[0], case=args):
                    before = tree_bytes(self.vault), tree_bytes(self.state)
                    denied = run(entry, *args)
                    self.assertEqual(denied.returncode, 2, denied.stdout + denied.stderr)
                    self.assertEqual(json.loads(denied.stdout)['reason'], 'invalid_request')
                    self.assertEqual(changed(before), [])
        self.assertEqual(self.inspect(self.ctx)['mode'], 'on')
        baseline = {}
        for entry in entries:
            read = run(entry)
            self.assertEqual(read.returncode, 0)
            baseline[entry[0]] = json.loads(read.stdout)
            self.assertEqual(baseline[entry[0]]['status'], 'current')
        saved_config = self.config.read_bytes()
        self.config.unlink()
        try:
            for entry in entries:
                with self.subTest(entry[0], case='config_error read'):
                    before = tree_bytes(self.vault), tree_bytes(self.state)
                    read = run(entry)
                    self.assertEqual(read.returncode, 0)
                    self.assertEqual(json.loads(read.stdout), baseline[entry[0]])
                    self.assertEqual(changed(before), [])
                for args in (('--context-chars', '5000'), ('--auto-sync=off',)):
                    with self.subTest(entry[0], case=('config_error', *args)):
                        before = tree_bytes(self.vault), tree_bytes(self.state)
                        denied = run(entry, *args)
                        self.assertEqual(denied.returncode, 2, denied.stdout + denied.stderr)
                        self.assertEqual(json.loads(denied.stdout)['reason'], 'invalid_request')
                        self.assertEqual(changed(before), [])
            self.config.write_text(json.dumps({'vault_id': '0' * 64}), encoding='utf-8')
            for entry in entries:
                self.assertEqual(run(entry).returncode, 2)
        finally:
            self.config.write_bytes(saved_config)

    def test_installed_human_reads_while_selective(self):
        """The installed entry keeps --human output for permitted reads in on and config_error."""
        result = install(self.vault, self.state, self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.env['BEYIN_UPDATES_OFF'] = '1'
        (self.vault / 'notes').mkdir()
        (self.vault / 'notes/sample.md').write_text('# Synthetic sample\n', encoding='utf-8')
        synced = run_python(self.vault / 'beyin.py', ['sync'], self.vault, self.env)
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.enable()

        def run(*args):
            return run_python(self.vault / 'beyin.py', list(args), self.vault, self.env)

        def is_json(raw):
            try:
                json.loads(raw)
            except ValueError:
                return False
            return True

        commands = (('recap', '--human'), ('journey', '--human'), ('parts', '--human'),
                    ('preferences', '--human'))
        saved_config = self.config.read_bytes()
        for mode in ('on', 'config_error'):
            if mode == 'config_error':
                self.config.unlink()
            for args in commands:
                with self.subTest(mode, command=args):
                    before = tree_bytes(self.vault), tree_bytes(self.state)
                    shown = run(*args)
                    self.assertEqual(shown.returncode, 0, shown.stdout + shown.stderr)
                    self.assertTrue(shown.stdout.strip())
                    self.assertFalse(is_json(shown.stdout), shown.stdout[:200])
                    self.assertEqual((tree_bytes(self.vault), tree_bytes(self.state)), before)
            with self.subTest(mode, command='--json wins'):
                forced = run('recap', '--human', '--json')
                self.assertEqual(forced.returncode, 0, forced.stderr)
                self.assertTrue(is_json(forced.stdout))
            with self.subTest(mode, command='refusal stays JSON'):
                denied = run_python(self.vault / 'beyin.py', ['moc', '--human'], self.vault, self.env, {})
                self.assertNotEqual(denied.returncode, 0)
                self.assertIn(json.loads(denied.stdout)['reason'], ('invalid_request', 'config_error'))
        self.config.write_bytes(saved_config)

    def test_installed_copy_reads_pair(self):
        result = install(self.vault, self.state, self.env)
        self.assertEqual(result.returncode, 0)
        def preferences():
            result = run_python(self.vault / 'beyin.py', ['preferences', '--json'], self.vault, self.env)
            self.assertEqual(result.returncode, 0)
            return json.loads(result.stdout)

        before = preferences()
        current = self.enable()
        code = """
import sys
from pathlib import Path
vault, state = map(Path, sys.argv[1:])
sys.path.insert(0, str(vault / '.claude/scripts'))
from beyin_v3_selection_state import Context, inspect_state
from datetime import datetime, timezone
print(inspect_state(Context(vault, state, lambda: datetime(2026, 1, 1, tzinfo=timezone.utc)))['mode'])
"""
        result = run_python('-c', [code, self.vault, self.state], self.vault, self.env)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), b'on')
        self.assertEqual(self.change(self.ctx, current, 'off')['mode'], 'off')
        self.assertEqual(preferences(), before)
