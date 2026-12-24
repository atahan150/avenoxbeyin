"""The private acceptance ledger is shared by every managed route."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
import importlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import UUID

from v3_package_helpers import ROOT
from v3_selection_helpers import SelectionCase
import v3_selection_policy_test as fixtures


def attempt(ctx, request, route, finish_status=None):
    import beyin_v3_notes as notes
    import beyin_v3_selection as policy

    with notes.vault_locked(ctx.vault):
        args = (ctx, request['selection'], request['op'], request['payload'])
        if not (ROOT / 'template/.claude/scripts/beyin_v3_selection_store.py').is_file():
            return policy.evaluate(*args)
        import beyin_v3_selection_store as store

        decision = policy.evaluate(*args, check_freshness=False)
        if not decision.get('accepted'):
            return decision
        with closing(store.open_store(ctx)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            result = store.reserve(db, ctx, request, route, decision['target'] or {})
            if finish_status and result.get('accepted'):
                store.finish(db, result['key'], finish_status)
            return result


class SelectionStoreTest(SelectionCase):
    native_id = fixtures.SelectionPolicyTest.native_id
    mode = fixtures.SelectionPolicyTest.mode
    open_session = fixtures.SelectionPolicyTest.open_session
    request = fixtures.SelectionPolicyTest.request

    def setUp(self):
        super().setUp()
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.mode()
        self.open_session()
        self.db_path = self.state / 'selective/suggestions.sqlite3'
        self.key_path = self.state / 'selective/store-key.bin'
        self.enterContext(fixtures.working_directory(self.project))
        self.sequence = 0

    def store(self):
        name = 'beyin_v3_selection_store'
        self.assertTrue((ROOT / 'template/.claude/scripts' / (name + '.py')).is_file(),
                        'The shared private store is missing')
        return importlib.import_module(name)

    def timed_request(self, seconds=0, *, kind='knowledge', op='note_create'):
        self.sequence += 1
        view = self.sessions.selection_status(self.ctx, 'claude', self.native_id, self.project)
        request = self.request(kind, op, opened=view)
        milliseconds = int(self.now.timestamp()) * 1000 + round(seconds * 1000)
        identity, issued = fixtures.request_clock(milliseconds * 1_000_000, lambda bits: self.sequence)
        request['selection'].update(request_id=identity, issued_at=issued)
        return request

    def test_first_acceptance(self):
        for direction in (-1, 1):
            answers = [attempt(self.ctx, self.timed_request(direction * offset), 'direct')
                       for offset in (300, 300.001)]
            accepted = [answer.get('accepted', False) for answer in answers]
            self.assertEqual(accepted, [True, False])
            self.assertEqual(answers[1]['reason'], 'expired')

        request = self.timed_request()
        self.assertTrue(attempt(self.ctx, request, 'direct', 'pending').get('accepted'))
        self.now += timedelta(seconds=301)
        refreshed = deepcopy(request)
        refreshed['selection']['issued_at'] = self.timed_request()['selection']['issued_at']
        self.assertEqual(attempt(self.ctx, refreshed, 'direct')['reason'], 'invalid_request')
        bad_variant = deepcopy(request)
        original = UUID(request['selection']['request_id'])
        bad_variant['selection']['request_id'] = str(UUID(int=original.int & ~(0b11 << 62)))
        self.assertEqual(attempt(self.ctx, bad_variant, 'direct')['reason'], 'invalid_request')
        self.now += timedelta(days=30, seconds=-302)
        self.assertEqual(attempt(self.ctx, request, 'direct')['reason'], 'conflict')
        self.now += timedelta(seconds=1)
        exact = attempt(self.ctx, request, 'direct')
        self.assertEqual(exact['reason'], 'expired')
        self.assertFalse(exact.get('accepted', False))
        with closing(self.store().open_store(self.ctx, readonly=True)) as db:
            row = db.execute('SELECT fingerprint, status FROM requests WHERE request_id=?',
                             (request['selection']['request_id'],)).fetchone()
            self.assertEqual(tuple(row), (None, 'pending'))

    def test_once_across_routes(self):
        first = self.timed_request()
        second = self.timed_request(kind='work', op='task_create')
        second['selection'].update({key: first['selection'][key] for key in ('request_id', 'issued_at')})
        self.native_id = 'fixture-conversation-2'
        self.open_session()
        second['selection']['session'] = self.native_id
        code = """
