"""A timed preference replaces a matching permanent one only when delivered."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import time
import unicodedata
from unittest import mock

from v3_package_helpers import isolated_env
from v3_timed_write_test import FUTURE, Vault
import beyin_v3 as runtime
import beyin_v3_companion as companion
import beyin_v3_continuity as continuity
import beyin_v3_dedupe as dedupe
import beyin_v3_hook as hook
import beyin_v3_jev as jev
from beyin_v3_learning import topic_records
import beyin_v3_passage as passage
import beyin_v3_timed as timed


BEFORE = datetime(2098, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
AFTER = BEFORE + timedelta(seconds=1)
QUERY = 'Marti tema'
TARGET = 'p/k.md'
T1 = 'p/t1.md'
T2 = 'p/t2.md'
BIG = 16000
SMALL = 1100
LARGE_FACTS = {'example': 'x' * 2600}


class OverrideTest(Vault):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict('os.environ', isolated_env(self.root / 'home'), clear=True))
        self.permanent()

    def note(self, source, body, **meta):
        path = self.vault / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'---\n{json.dumps(meta)}\n---\n{body}\n', encoding='utf-8')
        self.engine.sync()

    def permanent(self, **meta):
        self.note(TARGET, 'Marti sunumunda mavi tema kullan.',
                  **dict({'id': 'k', 'kind': 'preference', 'status': 'active'}, **meta))

    def temporary(self, ident='t1', source=T1, target=TARGET, **meta):
        text = ('Marti tema. Marti tema.' if ident == 't1' else
                'Marti sunumunda tema için geçici turuncu renk seç.')
        self.note(source, text, **dict({'id': ident, 'kind': 'preference', 'status': 'active',
                                      'preference_until': FUTURE, 'preference_override': target}, **meta))

    def strict(self, query=QUERY, **kwargs):
        # Exercise the passage path directly so its note-level fallback cannot hide a failure.
        return passage.context_for(self.store, 'claude', query, **kwargs)

    @staticmethod
    def ids(context):
        return [r['id'] for r in context['records']]

    def opening(self, budget=BIG):
        return companion.context(self.store, budget, 'synthetic', 'claude', QUERY, now=BEFORE)

    def test_t_replaces_p_while_active_and_p_returns_after(self):
        self.temporary()
        self.assertEqual(self.ids(self.store.retrieve(QUERY, now=BEFORE)), ['t1'])
        self.assertEqual(self.ids(self.store.retrieve(QUERY, now=AFTER)), ['k'])
        self.assertIn('Marti sunumunda mavi', (self.vault / TARGET).read_text(encoding='utf-8'))

    def test_many_t_first_fitting_wins_others_absent(self):
        self.temporary()
        self.temporary('t2', T2)
        for read in (self.store.retrieve, self.strict):
            with self.subTest(route=read.__name__):
                self.assertEqual(self.ids(read(QUERY, now=BEFORE, limit=1)), ['t1'])
        self.temporary(facts=LARGE_FACTS)
        for read in (self.store.retrieve, self.strict):
            with self.subTest(route=read.__name__):
                self.assertEqual(self.ids(read(QUERY, now=BEFORE, limit=1, budget_chars=SMALL)), ['t2'])
        self.temporary('t2', T2, facts=LARGE_FACTS)
        for read in (self.store.retrieve, self.strict):
            with self.subTest(route=read.__name__):
                self.assertEqual(self.ids(read(QUERY, now=BEFORE, limit=1, budget_chars=SMALL)), ['k'])

    def test_strict_alternative_can_replace_target_above_the_rank_cutoff(self):
        self.permanent(title=QUERY)
        self.temporary('t2', T2)
        for i in range(3):
            self.note(f'p/other-{i}.md', 'Marti tema için başka bir tasarım notu.',
                      id=f'other-{i}', title=QUERY)
        ranked = self.strict(now=BEFORE, limit=10)
        self.assertEqual(set(self.ids(ranked)), {'t2', 'other-0', 'other-1', 'other-2'})
        # The linked T still qualifies by its words. A prefix of the ordinary
        # ranking does not reach it, even with an extra slot for the group.
        with mock.patch.object(passage, 'override_links', return_value={}):
            ordinary = self.strict(now=BEFORE, limit=10)
        self.assertGreater(self.ids(ordinary).index('t2'), 1)
        limit = self.ids(ordinary).index('k') + 1
        self.assertIn('t2', self.ids(self.strict(now=BEFORE, limit=limit)))

    def test_smaller_envelope_retries_ranked_timed_choices_before_permanent(self):
        self.temporary(facts=LARGE_FACTS)
        self.temporary('t2', T2)
        for read in (self.store.retrieve, self.strict):
            with self.subTest(route=read.__name__):
                ctx = read(QUERY, now=BEFORE, budget_chars=BIG, limit=1)
                self.assertEqual(self.ids(ctx), ['t1'])
                roomy, first = runtime.render_context(ctx, BIG)
                self.assertNotIn(T2, roomy)
                text, second = runtime.render_context(first, SMALL)
                self.assertEqual(self.ids(second), ['t2'])
                self.assertEqual(second.sources[0]['preference_override'], TARGET)
                self.assertEqual(second.replaced['t2']['id'], 'k')
                self.assertLessEqual(len(text), SMALL)
                for hidden in (TARGET, T1, 'preference_override'):
                    self.assertNotIn(hidden, text)
                if read == self.strict:
                    self.assertIn('t2', second.evidence)

    def test_timed_alternative_preserves_score_without_pulling_in_unranked_target(self):
        self.temporary(facts=LARGE_FACTS)
        self.temporary('t2', T2)
        by_id = {r['id']: r for r in self.store.candidates(QUERY, now=BEFORE)}
        ranked = runtime.pack_context([by_id['t1'], by_id['t2']], limit=1, budget_chars=BIG,
                                      scores=[4.0, 1.5], overrides={'t1': 'k', 't2': 'k'})
        self.assertEqual(self.ids(ranked), ['t1'])
        text, delivered = runtime.render_context(ranked, SMALL)
        self.assertEqual(self.ids(delivered), ['t2'])
        self.assertEqual(delivered.scores, (1.5,))
        self.assertEqual(delivered.replaced, {})
        self.assertNotIn(TARGET, text)

    def test_opening_retries_shorter_timed_label(self):
        self.note('Companion/Core.md', '# Kimlik\n\nSentetik yoldaş.')
        self.note('Companion/Kurallar.md', '# Kurallar\n\n- Sentetik kaynakları kullan.')
        long_source = 'p/longer-timed-source.md'
        self.temporary(source=long_source)
        self.temporary('t2', T2)
        ctx = self.strict(now=BEFORE)
        self.assertEqual(self.ids(ctx), ['t1'])
        with mock.patch.object(self.store, 'context_for', return_value={'records': []}):
            base = self.opening()
        label = f'\n[Related source: {long_source} | until {FUTURE} | scope global]\n'
        with mock.patch.object(self.store, 'context_for', return_value=ctx):
            report = {}
            tight = companion.context(self.store, len(base) + len(label) + 40, 'synthetic', 'claude', QUERY,
                                      now=BEFORE, report=report)
        self.assertIn(f'[Related source: {T2} | until {FUTURE} | scope global]', tight)
        self.assertNotIn(TARGET, tight)
        self.assertNotIn('preference_override', json.dumps(report['related_records']))
        self.assertEqual(report['related_forget_ids'], ['k'])

    def test_t_not_fitting_keeps_p_in_render_and_opening(self):
        self.temporary(facts=LARGE_FACTS)
        ctx = self.strict(now=BEFORE, budget_chars=BIG)
        self.assertEqual(self.ids(ctx), ['t1'])
        roomy, delivered = runtime.render_context(ctx, BIG)
        self.assertEqual(self.ids(delivered), ['t1'])
        self.assertNotIn(TARGET, roomy)
        self.assertNotIn('preference_override', roomy)
        self.assertEqual(delivered.replaced['t1']['id'], 'k')
        text, delivered = runtime.render_context(delivered, SMALL)
        self.assertEqual(self.ids(delivered), ['k'])
        self.assertEqual([r['id'] for r in delivered.sources], ['k'])
        self.assertEqual(delivered.replaced, {})
        self.assertIn(TARGET, text)
        self.assertNotIn(T1, text)
        self.assertLessEqual(len(text), SMALL)

        self.note('Companion/Core.md', '# Kimlik\n\nSentetik yoldaş.')
        self.note('Companion/Kurallar.md', '# Kurallar\n\n- Sentetik kaynakları kullan.')
        self.assertIn(TARGET, self.opening(SMALL))
        report = {}
        companion.context(self.store, BIG, 'synthetic', 'claude', QUERY, now=BEFORE, report=report)
        self.assertEqual(report['related_forget_ids'], ['k'])
        with mock.patch.object(self.store, 'context_for', return_value={'records': []}):
            base = self.opening()
        label = f'\n[Related source: {T1} | until {FUTURE} | scope global]\n'
        # A small envelope has exactly 40 body characters after T's label.
        # Force the already-ranked T into the opening to exercise the label-level fallback.
        with mock.patch.object(self.store, 'context_for', return_value=ctx):
            tight = self.opening(len(base) + len(label) + 40)
        self.assertIn(TARGET, tight)
        self.assertNotIn(T1, tight)

    def test_inert_links(self):
        cases = [
            ('missing', {}, {}, 'p/missing.md', ['k', 't1']),
            ('note', {'kind': 'note'}, {}, TARGET, ['k', 't1']),
            ('timed', {'preference_until': FUTURE}, {}, TARGET, ['k', 't1']),
            ('scope', {}, {'project': 'Marti'}, TARGET, ['k', 't1']),
            ('private', {'visibility': 'private'}, {}, TARGET, ['t1']),
            ('case', {}, {}, 'p/K.md', ['k', 't1']),
        ]
        for name, permanent, temporary, target, expected in cases:
            with self.subTest(name=name):
                self.permanent(**permanent)
                self.temporary(target=target, **temporary)
                ctx = self.store.retrieve(QUERY, now=BEFORE)
                self.assertCountEqual(self.ids(ctx), expected)
                self.assertEqual(getattr(ctx, 'overrides', {}), {})
                text, _ = runtime.render_context(ctx, BIG)
                self.assertNotIn('preference_override', text)
                if name in ('missing', 'private', 'case'):
                    self.assertNotIn(target, text)

    def test_normalized_target_must_be_unique_and_not_superseded(self):
        nfc = 'p/şablon.md'
        nfd = unicodedata.normalize('NFD', nfc)
        timed_record = {'id': 't', 'source': T1, 'kind': 'preference', 'preference_until': FUTURE,
                        'preference_override': nfc, 'preference_scope': 'global'}
        permanent = {'id': 'k', 'source': nfd, 'kind': 'preference'}
        duplicate = dict(permanent, id='other', source=nfc, kind='note')
        self.assertEqual(runtime.override_links([timed_record], [permanent], None), {'t': 'k'})
        self.assertEqual(runtime.override_links([timed_record], [permanent, duplicate], None), {})
        self.assertEqual(runtime.override_links([timed_record], [permanent], None, frozenset({'k'})), {})

    def test_link_does_not_pull_t_into_query(self):
        self.temporary()
        for read in (self.store.retrieve, self.strict):
            with self.subTest(route=read.__name__):
                self.assertEqual(self.ids(read('mavi', now=BEFORE)), ['k'])

    def test_continuity_does_not_ignore_t(self):
        now = time.time()
        timed_now = datetime.fromtimestamp(now, timezone.utc)
        future = (timed_now + timedelta(days=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
        anchor = self.strict(now=timed_now)
        continuity.remember(self.store, 'claude', 'synthetic', QUERY, anchor, now=now)
        # Use the independently verified topic map: it loads only 'k', never the new T.
        self.temporary(preference_until=future)
        self.assertEqual([r['id'] for r in topic_records(self.store, {'k'})], ['k'])
        local = {'records': []}
        params = dict(budget_chars=BIG, now=now)
        args = (self.store, 'claude', 'synthetic', 'onu açıkla', local)
        self.assertEqual(continuity.resolve(*args, timed_now=timed_now, **params), (local, False))
        got, inherited = continuity.resolve(*args, timed_now=timed_now + timedelta(days=3), **params)
        self.assertTrue(inherited)
        self.assertEqual(self.ids(got), ['k'])

    def test_scores_and_widening_with_many_t(self):
        def record(ident, body, **meta):
            return dict(id=ident, source=f'p/{ident}.md', text=body, **meta)

        p = record('k', 'Marti tema mavi.')
        t1 = record('t1', 'Marti tema mor.', facts=LARGE_FACTS)
        t2 = record('t2', 'Marti tema turuncu.', kind='preference', preference_until=FUTURE,
                    preference_scope='global', facts={'example': 'x' * 500})
        other = record('other', 'Başka kısa bir açıklama.')
        records = [p, t1, other, t2]
        links = {'t1': 'k', 't2': 'k'}
        params = dict(budget_chars=SMALL, query={'t1': QUERY, 'other': QUERY, 't2': QUERY},
                      share='balanced', scores=[0.1, 8.0, 1.0, 1.5], overrides=links)
        packed = runtime.pack_context(records, **params)
        self.assertEqual(self.ids(packed), ['t2', 'other'])
        self.assertEqual(packed.scores, (1.5, 1.0))
        self.assertEqual(packed.share, 'balanced')
        self.assertEqual(packed.replaced, {'t2': p})
        broad = dict(t2, text=t2['text'] + ' Bir ek bölüm.')
        extension = dict(broad, text=broad['text'] + ' Bir ek açıklama.')
        widened = runtime.pack_widened(records, {'t2': broad}, extensions={'t2': [extension]}, **params)
        self.assertEqual(self.ids(widened), ['t2', 'other'])
        self.assertEqual(widened['records'][0]['text'], extension['text'])
        self.assertEqual(widened.sources[0], t2)
        self.assertEqual(widened.scores, (1.5, 1.0))
        self.assertEqual(widened.overrides, links)
        self.assertEqual(widened.replaced, {'t2': p})
        with mock.patch.object(runtime, '_dominant_top_score', wraps=runtime._dominant_top_score) as dominance:
            _, large = runtime.render_context(widened, SMALL)
            _, small = runtime.render_context(widened, 400)
        self.assertIn(mock.call(1.5, 1.0), dominance.call_args_list)
        self.assertEqual(self.ids(large), ['t2', 'other'])
        self.assertEqual(self.ids(small), ['k', 'other'])
        self.assertEqual(small.scores, (1.5, 1.0))

        dominant = runtime.pack_context(records, **dict(params, scores=[0.1, 8.0, 1.0, 3.0]))
        self.assertEqual(dominant.share, 'top')
        self.assertEqual(dominant.scores, (3.0, 1.0))
        fallback = runtime.pack_context(records, **dict(params, budget_chars=400))
        self.assertEqual(self.ids(fallback), ['k', 'other'])
        self.assertEqual(fallback.scores, (0.1, 1.0))
        snippets = dict(terms={'t1': {'mor'}, 't2': {'turuncu'}, 'other': {'başka'}})
        for listed in (
            runtime.pack_list_context(records, overrides=links, **snippets),
            runtime.pack_context(records, list_mode=True, overrides=links),
            runtime.pack_widened(records, {}, list_mode=True, overrides=links),
        ):
            self.assertEqual(self.ids(listed), ['t1', 'other'])
            self.assertEqual(listed.overrides, links)
            self.assertEqual(listed.replaced, {'t1': p})

    def test_auto_jev_keeps_local_fallback_when_reranking(self):
        query = 'Marti tema tavsiyesi'
        self.permanent(title='Permanent')
        self.temporary(title='Marti tema', facts=LARGE_FACTS)
        self.note('p/loose.md', 'Marti için başka bilgiler.', id='loose', title='Loose')
        local = self.strict(query, now=BEFORE, budget_chars=BIG)
        self.assertEqual(self.ids(local), ['t1'])
        def advise(_state, _query, cards, **kwargs):
            scores = {card['id']: float(card['title'] != 'Permanent') for card in cards}
            return dict(mode='on', degraded=False, scores=dict(scores, topical=1.0))

        mode = dict(valid=True, mode='on', features=['auto_context'])
        limits = dict(gate=0.5, keep=0.5, rescue=0.5, verified=True)
        with (
            mock.patch.object(jev.client, 'inspect_config', return_value=mode),
            mock.patch.object(jev, 'remote_gate', return_value=lambda record: True),
            mock.patch.object(jev.client, 'evaluate', side_effect=advise) as evaluate,
            mock.patch.object(jev, 'limits', return_value=limits),
        ):
            result = jev.auto_context(self.store, 'claude', query, local, now=BEFORE, budget_chars=BIG)
        evaluate.assert_called_once()
        self.assertIsNot(result, local)
        self.assertNotIn('k', self.ids(result))
        self.assertIn('loose', self.ids(result))
        self.assertEqual(result.overrides, {'t1': 'k'})
        self.assertEqual(result.replaced['t1']['id'], 'k')
        _, delivered = runtime.render_context(result, SMALL)
        self.assertIn('k', self.ids(delivered))
        self.assertNotIn('t1', self.ids(delivered))

    def test_manual_jev_retains_ranked_override_and_fallback(self):
        self.permanent(project='Demo')
        self.temporary(project='Demo', facts=LARGE_FACTS)
        mode = dict(valid=True, mode='on', features=['context'])
        advice = dict(mode='on', degraded=False, facet_scores={0: {'t1': 2.0}})
        with (
            mock.patch.object(timed, 'utc_now', return_value=BEFORE),
            mock.patch.object(jev.client, 'inspect_config', return_value=mode),
            mock.patch.object(jev, 'remote_gate', return_value=lambda record: True),
            mock.patch.object(jev, '_packaged', return_value=advice) as evaluate,
        ):
            result = jev.advise_context(self.store, QUERY, project='Demo', budget_chars=BIG)
        evaluate.assert_called_once()
        self.assertEqual(self.ids(result), ['t1'])
        self.assertEqual(result.overrides, {'t1': 'k'})
        self.assertEqual(result.replaced['t1']['id'], 'k')
        text, delivered = runtime.render_context(result, SMALL)
        self.assertEqual(self.ids(delivered), ['k'])
        self.assertNotIn('preference_override', text)

    def test_expired_t_returns_p_in_same_session_with_and_without_dedupe(self):
        for enabled in (False, True):
            with self.subTest(dedupe=enabled):
                session = f'synthetic-{enabled}'
                start = BEFORE + timedelta(seconds=3 * enabled)
                active = start + timedelta(seconds=1)
                expiry = start + timedelta(seconds=2)
                dedupe.save_settings(self.state, enabled)
                ledger = dedupe._session_file(self.state, 'claude', session)
                self.assertEqual(self.prompt(session, start), ['k'])
                if enabled:
                    self.assertIn('k', dedupe._read_ledger(ledger)[0])
                self.temporary(preference_until=expiry.strftime('%Y-%m-%dT%H:%M:%SZ'))
                self.assertEqual(self.prompt(session, active), ['t1'])
                if enabled:
                    self.assertEqual(set(dedupe._read_ledger(ledger)[0]), {'t1'})
                    self.assertEqual(self.prompt(session, active), [])
                self.assertEqual(self.prompt(session, expiry), ['k'])

    def test_opening_delivery_also_forgets_permanent_preference(self):
        self.note('Companion/Core.md', '# Kimlik\n\nSentetik yoldaş.')
        self.note('Companion/Kurallar.md', '# Kurallar\n\n- Sentetik kaynakları kullan.')
        dedupe.save_settings(self.state, True)
        session = 'synthetic-opening'
        self.assertEqual(self.prompt(session, BEFORE - timedelta(seconds=1)), ['k'])
        ledger = dedupe._session_file(self.state, 'claude', session)
        self.assertIn('k', dedupe._read_ledger(ledger)[0])
        self.temporary()
        with mock.patch.object(companion, 'relevant', return_value=True):
            opening = self.hook_text(session, BEFORE)
        self.assertIn(f'[Related source: {T1} | until {FUTURE} | scope global]', opening)
        self.assertNotIn(TARGET, opening)
        self.assertNotIn('k', dedupe._read_ledger(ledger)[0])
        self.assertEqual(self.prompt(session, AFTER), ['k'])

    def test_override_from_another_query_restores_target_in_same_session(self):
        self.note('Companion/Core.md', '# Kimlik\n\nSentetik yoldaş.')
        self.note('Companion/Kurallar.md', '# Kurallar\n\n- Sentetik kaynakları kullan.')
        self.temporary('t2', T2)
        ranked = self.strict('turuncu', now=BEFORE)
        self.assertEqual(self.ids(ranked), ['t2'])
        self.assertEqual(ranked.overrides, {'t2': 'k'})
        self.assertEqual(ranked.replaced, {})

        dedupe.save_settings(self.state, True)
        for opening in (False, True):
            with self.subTest(opening=opening):
                session = f'synthetic-cross-query-{opening}'
                ledger = dedupe._session_file(self.state, 'claude', session)
                self.assertEqual(self.prompt(session, BEFORE - timedelta(seconds=1), 'mavi'), ['k'])
                self.assertIn('k', dedupe._read_ledger(ledger)[0])
                if opening:
                    with mock.patch.object(companion, 'relevant', return_value=True):
                        text = self.hook_text(session, BEFORE, 'turuncu')
                    self.assertIn(f'[Related source: {T2} | until {FUTURE} | scope global]', text)
                    self.assertNotIn(TARGET, text)
                else:
                    self.assertEqual(self.prompt(session, BEFORE, 'turuncu'), ['t2'])
                active_ledger = dedupe._read_ledger(ledger)[0]
                self.assertEqual(self.prompt(session, AFTER, 'mavi'), ['k'])
                self.assertNotIn('k', active_ledger)

    def test_filtering_a_duplicate_keeps_scores_and_fallback(self):
        self.temporary(facts=LARGE_FACTS)
        self.note('p/seen.md', 'Marti tema için eski bir örnek.', id='seen')
        by_id = {r['id']: r for r in self.store.candidates(QUERY, now=BEFORE)}
        records = [by_id[i] for i in ('seen', 't1', 'k')]
        packed = runtime.pack_context(records, budget_chars=BIG, share='balanced',
                                      scores=[2.0, 3.0, 1.0], overrides={'t1': 'k'})
        dedupe.save_settings(self.state, True)
        dedupe.record_delivered(self.state, 'claude', 'synthetic', [by_id['seen']])
        kept, duplicates = dedupe.drop_delivered(self.state, 'claude', 'synthetic', packed)
        self.assertEqual([r['id'] for r in duplicates], ['seen'])
        self.assertEqual(kept.scores, (3.0,))
        self.assertEqual(kept.share, 'balanced')
        self.assertEqual(kept.overrides, {'t1': 'k'})
        _, delivered = runtime.render_context(kept, SMALL)
        self.assertEqual(self.ids(delivered), ['k'])
        self.assertEqual(delivered.scores, (3.0,))

    def test_failed_forget_write_lets_permanent_preference_be_new_again(self):
        record, = self.store.retrieve(QUERY, now=BEFORE)['records']
        dedupe.save_settings(self.state, True)
        session = 'synthetic'
        dedupe.record_delivered(self.state, 'claude', session, [record])
        self.assertEqual(dedupe.filter_novel(self.state, 'claude', session, [record]), ([], [record]))
        with mock.patch.object(dedupe.os, 'replace', side_effect=OSError):
            dedupe.record_delivered(self.state, 'claude', session, [], forget_ids=['k'])
        self.assertEqual(dedupe.filter_novel(self.state, 'claude', session, [record]), ([record], []))

    def prompt(self, session, now, query=QUERY):
        text = self.hook_text(session, now, query)
        if not text:
            return []
        envelope, _ = json.JSONDecoder().raw_decode(text[text.index('{'):])
        return self.ids(envelope)

    def hook_text(self, session, now, query=QUERY):
        payload = json.dumps(dict(hook_event_name='UserPromptSubmit', session_id=session,
                                  cwd=str(self.vault), prompt=query))
        argv = ['hook', '--vault', str(self.vault), '--state', str(self.state), '--harness', 'claude']
        with (
            mock.patch.dict('os.environ', {'BEYIN_V3_NO_SPAWN': '1'}),
            mock.patch('sys.argv', argv),
            mock.patch('sys.stdin', io.StringIO(payload)),
            mock.patch.object(hook, 'time', mock.Mock(wraps=time, **{'time.return_value': now.timestamp()})),
            redirect_stdout(io.StringIO()) as output,
        ):
            hook.main()
        text = json.loads(output.getvalue()).get('hookSpecificOutput', {}).get('additionalContext', '')
        self.assertNotIn('preference_override', text)
        return text

    def test_same_routes_same_choice(self):
        self.temporary()
        self.temporary('t2', T2)
        for route in (
            self.store.retrieve,
            self.strict,
            lambda query, **kw: self.store.retrieve(query, list_mode=True, **kw),
        ):
            with self.subTest(route=route.__name__):
                self.assertEqual(self.ids(route(QUERY, now=BEFORE)), ['t1'])
