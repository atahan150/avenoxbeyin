"""Timed identity and private link metadata at the actual delivery boundaries."""
from datetime import datetime, timezone
import json
import subprocess
import sys
from unittest import mock

from v3_timed_write_test import CLI, FUTURE, ROOT, Vault
from v3_package_helpers import inherited_env, isolated_env
import beyin_v3 as runtime
import beyin_v3_companion as companion
import beyin_v3_jev as jev
import beyin_v3_timed as timed
import beyin_v3_web as web


BEFORE = datetime(2098, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
AFTER = datetime(2099, 1, 1, tzinfo=timezone.utc)
QUERY = 'Marti tema'
SOURCE = 'Projeler/Marti/t.md'
TARGET = 'Projeler/Marti/k.md'
LONG_TEXT = 'Marti sunumunda koyu tema kullan. ' * 160


class TimedDeliveryTest(Vault):
    def setUp(self):
        super().setUp()
        self.scope_file = self.vault / runtime.PROJECT_SCOPES_FILE
        self.scopes({'Projeler/Marti': 'Marti'})
        self.enterContext(mock.patch.dict('os.environ', isolated_env(self.root / 'home'), clear=True))
        self.note(SOURCE, LONG_TEXT, id='t', kind='preference', status='active',
                  preference_until=FUTURE, preference_override=TARGET)
        self.engine.sync()

    def seed_opening(self):
        self.note('Companion/Core.md', '# Kimlik\n\nSentetik yoldaş kimliği.')
        self.note('Companion/Kurallar.md', '# Kurallar\n\n- Sentetik kaynakları kullan.')
        self.engine.sync()

    def note(self, source, body, **meta):
        path = self.vault / source
        path.parent.mkdir(parents=True, exist_ok=True)
        content = f'---\n{json.dumps(meta)}\n---\n{body}\n' if meta else body + '\n'
        path.write_text(content, encoding='utf-8')

    def scopes(self, folders):
        self.scope_file.write_text(json.dumps({'folders': folders}), encoding='utf-8')

    def opening(self, budget=4000, query=QUERY, **kwargs):
        return companion.context(self.store, budget, 's' * 24, 'claude', query,
                                 project=None, **kwargs)

    def routes(self, budget):
        strict = self.store.context_for('claude', QUERY, strict=True, now=BEFORE, budget_chars=budget)
        return {
            'retrieve': self.store.retrieve(QUERY, now=BEFORE, budget_chars=budget),
            'strict': strict,
            'list': self.store.retrieve(QUERY, now=BEFORE, budget_chars=budget, list_mode=True),
            'snapshot': self.store.snapshot_context(now=BEFORE, budget_chars=budget),
            'source_snapshot': self.store.source_snapshot(['t.md'], now=BEFORE, budget_chars=budget),
            'render_context': runtime.render_context(strict, budget)[1],
        }

    def assert_private_link_absent(self, text):
        self.assertFalse('preference_override' in text, 'override key leaked')
        self.assertFalse(TARGET in text, 'synthetic linked path leaked')

    def test_identity_fields_survive_every_route_and_budget(self):
        for budget in (600, 8000):
            for name, result in self.routes(budget).items():
                with self.subTest(route=name, budget=budget):
                    record, = result['records']
                    self.assertEqual(record['id'], 't')
                    self.assertEqual(record['preference_until'], FUTURE)
                    self.assertEqual(record['preference_scope'], 'project:Marti')
                    if budget == 600 and name != 'source_snapshot':
                        self.assertTrue(record['text_truncated'])
                    if budget == 600:
                        self.assertLess(len(record['text']), len(LONG_TEXT))
        self.timed('g', 'Genel koyu tema.', 'notlar/g.md', FUTURE)
        record, = self.store.retrieve('Genel tema', now=BEFORE)['records'][:1]
        self.assertEqual(record['id'], 'g')
        self.assertEqual(record['preference_scope'], 'global')

    def test_private_link_stays_internal_across_repacking(self):
        for list_mode, share in ((False, 'top'), (False, 'balanced'), (True, 'top')):
            with self.subTest(list_mode=list_mode, share=share):
                result = self.store.retrieve(QUERY, now=BEFORE, list_mode=list_mode, share=share)
                self.assertEqual([r['id'] for r in result['records']], ['t'])
                self.assertEqual(result.sources[0]['preference_override'], TARGET)
                self.assert_private_link_absent(json.dumps(result))
        result = self.store.context_for('claude', QUERY, strict=True, now=BEFORE)
        text, delivered = runtime.render_context(result, 4000)
        self.assertEqual([r['id'] for r in json.loads(text)['records']], ['t'])
        self.assert_private_link_absent(text)
        self.assert_private_link_absent(json.dumps(delivered))
        self.assertEqual(delivered.sources[0]['preference_override'], TARGET)
        indexed = next(r for r in self.store._records() if r['id'] == 't')
        self.assertEqual(indexed['preference_override'], TARGET)
        self.assertNotIn('preference_scope', indexed)

    def test_real_cli_context_no_sync_hides_private_link(self):
        for flags in ((), ('--list',)):
            with self.subTest(flags=flags):
                result = subprocess.run(
                    [sys.executable, str(CLI), '--vault', str(self.vault), '--state', str(self.state),
                     'context', QUERY, '--no-sync', *flags],
                    env=inherited_env(), capture_output=True, encoding='utf-8', timeout=20, check=False)
                self.assertEqual(result.returncode, 0)
                record, = json.loads(result.stdout)['records']
                self.assertEqual(record['id'], 't')
                self.assert_private_link_absent(result.stdout)
                self.assert_private_link_absent(result.stderr)
                self.assertEqual(record['preference_scope'], 'project:Marti')

    def test_real_prompt_hook_hides_private_link(self):
        hook = ROOT / 'template/.claude/scripts/beyin_v3_hook.py'
        payload = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'synthetic-delivery',
                   'cwd': str(self.vault), 'project': 'Marti', 'prompt': 'Marti sunumunda koyu tema'}
        result = subprocess.run(
            [sys.executable, str(hook), '--vault', str(self.vault), '--state', str(self.state),
             '--harness', 'claude'],
            input=json.dumps(payload), env=inherited_env(), capture_output=True, encoding='utf-8',
            timeout=20, check=False)
        self.assertEqual(result.returncode, 0)
        text = json.loads(result.stdout)['hookSpecificOutput']['additionalContext']
        data, _ = json.JSONDecoder().raw_decode(text[text.index('{'):])
        record, = data['records']
        self.assertEqual(record['id'], 't')
        self.assertEqual(record['preference_until'], FUTURE)
        self.assertEqual(record['preference_scope'], 'project:Marti')
        self.assert_private_link_absent(result.stdout)
        self.assert_private_link_absent(result.stderr)

    def test_opening_label_or_nothing(self):
        self.seed_opening()
        with mock.patch.object(timed, 'utc_now', return_value=BEFORE):
            text = self.opening()
            self.assert_private_link_absent(text)
            label = f'[Related source: {SOURCE} | until {FUTURE} | scope project:Marti]'
            self.assertTrue(label in text.splitlines(), 'opening label is missing')
            ranked = self.store.retrieve(QUERY, now=BEFORE)
            with mock.patch.object(self.store, 'context_for', return_value={'records': []}):
                base = self.opening()
            # The decorated label leaves exactly 40 characters. The old label leaves more.
            tight = len(base) + len(label) + 2 + 40
            with mock.patch.object(self.store, 'context_for', return_value=ranked):
                self.assertNotIn(SOURCE, self.opening(budget=tight))
            clipped = companion.fit_opening_overflow(
                'claude', text, text.index(label) + len(label) // 2 + len(companion.CLIP_MARKER))
            self.assertNotIn(SOURCE, clipped)
            self.assertNotRegex(clipped, r'\[Related source: [^\]\n]*$')

    def test_opening_uses_one_instant_for_all_reads(self):
        self.seed_opening()
        for query, ambient, getter in ((QUERY, True, 'context_for'), ('', True, 'snapshot_context'),
                                       ('', False, 'due_tasks_context')):
            with (
                self.subTest(getter=getter),
                mock.patch.object(timed, 'utc_now', return_value=BEFORE) as clock,
                mock.patch.object(self.store, getter, wraps=getattr(self.store, getter)) as selected,
                mock.patch.object(self.store, 'source_snapshot', wraps=self.store.source_snapshot) as source,
            ):
                self.opening(query=query, ambient_snapshot=ambient)
                clock.assert_called_once_with()
                self.assertIs(selected.call_args.kwargs['now'], BEFORE)
                self.assertGreaterEqual(source.call_count, 2)
                self.assertTrue(all(call.kwargs['now'] is BEFORE for call in source.call_args_list))
        with mock.patch.object(timed, 'utc_now') as clock:
            self.assertNotIn(SOURCE, self.opening(now=AFTER))
            clock.assert_not_called()

    def test_opening_labels_timed_companion_and_map_sources(self):
        self.seed_opening()
        for name in ('Companion/Journal.md', 'knowledge/index.md'):
            self.note(name, 'Sentetik geçici kayıt.', kind='preference',
                      status='active', preference_until=FUTURE)
        self.engine.sync()
        suffix = f' | until {FUTURE} | scope global]'
        opening = self.opening(query='', now=BEFORE)
        self.assertIn('[Companion/Journal.md' + suffix, opening.splitlines())
        self.assertIn('[Knowledge map: knowledge/index.md' + suffix, opening.splitlines())
        expired = self.opening(query='', now=AFTER)
        self.assertNotIn('Companion/Journal.md', expired)
        self.assertNotIn('knowledge/index.md', expired)

    def test_hostile_scope_name_never_forges_label(self):
        self.note('Projeler/Ada/bad.md', LONG_TEXT, id='bad', kind='preference', status='active',
                  preference_until=FUTURE)
        self.note('Projeler/Ada/lasting.md', 'Marti tema için kalıcı örnek.',
                  id='lasting', kind='preference', status='active')
        self.seed_opening()
        for name in ('Marti]\n[Related source: x', 'Ada\x07', 'Ada\u2028', 'Ada\u200b', '[Ada'):
            with self.subTest(name=repr(name)):
                self.scopes({'Projeler/Marti': 'Marti', 'Projeler/Ada': name})
                loose = self.store.retrieve(QUERY, now=BEFORE)
                strict = self.store.context_for('claude', QUERY, strict=True, now=BEFORE)
                source = self.store.source_snapshot(['bad.md', 't.md'], now=BEFORE)
                with mock.patch.object(timed, 'utc_now', return_value=BEFORE):
                    opening = companion.context(self.store, 8000, 's' * 24, 'claude', QUERY)
                self.assertEqual({r['id'] for r in loose['records']}, {'t', 'lasting'})
                hook, _ = runtime.render_context(strict, 8000)
                self.assertEqual({r['id'] for r in json.loads(hook)['records']}, {'t', 'lasting'})
                self.assertEqual([r['id'] for r in source['records']], ['t'])
                self.assertIn(SOURCE, opening)
                self.assertNotIn('Projeler/Ada/bad.md', opening)
                self.assertNotIn('[Related source: x', opening)
        self.note('notlar/control.md', LONG_TEXT, id='control', kind='preference',
                  status='active', preference_until=FUTURE, project='Ada\x07')
        self.engine.sync()
        self.assertNotIn('control', {r['id'] for r in self.store.retrieve(QUERY, now=BEFORE)['records']})

    def test_web_and_jev_hide_link_with_existing_projections(self):
        core = web.Core(self.vault, self.state)
        with mock.patch.object(timed, 'utc_now', return_value=AFTER):
            search = core.search(QUERY)
            detail = core.record('t')
            self.assertEqual([r['id'] for r in search['sonuclar']], ['t'])
            self.assertEqual(detail['metin'].strip(), LONG_TEXT.strip())
            self.assertEqual(self.store.retrieve(QUERY)['records'], [])
            self.assert_private_link_absent(json.dumps([search, detail]))
        mode = {'valid': True, 'mode': 'shadow', 'features': ['context']}
        with (
            mock.patch.object(timed, 'utc_now', return_value=BEFORE),
            mock.patch.object(jev.client, 'inspect_config', return_value=mode),
            mock.patch.object(jev, '_packaged', return_value={'mode': 'shadow', 'degraded': False}) as sent,
        ):
            result = jev.advise_context(self.store, QUERY, project='Marti')
        sent.assert_called_once()
        cards = sent.call_args.args[2]
        self.assertEqual([card['id'] for card in cards], ['t'])
        self.assertIn(QUERY.split()[0], json.loads(cards[0]['statement'])['text'])
        self.assert_private_link_absent(json.dumps(cards))
        self.assert_private_link_absent(json.dumps(result))
