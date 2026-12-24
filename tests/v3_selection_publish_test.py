"""Process interruptions in the shared Markdown publication path."""
from contextlib import closing, ExitStack
from datetime import datetime, timedelta
import errno
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from unittest.mock import patch

from v3_package_helpers import ROOT, install, run_python
from v3_selection_helpers import SelectionCase
import v3_selection_policy_test as fixtures
from v3_selection_store_test import attempt


PUBLISHED = b'---\nkind: note\n---\nSynthetic sample result.\n'
APPROVED = b'---\nkind: note\nvisibility: internal\nremote_allowed: false\n---\nSynthetic sample result.\n'
EXIT_INTERRUPTED = 37


def change(source, previous=None, final=PUBLISHED):
    return {'target': source, 'previous': previous, 'final': final}


def invoke(ctx, request, route, changes, approval=None):
    import beyin_v3_selection_publish as publication
    if route == 'suggestion':
        def authorize():
            return {'target_kind': 'note', 'target': changes[0]['target'],
                    'binding': None, 'generation': request['selection']['generation']}
        accepted = {'route': route, 'request': request, 'approval': approval, 'authorize': authorize}
    else:
        accepted = {'route': route, 'request': request}
    if len(changes) > 1:
        def authorize_extra(ctx, decision, change):
            return change['target'] == 'notes/additional.md'
        accepted['authorize_extra'] = authorize_extra
    return publication.publish(ctx, accepted, changes)


def interrupted(ctx, request, route, changes, approval, point, trace):
    import beyin_v3_selection_publish as publication
    from beyin_v3_sync import SyncEngine

    def stop():
        os._exit(EXIT_INTERRUPTED)

    def wrapper(call, *, before=False):
        def interrupted_call(*args, **kwargs):
            if before:
                stop()
            result = call(*args, **kwargs)
            stop()
        return interrupted_call

    replace = publication._replace

    def count_replace(*args, **kwargs):
        if point == 'before_replace':
            stop()
        result = replace(*args, **kwargs)
        with trace.open('a', encoding='utf-8') as stream:
            stream.write('replace\n')
        if point == 'after_replace':
            stop()
        return result

    outcome = publication.outcome

    def interrupted_outcome(*args, **kwargs):
        if 'written' in args:
            stop()
        return outcome(*args, **kwargs)

    with ExitStack() as patches:
        patches.enter_context(patch.object(publication, '_replace', count_replace))
        if point == 'reserve':
            patches.enter_context(patch.object(publication, '_save_marker',
                                               wrapper(publication._save_marker, before=True)))
        elif point == 'prepare':
            patches.enter_context(patch.object(publication, '_prepare_file', wrapper(publication._prepare_file)))
        elif point == 'marker':
            save = publication._save_marker

            def marked(ctx, ref, marker):
                save(ctx, ref, marker)
                if marker['phase'] == 'ready':
                    stop()
            patches.enter_context(patch.object(publication, '_save_marker', marked))
        elif point == 'index':
            patches.enter_context(patch.object(SyncEngine, 'index_existing', wrapper(SyncEngine.index_existing)))
        elif point == 'response':
            patches.enter_context(patch.object(publication, 'outcome', interrupted_outcome))
        result = invoke(ctx, request, route, changes, approval)
        print(json.dumps(result))


