"""Admission and isolation of unapproved lessons in disposable vaults."""
from contextlib import closing
from datetime import timedelta
import importlib
import multiprocessing
from pathlib import Path
import subprocess
from unittest.mock import patch

from v3_package_helpers import ROOT, run_python
from v3_selection_helpers import SelectionCase, tree_bytes
import v3_selection_policy_test as fixtures
import v3_selection_work_test as work_fixtures


def deliver(vault, state, now, requests, ready, pipe):
    from beyin_v3_selection import dispatch
    from beyin_v3_selection_state import Context

    with pipe:
        ready.wait(timeout=15)
        ctx = Context(vault, state, lambda: now)
        pipe.send([dispatch(ctx, request)['status'] for request in requests])


class SelectionSuggestTest(SelectionCase):
    native_id = fixtures.SelectionPolicyTest.native_id
    mode = fixtures.SelectionPolicyTest.mode
    open_session = fixtures.SelectionPolicyTest.open_session
    request = fixtures.SelectionPolicyTest.request
    cli_result = fixtures.SelectionPolicyTest.cli_result
    install_entry = fixtures.SelectionPolicyTest.install_entry
    envelope = work_fixtures.SelectionWorkTest.envelope
    bind = work_fixtures.SelectionWorkTest.bind
    file = work_fixtures.SelectionWorkTest.file
    send = work_fixtures.SelectionWorkTest.send

    def setUp(self):
        super().setUp()
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.policy = importlib.import_module('beyin_v3_selection')
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.scope = importlib.import_module('beyin_v3_selection_scope')
        self.content = importlib.import_module('beyin_v3_selection_content')
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.sequence = 0
        self.mode()
        self.open_session()

    def suggestion(self, text='Measure before changing sample size', *, destination='knowledge', scope='global'):
        return self.envelope('suggest', {'text': text, 'destination': destination},
                             kind='suggestion', scope=scope)

    def pool(self, *, readonly=False):
        name = 'beyin_v3_suggestions'
        self.assertTrue((ROOT / 'template/.claude/scripts' / (name + '.py')).is_file(),
                        'The separate suggestions interface is missing')
        module = importlib.import_module(name)
        self.assertTrue(callable(getattr(module, 'rows', None)), 'Suggestions list is missing')
        return module.rows(self.ctx, readonly=readonly)

    def test_counts(self):
        request = self.suggestion('Repeat the calibration after replacing the sample')
        statuses = [self.send(request)['status'] for _ in range(10)]
        self.assertEqual(statuses, ['suggested', *(['unchanged'] * 9)])
        original, = self.pool()
        self.now += timedelta(seconds=1)
        self.assertEqual(self.send(request)['status'], 'unchanged')
        self.assertEqual(self.pool(), [original])
        requests = [self.suggestion() for _ in range(10)]
        mp = multiprocessing.get_context('spawn')
        ready = mp.Barrier(2)
        jobs = []
        try:
            with fixtures.working_directory(self.project):
                for batch in (requests[:5], requests[5:]):
                    receiver, sender = mp.Pipe(duplex=False)
                    with sender:
                        worker = mp.Process(target=deliver,
                                            args=(self.vault, self.state, self.now, batch, ready, sender))
                        worker.start()
                    jobs.append((worker, receiver))
            for worker, receiver in jobs:
                self.assertTrue(receiver.poll(30), 'Suggestion worker timed out')
                self.assertEqual(receiver.recv(), ['suggested'] * 5)
                worker.join(timeout=5)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker, receiver in jobs:
                if worker.is_alive():
                    worker.kill()
                worker.join()
                worker.close()
                receiver.close()
        first, parallel = sorted(self.pool(), key=lambda row: row['count'])
        counts = [first['count'], parallel['count']]
        self.assertEqual(counts, [1, 10])
        self.assertEqual((first['revision'], parallel['revision']), (1, 10))
        self.assertEqual(len(parallel['provenance']), 1)

    def test_destination_collision(self):
        self.assertEqual(self.send(self.suggestion('Çizgiyi  ölç'))['status'], 'suggested')
        before = self.pool()
        alternative = self.suggestion('  C\u0327izgiyi\tölç  ', destination='global_rule')
        self.now += timedelta(seconds=1)
        self.assertEqual(self.send(alternative)['reason'], 'conflict')
        after = self.pool()
        self.assertEqual(after, before)
        alternative['payload']['destination'] = 'knowledge'
        self.assertEqual(self.send(alternative)['status'], 'suggested')

    def test_pending_approval_preserves_shown_revision(self):
        from beyin_v3_selection_publish import _publication_ref
        from beyin_v3_selection_store import open_store, publication_key, write_publication

        self.assertEqual(self.send(self.suggestion())['status'], 'suggested')
        row, = self.pool()
        with closing(open_store(self.ctx)) as db, db:
            key = publication_key(db, self.ctx)
            ref = _publication_ref(key, 'suggestion', [row['id'], row['revision']])
            write_publication(db, key, ref, {'route': 'suggestion'})
        request = self.suggestion()
        self.assertEqual(self.send(request)['reason'], 'conflict')
        self.assertEqual(self.pool(), [row])
        with closing(open_store(self.ctx)) as db, db:
            db.execute('DELETE FROM publications WHERE ref=?', (ref,))
        self.assertEqual(self.send(request)['status'], 'suggested')

    def test_only_lesson(self):
        for size, expected in ((0, 'error'), (1, 'suggested'), (500, 'suggested'), (501, 'error')):
            with self.subTest(size=size):
                self.assertEqual(self.send(self.suggestion('a' * size))['status'], expected)
        cases = [
            ('line break', self.suggestion('Line\u2028break'), 'invalid_request'),
            ('opt out', self.suggestion('[nosave] Measure the sample'), 'no_save'),
            ('quote', self.suggestion('“No, do not run that again”'), 'invalid_request'),
            ('sensitive', self.suggestion('DB_PASSWORD=' + 'Synthetic' + str(234567890)), 'sensitive'),
            ('scope', self.suggestion(scope='project'), 'ambiguous_scope'),
            ('target', self.suggestion(destination='project_decision'), 'invalid_request'),
        ]
        for name, basis, extra in (
                ('single objection', 'single_objection', {}),
                ('day limit', 'inferred_lesson', {'until': 'local_day_end'}),
                ('untrusted source', 'untrusted', {}),
                ('extra provenance', 'inferred_lesson', {})):
            request = self.suggestion()
            request['selection'].update(basis=basis, **extra)
            if name == 'extra provenance':
                request['payload']['provenance'] = {'trusted': False}
            cases.append((name, request, 'invalid_request'))
        before = self.pool()
        for name, request, reason in cases:
            with self.subTest(name=name):
                self.assertEqual(self.send(request)['reason'], reason)
        self.assertTrue(self.pool() == before, 'Rejected inputs changed the pool')
        self.sessions.block_session(self.ctx, 'claude', self.native_id)
        self.assertEqual(self.send(self.suggestion())['reason'], 'no_save')
        self.assertEqual(self.pool(), before)

    def test_project_scope(self):
        for key in ('alpha', 'beta'):
            self.bind(key)
            request = self.suggestion(scope='project', destination='project_decision')
            self.assertEqual(self.send(request)['status'], 'suggested')
        rows = self.pool()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row['scope_key'] for row in rows}), 2)
        for row in rows:
            source, = row['provenance']
            self.assertEqual(source['harness'], 'claude')
            self.assertIsNotNone(source['binding'])
            self.assertNotIn('synthetic-', repr(source))
            self.assertNotIn(str(self.root), repr(source))

    def test_installed_entry(self):
        self.install_entry()
        runner = self.root / 'fixed_clock.py'
        runner.write_text("""
from datetime import datetime
from pathlib import Path
import runpy
import sys

script, clock, *args = sys.argv[1:]
path = Path(script)
runtime = path.parent / '.claude/scripts' if path.name == 'beyin.py' else (
    path.parent.parent / 'template/.claude/scripts')
sys.path.insert(0, str(runtime))
import beyin_v3_selection as policy

policy.cli_context = lambda vault, state: policy.Context(vault, state, lambda: datetime.fromisoformat(clock))
sys.argv = [script, *args]
runpy.run_path(script, run_name='__main__')
""", encoding='utf-8')
        request = self.suggestion()
        routes = (
            (ROOT / 'scripts/beyin_v3.py', ['--vault', self.vault, '--state', self.state, '--json'], 'suggested'),
            (self.vault / 'beyin.py', [], 'unchanged'),
        )
        for script, bound, status in routes:
            run = run_python(runner, [script, self.now.isoformat(), *bound, 'selective-write'],
                             self.project, self.env, request)
            self.assertEqual(run.returncode, 0)
            self.assertEqual(self.cli_result(run)['status'], status)
        self.assertEqual([row['count'] for row in self.pool()], [1])

    def test_distinct_source_proofs(self):
        import beyin_v3_selection_store as store

        # Stores from the previous task have the same version without this table.
        with closing(store.open_store(self.ctx)) as db, db:
            db.execute('DROP TABLE suggestion_sources')
        self.assertEqual(self.pool(readonly=True), [])
        self.assertEqual(self.send(self.suggestion())['status'], 'suggested')
        self.now += timedelta(seconds=1)
        raw = 'fixture-second-harness'
        opened = self.sessions.observe(self.ctx, 'codex', 'SessionStart', {
            'hook_event_name': 'SessionStart', 'session_id': raw, 'source': 'startup', 'cwd': str(self.project),
        })
        self.assertTrue(opened['can_write'])
        for _ in range(2):
            request = self.suggestion()
            request['selection'].update(harness='codex', session=raw)
            self.assertEqual(self.send(request)['status'], 'suggested')
        row, = self.pool()
        self.assertEqual((row['count'], row['revision']), (3, 3))
        self.assertEqual(sorted(source['harness'] for source in row['provenance']), ['claude', 'codex'])
        self.assertEqual(row['last_at'], self.now.isoformat().replace('+00:00', 'Z'))

    def test_three_routes(self):
        from beyin_v3_mutation import set_enabled

        set_enabled(self.state, True)
        for first, order in (
                ('direct', ('direct', 'queue', 'suggestion')),
                ('queue', ('queue', 'suggestion', 'direct')),
                ('suggestion', ('suggestion', 'direct', 'queue'))):
            with self.subTest(first=first), fixtures.working_directory(self.project):
                note = self.envelope('note_create', {'source': f'notes/{first}.md', 'text': 'Fixture note'})
                lesson = self.suggestion()
                lesson['selection'].update({key: note['selection'][key] for key in ('request_id', 'issued_at')})
                routes = {
                    'direct': lambda: self.policy.dispatch(self.ctx, note),
                    'queue': lambda: self.policy.enqueue_selected(self.ctx, 'note_create', note),
                    'suggestion': lambda: self.policy.dispatch(self.ctx, lesson),
                }
                results = [routes[route]() for route in order]
                self.assertEqual(results[0]['status'], {'direct': 'written', 'queue': 'queued',
                                                        'suggestion': 'suggested'}[first])
                self.assertEqual([result['reason'] for result in results[1:]], ['conflict', 'conflict'])
        self.assertEqual([row['count'] for row in self.pool()], [1])
        self.assertEqual(sorted(path.name for path in (self.vault / 'notes').glob('*.md')), ['direct.md'])

    def test_expiry_and_atomic_failure(self):
        import sqlite3
        from beyin_v3_selection_store import open_store

        self.pool()
        request = self.suggestion()
        with patch('beyin_v3_suggestions.finish', side_effect=sqlite3.OperationalError):
            self.assertEqual(self.send(request)['reason'], 'storage_error')
        self.assertEqual(self.pool(), [])
        self.assertEqual(self.send(request)['status'], 'suggested')
        self.now += timedelta(days=29)
        late = self.suggestion()
        self.assertEqual(self.send(late)['status'], 'suggested')
        self.now += timedelta(days=1)
        self.assertEqual(self.pool(readonly=True), [])
        self.assertEqual(self.pool(), [])
        with closing(open_store(self.ctx, readonly=True)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM suggestions').fetchone()[0], 0)
            self.assertEqual([tuple(row) for row in db.execute(
                'SELECT fingerprint, suggestion_id FROM requests')], [(None, None)])
        self.assertEqual(self.send(late)['reason'], 'conflict')
        self.assertEqual(self.send(request)['reason'], 'expired')
        self.assertEqual(self.send(self.suggestion())['status'], 'suggested')

    def git(self, *args):
        result = subprocess.run(['git', '-C', str(self.vault), *map(str, args)], env=self.env,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, 'Synthetic Git command failed')
        return result.stdout

    def test_pool_isolation(self):
        from beyin_v3 import MemoryStore
        from beyin_v3_devices import sync_once
        import beyin_v3_devices as devices
        from beyin_v3_jev import advise_context
        from beyin_v3_jev_client import set_mode
        from beyin_v3_sync import SyncEngine, render
        from beyin_v3_web import Core, WebError

        marker = 'poolmarkerxqz451'
        self.file('notes/calibration.md', render(
            {'id': 'calibration', 'kind': 'note', 'project': 'Samples', 'visibility': 'public',
             'remote_allowed': True}, 'Calibrate the sample twice.'))
        self.install_entry()
        sync = SyncEngine(self.vault, self.state)
        sync.sync(index_only=True)
        ledgers = ('observations.jsonl', 'learning-state.jsonl')
        before = {name: (self.state / name).read_bytes() for name in ledgers if (self.state / name).exists()}
        request = self.suggestion(f'Calibrate the sample after a delay {marker}')
        self.assertEqual(self.send(request)['status'], 'suggested')
        self.assertEqual(self.pool()[0]['text'].count(marker), 1)
        self.assertEqual({name: (self.state / name).read_bytes()
                          for name in ledgers if (self.state / name).exists()}, before)
        sync.sync(index_only=True)
        memory = MemoryStore(self.state, self.vault, read_only=True)
        query = 'Calibrate the sample'
        search = memory.retrieve(marker)
        candidates = memory.candidates(query)
        context = memory.context_for('claude', query)
        self.assertIn('calibration', {row['id'] for row in candidates})
        web = Core(self.vault, self.state)
        web_search = web.search(query)
        self.assertIn('calibration', {row['id'] for row in web_search['sonuclar']})
        try:
            web_memory = web.memory()
        except WebError as error:
            web_memory = str(error)
        outputs = [search, candidates, context, web_search, web_memory]
        for args in (['learn', '--list'], ['learn', '--review'], ['observation', 'list'], ['triage'], ['recap']):
            outputs.append(self.cli_result(fixtures.SelectionPolicyTest.entry(self, 'source', args)))
        set_mode(self.state, 'on', enable=['context'])
        sent = []

        def receive(url, body, key, timeout):
            sent.append(body)
            return {'answers': {question: {'type': 'noul', 'noul': 0.99} for question in body['questions']}}

        with patch.dict('os.environ', {'TYPESAFE_API_KEY': 'synthetic-fixture'}):
            advise_context(memory, query, project='Samples', transport=receive)
        self.assertEqual(len(sent), 1)
        self.assertIn('calibration', repr(sent))
        outputs.extend(sent)
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('add', '.')
        self.git('commit', '-m', 'Fixture baseline')
        remote = self.root / 'fixture-remote.git'
        self.git('clone', '--bare', '.', remote)
        self.git('remote', 'add', 'origin', remote)
        self.git('fetch', 'origin')
        self.git('branch', '--set-upstream-to=origin/main')
        self.git('commit', '--allow-empty', '-m', 'Fixture pending send')
        devices.apply(self.vault, self.state, {'level': 'computers'})
        archive = self.git('archive', 'HEAD')
        self.assertIn(b'Calibrate the sample twice.', archive)
        device_payloads = []
        real_git = devices._git

        def observe(vault, *args, **kwargs):
            if args[0] == 'push':
                device_payloads.append(self.git('archive', 'HEAD'))
                return subprocess.CompletedProcess(args, 0, '', '')
            return real_git(vault, *args, **kwargs)

        with patch.object(devices, '_git', side_effect=observe):
            result = sync_once(self.vault, self.state, push=True, sync_callback=lambda: sync.sync(index_only=True))
        self.assertTrue(result['pushed'])
        self.assertEqual(len(device_payloads), 1)
        outputs.extend((archive, *device_payloads))
        self.mode('off')
        outputs.append(web.memory())
        outputs.extend(tree_bytes(self.vault).values())
        outputs.extend(path.read_bytes() for path in self.state.rglob('*')
                       if 'selective' not in path.relative_to(self.state).parts and path.is_file())
        hits = sum(marker.casefold() in repr(output).casefold() for output in outputs)
        self.assertEqual(hits, 0)
