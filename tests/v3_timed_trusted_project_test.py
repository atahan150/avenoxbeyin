"""Exercise the automatic delivery paths against one synthetic, offline vault."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
from importlib import util
import io
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from v3_package_helpers import inherited_env, isolated_env
from v3_timed_write_test import FUTURE, ROOT, Vault
from beyin_v3 import MemoryStore
import beyin_v3_companion as companion
import beyin_v3_continuity as continuity
import beyin_v3_hook as hook
import beyin_v3_jev as jev
import beyin_v3_jev_client as client
import beyin_v3_projects as projects

BEFORE = datetime(2098, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
END = datetime(2099, 1, 1, tzinfo=timezone.utc)
QUERY = 'Marti tema tasarım renk'
FOLLOW = 'bunu detaylandır'
HOOK = ROOT / 'template/.claude/scripts/beyin_v3_hook.py'


class TrustedProjectTest(Vault):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, isolated_env(self.root / 'home'), clear=True))
        self.scope_file = self.vault / projects.PROJECT_SCOPES_FILE
        self.note('km', 'Projeler/Marti/km.md')
        self.note('tm', 'Projeler/Marti/tm.md', timed=True)
        self.note('ta', 'Projeler/Ada/ta.md', timed=True)
        self.note('tg', 'notes/tg.md', timed=True)
        self.note('core', 'Companion/Core.md', body='Sentetik kimlik.')
        self.note('rules', 'Companion/Kurallar.md', body='Sentetik kurallar.')
        self.outside = self.root / 'Marti'
        self.outside.mkdir()
        self.unrelated = self.root / 'baska'
        self.unrelated.mkdir()
        (self.vault / 'Projeler/Tahmin').mkdir()
        (self.vault / 'Projeler/Marti/alt').mkdir()
        self.folders = {'Projeler/Marti': 'Marti', 'Projeler/Ada': 'Ada'}
        self.scopes(self.folders)
        self.engine.sync()

    def note(self, ident, source, *, timed=False, body=None, **extra):
        path = self.vault / source
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = dict(id=ident, title=ident, **extra)
        if timed:
            meta.update(kind='preference', preference_until=FUTURE)
        if body is None:
            body = 'Marti tema tasarım renk. Sentetik renk paleti ve tema seçimi.'
        path.write_text(f'---\n{json.dumps(meta)}\n---\n{body}\n', encoding='utf-8')

    def scopes(self, folders):
        self.scope_file.write_text(json.dumps({'folders': folders}), encoding='utf-8')

    def output(self, payload, *, in_process=False):
        payload = dict(cwd=str(self.outside), session_id='synthetic-topic',
                       hook_event_name='UserPromptSubmit', prompt=QUERY) | payload
        argv = ['--vault', str(self.vault), '--state', str(self.state), '--harness', 'claude']
        env = inherited_env()
        env.pop('BEYIN_V3_SKIP', None)
        if in_process:
            output = io.StringIO()
            with (mock.patch.object(sys, 'argv', [str(HOOK), *argv]),
                  mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))),
                  mock.patch.dict(os.environ, env, clear=True),
                  redirect_stdout(output)):
                hook.main()
            raw = output.getvalue()
        else:
            result = subprocess.run([sys.executable, str(HOOK), *argv], input=json.dumps(payload),
                                    cwd=self.root, env=env, capture_output=True, text=True,
                                    encoding='utf-8', timeout=20, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            raw = result.stdout
        return json.loads(raw).get('hookSpecificOutput', {}).get('additionalContext', '')

    def delivered(self, text):
        return {r['id'] for r in self.store._records() if r['source'] in text}

    def anchor(self, ident, session, *, now=None):
        row = next(r for r in self.store._records() if r['id'] == ident)
        continuity.remember(self.store, 'claude', session, QUERY, {'records': [row]}, now=now)

    def test_rule_folder_is_trusted_name_guess_is_not(self):
        from beyin_v3_projects import trusted_project

        inside = str(self.vault / 'Projeler/Marti/alt')
        self.assertEqual(trusted_project(self.vault, {'cwd': inside}, 'claude'), 'Marti')
        self.assertEqual(trusted_project(self.vault, {'project': 'Ada', 'cwd': inside}, 'claude'), 'Ada')
        self.assertEqual(trusted_project(self.vault, {'workspacePaths': [inside]}, 'antigravity'), 'Marti')
        for payload in ({'cwd': str(self.outside), 'prompt': QUERY},
                        {'cwd': str(self.vault / 'Projeler/Tahmin'), 'project': ' '},
                        {'cwd': str(self.vault / 'Projeler/Marti/tm.md'), 'project': 1},
                        {'cwd': str(self.vault / 'Projeler/Marti/yok')}):
            with self.subTest(payload=payload):
                self.assertIsNone(trusted_project(self.vault, payload, 'claude'))
        self.assertIsNone(trusted_project(self.vault, {'cwd': inside}, 'antigravity'))

        self.scopes(self.folders | {'Projeler/Marti/alt': 'Alt'})
        self.assertEqual(trusted_project(self.vault, {'cwd': inside}, 'claude'), 'Alt')
        self.scopes(self.folders | {'Projeler/Marti/alt': 'Alt', 'Projeler/Marti/ALT': 'Başka'})
        with mock.patch.object(projects, '_scope_warning'):
            self.assertIsNone(trusted_project(self.vault, {'cwd': inside}, 'claude'))

    def test_opening_and_strict_turn_drop_project_timed_without_trust(self):
        for payload in ({'hook_event_name': 'SessionStart'},
                        {'prompt': 'my preferences ' + QUERY, 'cwd': str(self.unrelated)}, {}):
            with self.subTest(payload=payload):
                ids = self.delivered(self.output(payload))
                self.assertTrue({'tg', 'km'} <= ids, ids)
                self.assertFalse({'tm', 'ta'} & ids, ids)

    def test_trusted_project_keeps_own_timed_without_narrowing_search(self):
        for payload in ({'cwd': str(self.vault / 'Projeler/Marti')},
                        {'cwd': str(self.vault / 'Projeler/Marti'), 'hook_event_name': 'SessionStart'}):
            with self.subTest(payload=payload):
                ids = self.delivered(self.output(payload))
                self.assertTrue({'tm', 'tg', 'km'} <= ids, ids)
                self.assertNotIn('ta', ids)
        ids = self.delivered(self.output({'project': 'Ada'}))
        self.assertEqual(ids, {'ta'})  # explicit project still scopes ordinary retrieval

    def test_continuity_hook_filters_anchors_without_trust(self):
        # Continuity validates a saved topic atomically. Give each note its own delivered anchor.
        for ident in ('tm', 'ta', 'tg', 'km'):
            with self.subTest(ident=ident):
                self.anchor(ident, ident)
                text = self.output({'session_id': ident, 'prompt': FOLLOW, 'cwd': str(self.unrelated)})
                if ident in ('tm', 'ta'):
                    self.assertNotIn(ident, self.delivered(text))
                else:
                    self.assertIn(ident, self.delivered(text))
                    self.assertIn('local_source_refs', text)
        self.anchor('tm', 'trusted')
        text = self.output({'session_id': 'trusted', 'prompt': FOLLOW,
                            'cwd': str(self.vault / 'Projeler/Marti')})
        self.assertEqual(self.delivered(text), {'tm'})
        self.assertIn('local_source_refs', text)

    def test_continuity_keeps_float_now_contract(self):
        at = BEFORE.timestamp()
        self.anchor('tm', 'clock', now=at)
        saved = continuity._read(continuity._path(self.store, 'claude', 'clock'), at)
        self.assertIs(type(saved['at']), float)
        self.assertEqual(saved['at'], at)
        local = {'records': []}
        read = dict(budget_chars=4000, now=at + 1)
        args = (self.store, 'claude', 'clock', FOLLOW, local)
        for timed_args in ({'timed_now': BEFORE, 'timed_project': 'Marti'}, {'timed_now': None}):
            with self.subTest(timed_args=timed_args):
                ctx, inherited = continuity.resolve(*args, **read, **timed_args)
                self.assertTrue(inherited)
                self.assertEqual(self.delivered(json.dumps(ctx)), {'tm'})
        for now, project in ((END, 'Marti'), (BEFORE, None)):
            with self.subTest(now=now, project=project):
                self.assertEqual(continuity.resolve(*args, **read, timed_now=now, timed_project=project),
                                 (local, False))

    def test_scope_unreadable_or_missing_is_safe(self):
        from beyin_v3_projects import trusted_project

        inside = {'cwd': str(self.vault / 'Projeler/Marti')}
        # Explicit scope survives removal of the folder map in already indexed records.
        self.note('tm', 'Projeler/Marti/tm.md', timed=True, project='Marti')
        self.note('ta', 'Projeler/Ada/ta.md', timed=True, project='Ada')
        self.engine.sync()
        self.scope_file.unlink()
        self.assertIsNone(trusted_project(self.vault, inside, 'claude'))
        self.assertEqual(self.delivered(self.output(inside)), {'km', 'tg'})
        self.scope_file.write_text('{', encoding='utf-8')
        self.assertIsNone(trusted_project(self.vault, inside, 'claude'))
        self.assertEqual(trusted_project(self.vault, inside | {'project': 'Ada'}, 'claude'), 'Ada')
        # Task 4/7 fail closed: a damaged map cannot prove that an unscoped note is global.
        self.assertEqual(self.delivered(self.output(inside)), {'km'})

    def test_manual_unfiltered_search_and_visibility_are_unchanged(self):
        self.note('tp', 'notes/tp.md', timed=True, visibility='public')
        self.note('tw', 'notes/tw.md', timed=True, workspace_readers=['ada-ws'])
        self.engine.sync()

        def results(**kwargs):
            return {r['id'] for r in self.store.retrieve('tema', now=BEFORE, limit=20, **kwargs)['records']}

        self.assertTrue({'tm', 'ta', 'tg', 'km'} <= results())
        self.assertEqual(results(audience='public') & {'tg', 'tp', 'tw'}, {'tp'})
        self.assertNotIn('tw', results(project='Marti'))
        self.assertIn('tw', results(project='ada-ws'))

    def test_manual_readers_keep_store_defaults_across_module_loads(self):
        # The CLI and evaluator can load the runtime under their own module name.
        spec = util.spec_from_file_location('timed_alternate_engine', HOOK.with_name('beyin_v3.py'))
        engine = util.module_from_spec(spec)
        self.enterContext(mock.patch.dict(sys.modules, {spec.name: engine}))
        spec.loader.exec_module(engine)
        reader = engine.MemoryStore(self.state, self.vault, read_only=True)
        self.addCleanup(reader.close)
        self.note('rule', 'Projeler/Marti/Kurallar.md', timed=True, tetikler=['tasarım renk'])
        self.engine.sync()
        self.anchor('tm', 'manual')
        with self.subTest(reader='companion'):
            text = companion.context(reader, 4000, 'manual', 'claude', QUERY, now=BEFORE)
            self.assertTrue({'tm', 'ta', 'tg'} <= self.delivered(text))
        with self.subTest(reader='continuity'):
            _, inherited = continuity.resolve(reader, 'claude', 'manual', FOLLOW, {'records': []},
                                               budget_chars=4000, timed_now=BEFORE)
            self.assertTrue(inherited)
        with self.subTest(reader='jev'):
            self.assertTrue({'tm', 'ta', 'tg'} <= jev._eligible(reader, None, now=BEFORE).keys())
        with self.subTest(reader='trigger'):
            self.assertEqual(projects.resolve_project_from_query(self.vault, QUERY, store=reader,
                                                                 require_trigger=True, now=BEFORE), 'Marti')

    def test_jev_hook_gates_loose_candidates_and_its_retry(self):
        self.note('lm', 'Projeler/Marti/lm.md', timed=True, body='Tema. Sentetik gevşek proje örneği.')
        self.note('lg', 'notes/lg.md', timed=True, body='Tema. Sentetik gevşek genel örnek.')
        self.engine.sync()
        self.assertNotIn('lg', self.delivered(self.output({})))  # only the loose pool finds it
        client.set_mode(self.state, 'on', enable=['auto_context'])
        calls = []

        def transport(url, body, key, timeout):
            calls.append({note['title'] for note in body['state']['notes'].values()})
            return {'answers': {q: {'type': 'noul', 'noul': 0.99} for q in body['questions']}}

        with (mock.patch.dict(os.environ, {'TYPESAFE_API_KEY': 'fixture'}),
              mock.patch.object(client, '_transport', transport),
              mock.patch.object(jev, '_eligible', wraps=jev._eligible) as eligible,
              mock.patch.object(MemoryStore, 'candidates', autospec=True,
                                side_effect=MemoryStore.candidates) as candidates,
              mock.patch.object(MemoryStore, 'context_for', autospec=True,
                                side_effect=MemoryStore.context_for) as local):
            text = self.output({}, in_process=True)
            self.assertEqual(len(calls), 1)
            self.assertTrue({'km', 'tg', 'lg'} <= calls[0], calls[0])
            self.assertFalse({'tm', 'ta', 'lm'} & calls[0], calls[0])
            self.assertTrue({'km', 'tg', 'lg'} <= self.delivered(text), text)
            self.assertFalse({'tm', 'ta', 'lm'} & self.delivered(text), text)

            def stale_transport(url, body, key, timeout):
                answer = transport(url, body, key, timeout)
                (self.vault / 'notes/lg.md').write_text('Sentetik kaynak değişti.\n', encoding='utf-8')
                return answer

            with mock.patch.object(client, '_transport', stale_transport):
                text = self.output({'prompt': QUERY + ' seçimi'}, in_process=True)
            self.assertEqual(len(calls), 2)
            self.assertTrue({'km', 'tg'} <= self.delivered(text), text)
            self.assertFalse({'tm', 'ta', 'lm', 'lg'} & self.delivered(text), text)
            self.assertEqual(local.call_count, 3)  # both strict reads and the source-change retry
            self.assertEqual(candidates.call_count, 2)
            for index in (0, 1):
                self.assertIs(candidates.call_args_list[index].kwargs['now'],
                              local.call_args_list[index].kwargs['now'])
            retry_at = local.call_args.kwargs['now']
            self.assertIs(retry_at, candidates.call_args.kwargs['now'])
            self.assertIs(retry_at, eligible.call_args.kwargs['now'])
            self.assertTrue(all(call.kwargs['timed_project'] is None for read in (local, candidates, eligible)
                                for call in read.call_args_list))

    def test_special_opening_sources_follow_trust_even_after_compaction(self):
        short = hashlib.sha256(b'synthetic-topic').hexdigest()[:8]
        private_to_project = {
            'journal': ('Companion/Journal.md', 'Sentetik proje günlüğü.'),
            'map': ('knowledge/index.md', 'Sentetik proje bilgi haritası.'),
            'person': ('notes/kisiler/Ornek.md', '# Örnek\n\nSentetik kişi kaydı.'),
            'rule': ('Projeler/Marti/Kurallar.md', 'Sentetik proje kuralı.'),
            'handoff': ('Companion/Last-Session.md',
                        '## 2026-01-02 10:00 · Diğer · 11111111\n\nYeni oturum.\n\n'
                        f'## 2026-01-01 10:00 · Örnek · {short}\n\nAçık adım sürüyor.'),
        }
        for ident, (source, body) in private_to_project.items():
            self.note(ident, source, timed=True, project='Marti', body=body,
                      **({'tetikler': ['tasarım renk']} if ident == 'rule' else {}))
        self.engine.sync()
        for source in ('startup', 'compact'):
            with self.subTest(source=source):
                payload = {'hook_event_name': 'SessionStart', 'source': source}
                untrusted = self.output(payload)
                trusted = self.output(payload | {'cwd': str(self.vault / 'Projeler/Marti')})
                self.assertFalse(set(private_to_project) & self.delivered(untrusted))
                self.assertNotIn('Açık adım sürüyor.', untrusted)
                self.assertTrue(set(private_to_project) <= self.delivered(trusted))
                if source == 'compact':
                    self.assertIn('Açık adım sürüyor.', trusted)
        self.assertNotIn('rule', self.delivered(self.output({})))
        label = f' | until {FUTURE} | scope project:Marti'
        text = self.output({'cwd': str(self.vault / 'Projeler/Marti')})
        self.assertIn(f'Project rules [Projeler/Marti/Kurallar.md{label}]', text)
        notice, _ = companion.compact_card_notice(self.store, 'synthetic-topic',
                                                  now=BEFORE, timed_project='Marti')
        self.assertIn(f'Companion/Last-Session.md{label}', notice)

    def test_companion_due_tasks_share_the_read_instant(self):
        self.note('due', 'notes/due.md', kind='task', status='active', due_at='2001-01-01',
                  body='Süresi gelen sentetik görev.')
        self.engine.sync()
        with (mock.patch.object(self.store, 'due_tasks_context', wraps=self.store.due_tasks_context) as due,
              mock.patch.object(self.store, 'source_snapshot', wraps=self.store.source_snapshot) as sources):
            text = companion.context(self.store, 4000, 'synthetic-topic', 'claude',
                                     ambient_snapshot=False, now=BEFORE, timed_project='Marti')
        self.assertIn('due', self.delivered(text))
        due.assert_called_once()
        for call in [due.call_args, *sources.call_args_list]:
            self.assertIs(call.kwargs['now'], BEFORE)
            self.assertEqual(call.kwargs['timed_project'], 'Marti')

    def test_hook_passes_one_timed_instant_through_a_turn_and_a_rebudgeted_opening(self):
        # Only the foreground hook's wall clock is frozen. The continuity ledger uses its Unix value.
        with (mock.patch.object(hook, 'time', wraps=time) as clock,
              mock.patch.object(continuity, 'resolve', wraps=continuity.resolve) as resolve,
              mock.patch.object(continuity, 'remember', wraps=continuity.remember) as remember,
              mock.patch.object(companion, 'context', wraps=companion.context) as render,
              mock.patch.object(companion, 'client_rebudget', side_effect=[3500, None, None])):
            clock.time.return_value = BEFORE.timestamp()
            self.output({'hook_event_name': 'SessionStart'}, in_process=True)
            self.assertEqual(render.call_count, 2)
            first, second = [call.kwargs['now'] for call in render.call_args_list]
            self.assertEqual(first, BEFORE)
            self.assertIs(first, second)
            self.output({}, in_process=True)
            self.assertEqual(resolve.call_args.kwargs['timed_now'], BEFORE)
            self.assertIs(type(resolve.call_args.kwargs['now']), float)
            self.assertEqual(remember.call_args.kwargs['now'], resolve.call_args.kwargs['now'])


if __name__ == '__main__':
    unittest.main()