from datetime import datetime
import json
from pathlib import Path
import sys
from v3_selection_store_test import attempt
from beyin_v3_selection_state import Context

vault, state = map(Path, sys.argv[1:3])
ctx = Context(vault, state, lambda: datetime.fromisoformat(sys.argv[3]))
decision = attempt(ctx, json.load(sys.stdin), sys.argv[4])
print(json.dumps({key: decision[key] for key in ('accepted', 'reason') if key in decision}))
"""
        env = dict(self.env, PYTHONPATH=os.pathsep.join(map(str, [
            ROOT / 'tests', ROOT / 'template/.claude/scripts'])))
        jobs = []
        try:
            for route in ('direct', 'queue'):
                jobs.append(subprocess.Popen(
                    [sys.executable, '-c', code, str(self.vault), str(self.state),
                     self.now.isoformat(), route], cwd=self.project, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            for job, request in zip(jobs, (first, second)):
                job.stdin.write(json.dumps(request).encode())
                job.stdin.close()
                job.stdin = None
            replies = []
            for job in jobs:
                stdout, stderr = job.communicate(timeout=20)
                self.assertEqual((job.returncode, stderr), (0, b''))
                replies.append(json.loads(stdout))
        finally:
            for job in jobs:
                if job.poll() is None:
                    job.kill()
                job.communicate()
        reservations = sum(reply.get('accepted', False) for reply in replies)
        self.assertEqual(reservations, 1)
        second = next(reply for reply in replies if not reply.get('accepted'))
        self.assertEqual(second['reason'], 'conflict')

        self.native_id = fixtures.SelectionPolicyTest.native_id
        third = self.timed_request(kind='suggestion', op='suggest')
        third['selection'].update({key: first['selection'][key] for key in ('request_id', 'issued_at')})
        self.assertEqual(attempt(self.ctx, third, 'suggestion')['reason'], 'conflict')

    def test_late_replay(self):
        request = self.timed_request()
        self.assertTrue(attempt(self.ctx, request, 'direct', 'written').get('accepted'))
        self.now += timedelta(seconds=301)
        repeated = attempt(self.ctx, request, 'direct')
        self.assertFalse(repeated.get('accepted', False))
        self.assertEqual(repeated['status'], 'unchanged')
        with closing(self.store().open_store(self.ctx, readonly=True)) as db:
            reservations = db.execute('SELECT count(*) FROM requests').fetchone()[0]
        self.assertEqual(reservations, 1)
        self.sessions.block_session(self.ctx, 'claude', self.native_id)
        self.assertEqual(attempt(self.ctx, request, 'direct')['reason'], 'no_save')

    def test_preference_deadline_uses_first_server_clock(self):
        request = self.timed_request(-100, kind='today', op='preference_create')
        timed = importlib.import_module('beyin_v3_timed')
        first_at = self.now
        deadline = '2026-12-15T00:00:00Z'
        with patch.object(timed, 'next_local_day_start', return_value=deadline) as end_of_day:
            first = attempt(self.ctx, request, 'queue', 'queued')
            self.assertTrue(first['accepted'])
            self.now += timedelta(seconds=301)
            repeated = attempt(self.ctx, request, 'queue')
            self.assertEqual(repeated['accepted_at'], first_at)
            self.assertEqual(repeated['expires_at'], deadline)
            self.now = datetime.fromisoformat(deadline)
            self.assertEqual(attempt(self.ctx, request, 'queue')['reason'], 'expired')
        end_of_day.assert_called_once_with(first_at)

    def test_request_fields_are_bound(self):
        request = self.timed_request()
        request['payload']['text'] = 'The fixture measures purple blocks.'
        self.assertTrue(attempt(self.ctx, request, 'direct', 'written')['accepted'])
        alternate = deepcopy(request)
        alternate['payload'] = dict(reversed(list(request['payload'].items())))
        self.assertEqual(attempt(self.ctx, alternate, 'direct')['status'], 'unchanged')
        self.assertEqual(attempt(self.ctx, request, 'queue')['reason'], 'conflict')
        for field, replacement in (('source', 'notes/different.md'), ('text', 'Different fixture body.')):
            alternate = deepcopy(request)
            alternate['payload'][field] = replacement
            self.assertEqual(attempt(self.ctx, alternate, 'direct')['reason'], 'conflict')
        self.native_id = 'fixture-conversation-other'
        self.open_session()
        alternate = deepcopy(request)
        alternate['selection']['session'] = self.native_id
        self.assertEqual(attempt(self.ctx, alternate, 'direct')['reason'], 'conflict')
        stored = self.db_path.read_bytes()
        self.assertFalse(any(value.encode() in stored for value in request['payload'].values()))

    def test_pool_and_acceptance_share_a_transaction(self):
        notes = importlib.import_module('beyin_v3_notes')
        store = self.store()
        request = self.timed_request(kind='suggestion', op='suggest')
        with notes.vault_locked(self.vault), closing(store.open_store(self.ctx)) as db:
            for commit in (False, True):
                db.execute('BEGIN IMMEDIATE')
                result = store.reserve(db, self.ctx, request, 'suggestion', {})
                self.assertTrue(result['accepted'])
                row_id = 'fixture-row'
                db.execute(
                    'INSERT INTO suggestions VALUES (?, 1, ?, ?, ?, ?, 1, 1, 1, NULL, 2)',
                    (row_id, 'Sample lesson', 'sample lesson', 'global', 'knowledge'))
                db.execute('UPDATE requests SET suggestion_id=? WHERE vault_id=? AND harness=? AND request_id=?',
                           (row_id, *result['key']))
                store.finish(db, result['key'], 'suggested')
                if os.name == 'posix':
                    journal = self.db_path.with_name(self.db_path.name + '-journal')
                    self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o600)
                if commit:
                    db.commit()
                else:
                    db.rollback()
                count = db.execute('SELECT count(*) FROM requests JOIN suggestions ON suggestion_id=id').fetchone()[0]
                self.assertEqual(count, int(commit))

    def test_private_store(self):
        store = self.store()
        with closing(store.open_store(self.ctx, readonly=True)) as db:
            self.assertEqual(db.execute('PRAGMA secure_delete').fetchone()[0], 1)
            self.assertEqual(db.execute('PRAGMA temp_store').fetchone()[0], 2)
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
            with self.assertRaises(sqlite3.OperationalError):
                db.execute('DELETE FROM requests')
        self.assertTrue(self.key_path.is_file())

        request = self.timed_request()
        self.assertTrue(attempt(self.ctx, request, 'direct', 'written')['accepted'])
        sync = importlib.import_module('beyin_v3_sync')
        index = self.state / 'memory.sqlite3'
        (self.vault / 'Fixture.md').write_text('# Fixture\n\nA synthetic ordinary note.\n', encoding='utf-8')
        for _ in range(2):
            sync.SyncEngine(self.vault, self.state).sync(index_only=True)
            self.assertTrue(index.is_file())
            index.unlink()
        self.assertEqual(attempt(self.ctx, request, 'direct')['status'], 'unchanged')

        inside = replace(self.ctx, state=self.vault / 'state')
        inside.state.mkdir()
        with self.assertRaises(store.StoreError):
            store.open_store(inside)
        original_lstat = Path.lstat

        def denied(path):
            if path == self.key_path:
                raise PermissionError
            return original_lstat(path)

        with patch.object(Path, 'lstat', denied):
            with self.assertRaises(store.StoreError):
                store.open_store(self.ctx)
        self.key_path.unlink()
        broken = self.selection.inspect_state(self.ctx)
        self.assertEqual(broken['mode'], 'config_error')
        self.assertEqual(self.selection.set_mode(self.ctx, broken, 'on')['code'], 409)
        with self.assertRaises(store.StoreError):
            store.open_store(self.ctx)
        self.assertFalse(self.key_path.exists())
        self.assertEqual(self.selection.set_mode(self.ctx, broken, 'on', recover=True)['mode'], 'on')
        self.assertEqual(attempt(self.ctx, request, 'direct')['reason'], 'session_unverified')
        self.db_path.write_bytes(b'broken synthetic database')
        with self.assertRaises(store.StoreError):
            store.open_store(self.ctx)
        self.assertEqual(self.db_path.stat().st_size, len(b'broken synthetic database'))

    def test_recovery_accepts_new_session_after_missing_database(self):
        self.check_recovery_accepts_new_session('missing_database')

    def test_recovery_accepts_new_session_after_corrupt_database(self):
        self.check_recovery_accepts_new_session('corrupt_database')

    def test_recovery_accepts_new_session_after_missing_key(self):
        self.check_recovery_accepts_new_session('missing_key')

    def check_recovery_accepts_new_session(self, damage):
        old_requests = [self.timed_request(offset) for offset in (0, 300)]
        for request in old_requests:
            self.assertTrue(attempt(self.ctx, request, 'direct', 'written')['accepted'])
        if damage == 'missing_database':
            self.db_path.unlink()
        elif damage == 'corrupt_database':
            self.db_path.write_bytes(b'broken synthetic database')
        else:
            self.key_path.unlink()
        broken = self.selection.inspect_state(self.ctx, verify_store=True)
        self.assertEqual(broken['mode'], 'config_error')
        recovered = self.selection.set_mode(self.ctx, broken, 'on', recover=True)
        self.assertEqual(recovered['mode'], 'on')
        self.native_id = 'fixture-conversation-after-' + damage
        self.open_session()
        current = self.timed_request()

        for request in old_requests:
            self.assertEqual(attempt(self.ctx, request, 'direct')['reason'], 'session_unverified')
            old_session = deepcopy(request)
            old_session['selection']['generation'] = current['selection']['generation']
            self.assertEqual(attempt(self.ctx, old_session, 'direct')['reason'], 'session_unverified')
            old_config = deepcopy(request)
            old_config['selection']['session'] = current['selection']['session']
            old_config['selection']['generation']['generation'] = recovered['generation']
            self.assertEqual(attempt(self.ctx, old_config, 'direct')['reason'], 'conflict')

        result = attempt(self.ctx, current, 'direct', 'written')
        self.assertIs(result['accepted'], True, result.get('reason'))
        self.assertEqual(attempt(self.ctx, current, 'direct')['status'], 'unchanged')

    def test_preexisting_recovery_cutoff_does_not_block_new_requests(self):
        cutoff = (int(self.now.timestamp()) + 300) * 1_000_000
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('UPDATE identity SET reject_issued_through=? WHERE slot=1', (cutoff,))
        self.assertTrue(attempt(self.ctx, self.timed_request(), 'direct')['accepted'])

    def test_recovery_checks_database_schema(self):
        store = self.store()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('DROP TABLE requests')
        with self.assertRaises(store.StoreError):
            store.open_store(self.ctx)
        shown = self.selection.inspect_state(self.ctx, verify_store=True)
        self.assertEqual(shown['mode'], 'config_error')
        os.utime(self.db_path, ns=(self.db_path.stat().st_atime_ns, self.db_path.stat().st_mtime_ns + 1))
        self.assertEqual(self.selection.set_mode(self.ctx, shown, 'on', recover=True)['code'], 409)
        shown = self.selection.inspect_state(self.ctx, verify_store=True)
        self.assertEqual(self.selection.set_mode(self.ctx, shown, 'on', recover=True)['mode'], 'on')
        with closing(store.open_store(self.ctx, readonly=True)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM requests').fetchone()[0], 0)

    @unittest.skipUnless(os.name == 'posix', 'POSIX paths and modes')
    def test_private_paths_and_side_files(self):
        store = self.store()
        self.assertEqual(stat.S_IMODE(self.db_path.parent.stat().st_mode), 0o700)
        for path in (self.key_path, self.db_path):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            path.chmod(0o640)
            with self.assertRaises(store.StoreError):
                store.open_store(self.ctx)
            path.chmod(0o600)
        link = self.root / 'linked-state'
        link.symlink_to(self.state, target_is_directory=True)
        with self.assertRaises(store.StoreError):
            store.open_store(replace(self.ctx, state=link))
        journal = self.db_path.with_name(self.db_path.name + '-journal')
        journal.symlink_to(self.db_path)
        with self.assertRaises(store.StoreError):
            store.open_store(self.ctx)
        self.assertTrue(journal.is_symlink())
