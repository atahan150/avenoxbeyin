"""Explicit approval at the local HTTP boundary in an isolated synthetic vault."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
import json
import re
from threading import Barrier, Thread
from unittest.mock import patch

from v3_selection_helpers import SelectionCase
import v3_selection_suggest_test as admission
import v3_web_test as browser_fixture
from v3_web_test import web

import beyin_v3_selection as policy
import beyin_v3_selection_content as content
import beyin_v3_selection_publish as publication
import beyin_v3_selection_scope as scope
import beyin_v3_selection_session as sessions
import beyin_v3_suggestions as pool
from beyin_v3_selection_store import open_store
from beyin_v3_sync import parse


HTTP_SKIPPED = {'conflict': 409, 'expired': 410}


class Interrupted(BaseException):
    pass


class SelectionApprovalTest(SelectionCase):
    native_id = admission.SelectionSuggestTest.native_id
    mode = admission.SelectionSuggestTest.mode
    open_session = admission.SelectionSuggestTest.open_session
    request = admission.SelectionSuggestTest.request
    envelope = admission.SelectionSuggestTest.envelope
    bind = admission.SelectionSuggestTest.bind
    send = admission.SelectionSuggestTest.send
    suggestion = admission.SelectionSuggestTest.suggestion
    write_headers = browser_fixture.WebFixture.write_headers
    http = browser_fixture.WebFixture.request
    stop_server = browser_fixture.WebFixture.stop_server

    def setUp(self):
        super().setUp()
        self.sessions, self.scope, self.policy, self.content = sessions, scope, policy, content
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.sequence = 0
        self.mode()
        self.open_session()
        self.enterContext(patch.object(policy, 'cli_context', return_value=self.ctx))
        self.core = web.Core(self.vault, self.state)
        self.server = web.WebServer(0, self.core)
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.host = f'127.0.0.1:{self.server.port}'
        self.cookie, self.csrf = self.login()

    def login(self):
        response, _ = self.http('GET', '/?token=' + self.server.new_launch_token())
        self.assertEqual(response.status, 303)
        cookie = response.getheader('Set-Cookie').split(';')[0]
        response, page = self.http('GET', '/', {'Cookie': cookie})
        self.assertEqual(response.status, 200)
        return cookie, re.search(rb'name="beyin-csrf" content="([^"]+)"', page).group(1).decode()

    def view(self, cookie=None):
        response, body = self.http('GET', '/api/oneriler', {'Cookie': cookie or self.cookie})
        self.assertEqual(response.status, 200, 'Suggestion review list is missing or unavailable')
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        return json.loads(body)['suggestions']

    def post(self, action, row, *, browser=None, **extra):
        browser = browser or (self.cookie, self.csrf)
        data = {key: row[key] for key in ('id', 'revision')}
        data.update(token=row['tokens'][action], **extra)
        response, body = self.http('POST', '/api/oneriler/' + action, self.write_headers(*browser), body=data)
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        return response.status, json.loads(body)

    def add(self, *args, **kwargs):
        self.assertEqual(self.send(self.suggestion(*args, **kwargs))['status'], 'suggested')

    def notes(self):
        return list(self.vault.rglob('oneriden-*.md'))

    def companion(self, name='Numune Companion'):
        folder = self.vault / name
        folder.mkdir()
        return folder / 'Kurallar.md'

    def test_last_shown(self):
        self.add()
        old, = self.view()
        status, result = self.post('duzenle', old, text='Measure the revised specimen')
        self.assertEqual(status, 200)
        publications = len(self.notes())
        self.assertEqual(publications, 0)
        edited = result['suggestion']
        self.assertEqual(edited['revision'], old['revision'] + 1)
        self.assertEqual(set(edited['tokens']), {'duzenle', 'reddet', 'onayla'})
        self.assertTrue(set(edited['tokens'].values()).isdisjoint(old['tokens'].values()))
        self.assertEqual(self.post('onayla', old)[0], 409)
        other = self.login()
        self.assertEqual(self.post('onayla', edited, browser=other)[0], 409)
        with patch.object(self.server, 'read_only', True):
            readonly, = self.view()
            self.assertNotIn('tokens', set(readonly))
        self.assertEqual(self.post('onayla', edited)[1]['status'], 'written')
        path, = self.notes()
        self.assertIn('Measure the revised specimen', path.read_text())

    def test_old_view_mode_and_target(self):
        source = self.companion()
        self.add(destination='global_rule')
        row, = self.view()
        self.mode('off')
        self.assertEqual(self.view(), [])
        self.mode()
        self.assertEqual(self.post('onayla', row)[0], 409)
        fresh, = self.view()
        source.parent.rename(self.vault / 'earlier')
        source.parent.mkdir()
        status, body = self.post('onayla', fresh)
        self.assertEqual((status, body['reason']), (409, 'conflict'))
        self.assertEqual(body['mesaj'], 'conflict')
        self.assertFalse(source.exists())

    def test_two_tabs(self):
        for action in ('duzenle', 'reddet', 'onayla', 'repeat'):
            with self.subTest(action=action):
                self.add('Measure specimen ' + action)
                first = next(row for row in self.view() if row['text'] == 'Measure specimen ' + action)
                second = next(row for row in self.view() if row['id'] == first['id'])
                before = len(self.notes())
                if action == 'repeat':
                    self.add(first['text'])
                    self.assertEqual(self.post('onayla', second)[0], 409)
                    current = next(row for row in self.view() if row['id'] == first['id'])
                    self.assertEqual(self.post('onayla', current)[0], 200)
                elif action == 'onayla':
                    start = Barrier(2, timeout=5)

                    def approve(row):
                        start.wait()
                        return self.post('onayla', row)[0]

                    with ThreadPoolExecutor(max_workers=2) as workers:
                        codes = list(workers.map(approve, (first, second)))
                    self.assertEqual(codes.count(200), 1)
                    self.assertIn(next(code for code in codes if code != 200), (409, 410))
                else:
                    extra = {'text': 'Measure altered specimen'} if action == 'duzenle' else {}
                    self.assertEqual(self.post(action, first, **extra)[0], 200)
                    self.assertEqual(self.post('onayla', second)[0], 409 if action == 'duzenle' else 410)
                publications = len(self.notes()) - before
                self.assertLessEqual(publications, 1)
                self.assertEqual(publications, int(action in ('onayla', 'repeat')))

    def test_one_bad_source(self):
        for change, reason in (('blocked', 'source_blocked'), ('legacy', 'source_blocked'),
                               ('missing', 'source_unverified'), ('binding', 'source_unverified'),
                               ('closed', 'written')):
            with self.subTest(change=change):
                self.bind(change)
                text = 'Measure the sample at ' + change
                self.add(text, scope='project')
                self.native_id = 'synthetic-second-' + change
                self.open_session()
                self.add(text, scope='project')
                row = next(row for row in self.view() if row['text'] == text)
                before = len(self.notes())
                if change == 'blocked':
                    self.assertEqual(sessions.block_session(self.ctx, 'claude', self.native_id)['status'], 'written')
                elif change == 'legacy':
                    record = sessions.lookup(self.ctx, 'claude', self.native_id)
                    reminders = self.state / 'receipt-reminders'
                    reminders.mkdir(exist_ok=True)
                    for suffix in ('.done', '.kdone'):
                        (reminders / (record['raw_digest'][:24] + suffix)).touch()
                elif change == 'missing':
                    view = self.selection.inspect_state(self.ctx)
                    key = (view['vault_id'], 'claude', sessions._hash(self.native_id))
                    with sessions._store(self.ctx, view, write=True) as db:
                        for table in ('session_digests', 'sessions'):
                            db.execute(f'DELETE FROM {table} WHERE vault_id=? AND harness=? AND raw_digest=?', key)
                elif change == 'binding':
                    binding = sessions.lookup(self.ctx, 'claude', self.native_id)['binding']
                    result = scope.change_binding(self.ctx, scope.inspect_bindings(self.ctx), 'unbind', binding)
                    self.assertEqual(result['mode'], 'on')
                else:
                    sessions.observe(self.ctx, 'claude', 'SessionEnd', {'hook_event_name': 'SessionEnd', 'session_id': self.native_id})
                    self.assertTrue(sessions.lookup(self.ctx, 'claude', self.native_id, closed=True)['closed'])
                status, body = self.post('onayla', row)
                reply = status, body['reason']
                if change in ('blocked', 'legacy'):
                    self.assertEqual(reply, (409, 'source_blocked'))
                else:
                    self.assertEqual(reply, (200 if change == 'closed' else 409, reason))
                self.assertEqual(len(self.notes()) - before, int(change == 'closed'))
                if change != 'closed':
                    remaining = next(item for item in self.view() if item['id'] == row['id'])
                    self.assertEqual(set(remaining['tokens']), {'reddet'})
                    self.assertEqual(self.post('reddet', remaining)[0], 200)

    def test_sources_from_separate_roots_of_same_project(self):
        original = self.bind('first-root')
        target = original.target
        self.add(scope='project')
        self.project = self.root / 'second-root'
        self.project.mkdir()
        self.native_id = 'synthetic-second-root'
        result = scope.change_binding(self.ctx, scope.inspect_bindings(self.ctx), 'bind',
                                      {'root': str(self.project), 'folder': target['folder']})
        self.assertEqual(result['mode'], 'on')
        self.open_session()
        self.add(scope='project')
        row, = self.view()
        self.assertEqual(row['count'], 2)
        self.assertIn('onayla', set(row['tokens']))
        self.assertEqual(self.post('onayla', row)[0], 200)
        note, = self.notes()
        self.assertEqual(note.parent, self.vault / target['folder'])

    def test_final_source_recheck(self):
        self.add()
        row, = self.view()
        stage = publication._stage_changes

        def block_after_staging(*args, **kwargs):
            stage(*args, **kwargs)
            self.assertEqual(sessions.block_session(self.ctx, 'claude', self.native_id)['status'], 'written')

        with patch.object(publication, '_stage_changes', side_effect=block_after_staging), \
                patch.object(publication, '_replace', wraps=publication._replace) as writes:
            status, reply = self.post('onayla', row)
        self.assertEqual((status, reply['reason']), (409, 'source_blocked'))
        self.assertEqual(writes.call_count, 0)
        self.assertEqual(self.notes(), [])
        denied, = self.view()
        self.assertEqual(set(denied['tokens']), {'reddet'})

    def test_approval_crash(self):
        prepare = publication._prepare_file
        replace = publication._replace
        settle = publication._settle

        def interrupted_cleanup(*args, **kwargs):
            if kwargs.get('unpublished_only'):
                return None
            return settle(*args, **kwargs)

        for phase in ('before', 'after', 'replaced'):
            with self.subTest(phase=phase):
                self.add('Measure specimen ' + phase)
                row = next(item for item in self.view() if item['text'].endswith(phase))
                other_tab = next(item for item in self.view() if item['id'] == row['id'])
                path = self.vault / 'notes' / ('oneriden-' + row['id'] + '.md')

                def cut(*args):
                    (prepare if phase == 'before' else replace)(*args)
                    raise Interrupted

                cut_point = '_prepare_file' if phase == 'before' else '_replace'
                with patch.object(publication, cut_point, side_effect=cut), \
                        patch.object(publication, '_settle', side_effect=interrupted_cleanup), \
                        patch('threading.excepthook', lambda _: None):
                    with self.assertRaises(ConnectionError):
                        self.post('onayla', row)
                self.assertEqual(path.exists(), phase != 'before')
                if phase == 'replaced':
                    replacement = path.with_suffix('.fixture')
                    replacement.write_bytes(path.read_bytes())
                    replacement.replace(path)
                with patch.object(publication, '_replace', wraps=replace) as writes:
                    visible = {item['id']: item for item in self.view()}
                    if phase == 'before':
                        self.assertEqual(self.post('onayla', row)[0], 409)
                        self.assertEqual(self.post('onayla', other_tab)[0], 409)
                        self.assertEqual(self.post('onayla', visible[row['id']])[1]['status'], 'written')
                    elif phase == 'after':
                        self.assertNotIn(row['id'], visible)
                    else:
                        self.assertIn(row['id'], visible)
                        self.assertNotIn('onayla', set(visible[row['id']].get('tokens', {})))
                    self.assertEqual(writes.call_count, int(phase == 'before'))
                if phase == 'after':
                    self.assertIn('notes/' + path.name, self.indexed_sources())

    def test_partial_approval_reconciles_without_publishing_again(self):
        self.add()
        row, = self.view()
        with patch.object(publication, '_index', side_effect=OSError):
            status, reply = self.post('onayla', row)
        self.assertEqual((status, reply['status'], reply['reason'], reply['notify']),
                         (200, 'partial', 'source_written_pending_index', True))
        path, = self.notes()
        identity = path.stat().st_ino
        self.assertEqual(pool.rows(self.ctx, readonly=True), [])
        with closing(open_store(self.ctx, readonly=True)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM suggestion_sources').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM publications').fetchone()[0], 1)
        with patch.object(publication, '_replace', wraps=publication._replace) as writes:
            self.assertEqual(self.view(), [])
            self.assertEqual(self.post('onayla', row)[0], 409)
        self.assertEqual(writes.call_count, 0)
        self.assertEqual(path.stat().st_ino, identity)
        self.assertIn('notes/' + path.name, self.indexed_sources())

    def test_first_publication_fault_shows_notice_and_repeat_is_silent(self):
        from beyin_v3_selection_result import notice

        self.add()
        messages = []
        with patch.object(publication, '_stage_changes', side_effect=PermissionError):
            for _ in range(2):
                row, = self.view()
                status, result = self.post('onayla', row)
                self.assertEqual((status, result['reason']), (503, 'storage_error'))
                messages.append(result['mesaj'])
        first = notice({'status': 'error', 'reason': 'storage_error', 'notify': True, 'target_kind': 'note'})
        self.assertEqual(messages, [first, ''])
        self.assertEqual(self.notes(), [])

    def test_publication_skip_keeps_visible_reason(self):
        self.add()
        for reason in ('conflict', 'expired'):
            row, = self.view()
            skipped = {'status': 'skipped', 'reason': reason, 'target_kind': 'note', 'notify': False}
            with patch.object(pool, 'publish_approval', return_value=skipped):
                status, body = self.post('onayla', row)
            self.assertEqual((status, body['reason'], body['mesaj']), (HTTP_SKIPPED[reason], reason, reason))
            self.assertEqual(self.notes(), [])

    def indexed_sources(self):
        import sqlite3

        with closing(sqlite3.connect(self.state / 'memory.sqlite3')) as db:
            return {json.loads(payload)['source'] for payload, in db.execute('SELECT payload FROM records')}

    def test_fixed_note_destination(self):
        for place in ('global', 'project', 'collision'):
            with self.subTest(place=place):
                folder = self.vault / 'notes'
                if place == 'project':
                    target = self.bind('alpha')
                    folder = self.vault / target.target['folder']
                self.add('Measure specimen ' + place, scope='project' if place == 'project' else 'global')
                row = next(item for item in self.view() if item['text'].endswith(place))
                path = folder / ('oneriden-' + row['id'] + '.md')
                if place == 'collision':
                    path.write_text('Independent fixture')
                    with patch.object(publication, '_replace', wraps=publication._replace) as writes:
                        status, _ = self.post('onayla', row)
                    self.assertEqual(status, 409)
                    self.assertEqual(writes.call_count, 0)
                    self.assertEqual(path.read_text(), 'Independent fixture')
                    continue
                self.assertEqual(self.post('onayla', row, destination='private')[0], 400)
                self.assertEqual(self.post('onayla', row)[0], 200)
                meta, _ = parse(path.read_text())
                self.assertEqual((meta['kind'], meta['visibility'], meta['remote_allowed']), ('note', 'internal', False))
                if place == 'project':
                    self.assertEqual((meta['project'], meta['project_id']),
                                     (target.target['project'], target.target['project_id']))
                else:
                    self.assertTrue({'project', 'project_id'}.isdisjoint(meta))

    def test_already_published_rule_is_unchanged(self):
        source = self.companion()
        self.add(destination='global_rule')
        first, = self.view()
        self.assertEqual(self.post('onayla', first)[0], 200)
        previous = source.read_bytes()
        identity = source.stat().st_ino
        self.add(destination='global_rule')
        duplicate, = self.view()
        with patch.object(publication, '_replace', wraps=publication._replace) as writes:
            status, reply = self.post('onayla', duplicate)
        self.assertEqual((status, reply.get('status')), (200, 'unchanged'))
        self.assertEqual(writes.call_count, 0)
        self.assertEqual(self.view(), [])
        self.assertEqual((source.stat().st_ino, source.read_bytes()), (identity, previous))

    def test_rule_resolution(self):
        source = self.companion()
        for fault in ('multiple', 'inspection', 'expired', 'valid'):
            self.add('Measure specimen ' + fault, destination='global_rule')
            row = next(item for item in self.view() if item['text'].endswith(fault))
            with self.subTest(fault=fault):
                if fault == 'multiple':
                    alternate = self.companion('İkinci Companion')
                    try:
                        self.assertEqual(self.post('onayla', row)[0], 409)
                    finally:
                        alternate.parent.rmdir()
                elif fault == 'inspection':
                    with patch.object(content.companion, 'directory', side_effect=OSError):
                        self.assertEqual(self.post('onayla', row)[0], 503)
                elif fault == 'expired':
                    self.now += timedelta(days=30)
                    status, body = self.post('onayla', row)
                    self.assertEqual((status, body['mesaj']), (410, 'expired'))
                    self.assertNotIn(row['id'], {item['id'] for item in self.view()})
                else:
                    self.assertEqual(self.post('onayla', row)[0], 200)
                    self.assertIn('Measure specimen valid', source.read_text())
                    continue
                self.assertFalse(source.exists())

    def call_hook(self, hook, intent):
        import io
        import sys

        data = {'hook_event_name': 'approve', 'session_id': self.native_id, **intent}
        argv = ['beyin_v3_hook.py', '--vault', str(self.vault), '--state', str(self.state), '--harness', 'claude']
        with patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', io.StringIO(json.dumps(data))), \
                patch.object(sys, 'stdout', io.StringIO()), patch.dict('os.environ', {'BEYIN_V3_NO_SPAWN': '1'}):
            hook.main()

    def test_nonweb_approval(self):
        import beyin_v3_hook as hook
        from v3_selection_policy_test import SelectionPolicyTest

        self.add()
        stored, = pool.rows(self.ctx, readonly=True)
        intent = {'id': stored['id'], 'revision': stored['revision'], 'token': 'fixture'}
        request = {'op': 'approve', 'selection': self.suggestion()['selection'], 'payload': intent}
        routes = {
            'cli': lambda: SelectionPolicyTest.entry(self, 'source', ['selective-write'], payload=request),
            'hook': lambda: self.call_hook(hook, intent),
            'learning': lambda: SelectionPolicyTest.entry(
                self, 'source', ['learn', '--resolve', 'distilled', '--session', self.native_id], payload=intent),
            'observation': lambda: SelectionPolicyTest.entry(self, 'source', ['observation', 'approve', stored['id']], payload=intent),
            'note': lambda: SelectionPolicyTest.entry(self, 'source', ['note-edit'], payload=intent),
            'queue': lambda: policy.enqueue_selected(self.ctx, 'approve', request),
        }
        for name, enter in routes.items():
            with self.subTest(name=name):
                enter()
                publications = len(self.notes())
                self.assertEqual(publications, 0)
                self.assertEqual(pool.rows(self.ctx, readonly=True), [stored])

    def test_approved_rule_scope(self):
        general = self.companion()
        cases = (('global', 'global_rule', '[kapsam:Başka]'),
                 ('project', 'project_decision', '[kapsam:Başka]'),
                 ('project', 'project_decision', '[kapsam:Example] [kapsam:genel]'))
        for index, (place, destination, tag) in enumerate(cases):
            with self.subTest(place=place, tag=tag):
                folder = general.parent
                if place == 'project':
                    project = self.bind('scope-' + str(index))
                    folder = self.vault / project.target['folder']
                self.add('Measure fixture ' + str(index), scope=place, destination=destination)
                admitted = next(item for item in pool.rows(self.ctx) if item['text'].endswith(str(index)))
                # Restore an incompatible older row to verify the final approval guard,
                # even though today's admission and edit checks stop these tags earlier.
                text = admitted['text'] + ' ' + tag
                with publication._transaction(self.ctx) as (db, _):
                    db.execute('UPDATE suggestions SET text=?, normalized=?, revision=revision+1 WHERE id=?',
                               (text, content.normalize(text), admitted['id']))
                row = next(item for item in self.view() if item['id'] == admitted['id'])
                self.assertEqual(row['text'], text)
                with patch.object(publication, '_replace', wraps=publication._replace) as writes:
                    status, reply = self.post('onayla', row)
                self.assertEqual((status, reply['reason']), (409, 'ambiguous_scope'))
                self.assertEqual(writes.call_count, 0)
                self.assertFalse((folder / 'Kurallar.md').exists())
                if place == 'project':
                    result = scope.change_binding(self.ctx, scope.inspect_bindings(self.ctx),
                                                  'unbind', project.target['binding'])
                    self.assertEqual(result['mode'], 'on')
        self.add('Compare three fixtures', destination='global_rule')
        compatible = next(item for item in self.view() if item['text'] == 'Compare three fixtures')
        self.assertEqual(self.post('onayla', compatible)[0], 200)
        self.assertIn(self.post('onayla', compatible)[0], (409, 410))
        self.assertEqual(general.read_text().count('Compare three fixtures'), 1)

        project = self.bind('compatible')
        self.add('Compare scoped fixtures [kapsam:Example]', scope='project', destination='project_decision')
        compatible = next(item for item in self.view() if item['text'].startswith('Compare scoped fixtures'))
        self.assertEqual(self.post('onayla', compatible)[0], 200)
        path = self.vault / project.target['folder'] / 'Kurallar.md'
        self.assertEqual(path.read_text().count('Compare scoped fixtures'), 1)
