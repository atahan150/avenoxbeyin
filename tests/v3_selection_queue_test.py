"""First-acceptance offline queue and public read boundaries."""
from datetime import timedelta
import hashlib
import importlib
import json
from unittest.mock import patch

from v3_selection_helpers import SelectionCase
from v3_package_helpers import ROOT, run_python
import v3_selection_work_test as work
import v3_selection_policy_test as fixtures


class SelectionQueueTest(SelectionCase):
    native_id = work.SelectionWorkTest.native_id
    mode = work.SelectionWorkTest.mode
    open_session = work.SelectionWorkTest.open_session
    request = work.SelectionWorkTest.request
    envelope = work.SelectionWorkTest.envelope
    file = work.SelectionWorkTest.file
    install_entry = work.SelectionWorkTest.install_entry

    def setUp(self):
        super().setUp()
        self.policy = importlib.import_module('beyin_v3_selection')
        self.sessions = self.policy.sessions
        self.mutation = importlib.import_module('beyin_v3_mutation')
        self.publication = importlib.import_module('beyin_v3_selection_publish')
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.sequence = 0
        self.queue = self.state / 'selective/queue'
        self.mutation.set_enabled(self.state, True)
        self.mode()
        self.open_session()
        self.enterContext(fixtures.working_directory(self.project))

    def test_direct_switch_refuses_config_error(self):
        """The Python switch refuses config_error like the CLI; the settings file stays as it was."""
        settings = self.state / self.mutation.SETTINGS_FILE
        before = settings.read_bytes()
        (self.state / 'selective/config.json').write_text('{}', encoding='utf-8')
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                result = self.mutation.set_enabled(self.state, enabled, vault=self.vault)
                self.assertEqual(settings.read_bytes(), before)
                self.assertEqual((result['status'], result['reason']), ('error', 'config_error'))

    def entry(self, route, args, *, payload=None):
        if route == 'source':
            return run_python(ROOT / 'scripts/beyin_v3.py',
                              ['--vault', self.vault, '--state', self.state, *args],
                              self.project, self.env, payload)
        return run_python(self.vault / 'beyin.py', args, self.project, self.env, payload)

    def enqueue(self, request, action=None):
        call = getattr(self.policy, 'enqueue_selected', None)
        self.assertTrue(callable(call), 'Missing first-acceptance enqueue')
        op = request['op']
        return call(self.ctx, action or ('note_create' if op == 'preference_create' else op), request)

    def replay(self, request):
        call = getattr(self.policy, 'replay_selected', None)
        self.assertTrue(callable(call), 'Missing verified replay')
        return call(self.ctx, (self.policy.inspect_state(self.ctx)['vault_id'],
                               request['selection']['harness'], request['selection']['request_id']))

    def note(self, name='queued'):
        return self.envelope('note_create', {'source': f'notes/{name}.md', 'text': 'Synthetic queue specimen'})

    def envelopes(self):
        return sorted(self.queue.glob('*.json'))

    def test_six_queue_pairs(self):
        source = self.file('notes/evidence.md', '---\nkind: note\n---\nOriginal sample.\n')
        task = self.envelope('task_create', {'id': 'old-task', 'result': 'First result', 'next_step': 'Continue measurement'})
        self.assertEqual(self.policy.dispatch(self.ctx, task)['status'], 'written')
        for action, request in (
            ('note_create', self.note()),
            ('note_create', self.envelope('preference_create', {'text': 'Use ceramic today'}, kind='today')),
            ('note_update', self.envelope('note_update', {
                'source': 'notes/evidence.md', 'old': 'Original', 'new': 'Updated',
                'expected_source_digest': hashlib.sha256(source.read_bytes()).hexdigest()})),
            ('task_create', self.envelope('task_create', {'id': 'new-task', 'result': 'Measured sample', 'next_step': 'Review specimen'})),
            ('task_update', self.envelope('task_update', {
                'id': 'old-task', 'result': 'Second measurement', 'next_step': 'Continue measurement', 'expected_revision': 1})),
            ('receipt', self.envelope('receipt', {
                'event_id': 'queue-event', 'result': 'Sample checked', 'refs': ['notes/evidence.md']})),
        ):
            with self.subTest(operation=request['op']):
                queued = self.enqueue(request, action)
                self.assertEqual(queued['status'], 'queued')
                self.assertEqual(self.replay(request)['status'], 'written')
        self.assertEqual(len(self.envelopes()), 6)

    def test_unauthorized_paths_leave_no_envelopes(self):
        for kind, op in [('global_rule', 'rule_add'), ('suggestion', 'suggest')]:
            request = self.request(kind, op)
            self.assertEqual(self.enqueue(request, 'note_create')['reason'], 'invalid_request')
        invalid = dict(self.note(), op='approve')
        self.assertEqual(self.enqueue(invalid, 'note_create')['reason'], 'invalid_request')
        self.mutation.set_enabled(self.state, False)
        self.assertEqual(self.enqueue(self.note())['reason'], 'queue_disabled')
        self.mutation.set_enabled(self.state, True)
        with patch.object(self.policy, '_build_source', side_effect=OSError):
            self.assertEqual(self.policy.dispatch(self.ctx, self.note())['status'], 'error')
        self.assertEqual(len(self.envelopes()), 0)

    def test_recheck_before_equality(self):
        legacy = {'mutation_id': 'legacy-sample', 'status': 'pending', 'action': 'note_create',
                  'source': 'notes/legacy.md', 'payload': {'text': 'Old queue sample'}}
        old = self.state / self.mutation.MUTATION_QUEUE_FILE
        old.write_text(json.dumps(legacy) + '\n')
        previous = old.read_bytes()
        self.mutation.replay_mutations(self.vault, self.state)
        self.assertEqual(old.read_bytes(), previous)
        self.assertFalse((self.vault / legacy['source']).exists())

        corrupt = self.note('corrupt')
        self.assertEqual(self.enqueue(corrupt)['status'], 'queued')
        envelope, = self.envelopes()
        raw = json.loads(envelope.read_text())
        raw['proof'] = '0' * 64
        envelope.write_text(json.dumps(raw))
        self.assertEqual(self.replay(corrupt)['reason'], 'conflict')

        blocked = self.note('blocked')
        self.assertEqual(self.enqueue(blocked)['status'], 'queued')
        from beyin_v3_sync import render
        exact = render({'kind': 'note', 'visibility': 'internal'}, blocked['payload']['text'] + '\n')
        self.file(blocked['payload']['source'], exact)
        self.sessions.block_session(self.ctx, 'claude', self.native_id)
        self.assertEqual(self.replay(blocked)['reason'], 'no_save')
        self.assertEqual(self.replay(blocked)['reason'], 'no_save')

        self.native_id = 'closed-conversation'
        self.open_session()
        closing = self.note('closed')
        queued = self.enqueue(closing)
        self.assertEqual(queued['status'], 'queued')
        closed_id = queued['mutation_id']
        self.sessions.observe(self.ctx, 'claude', 'SessionEnd', {
            'session_id': self.native_id, 'cwd': str(self.project), 'hook_event_name': 'SessionEnd'})
        closed = self.replay(closing)
        self.assertEqual(closed['reason'], 'session_closed')
        self.assertEqual(self.replay(closing), closed)
        self.assertFalse((self.vault / closing['payload']['source']).exists())
        self.assertEqual(self.mutation.resolve(self.state, closed_id, retry=True, vault=self.vault), closed)
        self.assertEqual(len(list(self.vault.rglob('*.sync-conflict-*.md'))), 0)

    def test_target_generation_switch_expiry_and_resolution(self):
        changing = self.note('changing')
        queued = self.enqueue(changing)
        self.assertEqual(queued['status'], 'queued')
        self.file(changing['payload']['source'], 'Other specimen\n')
        self.assertEqual(self.replay(changing)['reason'], 'conflict')
        retry = self.mutation.resolve(self.state, queued['mutation_id'], retry=True, vault=self.vault)
        self.assertEqual(retry['reason'], 'conflict')
        same_bytes = self.file('notes/replaced.md', '---\nkind: note\n---\nFirst measurement.\n')
        update = self.envelope('note_update', {'source': 'notes/replaced.md', 'old': 'First', 'new': 'Second',
                                               'expected_source_digest': hashlib.sha256(same_bytes.read_bytes()).hexdigest()})
        self.assertEqual(self.enqueue(update)['status'], 'queued')
        replacement = self.file('notes/replacement.md', same_bytes.read_text())
        replacement.replace(same_bytes)
        self.assertEqual(self.replay(update)['reason'], 'conflict')

        item_id = self.enqueue(self.note('resolution'))['mutation_id']
        self.assertEqual(self.mutation.resolve(self.state, item_id, retry=True, vault=self.vault)['status'], 'written')
        self.assertEqual(len(list(self.vault.rglob('*.sync-conflict-*.md'))), 0)

        expiry = self.note('expiry')
        self.assertEqual(self.enqueue(expiry)['status'], 'queued')
        self.mutation.set_enabled(self.state, False)
        self.assertEqual(self.replay(expiry)['reason'], 'queue_disabled')
        self.mutation.set_enabled(self.state, True)
        self.now += timedelta(days=30)
        self.assertEqual(self.replay(expiry)['reason'], 'expired')

        generation = self.note('generation')
        self.assertEqual(self.enqueue(generation)['status'], 'queued')
        self.mode('off')
        self.assertEqual(self.replay(generation)['reason'], 'no_save')
        self.mode()
        self.assertEqual(self.replay(generation)['reason'], 'conflict')

    def test_day_retains_exact_deadline(self):
        from v3_selection_today_test import local_clock
        from beyin_v3_sync import parse

        with local_clock('UTC-3'):
            request = self.envelope('preference_create', {'text': 'Choose ceramic today'}, kind='today')
            self.assertEqual(self.enqueue(request)['status'], 'queued')
            before = self.envelopes()[0].read_bytes()
            self.now += timedelta(hours=1)
        with local_clock('UTC-9'):
            self.assertEqual(self.enqueue(request)['status'], 'queued')
            self.assertEqual(self.envelopes()[0].read_bytes(), before)
            self.assertEqual(self.replay(request)['status'], 'written')
            note, = self.vault.glob('notes/tercih-*.md')
            self.assertEqual(parse(note.read_text())[0]['preference_until'], '2026-12-14T21:00:00Z')
            self.now += timedelta(hours=10)
            self.assertEqual(self.replay(request)['reason'], 'expired')

    def test_bulk_replay_ignores_completed_items(self):
        from beyin_v3_selection_store import pending_refs
        from v3_selection_today_test import local_clock

        closed = self.note('closed')
        self.assertEqual(self.enqueue(closed)['status'], 'queued')
        self.assertEqual(self.replay(closed)['status'], 'written')
        self.sessions.observe(self.ctx, 'claude', 'SessionEnd', {
            'session_id': self.native_id, 'cwd': str(self.project), 'hook_event_name': 'SessionEnd'})
        self.native_id = 'active-conversation'
        self.open_session()

        edited = self.note('edited')
        with local_clock('UTC-3'):
            daily = self.envelope('preference_create', {'text': 'Use ceramic today'}, kind='today')
            for request in (edited, daily):
                self.assertEqual(self.enqueue(request)['status'], 'queued')
                self.assertEqual(self.replay(request)['status'], 'written')
        self.assertEqual(pending_refs(self.ctx), ())
        previous = {path: path.read_bytes() for path in self.envelopes()}
        changed = self.file('notes/edited.md', '---\nkind: note\n---\nOwner amendment.\n')
        manual_bytes = changed.read_bytes()

        self.now += timedelta(hours=11)
        pending = self.note('still-pending')
        self.assertEqual(self.enqueue(pending)['status'], 'queued')
        result = self.policy.queue_cli(self.ctx, 'on', ['--replay'], None)
        self.assertEqual(result, dict(status='succeeded', applied=1, replayed=1,
                                      conflicts=0, skipped=0, failed=0))
        self.assertEqual({path: path.read_bytes() for path in previous}, previous)
        self.assertEqual(changed.read_bytes(), manual_bytes)
        self.assertTrue((self.vault / pending['payload']['source']).is_file())
        with patch.object(self.policy, 'cli_context', return_value=self.ctx):
            status = self.mutation.status(self.state, vault=self.vault)
        self.assertEqual((status['applied_count'], status['pending_count'], status['skipped_count']), (4, 0, 0))

        for request, reason in ((closed, 'session_closed'), (daily, 'expired'), (edited, 'conflict')):
            self.assertEqual(self.replay(request)['reason'], reason)

    def test_bulk_replay_recovers_pending_receipt(self):
        from beyin_v3_selection_store import pending_refs
        from beyin_v3_sync import SyncEngine

        source = self.file('notes/evidence.md', 'Synthetic evidence.\n')
        request = self.envelope('receipt', {'event_id': 'bulk-recovery', 'result': 'Evidence reviewed',
                                            'refs': [source.relative_to(self.vault).as_posix()]})
        self.assertEqual(self.enqueue(request)['status'], 'queued')
        self.interrupt(request, 'publication')
        self.assertEqual(len(pending_refs(self.ctx)), 1)
        receipt, = self.vault.glob('receipts/*.md')
        previous = receipt.stat().st_ino, receipt.read_bytes()
        with patch.object(self.publication, '_replace', side_effect=AssertionError):
            result = self.policy.queue_cli(self.ctx, 'on', ['--replay'], None)
        self.assertEqual(result, dict(status='succeeded', applied=1, replayed=1,
                                      conflicts=0, skipped=0, failed=0))
        self.assertEqual(pending_refs(self.ctx), ())
        self.assertEqual((receipt.stat().st_ino, receipt.read_bytes()), previous)
        with SyncEngine(self.vault, self.state).store._connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM selective_receipt_checkpoints').fetchone()[0], 1)

    def interrupt(self, request, point):
        runner = self.root / 'interrupt-queue.py'
        runner.write_text('''
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

runtime, vault, state, instant, point = sys.argv[1:]
sys.path.insert(0, runtime)
import beyin_v3_selection as policy
import beyin_v3_selection_publish as publication

ctx = policy.Context(Path(vault), Path(state), lambda: datetime.fromisoformat(instant))
request = json.load(sys.stdin)
selection = request['selection']

def stop(*args, **kwargs):
    os._exit(37)

if point != 'publication':
    write = policy._write_queue_envelope

    def interrupt_envelope(*args):
        if point == 'envelope':
            write(*args)
        stop()

    with patch.object(policy, '_write_queue_envelope', side_effect=interrupt_envelope):
        policy.enqueue_selected(ctx, 'note_create', request)
else:
    key = (policy.inspect_state(ctx)['vault_id'], selection['harness'], selection['request_id'])
    replace = publication._replace

    def interrupt_replace(*args):
        replace(*args)
        stop()

    with patch.object(publication, '_replace', side_effect=interrupt_replace):
        policy.replay_selected(ctx, key)
''')
        result = run_python(runner, [ROOT / 'template/.claude/scripts', self.vault, self.state,
                                     self.now.isoformat(), point], self.project, self.env, request)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (37, b'', b''))

    def test_reserved_queue_crash(self):
        request = self.note()
        self.interrupt(request, 'reservation')
        self.assertEqual(len(self.envelopes()), 0)
        self.now += timedelta(minutes=6)
        self.assertEqual(self.enqueue(request)['status'], 'queued')
        self.assertEqual(self.enqueue(request)['status'], 'queued')
        final_envelopes = len(self.envelopes())
        self.assertEqual(final_envelopes, 1)

    def test_envelope_rename_before_acknowledgment(self):
        request = self.note()
        self.interrupt(request, 'envelope')
        self.now += timedelta(minutes=6)
        self.assertEqual(self.replay(request)['status'], 'written')
        self.assertEqual(self.replay(request)['status'], 'unchanged')
        self.assertEqual(len(self.envelopes()), 1)

    def test_route_reuse(self):
        direct = self.note('direct')
        queued = self.note('second')
        self.assertEqual(self.policy.dispatch(self.ctx, direct)['status'], 'written')
        self.assertEqual(self.enqueue(direct)['reason'], 'conflict')
        self.assertEqual(self.enqueue(queued)['status'], 'queued')
        self.assertEqual(self.policy.dispatch(self.ctx, queued)['reason'], 'conflict')

    def test_queue_stdin_and_no_file_open(self):
        self.install_entry()
        path_marker = 'synthetic-argv-file'
        payload_marker = 'synthetic-file-body'
        filename = self.file(path_marker, json.dumps({'payload': payload_marker}))
        runner = self.root / 'queue-probe.py'
        runner.write_text('''
import datetime
import json
from pathlib import Path
import runpy
import sys

script, clock, log, *args = sys.argv[1:]
runtime = Path(script).parent / '.claude/scripts'
if runtime.is_dir():
    sys.path.insert(0, str(runtime))
else:
    sys.path.insert(0, str(Path(script).parent.parent / 'template/.claude/scripts'))
import beyin_v3_selection as policy

policy.cli_context = lambda vault, state: policy.Context(
    vault, state, lambda: datetime.datetime.fromisoformat(clock))

def audit(event, values):
    if event == 'open' and isinstance(values[0], str) and values[0].endswith('synthetic-argv-file'):
        with open(log, 'a', encoding='utf-8') as stream:
            stream.write('opened\\n')
sys.addaudithook(audit)
if '--probe-stdin' in args:
    args.remove('--probe-stdin')

    class UnreadableStdin:
        def __getattr__(self, name):
            with open(log, 'a', encoding='utf-8') as stream:
                stream.write('stdin-touch\\n')
            raise AssertionError(name)

    sys.stdin = UnreadableStdin()
sys.argv = [script, *args]
runpy.run_path(script, run_name='__main__')
''')
        for route in ('source', 'installed'):
            script = ROOT / 'scripts/beyin_v3.py' if route == 'source' else self.vault / 'beyin.py'
            bound = ['--vault', self.vault, '--state', self.state] if route == 'source' else []
            log = self.root / f'{route}.log'
            args = [script, self.now.isoformat(), log, *bound]
            payload = dict(self.note(route), action='note_create')
            accepted = run_python(runner, [*args, '--json', 'mutation-queue', '--enqueue', '--file', '-'],
                                  self.project, self.env, payload)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(json.loads(accepted.stdout)['status'], 'queued')
            for mode in ('on', 'config_error'):
                config = self.state / 'selective/config.json'
                config_bytes = config.read_bytes()
                if mode == 'config_error':
                    config.write_text('{')
                try:
                    rejected = run_python(runner, [*args, '--human', 'mutation-queue', '--enqueue',
                                                   '--file', filename], self.project, self.env)
                    self.assertNotEqual(rejected.returncode, 0)
                    if mode == 'config_error':
                        stdin = run_python(runner, [*args, '--probe-stdin', '--json', 'mutation-queue',
                                                    '--enqueue', '--file', '-'], self.project, self.env)
                        self.assertEqual(json.loads(stdin.stdout)['reason'], 'config_error')
                finally:
                    if mode == 'config_error':
                        config.write_bytes(config_bytes)
                logs = log.read_text() if log.exists() else ''
                self.assertNotIn('stdin-touch', logs)
                markers = (path_marker.encode(), payload_marker.encode())
                input_opens = logs.count('opened')
                stdout_hits = sum(rejected.stdout.count(marker) for marker in markers)
                stderr_hits = sum(rejected.stderr.count(marker) for marker in markers)
                log_hits = sum(logs.count(marker.decode()) for marker in markers)
                self.assertEqual((input_opens, stdout_hits, stderr_hits, log_hits), (0, 0, 0, 0))

    def test_queue_public_no_content(self):
        self.install_entry()
        markers = ('synthetic-legacy-body', 'synthetic-old-error', 'synthetic-selected-text',
                   'synthetic-path-marker')
        legacy = dict(mutation_id='synthetic-legacy', status='failed', error=markers[1], payload=markers[0])
        (self.state / self.mutation.MUTATION_QUEUE_FILE).write_text(json.dumps(legacy) + '\n')
        selected = self.envelope('note_create', {'source': 'notes/safe.md', 'text': markers[2]})
        self.assertEqual(self.enqueue(selected)['status'], 'queued')
        filename = self.root / markers[3]
        filename.write_text('{}')
        for mode in ('on', 'config_error'):
            if mode == 'config_error':
                (self.state / 'selective/config.json').write_text('{')
            direct = (self.mutation.list_mutations(self.state, vault=self.vault),
                      self.mutation.status(self.state, vault=self.vault),
                      self.mutation.doctor(self.state, vault=self.vault))
            self.assertTrue(all(isinstance(view, dict) and 'pending_count' in view for view in direct))
            self.assertFalse(any(marker in str(direct) for marker in markers))
            for route in ('source', 'installed'):
                for format_flag in ('--json', '--human'):
                    for args in (['mutation-queue'], ['mutation-queue', '--list'], ['doctor']):
                        result = self.entry(route, [format_flag, *args])
                        self.assertEqual(result.returncode, 0, (mode, route, format_flag, args))
                        rendered = (result.stdout + result.stderr).decode('utf-8')
                        self.assertFalse(any(marker in rendered for marker in markers))
                    result = self.entry(route, [format_flag, 'mutation-queue', '--enqueue', '--file', str(filename)])
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(any(marker.encode() in result.stdout + result.stderr for marker in markers))

    def test_queue_lost_ref(self):
        from beyin_v3_selection_store import pending_refs
        from beyin_v3_sync import SyncEngine
        for first_access in ('list', 'status', 'replay'):
            with self.subTest(first_access=first_access):
                request = self.note(first_access)
                self.assertEqual(self.enqueue(request)['status'], 'queued')
                self.interrupt(request, 'publication')
                self.assertEqual(len(pending_refs(self.ctx)), 1)
                path = self.vault / request['payload']['source']
                before = path.stat().st_ino, path.read_bytes()
                with patch.object(self.publication, '_replace', side_effect=AssertionError):
                    if first_access == 'replay':
                        self.assertEqual(self.replay(request)['status'], 'unchanged')
                    else:
                        call = self.mutation.list_mutations if first_access == 'list' else self.mutation.status
                        call(self.state, vault=self.vault)
                self.assertEqual(pending_refs(self.ctx), ())
                records = SyncEngine(self.vault, self.state).store._records()
                self.assertEqual(sum(row['source'] == request['payload']['source'] for row in records), 1)
                self.assertEqual((path.stat().st_ino, path.read_bytes()), before)
