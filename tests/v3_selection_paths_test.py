"""Selective entry points refuse before setup, copying or publication."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection
import importlib
import json
from threading import Thread
from unittest.mock import patch

from v3_selection_helpers import SelectionCase, content_rows, side_effects, tree_bytes
from v3_selection_policy_test import SelectionPolicyTest as PolicyFixture, working_directory
from v3_selection_work_test import SelectionWorkTest as WorkFixture


class SelectionPathsTest(SelectionCase):
    mode = PolicyFixture.mode
    native_id = PolicyFixture.native_id
    open_session = PolicyFixture.open_session
    request = PolicyFixture.request
    entry = PolicyFixture.entry
    install_entry = PolicyFixture.install_entry
    cli_result = PolicyFixture.cli_result
    envelope = WorkFixture.envelope
    file = WorkFixture.file
    task = WorkFixture.task

    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.sequence = 0
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.policy = importlib.import_module('beyin_v3_selection')
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.sync = importlib.import_module('beyin_v3_sync')
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.mode()
        self.open_session()
        self.engine = self.sync.SyncEngine(self.vault, self.state)
        self.store = self.engine.store
        self.install_entry()
        self.marker = 'Synthetic path sample 61843'
        self.attachment = self.root / 'sample.txt'
        self.attachment.write_text(self.marker, encoding='utf-8')

    def check_refused(self, result):
        self.assertIsInstance(result, dict)
        self.assertIn(result.get('reason'), ('invalid_request', 'config_error', 'session_unverified',
                                            'no_save', 'conflict'))
        self.assertNotIn(self.marker, json.dumps(result))

    def direct_refused(self, call):
        try:
            result = call()
        except ValueError as exc:
            self.assertNotIn(self.marker, str(exc))
            self.assertIn(str(exc), ('invalid_request', 'config_error', 'session_unverified', 'conflict', 'expired'))
        else:
            self.check_refused(result)

    def cli_refused(self, command, payload=None):
        for route in ('source', 'installed'):
            with self.subTest(route=route, command=command):
                done = self.entry(route, command, payload=payload)
                result = self.cli_result(done)
                if done.returncode == 0:
                    self.assertEqual(result['status'], 'skipped')
                self.check_refused(result)

    def assert_no_effects(self, operation):
        def auxiliary_state():
            return {name: raw for name, raw in tree_bytes(self.state).items()
                    if not name.startswith(('memory.sqlite3', 'selective/faults.sqlite3'))}

        before, rows = tree_bytes(self.vault), content_rows(self.store)
        auxiliary = auxiliary_state()
        with (patch('tempfile.mkstemp', wraps=__import__('tempfile').mkstemp) as mkstemp,
              patch('shutil.copyfile', wraps=__import__('shutil').copyfile) as copy,
              patch('tempfile.NamedTemporaryFile', wraps=__import__('tempfile').NamedTemporaryFile) as temp,
              patch('urllib.request.urlopen', side_effect=AssertionError('remote fixture call')) as remote):
            operation()
        sources, db_rows, inbox, copies, temporary, remote_calls = side_effects(
            before, tree_bytes(self.vault), rows, content_rows(self.store),
            copy.call_count, temp.call_count + mkstemp.call_count, remote.call_count)
        self.assertEqual((sources, db_rows, inbox, copies, temporary, remote_calls), (0, 0, 0, 0, 0, 0))
        self.assertEqual(auxiliary_state(), auxiliary)

    def test_denied_entry_matrix(self):
        checkpoint = importlib.import_module('beyin_v3_checkpoint')
        compact = importlib.import_module('beyin_v3_compact')
        homepages = importlib.import_module('beyin_v3_homepages')
        server = importlib.import_module('beyin_v3_ingest_server')
        yakala = importlib.import_module('beyin_v3_yakala')
        request = self.envelope('note_create', {'source': 'notes/sample.md', 'text': self.marker})
        legacy = {'id': 'sample', 'source': 'sample.md', 'text': self.marker}
        for case in ('unverified', 'banned', 'forged_owner', 'broken'):
            with self.subTest(case=case):
                selection = deepcopy(request['selection'])
                if case == 'unverified':
                    selection.pop('session')
                elif case == 'banned':
                    self.sessions.block_session(self.ctx, 'claude', self.native_id)
                elif case == 'forged_owner':
                    selection['owner'] = True
                else:
                    (self.state / 'selective/config.json').write_bytes(b'{broken fixture')
                note = dict(request['payload'], selection=selection)

                def denied():
                    for command, payload in (
                        (('note-create',), note), (('note-edit',), note), (('task-create',), note),
                        (('task-update',), note), (('ingest',), dict(legacy, selection=selection)),
                        (('receipt',), note), (('homepage-create',), note),
                        (('checkpoint', '--dry-run'), {'card': {'body': self.marker}, 'selection': selection}),
                        (('goal', '--set', self.marker), None), (('yakala', 'ekle', self.marker), None),
                        (('mutation-queue', '--enqueue'), note), (('chat-trace', 'write'), None),
                        (('learn', '--candidate', self.marker), None), (('observation', 'add'), note),
                        (('ingest-server',), None),
                    ):
                        self.cli_refused(command, payload)
                    for call in (
                        lambda: self.store.ingest(legacy),
                        lambda: self.store.update_task('sample', 1, {'text': self.marker}),
                        lambda: self.store.submit_receipt('sample', self.marker, ['sample.md'], 'manual'),
                        lambda: self.engine.receipt('sample', self.marker, ['sample.md'], 'manual'),
                        lambda: self.engine.note_edit(note),
                        lambda: self.engine.note_create('notes/sample.md', self.marker),
                        lambda: homepages.create(self.engine, note),
                        lambda: checkpoint.run_checkpoint(self.engine, self.vault, self.state,
                                                          {'card': {'body': self.marker}}, dry_run=True),
                        lambda: checkpoint.session_goal(self.store, 'claude', 'sample', self.marker),
                        lambda: compact.compact(self.vault, self.state, dry_run=True),
                        lambda: server.save_capture(self.vault, self.marker),
                        lambda: yakala.capture(self.vault, text=self.marker, files=[self.attachment], state=self.state),
                        lambda: yakala.enqueue_agent(self.vault, self.state, 'sample', self.marker),
                        lambda: yakala.enqueue_agent_batch(self.vault, self.state, request=self.marker),
                        lambda: yakala._agent_write_note(self.vault, self.state, {}, 'sample', self.marker),
                    ):
                        with self.subTest(writer=call.__code__.co_firstlineno):
                            self.direct_refused(call)

                self.assert_no_effects(denied)

    def test_batch_all_or_none(self):
        first = self.envelope('task_create', self.task())
        second = self.envelope('receipt', {'event_id': 'sample-event', 'result': self.marker,
                                          'refs': ['missing.md']})
        def denied():
            with working_directory(self.project):
                preflight = getattr(self.policy, 'preflight_batch', None)
                if preflight is None:
                    self.fail('Missing selective batch preflight')
                self.direct_refused(lambda: preflight(self.ctx, [first, second]))
                duplicate = self.envelope('task_create', dict(self.task(), result='Different sample.'))
                self.direct_refused(lambda: preflight(self.ctx, [first, duplicate]))
                self.check_refused(importlib.import_module('beyin_v3_checkpoint').run_checkpoint(
                    self.engine, self.vault, self.state, {'task': first, 'receipt': second}))
                self.check_refused(self.store.ingest([first, second]))
            self.cli_refused(('checkpoint',), {'task': first, 'receipt': second})
            self.cli_refused(('ingest',), [first, second])
        self.assert_no_effects(denied)

    def test_batch_policy_rejections_are_skipped(self):
        """§10: a batch preflight refused for a policy reason is skipped (exit 0), not an error."""
        first = self.envelope('task_create', self.task())
        second = self.envelope('task_create', dict(self.task(), id='sample-second', result='Second sample.'))
        duplicate = dict(deepcopy(second), selection=first['selection'])
        source = self.file('notes/sample.md', '# Sample\n\nIndexed sample.\n')
        self.engine.index_existing()
        record, = (row for _, payload in content_rows(self.store)[0]
                   if (row := json.loads(payload))['source'] == 'notes/sample.md')

        def expect(command, payload, reason):
            for route in ('source', 'installed'):
                with self.subTest(route=route, command=command, reason=reason):
                    done = self.entry(route, command, payload=payload)
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                    self.assertEqual(self.cli_result(done), {'status': 'skipped', 'reason': reason,
                                                             'notify': False, 'target_kind': 'none'})

        receipt = self.envelope('receipt', {'event_id': 'sample-event', 'result': 'Sample result.',
                                            'refs': ['notes/sample.md']})
        receipt['selection']['session'] = 'another-sample-session'

        def conflicts():
            expect(('checkpoint',), {'task': first, 'receipt': receipt}, 'conflict')
            expect(('ingest',), [first, duplicate], 'conflict')
            expect(('ingest',), [dict(record, source_sha256='0' * 64)], 'conflict')

        def banned():
            expect(('checkpoint',), {'task': first}, 'no_save')
            expect(('checkpoint', '--dry-run'), {'task': first}, 'no_save')
            expect(('ingest',), [first, second], 'no_save')

        self.assert_no_effects(conflicts)
        self.sessions.block_session(self.ctx, 'claude', self.native_id)
        self.assert_no_effects(banned)
        self.assertTrue(source.is_file())
        # Lock waits keep their own error, not invalid_request.
        notes = importlib.import_module('beyin_v3_notes')
        for exc in (notes.NoteConflict('writer busy'), TimeoutError()):
            with self.subTest(lock=type(exc).__name__), patch.object(notes, 'vault_locked', side_effect=exc):
                with self.assertRaises(self.policy.LegacyWriteDenied) as raised:
                    self.policy.managed_import(self.ctx, [record])
                self.assertEqual(str(raised.exception), 'lock_timeout')
        # A storage failure while writing the index row is a storage error, not a bad request.
        with patch.object(self.sync.SyncEngine, '__init__', side_effect=OSError(28, 'synthetic full disk')):
            with self.assertRaises(self.policy.LegacyWriteDenied) as raised:
                self.policy.managed_import(self.ctx, [record])
        self.assertEqual(str(raised.exception), 'storage_error')

    def test_import_source(self):
        source = self.file('notes/sample.md', '# Sample\n\n' + self.marker + '\n')
        self.engine.index_existing()
        record, = (row for _, payload in content_rows(self.store)[0]
                   if (row := json.loads(payload))['source'] == 'notes/sample.md')
        old_rows = content_rows(self.store)
        before = tree_bytes(self.vault)
        self.assertEqual(self.store.ingest(record), record)
        self.direct_refused(lambda: self.store.ingest(dict(record, text='Different synthetic body.')))
        self.direct_refused(lambda: self.store.ingest(dict(record, source='notes/absent.md')))
        self.assertTrue(source.is_file())
        self.assertEqual(tree_bytes(self.vault), before)
        self.assertEqual(content_rows(self.store), old_rows)
        for route in ('source', 'installed'):
            done = self.entry(route, ('ingest',), payload=[record])
            self.assertEqual(done.returncode, 0)
            self.assertEqual(self.cli_result(done), [record])
        self.cli_refused(('ingest',), [record, dict(record, text='Different synthetic body.')])
        self.assertEqual(content_rows(self.store), old_rows)
        manual = self.file('notes/new.md', '# Existing sample\n')
        request = {'id': 'md-' + hashlib.sha256(b'notes/new.md').hexdigest()[:24],
                   'source': 'notes/new.md', 'kind': 'note', 'text': '# Existing sample\n'}
        self.cli_refused(('ingest',), [request, dict(request, source='notes/missing.md')])
        self.assertEqual(content_rows(self.store), old_rows)
        indexed = self.store.ingest(request)
        self.assertEqual(indexed['source_sha256'], hashlib.sha256(manual.read_bytes()).hexdigest())
        self.assertEqual(len(content_rows(self.store)[0]), len(old_rows[0]) + 1)

    def test_workspace_provision_no_first_copy(self):
        spaces = importlib.import_module('beyin_v3_workspaces')
        previous = self.file('previous.md', self.marker)
        registry = self.file(spaces.WORKSPACES_FILE, json.dumps({
            'schema_version': 1, 'workspaces': {'pending': {'kind': 'general', 'provision': {
                'status': 'pending', 'plan': {'name': 'Pending', 'kind': 'general',
                                              'description': self.marker, 'rules': self.marker,
                                              'project_parent': 'projects', 'sources': ['projects/pending']},
            }}},
        }))
        old_registry = registry.read_bytes()
        for mode in ('on', 'config_error'):
            if mode == 'config_error':
                (self.state / 'selective/config.json').write_bytes(b'{broken fixture')
            with self.subTest(mode=mode):
                def denied():
                    for command in (('workspace', 'plan', 'sample'), ('workspace', 'provision', 'sample', '--dry-run'),
                                    ('workspace', 'provision', 'sample')):
                        self.cli_refused((*command, '--description', self.marker, '--rules', self.marker))
                    self.direct_refused(lambda: spaces.manage(self.vault, 'plan', 'sample', description=self.marker))
                    self.direct_refused(lambda: spaces.plan_workspace(self.vault, 'sample', description=self.marker))
                    for preview in (True, False):
                        self.direct_refused(lambda: spaces.provision_workspace(
                            self.vault, 'sample', description=self.marker, dry_run=preview))
                    self.cli_refused(('workspace', 'provision', 'pending'))
                    with patch.object(spaces, '_read_registry', side_effect=AssertionError('pending plan read')):
                        self.direct_refused(lambda: spaces.provision_workspace(self.vault, 'pending'))
                self.assert_no_effects(denied)
                self.assertEqual(previous.read_text(), self.marker)
                self.assertEqual(registry.read_bytes(), old_registry)

    def test_derived_writers(self):
        journey = importlib.import_module('beyin_v3_journey')
        lint = importlib.import_module('beyin_v3_lint')
        projections = importlib.import_module('beyin_v3_projections')
        self.file('knowledge/sample.md', self.marker)
        for mode in ('on', 'config_error'):
            if mode == 'config_error':
                (self.state / 'selective/config.json').write_bytes(b'{broken fixture')
            with self.subTest(mode=mode):
                def denied():
                    for command in (('moc',), ('journey', '--write'), ('recover-views',), ('sync', '--recover-views')):
                        self.cli_refused(command)
                    self.direct_refused(lambda: lint.manage(self.vault, 'moc', state=self.state))
                    self.direct_refused(lambda: lint.generate_moc(self.vault))
                    self.direct_refused(lambda: journey.write_journey(self.vault, self.state, {'content': self.marker}))
                    self.direct_refused(lambda: self.engine.sync(recover_views=True))
                    with self.store._connect() as db:
                        self.direct_refused(lambda: projections.project_receipts(self.engine, db, recover_views=True))
                        self.direct_refused(lambda: projections.project_work_receipts(self.engine, db))
                self.assert_no_effects(denied)
                for route in ('source', 'installed'):
                    before = tree_bytes(self.vault)
                    self.assertEqual(self.entry(route, ('journey',)).returncode, 0)
                    self.assertEqual(self.entry(route, ('sync',)).returncode, 0)
                    self.assertEqual(tree_bytes(self.vault), before)
                indexed = [json.loads(payload) for _, payload in content_rows(self.store)[0]]
                self.assertEqual([row['text'] for row in indexed if row['source'] == 'knowledge/sample.md'],
                                 [self.marker])


    def test_managed_aliases_and_checkpoint(self):
        for route in ('source', 'installed'):
            request = self.envelope('note_create', {'source': f'notes/{route}.md', 'text': self.marker})
            result = self.entry(route, ('note-create',), payload=dict(request['payload'], selection=request['selection']))
            self.assertEqual(result.returncode, 0)
            self.assertEqual(self.cli_result(result)['status'], 'written')
        self.file('notes/evidence.md', 'Measured samples.\n')
        task = self.envelope('task_create', self.task())
        receipt = self.envelope('receipt', {'event_id': 'sample-event', 'result': 'Measured samples.',
                                           'refs': ['notes/evidence.md'], 'next_step': 'Compare samples.'})
        request = {'task': task, 'receipt': receipt}
        before = tree_bytes(self.vault)
        preview = self.entry('installed', ('checkpoint', '--dry-run'), payload=request)
        self.assertEqual(self.cli_result(preview), {'status': 'ready', 'steps': 2})
        self.assertEqual(tree_bytes(self.vault), before)
        published = self.entry('source', ('checkpoint',), payload=request)
        self.assertEqual(self.cli_result(published)['status'], 'written')
        after = tree_bytes(self.vault)
        repeated = self.entry('installed', ('checkpoint',), payload=request)
        self.assertEqual(self.cli_result(repeated)['status'], 'unchanged')
        self.assertEqual(tree_bytes(self.vault), after)

    def assert_receipt_view_recovery(self, intervene=None):
        projections = importlib.import_module('beyin_v3_projections')
        publish = importlib.import_module('beyin_v3_selection_publish')
        store = importlib.import_module('beyin_v3_selection_store')
        results = importlib.import_module('beyin_v3_selection_result')
        self.file('notes/evidence.md', 'Measured samples.\n')
        payload = {'event_id': 'interrupted-outcome', 'result': 'Sample measurement completed.',
                   'refs': ['notes/evidence.md'], 'next_step': 'Verify the sample measurement.'}
        request = self.envelope('receipt', payload)
        outcomes = self.vault / 'knowledge/v3/outcomes.md'

        def dispatch(envelope):
            with working_directory(self.project):
                return self.policy.dispatch(self.ctx, envelope)

        def fault_refs():
            with results._fault_store(self.ctx, create=False) as (db, _):
                return db.execute('SELECT source FROM faults WHERE reason=?',
                                  ('source_written_pending_index',)).fetchall()

        def checkpoints():
            with self.store._connect() as db:
                if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='selective_receipt_checkpoints'").fetchone():
                    return []
                return db.execute('SELECT digest, source_digest FROM selective_receipt_checkpoints').fetchall()

        with patch.object(projections, 'project_work_receipts', side_effect=OSError) as projection:
            interrupted = dispatch(request)
        self.assertEqual((interrupted['status'], interrupted['reason'], interrupted['notify']),
                         ('partial', 'source_written_pending_index', True))
        projection.assert_called_once()
        ref = interrupted['ref']
        source, = (self.vault / 'receipts').glob('*.md')
        before = source.read_bytes(), source.stat().st_ino
        faults = [(hashlib.sha256(ref.encode()).hexdigest(),)]
        self.assertEqual(fault_refs(), faults)

        with patch.object(projections, 'project_work_receipts', wraps=projections.project_work_receipts) as projection:
            if intervene is not None:
                intervene(dispatch)
            projection.assert_not_called()
            self.assertFalse(outcomes.exists())
            self.assertEqual(checkpoints(), [])
            self.assertEqual(store.pending_refs(self.ctx), (ref,))
            _, _, marker, state = publish._admission(self.ctx, {'route': 'direct', 'request': request})
            self.assertTrue(marker['targets'][0]['published'])
            self.assertIn(state, ('pending', 'partial'))
            self.assertEqual(fault_refs(), faults)
            self.assertEqual(dispatch(request)['status'], 'unchanged')
            self.assertEqual(dispatch(request)['status'], 'unchanged')
            projection.assert_called_once()

        self.assertEqual(tuple((self.vault / 'receipts').glob('*.md')), (source,))
        self.assertEqual((source.read_bytes(), source.stat().st_ino), before)
        view = outcomes.read_text(encoding='utf-8')
        self.assertEqual(view.count(payload['result']), 1)
        self.assertEqual(view.count(payload['next_step']), 1)
        self.assertEqual(checkpoints(), [(hashlib.sha256(payload['event_id'].encode()).hexdigest(),
                                          hashlib.sha256(before[0]).hexdigest())])
        self.assertEqual(store.pending_refs(self.ctx), ())
        self.assertEqual(fault_refs(), [])

    def test_receipt_view_retry_after_interruption(self):
        self.assert_receipt_view_recovery()

    def test_receipt_view_retry_after_plain_sync(self):
        self.assert_receipt_view_recovery(lambda _: self.engine.sync())

    def test_receipt_view_retry_after_other_managed_write(self):
        def write_other(dispatch):
            note = self.envelope('note_create', {'source': 'notes/other.md', 'text': 'Another sample note.'})
            self.assertEqual(dispatch(note)['status'], 'written')

        self.assert_receipt_view_recovery(write_other)

    def test_work_view_requires_original_receipt_bytes(self):
        self.file('notes/evidence.md', 'Measured samples.\n')
        first = self.envelope('receipt', {'event_id': 'first-outcome', 'result': 'Attested sample outcome.',
                                          'refs': ['notes/evidence.md']})
        second = self.envelope('receipt', {'event_id': 'second-outcome', 'result': 'Second attested outcome.',
                                           'refs': ['notes/evidence.md']})
        with working_directory(self.project):
            self.assertEqual(self.policy.dispatch(self.ctx, first)['status'], 'written')
        outcomes = self.vault / 'knowledge/v3/outcomes.md'
        before = outcomes.read_bytes()
        self.assertIn(b'Attested sample outcome.', before)
        source, = (self.vault / 'receipts').glob('*.md')
        source.write_bytes(source.read_bytes().replace(b'Attested sample outcome.', self.marker.encode()))
        self.engine.sync()
        self.assertEqual(outcomes.read_bytes(), before)
        with working_directory(self.project):
            self.assertEqual(self.policy.dispatch(self.ctx, second)['status'], 'written')
        output = outcomes.read_text(encoding='utf-8')
        self.assertIn('Second attested outcome.', output)
        self.assertNotIn(self.marker, output)

    def test_mobile_bearer_is_not_selection(self):
        server = importlib.import_module('beyin_v3_ingest_server')
        token = 'synthetic-loopback-capture-token'
        with server.create_server(self.vault, port=0, token=token) as listener:
            thread = Thread(target=listener.serve_forever, daemon=True)
            thread.start()
            try:
                def denied():
                    client = HTTPConnection('127.0.0.1', listener.server_port, timeout=3)
                    try:
                        client.request('POST', '/ingest', self.marker, {'Authorization': 'Bearer ' + token})
                        response = client.getresponse()
                        self.assertEqual(response.status, 403)
                        self.check_refused(json.loads(response.read()))
                    finally:
                        client.close()
                self.assert_no_effects(denied)
            finally:
                listener.shutdown()
                thread.join(3)
                self.assertFalse(thread.is_alive())


del PolicyFixture, WorkFixture
