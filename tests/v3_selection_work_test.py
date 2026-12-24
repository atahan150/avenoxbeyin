"""Selective knowledge and work publication in disposable vaults."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import importlib
import json
from unittest.mock import patch

from v3_selection_helpers import SelectionCase
import v3_selection_policy_test as fixtures


class SelectionWorkTest(SelectionCase):
    native_id = fixtures.SelectionPolicyTest.native_id
    mode = fixtures.SelectionPolicyTest.mode
    open_session = fixtures.SelectionPolicyTest.open_session
    request = fixtures.SelectionPolicyTest.request
    entry = fixtures.SelectionPolicyTest.entry
    install_entry = fixtures.SelectionPolicyTest.install_entry
    cli_result = fixtures.SelectionPolicyTest.cli_result

    def setUp(self):
        super().setUp()
        self.policy = importlib.import_module('beyin_v3_selection')
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.scope = importlib.import_module('beyin_v3_selection_scope')
        self.sync = importlib.import_module('beyin_v3_sync')
        self.bridge = importlib.import_module('beyin_v3_bridge')
        self.content = importlib.import_module('beyin_v3_selection_content')
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.sequence = 0
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.mode()
        self.open_session()

    def file(self, source, text):
        path = self.vault / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def envelope(self, op, payload, *, kind=None, scope='global'):
        opened = self.sessions.selection_status(self.ctx, 'claude', self.native_id, self.project)
        request = self.request(kind or ('knowledge' if op.startswith('note_') else 'work'),
                               op, scope=scope, opened=opened)
        self.sequence += 1
        identity, issued = fixtures.request_clock(int(self.now.timestamp()) * 10**9, lambda _: self.sequence)
        request['selection'].update(request_id=identity, issued_at=issued)
        request['payload'] = payload
        return request

    def send(self, request):
        with fixtures.working_directory(self.project):
            return self.policy.dispatch(self.ctx, request)

    def write(self, op, payload, **fields):
        return self.send(self.envelope(op, payload, **fields))

    def bind(self, key):
        self.project = self.root / key / 'Example'
        self.project.mkdir(parents=True)
        folder = self.vault / key / 'Example'
        folder.mkdir(parents=True, exist_ok=True)
        result = self.scope.change_binding(self.ctx, self.scope.inspect_bindings(self.ctx), 'bind', {
            'root': str(self.project), 'folder': folder.relative_to(self.vault).as_posix(),
        })
        self.assertEqual(result['mode'], 'on')
        self.native_id = 'synthetic-' + key
        self.open_session()
        return self.content.automatic_scope(self.ctx, 'claude', {
            'session_id': self.native_id, 'cwd': str(self.project),
        })

    def task(self):
        return {'id': 'sample-task', 'result': 'Measured the samples.', 'next_step': 'Compare samples.'}

    def indexed_receipt(self, event_id):
        engine = self.sync.SyncEngine(self.vault, self.state)
        with engine.store._connect() as db:
            return json.loads(db.execute('SELECT payload FROM receipts WHERE id=?', (event_id,)).fetchone()[0])

    def test_queue_conflict_leaves_missing_parents_untouched(self):
        from v3_selection_store_test import attempt

        evidence = self.file('evidence.md', 'Reviewed measurement.\n')
        for op, payload, parent in (
            ('note_create', {'source': 'notes/nested/new.md', 'text': 'A measured result.'}, 'notes'),
            ('task_create', self.task(), 'tasks'),
            ('receipt', {'event_id': 'queue-event', 'result': 'A measured result.',
                         'refs': [evidence.name]}, 'receipts'),
        ):
            with self.subTest(op=op):
                request = self.envelope(op, payload)
                with fixtures.working_directory(self.project):
                    accepted = attempt(self.ctx, request, 'queue', 'queued')
                self.assertTrue(accepted['accepted'])
                folder = self.vault / parent
                self.assertFalse(folder.exists())
                self.assertEqual(self.send(request)['reason'], 'conflict')
                self.assertFalse(folder.exists())

    def test_admission_rejection_leaves_missing_parents_untouched(self):
        publication = importlib.import_module('beyin_v3_selection_publish')
        request = self.envelope('note_create', {'source': 'notes/nested/new.md', 'text': 'A measured result.'})
        notes = self.vault / 'notes'
        notes.mkdir()
        before = notes.stat().st_ino
        with patch.object(publication.store, 'reserve', return_value={
            'accepted': False, 'status': 'skipped', 'reason': 'expired',
        }) as reserve:
            self.assertEqual(self.send(request)['reason'], 'expired')
        reserve.assert_called_once()
        self.assertEqual(notes.stat().st_ino, before)
        self.assertEqual(list(notes.iterdir()), [])

    def test_missing_parent_rejects_replaced_ancestor(self):
        publication = importlib.import_module('beyin_v3_selection_publish')
        request = self.envelope('note_create', {'source': 'notes/nested/new.md', 'text': 'A measured result.'})
        notes = self.vault / 'notes'
        notes.mkdir()
        original = self.vault / 'original'
        accept = publication._accept

        def replace_ancestor(*args):
            reservation = accept(*args)
            notes.rename(original)
            notes.mkdir()
            return reservation

        with patch.object(publication, '_accept', side_effect=replace_ancestor):
            self.assertEqual(self.send(request)['reason'], 'conflict')
        self.assertEqual(list(original.iterdir()), [])
        self.assertEqual(list(notes.iterdir()), [])

    def test_retry_after_parent_creation_keeps_its_identity(self):
        publication = importlib.import_module('beyin_v3_selection_publish')
        request = self.envelope('note_create', {'source': 'notes/nested/new.md', 'text': 'A measured result.'})
        source = self.vault / request['payload']['source']
        with patch.object(publication, '_manifest', side_effect=OSError):
            self.assertEqual(self.send(request)['reason'], 'storage_error')
        self.assertFalse(source.exists())
        parent_identity = source.parent.stat().st_ino
        self.assertEqual(self.send(request)['status'], 'written')
        self.assertEqual(self.send(request)['status'], 'unchanged')
        self.assertEqual(source.parent.stat().st_ino, parent_identity)
        self.assertEqual(list(source.parent.iterdir()), [source])

    def test_knowledge_requires_save(self):
        create = self.envelope('note_create', {'source': 'notes/sample.md', 'text': 'Three samples. Keep this.'})
        denied = deepcopy(create)
        denied['selection']['basis'] = 'work_result'
        self.assertEqual(self.send(denied)['status'], 'error')
        self.assertFalse((self.vault / 'notes/sample.md').exists())
        self.assertEqual(self.send(create)['status'], 'written')
        path = self.vault / 'notes/sample.md'
        before = path.read_bytes()
        patch = {'source': 'notes/sample.md', 'old': 'Three', 'new': 'Four',
                 'expected_source_digest': hashlib.sha256(before).hexdigest()}
        denied = self.envelope('note_update', patch)
        denied['selection']['save'] = 'deny_content'
        self.assertEqual(self.send(denied)['status'], 'error')
        outside_edit = path.read_bytes()
        self.assertEqual(outside_edit, before)
        self.assertEqual(self.write('note_update', dict(patch, expected_source_digest='0' * 64))['reason'], 'conflict')
        edit = self.envelope('note_update', patch)
        self.assertEqual(self.send(edit)['status'], 'written')
        self.assertEqual(self.send(edit)['status'], 'unchanged')
        self.assertEqual(path.read_bytes(), before.replace(b'Three', b'Four'))
        private = self.file('notes/private.md', self.sync.render({
            'kind': 'note', 'visibility': 'private', 'remote_allowed': False,
        }, 'Private sample. Keep this.\n'))
        prior = private.read_bytes()
        request = self.envelope('note_update', {
            'source': 'notes/private.md', 'old': 'sample', 'new': 'measurement',
            'expected_source_digest': hashlib.sha256(prior).hexdigest(),
        })
        publication = importlib.import_module('beyin_v3_selection_publish')
        with self.content.notes.vault_locked(self.vault), fixtures.working_directory(self.project):
            extra = {'target': request['payload']['source'], 'previous': publication.snapshot(self.ctx, 'notes/private.md'),
                     'final': prior.replace(b'private', b'public').replace(b'sample', b'measurement')}
            result = publication.publish(self.ctx, {'request': request, 'route': 'direct'}, (extra,))
        self.assertEqual(result['reason'], 'conflict')
        self.assertEqual(private.read_bytes(), prior)
        self.assertEqual(self.send(request)['status'], 'written')
        self.assertEqual(private.read_bytes(), prior.replace(b'sample', b'measurement'))

    def test_work_once(self):
        self.file('notes/sample.md', 'Sample result.\n')
        self.assertEqual(self.write('task_create', self.task())['status'], 'written')
        update = self.envelope('task_update', dict(self.task(), result='Compared samples.', expected_revision=1))
        self.assertEqual(self.send(update)['status'], 'written')
        self.assertEqual(self.send(update)['status'], 'unchanged')
        self.assertEqual(self.write('task_update', update['payload'])['reason'], 'conflict')
        receipt = {'event_id': 'sample-event', 'result': 'Compared samples.', 'refs': ['notes/sample.md']}
        self.assertEqual(self.write('receipt', receipt)['status'], 'written')
        self.assertEqual(self.write('receipt', receipt)['status'], 'unchanged')
        revision = self.sync.parse((self.vault / 'tasks/sample-task.md').read_text())[0]['revision']
        engine = self.sync.SyncEngine(self.vault, self.state)
        with engine.store._connect() as db:
            events = db.execute('SELECT count(*) FROM receipts').fetchone()[0]
        self.assertEqual((revision, events), (2, 1))
        self.assertEqual(len(list((self.vault / 'receipts').glob('*.md'))), 1)
        scope = self.content.automatic_scope(self.ctx)
        view = self.bridge.project_context(self.vault, self.state, '', '', selection_scope=scope)
        self.assertIn('Compared samples.', view)
        self.assertIn('Compare samples.', view)
        self.file('notes/sample.md', self.sync.render({'kind': 'note', 'visibility': 'private'}, 'Sample result.\n'))
        self.assertEqual(self.write('receipt', receipt)['reason'], 'sensitive')
        self.assertEqual(len(list((self.vault / 'receipts').glob('*.md'))), 1)

    def test_wrong_kind(self):
        writes = 0
        for key in ('quote', 'title', 'facts', 'learning', 'reason', 'links', 'metadata', 'card', 'visibility'):
            with self.subTest(key=key):
                result = self.write('task_create', dict(self.task(), **{key: 'Synthetic value'}))
                writes += result['status'] == 'written'
        for kind in ('preference', 'task', 'fact', 'rule', 'receipt'):
            source = 'notes/typed-' + kind + '.md'
            path = self.file(source, self.sync.render({'kind': kind}, 'Previous body.\n'))
            raw = path.read_bytes()
            result = self.write('note_update', {'source': source, 'old': 'Previous', 'new': 'Edited',
                                                'expected_source_digest': hashlib.sha256(raw).hexdigest()})
            writes += result['status'] == 'written'
            self.assertEqual(path.read_bytes(), raw)
        for source in ('tasks/other.md', '../outside.md', 'knowledge/v3/outcomes.md'):
            writes += self.write('note_create', {'source': source, 'text': 'A sample.'})['status'] == 'written'
        self.assertEqual(writes, 0)
        self.assertFalse((self.vault / 'tasks').exists())
        direct = self.sync.SyncEngine(self.vault, self.state)
        with self.assertRaises(self.sync.ReceiptConflict):
            direct.store.submit_receipt('unapproved', 'Unapproved result.', ['notes/typed-fact.md'], 'claude')
        with self.assertRaises(self.content.notes.NoteConflict):
            self.content.notes.apply(direct, {'source': 'notes/unapproved.md', 'expected_sha256': None,
                                               'text': 'Unapproved text.'})
        self.assertFalse((self.vault / 'notes/unapproved.md').exists())

    def test_work_payload_mapping(self):
        first, second = 'notes/one.md', 'notes/two.md'
        for ref in (first, second):
            self.file(ref, 'Sample evidence.\n')
        refs = [second, first]
        self.assertEqual(self.write('task_create', dict(self.task(), refs=refs))['status'], 'written')
        metadata, body = self.sync.parse((self.vault / 'tasks/sample-task.md').read_text())
        self.assertEqual((metadata['owner'], metadata['revision'], metadata['status']), ('claude', 1, 'active'))
        self.assertEqual((metadata['evidence_refs'], metadata['next_action'], body),
                         (refs, self.task()['next_step'], self.task()['result'] + '\n'))
        receipt = {'event_id': 'sample-event', 'result': 'Measurements recorded.',
                   'refs': refs, 'next_step': 'Check the second measurement.'}
        self.assertEqual(self.write('receipt', receipt)['status'], 'written')
        event = self.indexed_receipt('sample-event')
        self.assertEqual((event['summary'], event['next_step'], event['refs']),
                         (receipt['result'], receipt['next_step'], refs))
        self.assertEqual(self.write('receipt', receipt)['status'], 'unchanged')
        self.assertEqual(self.write('receipt', dict(receipt, refs=refs[::-1]))['reason'], 'conflict')
        self.assertEqual(self.write('task_update', dict(self.task(), expected_revision=2))['reason'], 'conflict')
        for path in ((self.vault / 'knowledge/v3/outcomes.md'), *list((self.vault / 'daily/v3').glob('*.md'))):
            self.assertEqual(path.read_text().count(receipt['next_step']), 1)
        self.assertEqual(len(list((self.vault / 'daily/v3').glob('*.md'))), 1)
        projections = importlib.import_module('beyin_v3_projections')
        recap = importlib.import_module('beyin_v3_recap')
        engine = self.sync.SyncEngine(self.vault, self.state)
        with engine.store._connect() as db:
            checkpoint = db.execute('SELECT project_id, work_scope FROM receipt_checkpoints WHERE session=?',
                                    (event['session'],)).fetchone()
            self.assertEqual(checkpoint, (None, 'global'))
            result = projections.recent_receipts(db, today=self.now.date(), vault=self.vault,
                                                  include_session=True)
            summary = recap.collect_daily_summary(self.vault, self.state, engine.store, db, result,
                                                  None, lambda *_args, **_kwargs: True, today=self.now.date())
        self.assertEqual(summary['sessions'][0]['next_steps'], [receipt['next_step']])
        self.assertEqual(summary['open_tasks'][0]['next_step'], self.task()['next_step'])

    def test_project_work_isolation(self):
        left = self.bind('left')
        self.assertIsNotNone(left.target)
        left_id = left.target['project_id']
        left_event = {'session_id': self.native_id, 'cwd': str(self.project)}
        self.file('left/Example/evidence.md', 'Sample evidence.\n')
        bridge_scope = 'synthetic-bridge-scope'
        self.sessions.observe(self.ctx, 'claude', 'SessionStart',
                              dict(left_event, hook_event_name='SessionStart', source='resume'),
                              bridge_scope=bridge_scope)
        self.assertEqual(self.write('task_create', self.task(), scope='project')['status'], 'written')
        receipt = {'event_id': 'sample-event', 'result': 'Left result.', 'next_step': 'Left next step.',
                   'refs': ['left/Example/evidence.md']}
        self.assertEqual(self.write('receipt', receipt, scope='project')['status'], 'written')
        event = self.indexed_receipt(receipt['event_id'])
        checkpoint = hashlib.sha256(json.dumps([bridge_scope, self.native_id]).encode()).hexdigest()[:24]
        self.assertEqual((event['session'], event['project_id']), (checkpoint, left_id))
        engine = self.sync.SyncEngine(self.vault, self.state)
        with engine.store._connect() as db:
            scoped_checkpoint = db.execute(
                'SELECT project, project_id FROM selective_receipt_checkpoints WHERE digest=?',
                (hashlib.sha256(event['event_id'].encode()).hexdigest(),)).fetchone()
        self.assertEqual(scoped_checkpoint, (left.target['project'], left_id))
        path = self.file('tasks/unproved.md', self.sync.render({
            'kind': 'task', 'id': 'unproved', 'project': 'Example', 'owner': 'claude',
            'status': 'active', 'title': 'Unproved result', 'next_action': 'Unproved next step',
            'due_at': '2026-12-14', 'revision': 1,
        }, 'Unproved work.\n'))
        self.sync.SyncEngine(self.vault, self.state).sync()
        self.file('right/Example/evidence.md', 'Separate sample evidence.\n')
        before = {p: p.read_bytes() for p in self.vault.rglob('*.md')}
        right = self.bind('right')
        left = self.content.automatic_scope(self.ctx, 'claude', left_event)
        self.assertEqual(left.target['project'], right.target['project'])
        self.assertEqual(left.target['project_id'], left_id)
        self.assertNotEqual(left_id, right.target['project_id'])
        for op, payload in (('task_create', self.task()),
                            ('task_update', dict(self.task(), expected_revision=1, refs=['left/Example/evidence.md'])),
                            ('receipt', dict(receipt, refs=['right/Example/evidence.md']))):
            reason = self.write(op, payload, scope='project')['reason']
            self.assertEqual(reason, 'conflict')
        context = self.bridge.project_context(self.vault, self.state, '', '', selection_scope=right)
        self.assertEqual(context, '')
        context = self.bridge.project_context(self.vault, self.state, '', '', selection_scope=left)
        for text in ('Left result.', 'Left next step.', self.task()['result'], self.task()['next_step']):
            self.assertIn(text, context)
        self.assertIn(path, before)
        self.assertNotIn('Unproved', context)
        self.assertEqual({p: p.read_bytes() for p in self.vault.rglob('*.md')}, before)

    def test_completion_contract(self):
        task = self.task()
        source = 'tasks/sample-task.md'
        path = self.file(source, self.sync.render({
            'kind': 'task', 'id': task['id'], 'revision': 1, 'owner': 'claude',
            'status': 'active', 'completion_contract': 'strict',
            'completion_criterion': 'Review the sample result.',
        }, 'Original task.\n'))
        self.sync.SyncEngine(self.vault, self.state).sync()
        before = path.read_bytes()
        self.file('notes/irrelevant.md', 'A different task.\n')
        closing = {'id': task['id'], 'result': 'Reviewed samples.', 'expected_revision': 1}
        for refs in (None, ['notes/irrelevant.md']):
            payload = dict(closing, refs=refs) if refs else closing
            self.assertEqual(self.write('task_update', payload)['reason'], 'conflict')
            self.assertEqual(path.read_bytes(), before)
        self.file('notes/evidence.md', 'Reviewed calibration for sample-task.\n')
        self.assertEqual(self.write('task_update', dict(closing, refs=['notes/evidence.md']))['status'], 'written')
        metadata, body = self.sync.parse(path.read_text())
        self.assertEqual((metadata['status'], metadata['completion_contract'], metadata['revision']), ('done', 'strict', 2))
        self.assertEqual(metadata['completion_criterion'], 'Review the sample result.')
        self.assertEqual(body, closing['result'] + '\n')
        self.assertNotIn('next_action', metadata)
        self.assertEqual(self.write('task_create', {'id': 'unproved', 'result': 'Claimed completion.'})['reason'],
                         'conflict')

    def test_installed_selective_sources(self):
        self.install_entry()
        self.now = datetime.now(timezone.utc)
        self.open_session()
        note = {'source': 'notes/installed.md', 'text': 'Installed note result.'}
        receipt = {'event_id': 'installed-result', 'result': 'Installed work result.',
                   'refs': [note['source']], 'next_step': 'Verify the installed result.'}
        for op, payload, status in (('note_create', note, 'written'), ('receipt', receipt, 'written'),
                                    ('receipt', receipt, 'unchanged')):
            done = self.entry('installed', ['selective-write'], payload=self.envelope(op, payload))
            self.assertEqual(done.returncode, 0)
            self.assertEqual(self.cli_result(done)['status'], status)
        self.assertEqual(self.indexed_receipt(receipt['event_id'])['next_step'], receipt['next_step'])

    def test_receipt_projection_retry_preserves_the_source(self):
        projections = importlib.import_module('beyin_v3_projections')
        self.file('notes/evidence.md', 'Reviewed measurement.\n')
        request = self.envelope('receipt', {'event_id': 'retry-outcome', 'result': 'Measurement completed.',
                                            'refs': ['notes/evidence.md'], 'next_step': 'Check the measurement.'})
        with patch.object(projections, 'project_work_receipts', side_effect=OSError):
            self.assertEqual(self.send(request)['status'], 'partial')
            self.assertEqual(self.send(request)['status'], 'partial')
        source, = (self.vault / 'receipts').glob('*.md')
        before = source.read_bytes(), source.stat().st_ino
        self.assertEqual(self.send(request)['status'], 'unchanged')
        self.assertEqual((source.read_bytes(), source.stat().st_ino), before)
        outcomes = (self.vault / 'knowledge/v3/outcomes.md').read_text()
        self.assertEqual(outcomes.count('Measurement completed.'), 1)
        self.assertEqual(outcomes.count('Check the measurement.'), 1)