class SelectionPublishTest(SelectionCase):
    native_id = fixtures.SelectionPolicyTest.native_id
    mode = fixtures.SelectionPolicyTest.mode
    open_session = fixtures.SelectionPolicyTest.open_session
    request = fixtures.SelectionPolicyTest.request

    def setUp(self):
        super().setUp()
        runtime = ROOT / 'template/.claude/scripts'
        module = 'beyin_v3_selection_publish'
        if not (runtime / (module + '.py')).is_file():
            self.fail('Selective publication and reconciliation are missing')
        self.publish = importlib.import_module(module)
        self.store = importlib.import_module('beyin_v3_selection_store')
        self.sync = importlib.import_module('beyin_v3_sync')
        self.notes = importlib.import_module('beyin_v3_notes')
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.enterContext(fixtures.working_directory(self.project))
        self.sequence = 0
        self.env['PYTHONPATH'] = os.pathsep.join(map(str, (runtime, ROOT / 'tests')))
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.fixture('first')

    def fixture(self, name):
        self.ctx = self.context(name)
        self.vault, self.state = self.ctx.vault, self.ctx.state
        (self.vault / 'notes').mkdir()
        self.mode()
        self.open_session()
        self.trace = self.root / (name + '-replacements')

    def new_request(self, route='direct', *, update=False):
        opened = self.sessions.selection_status(self.ctx, 'claude', self.native_id, self.project)
        self.sequence += 1
        identity, issued = fixtures.request_clock(int(self.now.timestamp()) * 10**9, lambda bits: self.sequence)
        if route == 'suggestion':
            request = self.request('suggestion', 'suggest', opened=opened)
        else:
            request = self.request('knowledge', 'note_update' if update else 'note_create', opened=opened)
        request['selection'].update(request_id=identity, issued_at=issued)
        source = 'notes/example.md'
        if not update and route != 'suggestion':
            request['payload'].update(source=source, text='Synthetic sample result.')
        approval = None
        if route == 'suggestion':
            approval = ('a' * 32, 1)
            source = 'notes/oneriden-' + approval[0] + '.md'
            from beyin_v3_notes import vault_locked
            with vault_locked(self.vault), closing(self.store.open_store(self.ctx)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                result = self.store.reserve(db, self.ctx, request, route, {})
                self.assertTrue(result['accepted'])
                db.execute('INSERT INTO suggestions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           (*approval, request['payload']['text'], 'synthetic', 'global', 'knowledge',
                            1, 1, 1, None, self.store._microseconds(self.now + timedelta(days=30))))
                db.execute('UPDATE requests SET suggestion_id=? WHERE request_id=?', (approval[0], identity))
                self.store.finish(db, result['key'], 'suggested')
        elif route == 'queue':
            self.assertTrue(attempt(self.ctx, request, route, 'queued')['accepted'])
        return request, source, approval

    def crash(self, request, route, changes, approval, point):
        code = """
from datetime import datetime
from pathlib import Path
import json, sys
from beyin_v3_selection_state import Context
from v3_selection_publish_test import change, interrupted

vault, state, trace = map(Path, sys.argv[1:4])
ctx = Context(vault, state, lambda: datetime.fromisoformat(sys.argv[4]))
request, changes, approval = json.load(sys.stdin)
changes = tuple(change(source, previous, bytes.fromhex(final)) for source, previous, final in changes)
interrupted(ctx, request, sys.argv[5], changes, approval, sys.argv[6], trace)
"""
        data = [request, [(item['target'], item['previous'], item['final'].hex()) for item in changes], approval]
        done = subprocess.run([sys.executable, '-c', code, self.vault, self.state, self.trace,
                               self.now.isoformat(), route, point], input=json.dumps(data).encode(),
                              capture_output=True, cwd=self.project, env=self.env, timeout=20)
        self.assertEqual(done.returncode, EXIT_INTERRUPTED, done.stderr.decode())
        self.assertEqual(done.stdout, b'')

    def assert_indexed(self, source, document=PUBLISHED):
        engine = self.sync.SyncEngine(self.vault, self.state)
        with engine.store._connect() as db:
            row = db.execute('SELECT payload FROM records JOIN markdown_sources USING(id) WHERE source=?',
                             (source,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(json.loads(row[0])['source_sha256'], hashlib.sha256(document).hexdigest())

    def refs(self):
        return self.store.pending_refs(self.ctx)

    def test_crash_points(self):
        for point in ('reserve', 'prepare', 'marker', 'before_replace', 'after_replace', 'index', 'response'):
            with self.subTest(point=point):
                self.fixture(point)
                request, source, approval = self.new_request()
                changes = (change(source),)
                self.crash(request, 'direct', changes, approval, point)
                path = self.vault / source
                had_publication = path.exists()
                before = path.stat().st_ino if had_publication else None
                replacements = self.trace.read_text().count('replace') if self.trace.exists() else 0
                replace = self.publish._replace
                with patch.object(self.publish, '_replace', wraps=replace) as observed:
                    self.publish.reconcile_pending(self.ctx)
                    result = invoke(self.ctx, request, 'direct', changes)
                    self.assertIn(result['status'], ('written', 'unchanged'))
                    self.assertLessEqual(replacements + observed.call_count, 1)
                if had_publication:
                    self.assertEqual(path.stat().st_ino, before)
                self.assert_indexed(source)
                self.assertEqual(self.refs(), ())
                self.assertEqual(list(path.parent.glob('.beyin-publish-*')), [])

    def test_same_bytes_new_inode(self):
        for new_parent in (False, True):
            with self.subTest(new_parent=new_parent):
                self.fixture('inode-' + str(new_parent))
                request, source, approval = self.new_request()
                path = self.vault / source
                with patch.object(self.sync.SyncEngine, 'index_existing', side_effect=OSError(errno.ENOSPC, '')):
                    partial = invoke(self.ctx, request, 'direct', (change(source),), approval)
                if new_parent:
                    path.parent.rename(self.vault / 'moved')
                    path.parent.mkdir()
                    (self.vault / 'moved' / path.name).rename(path)
                else:
                    outside = self.root / 'replacement'
                    outside.write_bytes(path.read_bytes())
                    os.replace(outside, path)
                result = self.publish.reconcile(self.ctx, partial['ref'])
                self.assertEqual(result['reason'], 'conflict')
                self.assertEqual(self.refs(), (partial['ref'],))
                with patch.object(self.sync.SyncEngine, 'index_existing', side_effect=OSError(errno.ENOSPC, '')):
                    unrelated, other, _ = self.new_request()
                    unrelated['payload']['source'] = other = 'notes/unrelated.md'
                    another = invoke(self.ctx, unrelated, 'direct', (change(other),))
                self.assertFalse(another['notify'])

    def test_mixed_targets(self):
        for route in ('direct', 'queue'):
            with self.subTest(route=route):
                self.fixture('mixed-' + route)
                request, source, approval = self.new_request(route)
                other = 'notes/additional.md'
                changes = (change(source), change(other))
                self.crash(request, route, changes, approval, 'after_replace')
                first = (self.vault / source).stat().st_ino
                with patch.object(self.publish, '_replace', wraps=self.publish._replace) as observed:
                    self.publish.reconcile_pending(self.ctx)
                    self.assertEqual(observed.call_count, 0)
                    self.assert_indexed(source)
                    self.assertFalse((self.vault / other).exists())
                    self.assertEqual(list((self.vault / 'notes').glob('.beyin-publish-*')), [])
                    self.assertEqual(invoke(self.ctx, request, route, changes)['status'], 'written')
                    self.assertEqual(observed.call_count, 1)
                self.assertEqual((self.vault / source).stat().st_ino, first)
                self.assert_indexed(other)
                self.assertEqual(self.refs(), ())

    def test_prior_source_and_last_permission_check(self):
        request, source, _ = self.new_request(update=True)
        path = self.vault / source
        before = b'---\nkind: note\n---\nThree rows in the sample.\n'
        path.write_bytes(before)
        path.chmod(0o640)
        request['payload']['expected_source_digest'] = hashlib.sha256(before).hexdigest()
        final = before.replace(b'Three', b'Four')
        changes = (change(source, self.publish.snapshot(self.ctx, source), final),)
        self.crash(request, 'direct', changes, None, 'before_replace')
        self.publish.reconcile_pending(self.ctx)
        self.assertEqual(self.refs(), ())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(invoke(self.ctx, request, 'direct', changes)['status'], 'written')
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assert_indexed(source, final)

        self.fixture('blocked-after-preparation')
        request, source, _ = self.new_request()
        save = self.publish._save_marker

        def block(ctx, ref, marker):
            save(ctx, ref, marker)
            if marker['phase'] == 'ready':
                self.sessions.block_session(ctx, 'claude', self.native_id)
        with patch.object(self.publish, '_save_marker', block):
            result = invoke(self.ctx, request, 'direct', (change(source),))
        self.assertEqual((result['status'], result['reason']), ('skipped', 'no_save'))
        self.assertFalse((self.vault / source).exists())
        self.assertEqual(list((self.vault / 'notes').glob('.beyin-publish-*')), [])
        self.assertEqual(self.refs(), ())

    def test_fault_notice_across_publication_stages(self):
        for reason, failure in (('storage_error', OSError(errno.ENOSPC, '')), ('lock_timeout', TimeoutError())):
            with self.subTest(reason=reason):
                self.fixture(reason)
                request, source, _ = self.new_request()
                changes = (change(source),)
                with patch.object(self.publish, '_locks', side_effect=failure):
                    first = invoke(self.ctx, request, 'direct', changes)
                self.crash(request, 'direct', changes, None, 'before_replace')
                (ref,) = self.refs()
                with patch.object(self.publish, '_locks', side_effect=failure):
                    reconciled = self.publish.reconcile(self.ctx, ref)
                with patch.object(self.publish, '_verify_replace', side_effect=failure):
                    second = invoke(self.ctx, request, 'direct', changes)
                other, _, _ = self.new_request()
                other['payload']['source'] = 'notes/other.md'
                self.assertEqual(invoke(self.ctx, other, 'direct', (change('notes/other.md'),))['status'], 'written')
                with patch.object(self.publish, '_locks', side_effect=failure):
                    third = invoke(self.ctx, request, 'direct', changes)
                self.assertEqual(invoke(self.ctx, request, 'direct', changes)['status'], 'written')
                fourth_request, _, _ = self.new_request()
                fourth_request['payload']['source'] = 'notes/fourth.md'
                with patch.object(self.publish, '_locks', side_effect=failure):
                    fourth = invoke(self.ctx, fourth_request, 'direct', (change('notes/fourth.md'),))
                results = (first, reconciled, second, third, fourth)
                self.assertEqual([item['reason'] for item in results], [reason] * 5)
                self.assertEqual([item['notify'] for item in results], [True, False, False, False, True])

    def test_last_step_failure_cleanup(self):
        for failure, reason in ((PermissionError(), 'storage_error'), (self.publish._Conflict(), 'conflict')):
            with self.subTest(reason=reason):
                self.fixture(reason)
                request, source, _ = self.new_request()
                with patch.object(self.publish, '_verify_replace', side_effect=failure):
                    result = invoke(self.ctx, request, 'direct', (change(source),))
                self.assertEqual(result['reason'], reason)
                self.assertFalse((self.vault / source).exists())
                self.assertEqual(list((self.vault / 'notes').glob('.beyin-publish-*')), [])
                self.assertEqual(self.refs(), ())

    def test_cleanup_keeps_uncertain_or_partial_publication(self):
        self.fixture('uncertain')
        request, source, _ = self.new_request()
        path = self.vault / source

        def edit_externally(*args):
            path.write_bytes(PUBLISHED)
            raise self.publish._Conflict

        with patch.object(self.publish, '_verify_replace', edit_externally):
            result = invoke(self.ctx, request, 'direct', (change(source),))
        self.assertEqual(result['reason'], 'conflict')
        self.assertEqual(path.read_bytes(), PUBLISHED)
        (ref,) = self.refs()
        self.assertEqual(self.publish.reconcile(self.ctx, ref)['reason'], 'conflict')

        self.fixture('partial-last-step')
        request, source, _ = self.new_request()
        changes = (change(source), change('notes/additional.md'))
        verify = self.publish._verify_replace

        def fail_second(ctx, key, ref, marker, slot, change):
            if slot:
                raise PermissionError
            return verify(ctx, key, ref, marker, slot, change)

        with patch.object(self.publish, '_verify_replace', fail_second):
            result = invoke(self.ctx, request, 'direct', changes)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(self.refs(), (result['ref'],))
        inode = (self.vault / source).stat().st_ino
        self.assertEqual(invoke(self.ctx, request, 'direct', changes)['status'], 'written')
        self.assertEqual((self.vault / source).stat().st_ino, inode)

    def test_cleanup_failure_preserves_original_result(self):
        request, source, _ = self.new_request()
        with patch.object(self.publish, '_verify_replace', side_effect=self.publish._Conflict), \
                patch.object(self.publish, '_discard_temp', side_effect=PermissionError):
            result = invoke(self.ctx, request, 'direct', (change(source),))
        self.assertEqual((result['status'], result['reason']), ('skipped', 'conflict'))
        self.assertEqual(len(self.refs()), 1)
        self.publish.reconcile_pending(self.ctx)
        self.assertEqual(self.refs(), ())

    def test_partial_notice(self):
        request, source, _ = self.new_request()
        changes = (change(source),)
        with patch.object(self.sync.SyncEngine, 'index_existing', side_effect=OSError(errno.ENOSPC, '')):
            first = invoke(self.ctx, request, 'direct', changes)
            second = self.publish.reconcile(self.ctx, first['ref'])
        self.assertEqual(first['status'], 'partial')
        self.assertEqual(first['reason'], 'source_written_pending_index')
        other, _, _ = self.new_request()
        other['payload']['source'] = 'notes/other.md'
        verify = self.sync.SyncEngine.verify_publications

        def omit_affected(engine, proven, **kwargs):
            checked = verify(engine, proven, **kwargs)
            return tuple(name for name in checked if name != source)

        with patch.object(self.sync.SyncEngine, 'verify_publications', omit_affected):
            self.assertEqual(invoke(self.ctx, other, 'direct', (change('notes/other.md'),))['status'], 'written')
            third = self.publish.reconcile(self.ctx, first['ref'])
        self.assertEqual(self.publish.reconcile(self.ctx, first['ref'])['status'], 'written')
        new, _, _ = self.new_request()
        new['payload']['source'] = 'notes/new.md'
        with patch.object(self.sync.SyncEngine, 'index_existing', side_effect=OSError(errno.ENOSPC, '')):
            fourth = invoke(self.ctx, new, 'direct', (change('notes/new.md'),))
        self.assertEqual([item['notify'] for item in (first, second, third, fourth)],
                         [True, False, False, True])

        self.fixture('lost-warning')
        request, source, approval = self.new_request()
        self.crash(request, 'direct', (change(source),), approval, 'after_replace')
        (ref,) = self.refs()
        with patch.object(self.sync.SyncEngine, 'index_existing', side_effect=OSError(errno.ENOSPC, '')):
            self.publish.reconcile_pending(self.ctx)
            self.assertTrue(self.publish.reconcile(self.ctx, ref)['notify'])

    def test_lock_order(self):
        request, source, _ = self.new_request('queue')
        changes = (change(source),)
        with self.notes.vault_locked(self.vault):
            self.assertEqual(invoke(self.ctx, request, 'queue', changes)['reason'], 'lock_timeout')
            code = """
from datetime import datetime
import json, sys
from pathlib import Path
from unittest.mock import patch
from beyin_v3_selection_state import Context
import beyin_v3_notes as notes
from v3_selection_publish_test import change, invoke

vault, state = map(Path, sys.argv[1:3])
ctx = Context(vault, state, lambda: datetime.fromisoformat(sys.argv[3]))
lock = notes.vault_locked
with patch.object(notes, 'vault_locked', lambda path, **options: lock(path, timeout=0.05)):
    result = invoke(ctx, json.load(sys.stdin), 'queue', (change(sys.argv[4]),))
print(json.dumps(result))
"""
            timed = subprocess.run([sys.executable, '-c', code, self.vault, self.state, self.now.isoformat(), source],
                                   input=json.dumps(request).encode(), capture_output=True, cwd=self.project,
                                   env=self.env, timeout=10)
            self.assertEqual(timed.returncode, 0, timed.stderr.decode())
            self.assertEqual(json.loads(timed.stdout)['reason'], 'lock_timeout')
        with patch.object(self.publish.os, 'fsync', side_effect=OSError(errno.ENOSPC, '')):
            self.assertEqual(invoke(self.ctx, request, 'queue', changes)['reason'], 'storage_error')
        self.assertFalse((self.vault / source).exists())
        self.assertEqual(list((self.vault / 'notes').glob('.beyin-publish-*')), [])
        self.publish.reconcile_pending(self.ctx)
        self.assertEqual(self.refs(), ())
        from contextlib import contextmanager
        queue, vault = self.publish._queue_lock, self.notes.vault_locked
        order = []

        @contextmanager
        def observed_queue(state):
            with closing(self.store.open_store(self.ctx)) as db:
                db.execute('BEGIN IMMEDIATE')
                db.rollback()
            order.append('queue')
            with queue(state):
                yield

        @contextmanager
        def observed_vault(path, **kwargs):
            if Path(path) == self.vault:
                order.append('vault')
            with vault(path, **kwargs):
                yield

        with patch.object(self.publish, '_queue_lock', observed_queue), \
                patch.object(self.notes, 'vault_locked', observed_vault):
            self.assertEqual(invoke(self.ctx, request, 'queue', changes)['status'], 'written')
        self.assertEqual(order, ['queue', 'vault'])

    def test_pending_marker_contains_only_proofs(self):
        request, source, approval = self.new_request()
        self.crash(request, 'direct', (change(source),), approval, 'marker')
        (ref,) = self.refs()
        with closing(self.store.open_store(self.ctx, readonly=True)) as db:
            serialized = db.execute('SELECT marker FROM publications WHERE ref=?', (ref,)).fetchone()[0]
        for private in (source, self.native_id, str(self.vault), request['payload']['text'],
                        hashlib.sha256(PUBLISHED).hexdigest()):
            self.assertNotIn(private, serialized)
        self.publish.reconcile_pending(self.ctx)
        self.assertEqual(self.refs(), ())

    def test_rule_locks_and_hidden_index_proof(self):
        from contextlib import contextmanager
        from beyin_v3_selection_scope import change_binding, inspect_bindings

        companion = self.vault / 'Sample Companion'
        companion.mkdir()
        opened = self.sessions.selection_status(self.ctx, 'claude', self.native_id, self.project)
        request = self.request('global_rule', 'rule_add', opened=opened)
        rule = b'# Rules\n\n- Keep the synthetic review checklist.\n'
        source = 'Sample Companion/Kurallar.md'
        compact = self.publish._compact_lock
        observed = []

        @contextmanager
        def checked_compact(target):
            self.assertIsNotNone(self.publish.policy._lock_owner(self.ctx))
            observed.append(target)
            with compact(target):
                yield

        with patch.object(self.publish, '_compact_lock', checked_compact):
            self.assertEqual(invoke(self.ctx, request, 'direct', (change(source, final=rule),))['status'], 'written')
        self.assertEqual(observed, [companion])
        self.assert_indexed(source, rule)

        self.fixture('project-rule')
        folder = self.vault / 'projects/sample'
        folder.mkdir(parents=True)
        binding = change_binding(self.ctx, inspect_bindings(self.ctx), 'bind',
                                 {'root': str(self.project), 'folder': 'projects/sample'})
        self.assertEqual(binding['mode'], 'on')
        self.native_id = 'fixture-new-bound-conversation'
        opened = self.open_session()
        request = self.request('project_decision', 'rule_add', opened=opened)
        path = folder / '.rules.md'
        path.write_bytes(b'# Rules\n')
        source = path.relative_to(self.vault).as_posix()
        changes = (change(source, self.publish.snapshot(self.ctx, source), rule),)
        self.crash(request, 'direct', changes, None, 'after_replace')
        self.publish.reconcile_pending(self.ctx)
        self.assertEqual(path.read_bytes(), rule)
        self.assertEqual(self.refs(), ())
        engine = self.sync.SyncEngine(self.vault, self.state)
        with engine.store._connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM selective_rule_sources').fetchone()[0], 1)
            self.assertIsNone(db.execute('SELECT 1 FROM markdown_sources WHERE source=?', (source,)).fetchone())

    def test_lost_ref_discovery(self):
        for route in ('direct', 'queue', 'suggestion'):
            for point in ('marker', 'after_replace'):
                with self.subTest(route=route, point=point):
                    self.fixture(route + point)
                    if route == 'direct' and point == 'after_replace':
                        self.assertEqual(install(self.vault, self.state, self.env).returncode, 0)
                    request, source, approval = self.new_request(route)
                    document = APPROVED if route == 'suggestion' else PUBLISHED
                    self.crash(request, route, (change(source, final=document),), approval, point)
                    (ref,) = self.refs()
                    path = self.vault / source
                    inode = path.stat().st_ino if path.exists() else None
                    engine = self.sync.SyncEngine(self.vault, self.state)
                    engine.index_existing()  # Internal indexing never consumes pending references.
                    self.assertEqual(self.refs(), (ref,))
                    reader = self.sync.SyncEngine.reader(self.sync.MemoryStore(self.state, self.vault, read_only=True))
                    with self.assertRaises(ValueError):
                        reader.sync_existing()
                    self.assertEqual(self.refs(), (ref,))
                    if route == 'direct' and point == 'after_replace':
                        done = run_python(self.vault / 'beyin.py', ['--json', 'sync'], self.project, self.env)
                        self.assertEqual(done.returncode, 0, done.stderr.decode())
                    else:
                        with patch.object(self.publish, '_replace', wraps=self.publish._replace) as observed:
                            engine.sync()
                        self.assertEqual(observed.call_count, 0)
                    self.assertEqual(self.refs(), ())
                    new_source_writes = int((path.stat().st_ino if path.exists() else None) != inode)
                    new_replays = int(route == 'queue' and new_source_writes)
                    new_approvals = int(route == 'suggestion' and new_source_writes)
                    self.assertEqual((new_source_writes, new_replays, new_approvals), (0, 0, 0))
                    if inode:
                        self.assert_indexed(source, document)
                    if route == 'suggestion':
                        with closing(self.store.open_store(self.ctx, readonly=True)) as db:
                            count = db.execute('SELECT count(*) FROM suggestions').fetchone()[0]
                        self.assertEqual(count, int(inode is None))
