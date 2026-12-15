"""Selective writing returns fixed results and retains only active fault markers."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import importlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from v3_package_helpers import ROOT, install, run_python
from v3_selection_helpers import SelectionCase


RUNTIME = ROOT / 'template/.claude/scripts'
MODULE = 'beyin_v3_selection_result'
PENDING = 'source_written_pending_index'
REF_A = '44a0cb25e5b44cbb87e2af401082a04d'
REF_B = '073d4b718ffb44b9b9aa9f3d1872f06e'
REF_C = 'cfa43fb4ad2c42378491d30d0f17e841'
SESSION = 'fixture-session'
SKIP_REASONS = ('no_save', 'transient', 'ambiguous_scope', 'conflict', 'expired',
                'sensitive', 'session_closed')
ERROR_REASONS = ('config_error', 'session_unverified', 'invalid_request', 'storage_error',
                 'lock_timeout', 'internal_error')


class SelectionResultTest(SelectionCase):
    def setUp(self):
        super().setUp()
        if not (RUNTIME / (MODULE + '.py')).is_file():
            self.fail('Selective result interface is missing')
        self.result = importlib.import_module(MODULE)
        for member in ('outcome', 'recovered'):
            if not callable(getattr(self.result, member, None)):
                self.fail('Missing selective result interface: ' + member)
        self.enable(self.ctx)
        self.db = self.state / 'selective/faults.sqlite3'

    def enable(self, ctx):
        view = self.selection.set_mode(ctx, self.selection.inspect_state(ctx), 'on')
        self.assertEqual(view['mode'], 'on')

    def error(self, reason='storage_error', *, ctx=None, harness='claude', session=SESSION):
        return self.result.outcome(ctx or self.ctx, harness, session, 'error', reason, 'note')

    def partial(self, ref):
        return self.result.outcome(self.ctx, 'claude', SESSION, 'partial', PENDING, 'note', ref=ref)

    def start_probe(self, action, *args):
        process = subprocess.Popen(
            [sys.executable, __file__, action, str(RUNTIME), str(self.vault), str(self.state), *map(str, args)],
            cwd=ROOT, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.close_probe, process)
        return process

    @staticmethod
    def close_probe(process):
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)

    def finish_probe(self, process):
        output, errors = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(errors, '')
        return output

    def test_notify_once(self):
        ready = [self.root / 'first-ready', self.root / 'second-ready']
        processes = [self.start_probe('fault', marker) for marker in ready]
        deadline = time.monotonic() + 5
        while not all(marker.exists() for marker in ready) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(all(marker.exists() for marker in ready))
        for process in processes:
            process.stdin.write('start\n')
            process.stdin.flush()
        notices = sorted(
            (json.loads(self.finish_probe(process))['notify'] for process in processes),
            reverse=True,
        )
        success = self.result.outcome(self.ctx, 'claude', SESSION, 'written', 'written', 'task')
        self.assertFalse(success['notify'])
        notices.append(self.error()['notify'])
        skipped = self.result.outcome(self.ctx, 'claude', SESSION, 'skipped', 'no_save', 'note')
        self.assertFalse(skipped['notify'])
        notices.append(self.error()['notify'])
        self.result.recovered(self.ctx, 'claude', SESSION, 'storage_error')
        notices.append(self.error()['notify'])
        self.assertEqual(notices, [True, False, False, False, True])

    def test_independent_fault_keys(self):
        other = self.context('other')
        self.enable(other)
        cases = ({}, {'ctx': other}, {'harness': 'codex'}, {'session': 'other-session'},
                 {'session': None}, {'reason': 'config_error'})
        for case in cases:
            with self.subTest(case=tuple(case)):
                self.assertTrue(self.error(**case)['notify'])
                self.assertFalse(self.error(**case)['notify'])
        self.assertFalse(self.error(session='')['notify'])
        self.result.recovered(self.ctx, 'codex', SESSION, 'storage_error')
        self.assertFalse(self.error()['notify'])

    def test_public_fields(self):
        error = self.error()
        self.assertEqual(set(error), {'status', 'reason', 'notify', 'target_kind'})
        self.assertEqual(error, dict(status='error', reason='storage_error', notify=True, target_kind='note'))
        for status in ('written', 'queued', 'suggested', 'unchanged'):
            with self.subTest(status=status):
                actual = self.result.outcome(self.ctx, 'claude', SESSION, status, status, 'note', ref=REF_A)
                expected = dict(status=status, reason=status, notify=False, target_kind='note')
                if status == 'written':
                    expected['ref'] = REF_A
                self.assertEqual(actual, expected)
        self.assertEqual(self.partial(REF_B),
                         dict(status='partial', reason=PENDING, notify=True, target_kind='note', ref=REF_B))

    def test_closed_reasons(self):
        for status, reasons in (('skipped', SKIP_REASONS), ('error', ERROR_REASONS)):
            for reason in reasons:
                with self.subTest(status=status, reason=reason):
                    expected = dict(status=status, reason=reason, notify=(status == 'error'), target_kind='note')
                    self.assertEqual(self.result.outcome(self.ctx, 'claude', SESSION, status, reason, 'note',
                                                         ref=REF_A), expected)
                    expected['notify'] = False
                    self.assertEqual(self.result.outcome(self.ctx, 'claude', SESSION, status, reason, 'note'),
                                     expected)

    def test_foreign_values_are_redacted(self):
        marker = 'fixture text with spaces'
        stderr, stdout = io.StringIO(), io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(stdout):
            expected = dict(status='error', reason='internal_error', notify=True, target_kind='none')
            self.assertEqual(self.result.outcome(self.ctx, marker, marker, marker, marker, marker, ref=marker),
                             expected)
            self.assertEqual(self.result.outcome(self.ctx, 'claude', marker, 'written', 'written', 'note',
                                                 ref=marker),
                             dict(status='written', reason='written', notify=False, target_kind='note'))
            self.assertEqual(self.result.outcome(self.ctx, 'claude', marker, 'written', 'no_save', 'note'),
                             dict(status='error', reason='internal_error', notify=True, target_kind='note'))
            self.assertTrue(self.error()['notify'])
            self.assertTrue(self.partial(REF_A)['notify'])
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ('', ''))
        stored = self.db.read_bytes()
        for value in (marker, SESSION, REF_A):
            self.assertNotIn(value.encode(), stored)

    def test_policy_and_success_leave_store_absent(self):
        self.result.outcome(self.ctx, 'claude', SESSION, 'skipped', 'sensitive', 'note')
        self.result.outcome(self.ctx, 'claude', SESSION, 'written', 'written', 'note', ref=REF_A)
        self.result.recovered(self.ctx, 'claude', SESSION, 'storage_error')
        self.assertFalse(self.db.exists())

    def test_partial_recovers_only_matching_sources(self):
        notices = [self.partial(REF_A)['notify'], self.partial(REF_B)['notify']]
        self.result.recovered(self.ctx, 'claude', SESSION, PENDING)
        self.result.recovered(self.ctx, 'claude', SESSION, PENDING, ref=REF_C)
        self.result.recovered(self.ctx, 'codex', SESSION, PENDING, ref=REF_A)
        notices.append(self.partial(REF_A)['notify'])
        self.result.recovered(self.ctx, 'claude', SESSION, PENDING, ref=REF_A)
        notices.append(self.partial(REF_B)['notify'])
        self.result.recovered(self.ctx, 'claude', SESSION, PENDING, ref=REF_B)
        notices.append(self.partial(REF_C)['notify'])
        self.assertEqual(notices, [True, False, False, False, True])

    def test_partial_without_public_ref(self):
        first = self.partial(None)
        self.assertEqual(first, dict(status='partial', reason=PENDING, notify=True, target_kind='note'))
        self.assertFalse(self.partial(REF_A)['notify'])
        self.assertFalse(self.partial(None)['notify'])
        self.result.recovered(self.ctx, 'claude', SESSION, PENDING)
        self.assertFalse(self.partial(REF_A)['notify'])
        self.result.recovered(self.ctx, 'claude', SESSION, PENDING, ref=REF_A)
        self.assertTrue(self.partial(None)['notify'])

    def test_broken_configuration_uses_only_bound_state(self):
        (self.db.parent / 'config.json').write_text('{', encoding='ascii')
        self.assertEqual(self.selection.inspect_state(self.ctx)['mode'], 'config_error')
        self.assertTrue(self.error('config_error')['notify'])
        self.assertFalse(self.error('config_error')['notify'])
        foreign = self.context('foreign')
        swapped = self.selection.Context(self.vault, foreign.state, self.ctx.now)
        self.assertTrue(self.error('config_error', ctx=swapped)['notify'])
        self.assertFalse((foreign.state / 'selective').exists())
        self.assertTrue(self.error('config_error', ctx=foreign)['notify'])
        self.assertFalse((foreign.state / 'selective').exists())

    @unittest.skipUnless(os.name == 'posix', 'POSIX file permissions')
    def test_permission_denied_preserves_notice(self):
        if os.geteuid() == 0:
            self.skipTest('Root can write through POSIX file modes')
        directory = self.db.parent
        directory.chmod(0o500)
        try:
            self.assertTrue(self.error()['notify'])
            self.assertFalse(self.db.exists())
        finally:
            directory.chmod(0o700)
        self.assertTrue(self.error()['notify'])
        self.assertFalse(self.error()['notify'])
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(os.name == 'posix', 'POSIX links')
    def test_linked_fault_files_are_not_opened(self):
        external = self.root / 'external'
        expected = b'fixture outside the bound state'
        external.write_bytes(expected)
        self.db.symlink_to(external)
        with patch.object(sqlite3, 'connect', side_effect=AssertionError):
            self.assertTrue(self.error()['notify'])
        self.db.unlink()
        self.assertTrue(self.error()['notify'])
        self.db.with_name(self.db.name + '-journal').symlink_to(external)
        with patch.object(sqlite3, 'connect', side_effect=AssertionError):
            self.assertTrue(self.error()['notify'])
        self.assertEqual(external.read_bytes(), expected)

    def test_disk_full_preserves_notice(self):
        connect = sqlite3.connect
        failure_codes = []

        class SmallDatabase(sqlite3.Connection):
            def execute(self, sql, *args):
                try:
                    return super().execute(sql, *args)
                except sqlite3.OperationalError as exc:
                    failure_codes.append(exc.sqlite_errorcode)
                    raise

        def open_small(*args, **kwargs):
            db = connect(*args, **kwargs, factory=SmallDatabase)
            db.execute('PRAGMA max_page_count = 1')
            return db

        with patch.object(sqlite3, 'connect', side_effect=open_small):
            self.assertTrue(self.error()['notify'])
        self.assertIn(sqlite3.SQLITE_FULL, failure_codes)
        self.assertTrue(self.error()['notify'])
        self.assertFalse(self.error()['notify'])

    def test_notice_does_not_wait_for_vault_lock(self):
        from beyin_v3_notes import vault_locked

        with vault_locked(self.vault):
            process = self.start_probe('lock-timeout')
            self.assertEqual(json.loads(self.finish_probe(process)), [True, False])
        self.result.recovered(self.ctx, 'claude', SESSION, 'lock_timeout')
        self.assertTrue(self.error('lock_timeout')['notify'])

    def test_busy_fault_store_preserves_notice(self):
        self.assertTrue(self.error('config_error')['notify'])
        with closing(sqlite3.connect(self.db)) as holder:
            holder.execute('BEGIN IMMEDIATE')
            self.assertTrue(self.error()['notify'])
        self.assertTrue(self.error()['notify'])
        self.assertFalse(self.error()['notify'])

    def test_installed_result_matches_source(self):
        installed = self.context('installed')
        self.enable(installed)
        setup = install(installed.vault, installed.state, self.env)
        self.assertEqual(setup.returncode, 0)
        runtime = installed.vault / '.claude/scripts'
        probe = run_python(__file__, ('fault', runtime, installed.vault, installed.state), ROOT, self.env)
        self.assertEqual(probe.returncode, 0)
        self.assertEqual(probe.stderr, b'')
        self.assertEqual(json.loads(probe.stdout), self.error())


def probe(action, runtime, vault, state, ready=None):
    sys.path.insert(0, runtime)
    from beyin_v3_notes import NoteConflict, vault_locked
    from beyin_v3_selection_result import outcome
    from beyin_v3_selection_state import Context

    ctx = Context(Path(vault), Path(state), lambda: datetime(2026, 12, 14, 10, tzinfo=timezone.utc))
    if action == 'fault':
        if ready is not None:
            Path(ready).touch()
            sys.stdin.readline()
        print(json.dumps(outcome(ctx, 'claude', SESSION, 'error', 'storage_error', 'note')))
        return
    try:
        with vault_locked(ctx.vault, timeout=0):
            raise AssertionError('Expected the vault lock to be busy')
    except NoteConflict:
        with patch('beyin_v3_notes.vault_locked', side_effect=AssertionError):
            notices = [outcome(ctx, 'claude', SESSION, 'error', 'lock_timeout', 'note')['notify']
                       for _ in range(2)]
        print(json.dumps(notices))


if __name__ == '__main__':
    if len(sys.argv) in (5, 6) and sys.argv[1] in ('fault', 'lock-timeout'):
        probe(*sys.argv[1:])
    else:
        unittest.main()
