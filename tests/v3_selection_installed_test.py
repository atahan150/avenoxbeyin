"""Installed selective recording: old package, leak probe, update and rollback.

The old package is the plan's fixed synthetic base (BASE_ZIP). 3.0.0 and 3.0.1 are
synthetic package stamps, not client, model or release versions.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
import secrets
from pathlib import Path, PurePosixPath
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile

from v3_package_helpers import build_package, run_python
from v3_selection_helpers import (SelectionCase, exercise_installed, probe_counts, probe_environment,
                                  probe_writes, scan)
import v3_selection_policy_test as fixtures

# SelectionCase clears os.environ for each test; read the exported base once.
BASE_ZIP = os.environ.get('BASE_ZIP')
CLIENTS = ('claude', 'codex', 'antigravity')

ESCAPES = r'''
import hashlib, json, sys
from pathlib import Path
vault, state, text = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(vault / '.claude/scripts'))
import beyin_v3_learning as learning
import beyin_v3_observations as observations
counts = {'observation': 0, 'candidate': 0}
for harness in ('claude', 'codex', 'antigravity'):
    raw = hashlib.sha256(f'{harness}-fixture'.encode()).hexdigest()
    marker = state / 'receipt-reminders' / (raw + '.optout')
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    short = raw[:24]
    try:
        row = observations.add(vault, state, short, 'correction', text + harness, 'Synthetic quote')
        counts['observation'] += row.get('status') == 'added'
    except Exception:
        pass
    try:
        counts['candidate'] += 'candidate' in learning.stage_candidate(state, short, text + harness)
    except Exception:
        pass
print(json.dumps(counts))
'''


class SelectionInstalledTest(SelectionCase):
    native_id = 'installed-conversation'
    request = fixtures.SelectionPolicyTest.request

    def setUp(self):
        super().setUp()
        self.env['BEYIN_UPDATES_OFF'] = '1'
        # The installed entry checks requests against the wall clock.
        self.now = datetime.now(timezone.utc)
        self.sessions = __import__('beyin_v3_selection_session')
        self.project = self.root / 'outside'
        self.project.mkdir()

    # Packages ---------------------------------------------------------------------
    def base_zip(self):
        if not BASE_ZIP:
            self.skipTest('BASE_ZIP is not exported: the old package subtest needs the fixed base')
        base = Path(BASE_ZIP)
        self.assertTrue(base.is_absolute() and base.is_file(), 'BASE_ZIP must name the base package')
        checksum = base.with_name(base.name + '.sha256').read_text(encoding='ascii').split()
        self.assertEqual(checksum[1:], [base.name])
        self.assertEqual(hashlib.sha256(base.read_bytes()).hexdigest(), checksum[0])
        return base

    def unpack(self, package, target):
        with zipfile.ZipFile(package) as archive:
            for info in archive.infolist():
                name = PurePosixPath(info.filename)
                self.assertFalse(name.is_absolute() or '..' in name.parts or '\\' in info.filename,
                                 'unsafe package member')
            archive.extractall(target)
        return target

    def install_base(self):
        package = self.unpack(self.base_zip(), self.root / 'base-package')
        done = run_python(package / 'scripts/install_v3.py',
                          ['--vault', self.vault, '--state', self.state, '--version', '3.0.0'],
                          package, self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.stamp(), '3.0.0')

    def candidate(self):
        path = self.root / 'packages' / 'candidate.zip'
        build_package(path, '3.0.1', self.env)
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def stamp(self):
        return (self.vault / '.beyin-version').read_text(encoding='utf-8').strip()

    def entry(self, args, payload=None, env=None, cwd=None):
        return run_python(self.vault / 'beyin.py', args, cwd or self.vault, env or self.env, payload)

    # Fixtures ---------------------------------------------------------------------
    def enable(self):
        view = self.selection.set_mode(self.ctx, self.selection.inspect_state(self.ctx), 'on')
        self.assertEqual(view['mode'], 'on')

    def open_session(self, native):
        opened = self.sessions.observe(self.ctx, 'claude', 'SessionStart', {
            'hook_event_name': 'SessionStart', 'session_id': native, 'source': 'startup',
            'cwd': str(self.project)})
        self.assertTrue(opened and opened['can_write'])
        return self.sessions.selection_status(self.ctx, 'claude', native, self.project)

    def selective(self, native, kind, op, payload, env=None):
        self.native_id = native
        request = self.request(kind, op, opened=self.open_session(native))
        self.identify(request)
        request['payload'] = payload
        done = self.entry(['selective-write'], request, env=env, cwd=self.project)
        return done.returncode, json.loads(done.stdout or b'{}'), request

    def identify(self, request):
        """A fresh request identity at the wall clock for each installed write."""
        rid, when = fixtures.request_clock(time.time_ns(), lambda bits: secrets.randbits(bits))
        request['selection'].update(request_id=rid, issued_at=when)

    def escapes(self, text):
        script = self.root / 'escapes.py'
        script.write_text(ESCAPES, encoding='utf-8')
        done = subprocess.run([sys.executable, str(script), str(self.vault), str(self.state), text],
                              cwd=self.root, env=self.env, capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        counts = json.loads(done.stdout)
        note = self.entry(['--json', 'note-create'], {'source': 'knowledge/preference.md', 'text': text,
                                                     'metadata': {'kind': 'preference'}})
        counts['sessionless_preference'] = int(note.returncode == 0)
        return counts

    # Tests ------------------------------------------------------------------------
    def test_old_then_new(self):
        self.install_base()
        scripts = self.vault / '.claude/scripts'
        old_mode = (scripts / 'beyin_v3_selection_state.py').exists()
        old_selective = self.entry(['selective-write'], {}).returncode == 0
        old = self.escapes('Synthetic old escape sentence')
        package, _ = self.candidate()
        updated = self.entry(['update', '--package', package])
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertEqual(self.stamp(), '3.0.1')
        self.enable()
        new_mode = (scripts / 'beyin_v3_selection_state.py').exists()
        new = self.escapes('Synthetic new escape sentence')
        # The old package lacks the mode and lets all three original escapes through.
        self.assertEqual((old_mode, old_selective), (False, False))
        self.assertGreater(old['observation'], 0)
        self.assertGreater(old['candidate'], 0)
        self.assertGreater(old['sessionless_preference'], 0)
        self.assertTrue(new_mode)
        self.assertEqual(new, {'observation': 0, 'candidate': 0, 'sessionless_preference': 0})

    def test_no_first_copy(self):
        control = 'Zx23control' + os.urandom(6).hex()
        work = self.root / 'control'
        work.mkdir()
        with probe_writes(work, control) as seen:
            fd, temporary = tempfile.mkstemp(dir=work)
            os.write(fd, control.encode())
            os.close(fd)
            with open(work / 'staged', 'w', encoding='utf-8') as handle:
                handle.write(control)
            os.replace(work / 'staged', work / control)
            os.unlink(work / control)
            os.unlink(temporary)
            with closing(sqlite3.connect(work / 'control.sqlite3')) as db, db:
                db.execute('CREATE TABLE t(x)')
                db.execute('INSERT INTO t VALUES (?)', (control,))
                db.execute('DELETE FROM t')
            subprocess.run([sys.executable, '-c', 'pass', control], check=True, timeout=30)
            # An outbound request is counted before the probe refuses its connection.
            import http.client
            with self.assertRaises(OSError):
                http.client.HTTPConnection('192.0.2.1', 9, timeout=1).request('POST', '/', control)
        control_hits = seen['hits']
        # The deleted copies are gone from disk, yet every first copy was seen.
        self.assertEqual(seen['files'], 0)
        self.assertEqual(seen['network'], 1)
        for channel in ('file', 'path', 'sqlite', 'subprocess', 'outbound'):
            with self.subTest(channel=channel):
                self.assertGreater(control_hits[channel], 0)
        self.assertGreater(sum(control_hits.values()), 0)
        # The same probe inside an installed child process.
        probe = self.root / 'control-probe'
        env = probe_environment(probe, {'control': control}, self.env)
        done = subprocess.run([sys.executable, '-c', (
            'import os, sys; p = sys.argv[1]; open(p, "w").write(sys.argv[2]); os.unlink(p)'),
            str(work / 'child'), control], env=env, capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        child = probe_counts(probe, {'control': control})
        self.assertEqual(child['processes'], 1)
        self.assertGreater(child['hits']['control']['file'], 0)
        self.assertEqual(scan(work, {'control': control})['control'], 0)
        # The selective package: forbidden content leaves no copy anywhere.
        self.install_base()
        package, _ = self.candidate()
        self.assertEqual(self.entry(['update', '--package', package]).returncode, 0)
        self.enable()
        report = exercise_installed(self.vault, self.state, self.env)
        # Every installed command and the web server reported to the probe.
        self.assertEqual(report['probe_processes'], len(report['exits']) + 1)
        # Positive controls: the probe sees an allowed installed write, and the local
        # secret scanner's synthetic hit refuses the request.
        self.assertGreater(report['control_first_copies'], 0)
        self.assertEqual(report['control_files'], 1)
        self.assertEqual(report['statuses']['control'][0], 'written')
        self.assertGreater(report['flagged_scanner_hits'], 0)
        self.assertEqual(report['statuses']['flagged'], ('skipped', 'sensitive'))
        self.assertEqual(report['statuses']['lesson'][0], 'suggested')
        self.assertEqual(report['statuses']['blocked_note'][0], 'skipped')
        # Old content entries and the old browser writes are refused by the selective gate,
        # and the open selective queue skips the blocked conversation without queueing it.
        legacy = {name: code for name, code in report['exits'].items()
                  if name not in ('control', 'flagged', 'lesson', 'blocked_note', 'blocked_prompt',
                                  'queue_enable', 'blocked_queue')}
        self.assertEqual(len(legacy), 11)
        self.assertTrue(all(code != 0 for code in legacy.values()), legacy)
        self.assertEqual({report['statuses'][name] for name in legacy}, {('error', 'invalid_request')})
        self.assertEqual(report['statuses']['queue_enable'][0], 'ok')
        self.assertEqual(report['statuses']['blocked_queue'], ('skipped', 'no_save'))
        self.assertEqual({report['exits'][name] for name in ('control', 'flagged', 'lesson', 'blocked_prompt',
                                                              'queue_enable')}, {0})
        self.assertEqual(report['web'], [(403, 'session_unverified')] * 3)
        self.assertEqual(report['outbound'], 0)
        self.assertEqual(report['blocked_hits'], 0)
        self.assertEqual(report['lesson_elsewhere'], 0)
        self.assertGreater(report['lesson_pool'], 0)
        self.assertEqual((report['network'], report['download']), (0, 'not_called'))
        self.assertEqual((report['independent_logs'], report['independent_logs_changed']), (1, 0))

    def test_package_roundtrip(self):
        probe = self.root / 'roundtrip-probe'
        human = self.vault / 'notes/human.md'
        blocked_text = 'Zx23roundtripblocked' + os.urandom(6).hex()
        # The approved note doubles as the positive control of the installed probe.
        approved_text = 'Synthetic approved knowledge Zx23roundtripcontrol' + os.urandom(6).hex()
        needles = {'blocked': blocked_text, 'control': approved_text}
        env = probe_environment(probe, needles, self.env)
        stamps = []
        totals = {'hits': 0, 'control': 0, 'network': 0, 'download': 'not_called'}

        def drain():
            """Fold the probe reports written so far into totals; return their process count."""
            counted = probe_counts(probe, needles)
            totals['hits'] += sum(counted['hits']['blocked'].values())
            totals['control'] += counted['hits']['control']['file']
            totals['network'] += counted['network']
            if counted['download'] == 'called':
                totals['download'] = 'called'
            return counted['processes']

        self.install_base()
        stamps.append(self.stamp())
        old = self.escapes('Synthetic history sentence')
        self.assertGreater(old['observation'], 0)
        ledgers = {name: (self.state / name).read_bytes()
                   for name in ('observations.jsonl', 'learning-state.jsonl') if (self.state / name).exists()}
        self.assertTrue(ledgers)
        package, digest = self.candidate()
        human.parent.mkdir(parents=True, exist_ok=True)
        human.write_text('# Human note\n\nWritten by the owner.\n', encoding='utf-8')
        human_bytes = human.read_bytes()

        def step(args):
            self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), digest)
            done = self.entry(args, env=env)
            self.assertEqual(done.returncode, 0, done.stderr)
            stamps.append(self.stamp())

        step(['update', '--package', package])
        # Examples from tasks 4-22 through the installed entry.
        self.enable()
        drain()
        code, saved, request = self.selective('roundtrip-allowed', 'knowledge', 'note_create', {
            'source': 'notes/approved.md', 'text': approved_text}, env=env)
        self.assertEqual((code, saved['status']), (0, 'written'), saved)
        self.assertEqual(drain(), 1)
        self.assertGreater(totals['control'], 0)
        approved = self.vault / 'notes/approved.md'
        approved_bytes = approved.read_bytes()
        # A day preference with its first deadline, and a task with its work history.
        code, today, _ = self.selective('roundtrip-today', 'today', 'preference_create', {
            'text': 'Synthetic local runner for today'}, env=env)
        self.assertEqual((code, today['status']), (0, 'written'), today)
        day_note, = self.vault.glob('notes/tercih-*.md')
        sync_module = __import__('beyin_v3_sync')
        first_deadline = sync_module.parse(day_note.read_text(encoding='utf-8'))[0][
            __import__('beyin_v3_timed').UNTIL_KEY]
        self.assertTrue(first_deadline)
        for op, payload in (('task_create', {'id': 'roundtrip-task', 'result': 'Synthetic first result',
                                             'next_step': 'Synthetic next step'}),
                            ('task_update', {'id': 'roundtrip-task', 'result': 'Synthetic second result',
                                             'next_step': 'Synthetic next step', 'expected_revision': 1})):
            code, worked, _ = self.selective('roundtrip-work', 'work', op, payload, env=env)
            self.assertEqual((code, worked['status']), (0, 'written'), (op, worked))
        task = self.vault / 'tasks/roundtrip-task.md'

        def work_history():
            done = self.entry(['--json', 'history', 'roundtrip-task'], env=env)
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)

        history = work_history()
        self.assertEqual([(row['event_type'], row['revision']) for row in history], [('ingest', 1), ('update', 2)])
        kept = {path: path.read_bytes() for path in (day_note, task)}
        drain()
        code, suggested, _ = self.selective('roundtrip-lesson', 'suggestion', 'suggest', {
            'text': 'Synthetic unapproved lesson', 'destination': 'knowledge'}, env=env)
        self.assertEqual(suggested['status'], 'suggested')
        # The lesson call also runs under the first-copy probe.
        self.assertEqual(drain(), 1)
        self.sessions.block_session(self.ctx, 'claude', 'roundtrip-blocked')
        self.native_id = 'roundtrip-blocked'
        blocked = self.request('knowledge', 'note_create',
                               opened=self.sessions.selection_status(self.ctx, 'claude', 'roundtrip-blocked',
                                                                     self.project))
        self.identify(blocked)
        blocked['payload'] = {'source': 'notes/blocked.md', 'text': blocked_text}
        drain()
        self.assertNotEqual(self.entry(['selective-write'], blocked, env=env, cwd=self.project).returncode, 0)
        # The refused call itself ran under the first-copy probe.
        self.assertEqual(drain(), 1)
        queue_before = sorted(path.relative_to(self.state).as_posix() for path in self.state.rglob('*')
                              if 'queue' in path.name or 'intent' in path.name)
        suggestions = __import__('beyin_v3_suggestions')
        self.assertEqual(len(suggestions.rows(self.ctx)), 1)
        # Task 19 contract: package commands stay refused while selective or damaged.
        for mode in ('on', 'config_error'):
            with self.subTest(refused=mode):
                config = self.state / 'selective/config.json'
                saved_config = config.read_bytes()
                if mode == 'config_error':
                    config.write_bytes(b'{')
                for command in (['rollback'], ['recover'], ['update', '--package', package]):
                    done = self.entry(command, env=env)
                    self.assertEqual(done.returncode, 2, command)
                    self.assertEqual(json.loads(done.stdout)['reason'], 'invalid_request')
                config.write_bytes(saved_config)
                self.assertEqual(self.stamp(), '3.0.1')
        # The owner first turns selective recording off on purpose (spec section 11).
        view = self.selection.set_mode(self.ctx, self.selection.inspect_state(self.ctx), 'off')
        self.assertEqual(view['mode'], 'off')
        self.assertEqual(suggestions.rows(self.ctx), [])

        step(['rollback'])
        # The old validator opens and runs without the selective modules.
        self.assertFalse((self.vault / '.claude/scripts/beyin_v3_selection_state.py').exists())
        doctor = self.entry(['--json', 'doctor'], env=env)
        self.assertIn(doctor.returncode, (0, 4), doctor.stderr)
        sync = self.entry(['--json', 'sync'], env=env)
        self.assertEqual(sync.returncode, 0, sync.stderr)
        moved = sorted(path.relative_to(self.state).as_posix() for path in self.state.rglob('*')
                       if 'queue' in path.name or 'intent' in path.name)
        self.assertEqual(moved, queue_before)

        step(['update', '--package', package])
        # Reopening through the supported setting starts a new generation.
        self.enable()
        published = sorted(path.relative_to(self.vault).as_posix() for path in self.vault.rglob('*.md'))
        drain()
        replay = self.entry(['selective-write'], request, env=env, cwd=self.project)
        self.assertEqual(drain(), 1)
        self.assertNotIn(json.loads(replay.stdout or b'{}').get('status'), ('written', 'succeeded'))
        code, fresh, _ = self.selective('roundtrip-allowed-again', 'knowledge', 'note_create', {
            'source': 'notes/approved.md', 'text': approved_text}, env=env)
        self.assertNotIn(fresh['status'], ('written', 'succeeded'), fresh)
        reconcile = self.entry(['--json', 'sync'], env=env)
        self.assertEqual(reconcile.returncode, 0, reconcile.stderr)
        second_publish = int(sorted(path.relative_to(self.vault).as_posix()
                                    for path in self.vault.rglob('*.md')) != published)
        drain()
        blocked_hits = (totals['hits'] + scan(self.vault, {'b': blocked_text})['b']
                        + scan(self.state, {'b': blocked_text})['b'])
        self.assertEqual((blocked_hits, second_publish), (0, 0))
        self.assertEqual(stamps, ['3.0.0', '3.0.1', '3.0.0', '3.0.1'])
        self.assertEqual(totals['download'], 'not_called')
        self.assertEqual(totals['network'], 0)
        self.assertEqual(human.read_bytes(), human_bytes)
        self.assertEqual(approved.read_bytes(), approved_bytes)
        # The first deadline and the work history survive rollback and the second update.
        for path, raw in kept.items():
            self.assertEqual(path.read_bytes(), raw, path.name)
        self.assertEqual(sync_module.parse(day_note.read_text(encoding='utf-8'))[0][
            __import__('beyin_v3_timed').UNTIL_KEY], first_deadline)
        self.assertEqual(work_history(), history)
        for name, raw in ledgers.items():
            self.assertEqual((self.state / name).read_bytes(), raw, name)

    def test_selective_write_skips_secrets_from_any_folder(self):
        # selective-write is outside OUTSIDE_SECRET_COMMANDS: it scans the whole request
        # itself, inside and outside the vault, and skips it. The key is synthetic.
        from v3_package_helpers import install
        key = 'AKIA' + 'SYNTHETICKEY0042'
        done = install(self.vault, self.state, self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.enable()
        for label, cwd in (('outside', self.project), ('inside', self.vault)):
            self.project = cwd
            with self.subTest(folder=label):
                for kind, op, payload in (
                        ('knowledge', 'note_create', {'source': f'notes/{label}.md', 'text': 'Token ' + key}),
                        ('suggestion', 'suggest', {'text': 'Use ' + key, 'destination': 'knowledge'})):
                    self.native_id = f'secret-{label}-{op}'
                    request = self.request(kind, op, opened=self.open_session(self.native_id))
                    self.identify(request)
                    request['payload'] = payload
                    result = self.entry(['selective-write'], request, cwd=cwd)
                    self.assertNotIn(key.encode(), result.stdout + result.stderr)
                    self.assertEqual(json.loads(result.stdout)['status'], 'skipped', op)
                    self.assertEqual(json.loads(result.stdout)['reason'], 'sensitive', op)
        self.assertEqual(scan(self.vault, {'k': key})['k'] + scan(self.state, {'k': key})['k'], 0)

    def test_bounded_suite_contract(self):
        from contextlib import redirect_stdout
        import importlib.util
        import io
        from unittest.mock import patch
        import threading

        from v3_package_helpers import ROOT
        spec = importlib.util.spec_from_file_location('run_v3_tests_contract', ROOT / 'scripts/run_v3_tests.py')
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        synthetic = self.root / 'synthetic'
        (synthetic / 'tests').mkdir(parents=True)
        for name in ('v3_alpha_test.py', 'v3_beta_test.py', 'v3_gamma_test.py'):
            (synthetic / 'tests' / name).write_text(
                'import unittest\nclass T(unittest.TestCase):\n'
                '    def test_kept(self): pass\n    def test_wide(self): pass\n', encoding='utf-8')
        calls, lock, active, peak = [], threading.Lock(), [0], [0]

        def observed(args, **kwargs):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            try:
                time.sleep(0.05)
                calls.append((args[1:], kwargs['env'].get('BEYIN_V3_TEST_MAX_ACTIVE')))
                return subprocess.CompletedProcess(args, 0, b'', b'')
            finally:
                with lock:
                    active[0] -= 1

        stress = {'v3_beta_test.T.test_wide': 'synthetic wide race'}
        with patch.object(runner, 'ROOT', synthetic), patch.object(runner, 'BOUNDED_STRESS', stress), \
                patch.object(runner.compileall, 'compile_dir', return_value=True), \
                patch.object(runner.subprocess, 'run', side_effect=observed), \
                patch.object(runner.os, 'cpu_count', return_value=8):
            printed = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
            with redirect_stdout(printed):
                self.assertEqual(runner.main(['--jobs', '1', '--bounded-internal']), 0)
            printed.flush()
            text = printed.buffer.getvalue().decode('utf-8')
            bounded, calls[:] = list(calls), []
            self.assertIn('Çalıştırılmadı: v3_beta_test.T.test_wide (synthetic wide race)', text)
            self.assertIn('1 stress tests not run', text)
            self.assertEqual(runner.main(['--jobs', '4']), 0)
            default = list(calls)
            with self.assertRaises(SystemExit):
                runner.main(['--jobs', '2', '--bounded-internal'])
        modules = lambda rows: sorted(args[-1] for args, _ in rows)
        self.assertEqual(modules(bounded), modules(default))
        self.assertEqual({budget for _, budget in bounded}, {'2'})
        self.assertEqual({budget for _, budget in default}, {None})
        self.assertTrue(all('--bounded-module' in args for args, _ in bounded))
        self.assertFalse(any('--bounded-module' in args for args, _ in default))
        # One outer worker in the bounded run: measured again without the default run.
        active[0] = peak[0] = 0
        calls.clear()
        with patch.object(runner, 'ROOT', synthetic), patch.object(runner, 'BOUNDED_STRESS', stress), \
                patch.object(runner.compileall, 'compile_dir', return_value=True), \
                patch.object(runner.subprocess, 'run', side_effect=observed):
            runner.main(['--jobs', '1', '--bounded-internal'])
        self.assertEqual(peak[0], 1)
        # The module process skips only the registered wide test, with its reason.
        child = synthetic / 'child.py'
        child.write_text(
            'import sys, runpy\n'
            f'sys.argv = [{str(ROOT / "scripts/run_v3_tests.py")!r}, "--bounded-module", "v3_beta_test.py"]\n'
            f'module = runpy.run_path(sys.argv[0], run_name="contract")\n'
            'module["BOUNDED_STRESS"].clear()\n'
            'module["BOUNDED_STRESS"]["v3_beta_test.T.test_wide"] = "synthetic wide race"\n'
            'module["ROOT"] = __import__("pathlib").Path.cwd()\n'
            'module["bounded_module"]("v3_beta_test.py")\n', encoding='utf-8')
        done = subprocess.run([sys.executable, str(child)], cwd=synthetic, capture_output=True, timeout=60,
                              env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(b'skipped=1', done.stderr)
        self.assertIn(b'test_wide', done.stderr)
        self.assertIn('synthetic wide race'.encode(), done.stderr)
        self.assertIn(b'test_kept (v3_beta_test.T.test_kept) ... ok', done.stderr)
        # The helper caps a wider race without starting a third worker.
        from v3_selection_helpers import max_active, shares
        self.assertEqual((max_active(8, '2'), max_active(8, '16'), max_active(1, '2')), (2, 8, 1))
        self.assertEqual(shares(45, 2), [23, 22])
        self.assertEqual(sum(shares(12, 2)), 12)
        with self.assertRaises(ValueError):
            max_active(8, '1')

    def test_registered_stress_tests_exist(self):
        import importlib.util
        import unittest

        from v3_package_helpers import ROOT
        spec = importlib.util.spec_from_file_location('run_v3_tests_registry', ROOT / 'scripts/run_v3_tests.py')
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        loader = unittest.TestLoader()
        for test_id in runner.BOUNDED_STRESS:
            with self.subTest(test_id):
                module, cls, method = test_id.split('.')
                self.assertTrue((ROOT / 'tests' / (module + '.py')).is_file())
                source = (ROOT / 'tests' / (module + '.py')).read_text(encoding='utf-8')
                self.assertIn(f'class {cls}(', source)
                self.assertIn(f'def {method}(', source)
                # The registered identity loads as exactly that test.
                loaded = list(loader.loadTestsFromName(test_id))
                self.assertEqual([test.id() for test in loaded], [test_id])
                self.assertEqual(loader.errors, [])
