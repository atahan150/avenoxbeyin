"""Expiry and interruption recovery for the private suggestions pool."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import timedelta
import importlib
import io
import json
import os
import sqlite3
import sys
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch

from v3_package_helpers import ROOT
from v3_selection_helpers import SelectionCase, tree_bytes
import v3_selection_publish_test as publication
import v3_selection_suggest_test as admission


class SelectionExpiryTest(SelectionCase):
    mode = admission.SelectionSuggestTest.mode
    open_session = admission.SelectionSuggestTest.open_session
    request = admission.SelectionSuggestTest.request
    native_id = admission.SelectionSuggestTest.native_id
    suggestion = admission.SelectionSuggestTest.suggestion
    envelope = admission.SelectionSuggestTest.envelope
    send = admission.SelectionSuggestTest.send
    crash = publication.SelectionPublishTest.crash
    refs = publication.SelectionPublishTest.refs
    assert_indexed = publication.SelectionPublishTest.assert_indexed

    def setUp(self):
        super().setUp()
        self.pool = importlib.import_module('beyin_v3_suggestions')
        self.store = importlib.import_module('beyin_v3_selection_store')
        self.publish = importlib.import_module('beyin_v3_selection_publish')
        self.sync = importlib.import_module('beyin_v3_sync')
        self.policy = importlib.import_module('beyin_v3_selection')
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.enterContext(admission.fixtures.working_directory(self.project))
        self.sequence = 0
        self.env['PYTHONPATH'] = os.pathsep.join(map(str, (ROOT / 'template/.claude/scripts', ROOT / 'tests')))
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.fixture('primary')

    def fixture(self, name):
        self.ctx = self.context(name)
        self.vault, self.state = self.ctx.vault, self.ctx.state
        (self.vault / 'notes').mkdir()
        self.trace = self.root / (name + '-replacements')
        self.mode()
        self.open_session()

    def require(self, name):
        method = getattr(self.pool, name, None)
        if not callable(method):
            self.fail('Missing pool operation: ' + name)
        return method

    def db_rows(self, query, params=()):
        with closing(self.store.open_store(self.ctx, readonly=True)) as db:
            return [tuple(row) for row in db.execute(query, params)]

    def add(self, text='Synthetic calibration lesson'):
        request = self.suggestion(text)
        self.assertEqual(self.send(request)['status'], 'suggested')
        row, = (row for row in self.pool.rows(self.ctx, readonly=True) if row['text'] == text)
        return request, row

    def approval(self, row):
        return (row['id'], row['revision'])

    @contextmanager
    def writer_busy(self, *, release_on_wait):
        from beyin_v3_notes import vault_locked

        ready, release, unlocked = Event(), Event(), Event()

        def writer():
            with vault_locked(self.vault):
                ready.set()
                if not release.wait(5):
                    raise TimeoutError('fixture writer was not released')
            unlocked.set()

        now = 0

        def monotonic():
            nonlocal now
            now += 0.25
            return now

        def wait(delay):
            nonlocal now
            if release_on_wait:
                release.set()
                self.assertTrue(unlocked.wait(5), 'fixture writer did not release the lock')
            else:
                now += 15

        with ThreadPoolExecutor(max_workers=1) as worker:
            job = worker.submit(writer)
            try:
                self.assertTrue(ready.wait(5), 'fixture writer did not acquire the lock')
                with patch('beyin_v3_notes.time', SimpleNamespace(monotonic=monotonic, sleep=wait)):
                    yield unlocked
            finally:
                release.set()
                job.result(timeout=5)

    def test_interactive_pool_waits_for_writer(self):
        _, row = self.add()
        item, revision = self.approval(row)
        for name, operation, expected in (
                ('list', lambda: self.pool.rows(self.ctx), [row]),
                ('detail', lambda: self.pool.detail(self.ctx, item), row),
                ('sweep', lambda: self.pool.sweep(self.ctx), 0)):
            with self.subTest(action=name), self.writer_busy(release_on_wait=True) as unlocked:
                self.assertEqual(operation(), expected)
                self.assertTrue(unlocked.is_set())
        with self.writer_busy(release_on_wait=True) as unlocked:
            edited = self.pool.edit(self.ctx, item, revision, 'Synthetic updated lesson')
            self.assertEqual(edited['revision'], revision + 1)
            self.assertTrue(unlocked.is_set())
        with self.writer_busy(release_on_wait=True) as unlocked:
            self.pool.reject(self.ctx, item, edited['revision'])
            self.assertTrue(unlocked.is_set())
        self.assertEqual(self.pool.rows(self.ctx, readonly=True), [])

    def test_interactive_pool_lock_timeout(self):
        _, row = self.add()
        item, revision = self.approval(row)
        for name, operation in (
                ('list', lambda: self.pool.rows(self.ctx)),
                ('detail', lambda: self.pool.detail(self.ctx, item)),
                ('sweep', lambda: self.pool.sweep(self.ctx)),
                ('edit', lambda: self.pool.edit(self.ctx, item, revision, 'Synthetic update')),
                ('reject', lambda: self.pool.reject(self.ctx, item, revision))):
            with self.subTest(action=name), self.writer_busy(release_on_wait=False):
                with self.assertRaisesRegex(self.store.StoreError, '^lock_timeout$'):
                    operation()
        self.assertEqual(self.pool.rows(self.ctx, readonly=True), [row])

    def test_busy_publication_recovery_in_writable_list(self):
        from beyin_v3_web import Core

        request, row = self.add()
        item, revision = self.approval(row)
        source = 'notes/oneriden-' + item + '.md'
        self.crash(request, 'suggestion', (publication.change(source, final=publication.APPROVED),),
                   (item, revision), 'after_replace')
        inode = (self.vault / source).stat().st_ino
        ref, = self.refs()
        core = Core(self.vault, self.state)
        with patch.object(self.policy, 'cli_context', return_value=self.ctx):
            with patch.object(self.publish, '_locks', side_effect=TimeoutError) as locks:
                self.assertEqual(core.suggestion_rows(readonly=True), [row])
                locks.assert_not_called()
                with self.assertRaisesRegex(self.store.StoreError, '^lock_timeout$'):
                    core.suggestion_rows(readonly=False)
            self.assertEqual(self.refs(), (ref,))
            with self.writer_busy(release_on_wait=True) as unlocked, \
                    patch.object(self.publish, '_replace', wraps=self.publish._replace) as written:
                self.pool.maintain_pool(self.ctx)
                self.assertFalse(unlocked.is_set())
                self.assertEqual(self.refs(), (ref,))
                self.assertEqual(core.suggestion_rows(readonly=False), [])
                self.assertTrue(unlocked.is_set())
                written.assert_not_called()
        self.assertEqual(self.refs(), ())
        self.assertEqual((self.vault / source).stat().st_ino, inode)
        self.assert_indexed(source, publication.APPROVED)

    def test_background_does_not_wait_for_interactive_lock_budget(self):
        self.add()
        snapshot = tree_bytes(self.state / 'selective')
        self.now += timedelta(days=30)
        with self.writer_busy(release_on_wait=True) as unlocked:
            self.pool.maintain_pool(self.ctx)
            self.assertFalse(unlocked.is_set())
            self.assertEqual(self.pool.rows(self.ctx, readonly=True), [])
            self.assertEqual(tree_bytes(self.state / 'selective'), snapshot)
        self.pool.maintain_pool(self.ctx)
        self.assertEqual(self.db_rows('SELECT * FROM suggestions'), [])

    def test_expiry(self):
        edit = self.require('edit')
        detail = self.require('detail')
        initial = self.now
        visible, details, editable, approvable = [], [], [], []
        for second in (2_591_999, 2_592_000, 2_592_001):
            self.now = initial
            self.fixture('boundary-' + str(second))
            request, row = self.add()
            self.now += timedelta(seconds=second)
            item, revision = self.approval(row)
            visible.append(bool(self.pool.rows(self.ctx, readonly=True)))
            details.append(detail(self.ctx, item, readonly=True) is not None)
            source = 'notes/oneriden-' + item + '.md'
            accepted = {
                'route': 'suggestion', 'request': request, 'approval': (item, revision),
                'authorize': lambda: {'target_kind': 'note', 'target': source, 'binding': None,
                                      'generation': request['selection']['generation']},
            }
            approvable.append(bool(self.policy._publication_check(
                self.ctx, accepted, (publication.change(source, final=publication.APPROVED),)).get('accepted')))
            try:
                edit(self.ctx, item, revision, 'Synthetic revised lesson')
                editable.append(True)
            except self.store.StoreError as error:
                self.assertEqual(str(error), 'expired')
                editable.append(False)
            if not visible[-1]:
                self.assertEqual(self.db_rows('SELECT * FROM suggestion_sources'), [])
                self.assertEqual(self.db_rows('SELECT * FROM suggestions'), [])
        self.assertEqual(visible, [True, False, False])
        self.assertEqual(details, visible)
        self.assertEqual(approvable, visible)
        self.assertEqual(editable, visible)

    def test_edit_reject(self):
        edit, reject = self.require('edit'), self.require('reject')
        request, row = self.add()
        _, other = self.add('Use the reference sample twice')
        fields = ('count', 'first_at', 'expires_at')
        initial = tuple(row[name] for name in fields)
        old = row['revision']
        item = row['id']
        self.now += timedelta(days=20)
        for text, reason in ((other['text'], 'conflict'), ('bad\nshape', 'invalid_request'),
                             ('[nosave] Refuse to keep this', 'no_save'),
                             ('“A direct quotation”', 'invalid_request')):
            with self.subTest(reason=reason), self.assertRaisesRegex(self.store.StoreError, '^' + reason + '$'):
                edit(self.ctx, item, old, text)
        self.assertIn(row, self.pool.rows(self.ctx))
        edited = edit(self.ctx, item, old, 'RevisedSyntheticLesson')
        count, first_at, expires_at = (edited[name] for name in fields)
        self.assertEqual((count, first_at, expires_at), initial)
        revision = edited['revision']
        self.assertEqual(revision, old + 1)
        self.assertEqual(edited['provenance'], row['provenance'])
        self.assertEqual(edited['last_at'], row['last_at'])
        self.assertEqual(edited['edited_at'], self.now.isoformat().replace('+00:00', 'Z'))
        self.assertEqual(self.send(self.suggestion(edited['text']))['status'], 'suggested')
        repeated = self.require('detail')(self.ctx, item)
        self.assertEqual((repeated['count'], repeated['first_at'], repeated['expires_at']),
                         (count + 1, first_at, expires_at))

        with self.assertRaisesRegex(self.store.StoreError, '^conflict$'):
            reject(self.ctx, item, old)
        reject(self.ctx, item, repeated['revision'])
        self.assertEqual(self.db_rows("SELECT * FROM suggestion_sources WHERE suggestion_id=?", (item,)), [])
        self.assertEqual(self.db_rows(
            "SELECT fingerprint, suggestion_id, expires_at, accepted_at, status FROM requests "
            "WHERE status='consumed'"), [(None, None, None, 0, 'consumed')] * 2)
        markers = (row['text'].encode(), edited['text'].encode())
        text_hits = sum(needle.lower() in data.lower() for needle in markers
                        for data in tree_bytes(self.state / 'selective').values() if data is not None)
        self.assertEqual(text_hits, 0)
        self.assertEqual(self.send(request)['reason'], 'conflict')

    def test_two_edits(self):
        edit = self.require('edit')
        _, row = self.add()
        start = Barrier(2)

        def submit(text):
            start.wait(timeout=5)
            try:
                edit(self.ctx, *self.approval(row), text)
                return 'edited'
            except self.store.StoreError as error:
                return str(error)

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertCountEqual(workers.map(submit, ('Trial A', 'Trial B')), ['edited', 'conflict'])
        current, = self.pool.rows(self.ctx)
        self.assertEqual(current['revision'], row['revision'] + 1)

    def test_reused_retired_id(self):
        reject = self.require('reject')
        request, row = self.add()
        reject(self.ctx, *self.approval(row))
        self.assertEqual(self.send(request)['reason'], 'conflict')
        self.now += timedelta(days=30)
        self.pool.rows(self.ctx)
        self.assertEqual(self.db_rows('SELECT * FROM requests'), [])
        self.assertEqual(self.send(request)['reason'], 'expired')
        _, fresh = self.add()
        self.assertNotEqual(fresh['id'], row['id'])

    def test_off_cleanup_and_retry(self):
        from beyin_v3_retention import maintain

        self.add()
        memory = self.sync.SyncEngine(self.vault, self.state).store
        self.mode('off')
        self.now += timedelta(days=30)
        snapshot = tree_bytes(self.state / 'selective')
        self.assertEqual(self.pool.rows(self.ctx, readonly=True), [])
        self.assertEqual(tree_bytes(self.state / 'selective'), snapshot)
        with patch.object(self.pool, 'purge_suggestions', side_effect=sqlite3.OperationalError):
            maintain(memory, now=self.now.timestamp())
        self.assertEqual(tree_bytes(self.state / 'selective'), snapshot)
        self.assertEqual(maintain(memory, now=self.now.timestamp())['status'], 'throttled')
        self.assertEqual(self.db_rows('SELECT * FROM suggestions'), [])
        self.assertEqual(self.db_rows('SELECT * FROM suggestion_sources'), [])
        self.assertEqual(self.db_rows('SELECT * FROM requests'), [])

    def test_pool_lost_ref(self):
        from beyin_v3_retention import maintain
        from beyin_v3_web import Core

        for entry in ('list', 'maintenance'):
            for point in ('marker', 'after_replace'):
                with self.subTest(entry=entry, point=point):
                    self.fixture(entry + '-' + point)
                    request, row = self.add()
                    item = row['id']
                    source = 'notes/oneriden-' + item + '.md'
                    path = self.vault / source
                    self.crash(request, 'suggestion', (publication.change(source, final=publication.APPROVED),),
                               self.approval(row), point)
                    ref, = self.refs()
                    before = tree_bytes(self.vault)
                    identity = path.stat().st_ino if path.exists() else None
                    core = Core(self.vault, self.state)
                    view = getattr(core, 'suggestion_rows', None)
                    if not callable(view):
                        self.fail('Web core has no suggestions list')
                    # A marker whose target cannot be checked must stay intact during read-only use.
                    with patch.object(self.publish, '_discover_parents', side_effect=OSError), \
                            patch.object(self.publish, '_settle', wraps=self.publish._settle) as settled:
                        readonly, = view(readonly=True)
                        self.assertTrue({'token', 'tokens', 'approval_token'}.isdisjoint(readonly))
                        settled.assert_not_called()
                    self.assertEqual(self.refs(), (ref,))
                    self.assertEqual(tree_bytes(self.vault), before)
                    with patch.object(self.publish, '_replace', wraps=self.publish._replace) as written:
                        if entry == 'list':
                            view(readonly=False)
                        else:
                            memory = self.sync.SyncEngine(self.vault, self.state).store
                            maintain(memory, now=self.now.timestamp())
                    additional_writes, pending_rows = written.call_count, len(self.refs())
                    self.assertEqual((additional_writes, pending_rows), (0, 0))
                    if point == 'after_replace':
                        self.assertEqual(path.stat().st_ino, identity)
                        self.assert_indexed(source, publication.APPROVED)
                        self.assertEqual(self.db_rows('SELECT * FROM suggestions'), [])
                        self.assertEqual(self.db_rows('SELECT * FROM suggestion_sources'), [])
                        self.assertEqual(self.db_rows('SELECT fingerprint, suggestion_id, expires_at, accepted_at,'
                                                      ' status FROM requests'),
                                         [(None, None, None, 0, 'consumed')])
                    else:
                        self.assertFalse(path.exists())
                        self.assertEqual(self.pool.rows(self.ctx, readonly=True), [row])

    def test_pending_mutations_and_expired_stage(self):
        edit, reject = self.require('edit'), self.require('reject')
        request, row = self.add()
        approval = self.approval(row)
        source = 'notes/oneriden-' + row['id'] + '.md'
        change = publication.change(source, final=publication.APPROVED)
        self.crash(request, 'suggestion', (change,), approval, 'marker')
        ref, = self.refs()
        staged, = self.vault.glob('notes/.beyin-publish-*/document.tmp')
        with self.assertRaisesRegex(self.store.StoreError, '^conflict$'):
            edit(self.ctx, *approval, 'Edited while pending')
        with self.assertRaisesRegex(self.store.StoreError, '^conflict$'):
            reject(self.ctx, *approval)
        self.assertEqual(self.send(self.suggestion(row['text']))['reason'], 'conflict')
        decision = publication.invoke(self.ctx, request, 'suggestion', (change,), approval)
        self.assertEqual(decision['reason'], 'conflict')
        self.assertEqual(self.refs(), (ref,))
        path = self.vault / source
        self.assertFalse(path.exists())

        # An external edit can make the destination ambiguous while the private
        # staging copy still belongs to the expired publication.
        path.write_text('Independent fixture note', encoding='utf-8')
        self.now += timedelta(days=30)
        before = tree_bytes(self.state / 'selective')
        self.assertEqual(self.pool.rows(self.ctx, readonly=True), [])
        self.assertEqual(tree_bytes(self.state / 'selective'), before)
        self.assertTrue(staged.exists())
        self.assertEqual(self.pool.rows(self.ctx), [])
        self.assertFalse(staged.exists())
        self.assertEqual(path.read_text(encoding='utf-8'), 'Independent fixture note')
        self.assertEqual(self.refs(), (ref,))
        self.assertEqual(self.db_rows('SELECT * FROM suggestion_sources'), [])
        self.assertEqual(self.db_rows('SELECT * FROM suggestions'), [])
        self.assertEqual(self.db_rows('SELECT * FROM requests'), [])

    def test_writable_opening_sweeps_off_pool(self):
        import beyin_v3_hook as hook

        self.addCleanup(os.umask, os.umask(0o077))
        self.add()
        self.mode('off')
        self.now += timedelta(days=30)
        payload = {'hook_event_name': 'SessionStart', 'session_id': self.native_id,
                   'source': 'startup', 'cwd': str(self.project)}
        argv = ['beyin_v3_hook.py', '--vault', str(self.vault), '--state', str(self.state), '--harness', 'claude']
        with patch.object(sys, 'argv', argv), patch.dict(os.environ, {'BEYIN_V3_NO_SPAWN': '1'}), \
                patch.object(self.policy, 'cli_context', return_value=self.ctx), patch.object(sys, 'stdout', io.StringIO()):
            with patch.object(sys, 'stdin', io.StringIO(json.dumps(dict(payload, no_memory=True)))):
                hook.main()
            self.assertEqual(len(self.db_rows('SELECT * FROM suggestions')), 1)
            with patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))):
                hook.main()
        self.assertEqual(self.db_rows('SELECT * FROM suggestions'), [])
        self.assertEqual(self.db_rows('SELECT * FROM suggestion_sources'), [])
