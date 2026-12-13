"""Timed preference reads use one instant and leave the source and history intact."""
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
import io
import json
from unittest import mock

from v3_timed_write_test import Vault
from v3_package_helpers import isolated_env
import beyin_v3 as runtime
import beyin_v3_journey as journey
import beyin_v3_passage as passage
from beyin_v3_sync import SyncEngine
import beyin_v3_timed as timed
import beyin_v3_usage as usage
import beyin_v3_web as web


NOW = datetime(2026, 12, 13, 21, tzinfo=timezone.utc)
BEFORE = NOW - timedelta(seconds=1)
AFTER = NOW + timedelta(seconds=1)
UNTIL = '2026-12-14T00:00:00+03:00'
QUERY = 'Marti tema'


class ReadGateTest(Vault):
    def setUp(self):
        super().setUp()
        self.timed('t', 'Marti sunumunda koyu tema kullan.', 'p/t.md', UNTIL,
                   status='active', created_at='2026-12-13', tags=['koyu'])
        self.ingest('k', 'Marti sunumunda mavi tema kullan.', 'p/k.md',
                    kind='preference', status='active', created_at='2026-12-13', tags=['mavi'])

    def ingest(self, ident, text, source, **fields):
        path = self.vault / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + '\n', encoding='utf-8')
        return self.store.ingest(dict(id=ident, text=text, source=source, **fields))

    def write_and_sync(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        self.engine.sync()

    def strict(self, query, **kwargs):
        return self.store.context_for('claude', query, strict=True, **kwargs)

    def ids(self, result):
        return {record['id'] for record in result['records']}

    def routes(self, **kwargs):
        return {
            'retrieve': lambda: self.store.retrieve(QUERY, limit=10, **kwargs),
            'context': lambda: self.store.context_for('codex', QUERY, **kwargs),
            'strict': lambda: self.strict(QUERY, limit=10, **kwargs),
            'passage': lambda: passage.context_for(self.store, 'claude', QUERY, limit=10, **kwargs),
            'list': lambda: self.store.retrieve(QUERY, list_mode=True, limit=10, **kwargs),
            'candidates': lambda: {'records': self.store.candidates(QUERY, **kwargs)},
            'snapshot': lambda: self.store.snapshot_context(**kwargs),
            'source_snapshot': lambda: self.store.source_snapshot(['t.md', 'k.md'], source_directory='p', **kwargs),
        }

    def test_every_route_respects_boundary_on_same_index(self):
        path = self.vault / 'p/t.md'
        original = path.read_bytes()
        for label, now, expected in (('önce', BEFORE, {'t', 'k'}),
                                     ('eşit', NOW, {'k'}), ('sonra', AFTER, {'k'})):
            for name, read in self.routes(now=now).items():
                with self.subTest(label=label, route=name):
                    self.assertEqual(self.ids(read()), expected)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual({record['id'] for record in self.store._records()}, {'t', 'k'})

    def test_default_read_hides_expired_without_injected_time(self):
        with mock.patch.object(timed, 'utc_now', return_value=AFTER):
            self.assertEqual(self.ids(self.store.retrieve(QUERY)), {'k'})

    def test_due_tasks_context_applies_the_same_gate(self):
        self.timed('timed-due', 'Marti teslimi için koyu tema.', 'tasks/timed.md', UNTIL,
                   status='active', due_at='2026-12-12')
        self.ingest('due', 'Marti teslimine hazırlan.', 'tasks/due.md',
                    kind='task', status='active', due_at='2026-12-12')
        for now, expected in ((BEFORE, {'timed-due', 'due'}), (NOW, {'due'}), (AFTER, {'due'})):
            with self.subTest(now=now):
                out = self.store.due_tasks_context(today='2026-12-13', now=now)
                self.assertEqual(self.ids(out), expected)

    def test_invalid_hand_note_is_out_but_source_kept(self):
        path = self.vault / 'p/bad.md'
        original = '---\nkind: preference\npreference_until: 2026-12-14\n---\nMarti bozuk tercih.\n'
        self.write_and_sync(path, original)
        self.assertIn('p/bad.md', {record['source'] for record in self.store._records()})
        got = self.store.retrieve('Marti bozuk', now=NOW - timedelta(days=1))
        self.assertNotIn('p/bad.md', {record['source'] for record in got['records']})
        self.assertEqual(path.read_bytes(), original.encode('utf-8'))

    def test_expired_note_feeds_no_correction_or_dictionary(self):
        expires = '2026-12-13T00:00:00Z'
        self.timed('z', 'Zümrütkanat tercihi.', 'p/z.md', expires)
        self.timed('dictionary', '- akiskaresi = kahverengitas\n', runtime.TERM_DICTIONARY_SOURCE, expires)
        self.ingest('target', 'Kahverengitas ayarı.', 'p/target.md')
        kwargs = {'explicit': True, 'term_dictionary': True}
        active = self.store.retrieve('Zumrutknat', now=NOW - timedelta(days=1), **kwargs)
        self.assertIn('corrected_terms', active)
        self.assertEqual(self.ids(active), {'z'})
        for query in ('Zumrutknat', 'Zumrutkanat'):
            expired = self.store.retrieve(query, now=NOW, **kwargs)
            self.assertNotIn('corrected_terms', expired)
            self.assertEqual(expired['records'], [])
        active = self.store.retrieve('akiskaresi', now=NOW - timedelta(days=1), **kwargs)
        self.assertIn('target', self.ids(active))
        expired = self.store.retrieve('akiskaresi', now=NOW, **kwargs)
        self.assertEqual(expired['records'], [])

    def test_single_now_per_read(self):
        routes = self.routes()
        routes['eligible'] = lambda: {'records': self.store._eligible()[0]}
        for name, read in routes.items():
            with self.subTest(route=name):
                with mock.patch.object(timed, 'utc_now', side_effect=[BEFORE, NOW]) as clock:
                    result = read()
                clock.assert_called_once_with()
                self.assertEqual(self.ids(result), {'t', 'k'})
        with mock.patch.object(timed, 'utc_now', return_value=BEFORE) as clock:
            self.store.due_tasks_context(today='2026-12-13')
        clock.assert_called_once_with()

    def test_strict_fallback_reuses_sampled_now_and_scopes(self):
        (self.vault / runtime.PROJECT_SCOPES_FILE).write_text(
            json.dumps({'folders': {'p': 'Marti'}}), encoding='utf-8')
        read = self.enterContext(mock.patch.object(runtime, 'read_project_scopes', wraps=runtime.read_project_scopes))
        with mock.patch.object(passage, 'build', side_effect=RuntimeError('synthetic failure')) as build:
            with mock.patch.object(timed, 'utc_now', side_effect=[BEFORE, NOW]) as clock:
                result = self.strict(QUERY, timed_project='Marti')
        build.assert_called_once()
        clock.assert_called_once_with()
        read.assert_called_once_with(self.vault)
        self.assertEqual(self.ids(result), {'t', 'k'})

    def test_injected_now_is_used_without_sampling_the_clock(self):
        for name, read in self.routes(now=NOW).items():
            with self.subTest(route=name):
                with mock.patch.object(timed, 'utc_now') as clock:
                    self.assertEqual(self.ids(read()), {'k'})
                clock.assert_not_called()

    def test_expired_sources_are_not_verified_or_charged(self):
        remaining = (self.vault / 'p/k.md').stat().st_size
        with mock.patch.object(self.store, '_source', wraps=self.store._source) as verify:
            records, stale = self.store._eligible(now=NOW, max_read=remaining)
            verify.assert_called_once_with('p/k.md')
        self.assertEqual({record['id'] for record in records}, {'k'})
        self.assertEqual(stale, 0)
        with mock.patch.object(self.store, '_source', wraps=self.store._source) as verify:
            result = self.store.source_snapshot(['t.md', 'k.md'], source_directory='p', now=NOW)
            verify.assert_called_once_with('p/k.md')
        self.assertEqual(result['missing_sources'], ['t.md'])
        self.assertEqual(result['stale_excluded'], 0)

    def test_web_view_keeps_expired_timed_note(self):
        vault = self.root / 'web-vault'
        state = self.root / 'web-state'
        sources = (
            ('notes/t.md', 't', 'preference', 'active', UNTIL, 'Marti sunumunda koyu tema kullan.'),
            ('notes/k.md', 'k', 'preference', 'active', None, 'Marti sunumunda mavi tema kullan.'),
            ('notes/draft.md', 'draft', 'preference', 'draft', UNTIL, 'Marti sunumunda amber tema kullan.'),
            ('tasks/g.md', 'task-g', 'task', 'active', UNTIL, 'Marti gündemi için tema görevi.'),
        )
        for source, ident, kind, status, until, body in sources:
            path = vault / source
            path.parent.mkdir(parents=True, exist_ok=True)
            expiry = f'preference_until: {until}\n' if until else ''
            path.write_text(f'---\nid: {ident}\nkind: {kind}\nstatus: {status}\n{expiry}---\n{body}\n',
                            encoding='utf-8')
        engine = SyncEngine(vault, state)
        self.addCleanup(engine.store.close)
        engine.sync()
        with mock.patch.dict('os.environ', isolated_env(self.root / 'home'), clear=True):
            core = web.Core(vault, state)
            with mock.patch.object(timed, 'utc_now', return_value=AFTER):
                self.assertIn('t', {item['id'] for item in core.search(QUERY)['sonuclar']})
                self.assertEqual(core.record('t')['kaynak'], 'notes/t.md')
                self.assertEqual(core.visible_task('task-g')['id'], 'task-g')
                self.assertIn('task-g', {item['id'] for item in core.tasks()['gorevler']})
                self.assertIn('draft', {item['id'] for item in core.review()['taslaklar']})
                self.assertEqual(self.ids(engine.store.retrieve(QUERY)), {'k'})
        self.assertIn('t', {r['id'] for r in engine.store._eligible(now=AFTER, timed_gate=False)[0]})
        self.assertIn('t', {r['id'] for r in engine.store.candidates(QUERY, now=AFTER, timed_gate=False)})

    def test_automatic_scope_uses_mapping_only_once_and_only_if_needed(self):
        (self.vault / runtime.PROJECT_SCOPES_FILE).write_text(
            json.dumps({'folders': {'p': 'Marti'}}), encoding='utf-8')
        self.timed('t2', 'Marti sunumunda sarı tema kullan.', 'p/t2.md', UNTIL)
        with mock.patch.object(runtime, 'read_project_scopes', wraps=runtime.read_project_scopes) as read:
            self.assertEqual(self.ids(self.store.retrieve(QUERY, now=NOW, timed_project='Marti')), {'k'})
            read.assert_not_called()
            self.assertEqual(self.ids(self.store.retrieve(QUERY, now=BEFORE)), {'t', 't2', 'k'})
            read.assert_called_once_with(self.vault)  # explicit delivery labels need the scope too
            read.reset_mock()
            self.assertEqual(self.ids(self.store.retrieve(QUERY, now=BEFORE, timed_project='Marti')),
                             {'t', 't2', 'k'})
            read.assert_called_once_with(self.vault)
        for project in ('Yelken', None):
            for name, read in self.routes(now=BEFORE, timed_project=project).items():
                with self.subTest(route=name, project=project):
                    self.assertEqual(self.ids(read()), {'k'})

    def test_blocked_or_unreadable_scope_drops_timed_on_automatic_paths(self):
        path = self.vault / runtime.PROJECT_SCOPES_FILE
        for text, blocked in (('{"folders": {"p": "Marti", "P": "Yelken"}}', True), ('{', False)):
            path.write_text(text, encoding='utf-8')
            with self.subTest(blocked=blocked), redirect_stderr(io.StringIO()):
                if blocked:
                    scopes = runtime.read_project_scopes(self.vault)
                    self.assertIs(runtime.record_scope({'source': 'p/t.md'}, scopes), runtime.BLOCKED_SCOPE)
                for name, read in self.routes(now=BEFORE, timed_project='Marti').items():
                    with self.subTest(route=name):
                        self.assertEqual(self.ids(read()), {'k'})
                self.assertEqual(self.ids(self.store.retrieve(QUERY, now=BEFORE)), {'k'})
        self.ingest('explicit', 'Marti sunumunda yeşil tema kullan.', 'p/explicit.md', project='Marti')
        with self.assertRaises(ValueError):
            self.store.retrieve(QUERY, now=BEFORE, project='Marti')
        with mock.patch.object(runtime, 'read_project_scopes', wraps=runtime.read_project_scopes) as read:
            result = self.store.retrieve(QUERY, now=BEFORE, project='Marti', timed_project='Marti')
            self.assertEqual(self.ids(result), {'explicit'})
            read.assert_called_once_with(self.vault)
        path.unlink()
        target = self.vault / 'synthetic-scopes.json'
        target.write_text('{"folders": {"p": "Marti"}}', encoding='utf-8')
        try:
            path.symlink_to(target)
        except (OSError, NotImplementedError):
            return  # the malformed and blocked files above still exercise the closed gate
        self.assertEqual(self.ids(self.store.retrieve(QUERY, now=BEFORE, timed_project='Marti')), {'k', 'explicit'})
        self.assertEqual(self.ids(self.store.retrieve(QUERY, now=BEFORE)), {'k', 'explicit'})

    def test_missing_scope_file_uses_record_project_and_keeps_global_preferences(self):
        self.timed('scoped', 'Marti sunumunda amber tema kullan.', 'p/scoped.md', UNTIL, project='Marti')
        for project, expected in (('Marti', {'t', 'k', 'scoped'}), ('Yelken', {'t', 'k'}), (None, {'t', 'k'})):
            with self.subTest(project=project):
                self.assertEqual(self.ids(self.store.retrieve(QUERY, now=BEFORE, timed_project=project)), expected)
        result = self.store.candidates(QUERY, now=BEFORE, timed_project='Yelken', timed_gate=False)
        self.assertEqual({record['id'] for record in result}, {'t', 'k', 'scoped'})

    def test_rejected_lookup_and_history_unchanged(self):
        claim = 'Amber diyagramları kullanmayı tercih ediyor.'
        self.timed('rejected', claim, 'p/rejected.md', UNTIL, project='Marti',
                   validity='rejected', rejected_reason='düzeltildi', rejected_at='2026-12-12')
        with mock.patch.object(timed, 'utc_now', return_value=AFTER):
            events = self.store.history('t')
            self.assertEqual([event['record']['id'] for event in events], ['t'])
            self.assertEqual(events[0]['record']['preference_until'], UNTIL)
            matches = runtime.rejected_matches(self.store, claim, 'Marti')
            self.assertEqual([match['record_id'] for match in matches], ['rejected'])
            self.assertEqual(self.ids(self.store.retrieve(QUERY)), {'k'})

    def test_usage_and_journey_drop_expired_preferences_from_live_reports(self):
        usage.record_injected(self.state, self.store._records(), session='synthetic', turn='1', now=BEFORE)
        for ident in ('t', 'k'):
            usage.record_feedback(self.state, ident, 'wrong', session='synthetic')
        for now, expected in ((BEFORE, {'t', 'k'}), (AFTER, {'k'})):
            with self.subTest(now=now), mock.patch.object(timed, 'utc_now', return_value=now):
                self.assertEqual({r['id'] for r in usage.flagged_notes(self.state, self.store)}, expected)
                details = journey.live_details(self.vault, self.state, self.store, {'months': None}, {})
                self.assertEqual({r['source'] for r in details['first_observed']}, {f'p/{i}.md' for i in expected})
