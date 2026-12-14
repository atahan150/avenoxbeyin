"""Old recording paths in selective, damaged and explicitly disabled installations."""
import hashlib
import json
from unittest.mock import patch

from v3_package_helpers import install, run_python
from v3_selection_helpers import SelectionCase


CLIENTS = ('claude', 'codex', 'antigravity')
SENTENCE = 'Synthetic ceramic spindle with a scalloped collar'
UNSAVED = 'Synthetic maple control with a recessed dial'


class SelectionLegacyTest(SelectionCase):
    def setUp(self):
        super().setUp()
        import beyin_v3_chat_backfill as backfill
        import beyin_v3_chat_trace as trace
        import beyin_v3_corrections as corrections
        import beyin_v3_hook as hook
        import beyin_v3_learning as learning
        import beyin_v3_observations as observations
        import beyin_v3_usage as usage
        from beyin_v3_sync import SyncEngine

        self.backfill, self.trace, self.corrections = backfill, trace, corrections
        self.hook, self.learning, self.observations, self.usage = hook, learning, observations, usage
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.env['BEYIN_V3_RECEIPT_REMINDER'] = 'context'
        installed = install(self.vault, self.state, self.env)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.cli = self.vault / 'beyin.py'
        self.runtime_hook = self.vault / '.claude/scripts/beyin_v3_hook.py'
        self.engine = SyncEngine(self.vault, self.state)

    def change_mode(self, mode):
        view = self.selection.set_mode(self.ctx, self.selection.inspect_state(self.ctx), mode)
        self.assertEqual(view.get('mode'), mode)

    def status(self, args, payload=None):
        result = run_python(self.cli, ['--json', *args],
                            self.vault, self.env, payload)
        return result.returncode, json.loads(result.stdout)

    def event(self, event, raw, **fields):
        return dict(hook_event_name=event, session_id=raw, cwd=str(self.vault), **fields)

    def session(self, harness):
        return hashlib.sha256(f'{harness}-fixture'.encode()).hexdigest()[:24]

    def ledgers(self):
        return {file: (self.state / file).read_bytes()
                for file in (self.learning.LEARNING_STATE_FILE, self.observations.LEDGER)
                if (self.state / file).exists()}

    def seed_history(self):
        session = self.session('claude')
        row = self.observations.add(self.vault, self.state, session, 'correction', SENTENCE, 'Synthetic quote')
        self.learning.stage_candidate(self.state, session, SENTENCE, vault=self.vault)
        return row['id']

    def test_original_three_leaks(self):
        self.change_mode('on')
        for harness in CLIENTS:
            with self.subTest(harness=harness):
                short = self.session(harness)
                raw_digest = hashlib.sha256(f'{harness}-fixture'.encode()).hexdigest()
                marker = self.state / 'receipt-reminders' / (raw_digest + '.optout')
                marker.parent.mkdir(exist_ok=True)
                marker.touch()
                observation = self.observations.add(self.vault, self.state, short, 'correction', UNSAVED, 'Synthetic quote')
                candidate = self.learning.stage_candidate(self.state, short, UNSAVED)
                code, _ = self.status(['note-create'], {'source': f'knowledge/{harness}.md',
                                                         'text': UNSAVED, 'metadata': {'kind': 'preference'}})
                accepted = [int(observation.get('status') == 'added'), int('candidate' in candidate), int(code == 0)]
                self.assertEqual(accepted, [0, 0, 0])
        self.assertEqual(self.ledgers(), {})

    def test_hidden_copies(self):
        self.trace.configure(self.state, True)
        self.seed_history()
        self.corrections.record_prompt(self.vault, self.state, 'claude',
                                       self.event('UserPromptSubmit', 'old-fixture', prompt='Hayır, örnek cümle.'))
        self.assertIn('possible user correction', self.corrections.session_notice(self.vault, self.state))
        before = self.ledgers()
        old_event = self.hook.enqueue_event(self.vault, self.state,
                                           self.event('PostToolUse', 'old-fixture', event_id='old-fixture'),
                                           'claude', grant_origin={'project': SENTENCE, 'project_id': 'old-project'})
        old_path = self.state / 'hook-queue' / (old_event + '.json')
        queued_before = old_path.read_bytes()
        client_log = self.root / 'home' / 'client-transcript.jsonl'
        client_log.write_text(SENTENCE, encoding='utf-8')
        self.change_mode('on')
        for mode in ('on', 'config_error'):
            with self.subTest(mode=mode):
                if mode == 'config_error':
                    (self.state / 'selective/config.json').write_text('{}', encoding='utf-8')
                short = self.session('claude')
                expected_reason = 'invalid_request' if mode == 'on' else 'config_error'
                self.assertEqual(self.learning.resolve_candidates(self.state, session=short), 0)
                row = self.observations.list_items(self.vault, self.state)[0]
                for decision, args in (('reject', {'reason': UNSAVED}), ('approve', {'confirm': row['confirm']})):
                    result = self.observations.decide(self.engine, row['id'], decision, **args)
                    self.assertEqual(result.get('reason'), expected_reason)
                with patch.object(self.trace, '_lock', side_effect=AssertionError('trace lock opened')):
                    result = self.trace.write(self.vault, self.state, 'claude', short, UNSAVED)
                self.assertEqual(result.get('reason'), expected_reason)
                with patch.object(self.backfill, '_locate', side_effect=AssertionError('transcript was inspected')):
                    result = self.backfill.write(self.vault, self.state, 'c' * 24, UNSAVED)
                self.assertEqual(result.get('reason'), expected_reason)
                event = self.event('UserPromptSubmit', 'fresh-fixture', event_id='new-' + mode,
                                   prompt=UNSAVED, tool_input={'title': UNSAVED})
                event['cwd'] = str(self.root / UNSAVED)
                key = self.hook.enqueue_event(self.vault, self.state, event, 'claude',
                                              grant_origin={'project': UNSAVED, 'project_id': UNSAVED})
                queued = self.state / self.hook.LIFECYCLE_QUEUE / (key + '.json')
                self.assertEqual(set(json.loads(queued.read_bytes())), {'at', 'event', 'harness', 'session'})
                self.assertNotIn(UNSAVED.encode(), queued.read_bytes())
                exc = type(UNSAVED, (ValueError,), {})(UNSAVED)
                exc.beyin_settings_file = UNSAVED
                self.hook.record_error(self.state, exc)
                self.assertNotIn(UNSAVED.encode(), (self.state / 'hook-error.json').read_bytes())
                self.usage.record_injected(self.state, [{'id': 'fixture-note', 'source': UNSAVED + '.md'}],
                                           session=short, turn='fixture-turn')
                self.assertFalse((self.state / self.usage.DATABASE).exists())
                self.assertGreaterEqual(self.hook.drain_queue(self.vault, self.state)['processed'], 1)
                self.assertFalse(queued.exists())
                self.assertEqual(self.hook.enqueue_event(self.vault, self.state, event, 'claude'), key)
                self.assertFalse(queued.exists())
                self.assertEqual(old_path.read_bytes(), queued_before)
                opened = run_python(self.runtime_hook, ['--vault', self.vault, '--state', self.state, '--harness', 'claude'],
                                    self.vault, self.env, self.event('SessionStart', 'fresh-fixture', source='startup'))
                self.assertEqual(opened.returncode, 0, opened.stderr)
                new_warnings = sum(text.encode() in opened.stdout for text in ('possible user correction', 'learning candidates',
                                                                       'Unlinked lesson', 'chat-trace write'))
                self.assertEqual(new_warnings, 0)
                self.assertEqual(self.ledgers(), before)
                self.assertFalse((self.vault / 'knowledge/conversations').exists())
                self.assertEqual(client_log.read_text(encoding='utf-8'), SENTENCE)
                for root in (self.state, self.vault):
                    for path in root.rglob('*'):
                        if path.is_file():
                            self.assertNotIn(UNSAVED.encode(), path.read_bytes(), path.relative_to(root))

    def test_mode_change_during_drain_preserves_pending_event(self):
        import beyin_v3_skills as skills

        payload = self.event('PostToolUse', 'fixture', event_id='mode-switch')
        key = self.hook.enqueue_event(self.vault, self.state, payload, 'claude',
                                      grant_origin={'project': SENTENCE, 'project_id': 'legacy-project'})
        pending = self.state / 'hook-queue' / (key + '.json')
        before = pending.read_bytes()

        def activate_selection(_vault, _state):
            self.change_mode('on')
            return {}

        with patch.object(skills, 'sync_skills', side_effect=activate_selection):
            self.assertEqual(self.hook.drain_queue(self.vault, self.state)['processed'], 0)
        self.assertEqual(pending.read_bytes(), before)
        self.assertFalse((self.state / 'hook-done' / pending.name).exists())

    def test_pending_lifecycle_rechecks_opt_out(self):
        from beyin_v3_selection_session import event_access, event_opt_out, observe

        self.change_mode('on')
        for raw in ('blocked-fixture', 'allowed-fixture'):
            start = self.event('SessionStart', raw, source='startup')
            self.assertTrue(observe(self.ctx, 'claude', 'SessionStart', start)['can_write'])
            event = self.event('UserPromptSubmit', raw, event_id=raw, prompt=UNSAVED)
            self.hook.enqueue_event(self.vault, self.state, event, 'claude')
        tag = self.event('UserPromptSubmit', 'blocked-fixture', prompt='[kaydetme]')
        self.assertEqual(event_opt_out(self.ctx, 'claude', 'UserPromptSubmit', tag)['status'], 'written')
        self.assertEqual(event_access(self.ctx, 'claude', tag), 'blocked')
        self.assertEqual(self.hook.drain_queue(self.vault, self.state)['processed'], 2)
        with self.engine.store._connect() as db:
            sessions = db.execute('SELECT session FROM receipt_checkpoints').fetchall()
        allowed = hashlib.sha256(b'allowed-fixture').hexdigest()[:24]
        self.assertEqual(sessions, [(allowed,)])

    def test_old_readonly(self):
        self.seed_history()
        before = self.ledgers()
        self.change_mode('on')
        for mode in ('on', 'config_error'):
            with self.subTest(mode=mode):
                if mode == 'config_error':
                    (self.state / 'selective/config.json').write_text('{}', encoding='utf-8')
                for command, key in ((['observation', 'list', '--all'], 'observations'),
                                     (['learn', '--list', '--all'], 'candidates')):
                    code, result = self.status(command)
                    self.assertEqual(code, 0, (command, result))
                    self.assertIn(SENTENCE, json.dumps(result[key]))
                self.assertEqual(self.ledgers(), before)

    def test_package_commands_stay_open(self):
        # The owner must be able to update, return to the old package and finish an
        # interrupted transaction in every mode. No package content is an agent write.
        self.change_mode('on')
        for mode in ('on', 'config_error'):
            with self.subTest(mode=mode):
                if mode == 'config_error':
                    (self.state / 'selective/config.json').write_text('{}', encoding='utf-8')
                for command in (['recover'], ['update', '--plan', '--package', str(self.root / 'missing.zip')]):
                    result = run_python(self.cli, ['--json', *command], self.vault, self.env)
                    output = result.stdout + result.stderr
                    for reason in (b'invalid_request', b'config_error'):
                        self.assertNotIn(reason, output, command)
        # A rollback right after installation removes that installation: run it last.
        result = run_python(self.cli, ['--json', 'rollback'], self.vault, self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'uninstalled')

    def test_state_only_uses_the_bound_vault(self):
        self.change_mode('on')
        directory = self.state / 'selective'
        moved = self.state / 'displaced-selective'
        directory.rename(moved)
        self.assertFalse(self.selection.legacy_allowed(None, self.state))
        moved.rename(directory)
        (self.state / 'memory.sqlite3').rename(self.state / 'displaced-index.sqlite3')
        self.assertFalse(self.selection.legacy_allowed(None, self.state))
        self.assertEqual(self.learning.stage_candidate(self.state, 'fixture', UNSAVED)['reason'], 'config_error')
        self.assertEqual(self.ledgers(), {})

    def test_legacy_parity(self):
        self.trace.configure(self.state, True)
        self.seed_history()
        self.assertEqual(self.learning.resolve_candidates(self.state, session=self.session('claude')), 1)
        self.assertEqual(self.trace.write(self.vault, self.state, 'claude', self.session('claude'), SENTENCE)['status'],
                         'written')
        self.change_mode('on')
        self.change_mode('off')
        self.assertIn('candidate', self.learning.stage_candidate(self.state, self.session('codex'), SENTENCE))
        other = self.observations.add(self.vault, self.state, self.session('codex'), 'reaction', SENTENCE, 'Synthetic quote')
        self.assertEqual(other['status'], 'added')
        self.assertEqual(self.learning.resolve_candidates(self.state, session=self.session('codex')), 1)
        self.assertEqual(self.trace.write(self.vault, self.state, 'codex', self.session('codex'),
                                          SENTENCE + ' twice')['status'], 'written')
