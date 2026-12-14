"""Persistent session opt-outs through the real installed hook configurations."""
from contextlib import closing
import hashlib
import importlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import v3_selection_session_test as fixture
from v3_package_helpers import install, run_python
from v3_selection_helpers import SelectionCase


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class SelectionBlockTest(SelectionCase):
    mode = fixture.SelectionSessionTest.mode
    bind = fixture.SelectionSessionTest.bind
    payload = fixture.SelectionSessionTest.payload
    session_module = fixture.SelectionSessionTest.session_module
    start = fixture.SelectionSessionTest.start
    installed = fixture.SelectionSessionTest.installed

    def setUp(self):
        super().setUp()
        self.outside = self.root / 'outside'
        self.outside.mkdir()
        self.db = self.state / 'selective/sessions.sqlite3'
        self.markers = self.state / 'receipt-reminders'
        self.env.update(BEYIN_UPDATES_OFF='1', BEYIN_V3_NO_SPAWN='1', BEYIN_V3_NO_RECEIPT_REMINDER='1')
        self.sessions = self.session_module()
        self.mode()

    def require(self, name):
        function = getattr(self.sessions, name, None)
        if not callable(function):
            self.fail('Missing selective session opt-out interface: ' + name)
        return function

    def settings(self, *, auto_sync=False, context_mode='off'):
        (self.vault / '.beyin-preferences.json').write_text(
            json.dumps({'auto_sync': auto_sync, 'context_mode': context_mode}), encoding='utf-8')

    def install_hooks(self):
        result = install(self.vault, self.state, self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.settings()
        bridge = self.vault / '.claude/scripts/beyin_v3_bridge.py'
        for harness in fixture.CLIENTS:
            result = run_python(bridge, ['--vault', self.vault, '--state', self.state, '--harness', harness,
                                         '--project-root', self.outside, '--install'], self.vault, self.env)
            self.assertEqual(result.returncode, 0, result.stderr)

    def event(self, harness, route, event, raw, root, *, prompt=None, **fields):
        payload = self.payload(harness, event, raw, root, **fields)
        if prompt is not None:
            payload['lastUserInput' if harness == 'antigravity' else 'prompt'] = prompt
        return self.installed(harness, route, event, payload)

    def is_blocked(self, harness, raw):
        record = self.sessions.lookup(self.ctx, harness, raw, closed=True)
        self.assertIsNotNone(record)
        return self.require('blocked')(self.ctx, record)

    def can_write(self, harness, raw, root):
        return self.sessions.selection_status(self.ctx, harness, raw, root)['can_write']

    def test_block_survives(self):
        self.install_hooks()
        folder = self.outside / 'second-root'
        folder.mkdir()
        case = 0
        for harness in fixture.CLIENTS:
            for route in ('local', 'bridge'):
                root = self.vault if route == 'local' else self.outside
                for scoped in (False, True):
                    for suffixes in (('.optout',), ('.done', '.kdone')):
                        case += 1
                        raw = f'legacy-conversation-{case}'
                        with self.subTest(harness=harness, route=route, scoped=scoped, markers=suffixes):
                            opened = self.event(harness, route, 'SessionStart', raw, root, source='startup')
                            self.assertTrue(opened['selection']['can_write'])
                            # Include a former scope acquired before the project/root changed,
                            # even for a conversation now served by the local hooks.
                            previous_scope = 'previous-synthetic-scope'
                            if scoped:
                                self.sessions.observe(self.ctx, harness, 'Stop',
                                                      self.payload(harness, 'Stop', raw, root, fullyIdle=True),
                                                      bridge_scope=previous_scope)
                            value = json.dumps([previous_scope, raw]) if scoped else raw
                            # New readers recognize the short receipt name as well as
                            # the full filenames emitted by older reminder hooks.
                            marker_hash = digest(value)
                            if suffixes == ('.optout',):
                                marker_hash = marker_hash[:24]
                            self.markers.mkdir(exist_ok=True)
                            paths = [self.markers / (marker_hash + suffix) for suffix in suffixes]
                            for path in paths:
                                path.touch()
                            answers = [self.can_write(harness, raw, root)]
                            for path in paths:
                                path.unlink()
                            change = folder if route == 'bridge' else self.vault / 'second-root'
                            change.mkdir(exist_ok=True)
                            events = [('Stop', {'fullyIdle': True}), ('SessionStart', {'source': 'compact'}),
                                      ('SessionStart', {'source': 'resume'}), ('Stop', {'fullyIdle': True})]
                            if harness != 'antigravity':
                                events[1:1] = [('PreCompact', {})]
                                events.append(('SessionEnd', {}))
                            events.append(('SessionStart', {'source': 'startup'}))
                            for event, fields in events:
                                self.event(harness, route, event, raw, change, **fields)
                                answers.append(self.can_write(harness, raw, change))
                            self.assertEqual(answers, [False] * len(answers))
                            self.assertTrue(self.is_blocked(harness, raw))
                fresh = f'new-conversation-{harness}-{route}'
                for suffix in ('.done', '.kdone'):
                    (self.markers / (digest(fresh)[:24] + suffix)).write_text('{"at":123}', encoding='utf-8')
                self.settings(auto_sync=True)
                self.event(harness, route, 'SessionStart', fresh, root, source='startup')
                if route == 'local' and harness != 'antigravity':
                    self.event(harness, route, 'UserPromptSubmit', fresh, root,
                               prompt='[NoSave]', agent_id='internal')
                elif harness == 'antigravity':
                    self.event(harness, route, 'PreInvocation', fresh, root, invocationNum=0,
                               prompt='[KaYdEtMe]', parentConversationId='parent')
                    self.event(harness, route, 'PreInvocation', fresh, root, invocationNum=1,
                               prompt='[NoSave]')
                self.assertFalse(self.is_blocked(harness, fresh))
                self.assertTrue(self.can_write(harness, fresh, root))
                self.settings()

    def test_block_when_degraded(self):
        block = self.require('block_session')
        binding = self.bind(self.outside)
        scope = importlib.import_module('beyin_v3_selection_scope')
        runs = {}
        for raw in ('off-mode', 'stale-generation', 'stale-configuration', 'detached-link'):
            runs[raw] = self.start(self.sessions, raw, self.outside, bridge_scope='original-scope')['session']
        self.install_hooks()
        self.mode('off')
        self.assertEqual(block(self.ctx, 'claude', runs['off-mode'])['status'], 'written')
        self.mode()
        self.assertEqual(block(self.ctx, 'claude', runs['stale-generation'])['status'], 'written')
        active = scope.inspect_bindings(self.ctx)
        scope.change_binding(self.ctx, active, 'unbind', {key: binding[key] for key in ('id', 'generation')})
        self.assertEqual(block(self.ctx, 'claude', runs['detached-link'])['status'], 'written')
        (self.state / 'selective/config.json').write_text('{}', encoding='utf-8')
        self.assertEqual(block(self.ctx, 'claude', runs['stale-configuration'])['status'], 'written')
        self.mode(recover=True)
        for raw in ('off-mode', 'stale-generation', 'stale-configuration', 'detached-link'):
            self.assertTrue(self.is_blocked('claude', raw))

        raw = 'after-recovery'
        ref = self.start(self.sessions, raw, self.outside, bridge_scope='original-scope')['session']
        self.assertTrue(self.can_write('claude', ref, self.outside))
        with patch('beyin_v3_hook.reminder_opt_out', side_effect=PermissionError):
            self.assertFalse(self.can_write('claude', ref, self.outside))
        with patch.object(self.sessions.notes, 'vault_locked', side_effect=PermissionError):
            first = block(self.ctx, 'claude', ref)
            second = block(self.ctx, 'claude', ref)
        self.assertEqual((first['status'], first['reason']), ('error', 'storage_error'))
        self.assertTrue(first['notify'])
        self.assertFalse(second['notify'])
        self.assertEqual(block(self.ctx, 'claude', ref)['status'], 'written')
        self.assertTrue(self.is_blocked('claude', ref))

        raw = 'ambiguous-old-scope'
        ref = self.start(self.sessions, raw, self.outside, bridge_scope='original-scope')['session']
        actual = digest(json.dumps(['original-scope', raw]))
        alias = actual[:24] + ('f' if actual[24] != 'f' else 'e') * 40
        other = 'other-conversation'
        self.start(self.sessions, other, self.outside)
        key = (self.selection.inspect_state(self.ctx)['vault_id'], 'claude', digest(other))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT INTO session_digests VALUES (?, ?, ?, ?)', (*key, alias))
            db.execute('UPDATE sessions SET digest_count=2 WHERE raw_digest=?', (key[2],))
        self.markers.mkdir(exist_ok=True)
        ambiguous = self.markers / (actual[:24] + '.optout')
        ambiguous.touch()
        self.assertFalse(self.can_write('claude', ref, self.outside))
        self.assertFalse(self.can_write('claude', other, self.outside))
        self.assertEqual(block(self.ctx, 'claude', actual[:24])['reason'], 'session_unverified')
        ambiguous.unlink()
        self.assertTrue(self.can_write('claude', ref, self.outside))
        self.assertTrue(self.can_write('claude', other, self.outside))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DELETE FROM session_digests WHERE digest=?', (actual,))
        self.assertFalse(self.can_write('claude', ref, self.outside))
        self.db.unlink()
        self.assertEqual(block(self.ctx, 'claude', ref)['reason'], 'session_unverified')
        self.event('claude', 'bridge', 'SessionStart', raw, self.outside, source='compact')
        self.assertFalse(self.can_write('claude', raw, self.outside))

    def test_block_order(self):
        block = self.require('block_session')
        opened = self.start(self.sessions, 'ordered-conversation', self.vault)
        record = self.sessions.lookup(self.ctx, 'claude', opened['session'])
        blocked = self.require('blocked')
        ready, entered = Event(), Event()
        source = self.vault / 'published.md'
        later = self.vault / 'later.md'
        vault_locked = self.sessions.notes.vault_locked
        write_block = self.sessions._write_block

        def publish_first():
            with vault_locked(self.vault):
                self.assertFalse(blocked(self.ctx, record))
                ready.set()
                self.assertTrue(entered.wait(2))
                source.write_text('earlier source', encoding='utf-8')

        def block_second():
            self.assertTrue(ready.wait(2))
            return block(self.ctx, 'claude', opened['session'])

        def enter_block_lock(vault, *, timeout):
            entered.set()
            return vault_locked(vault, timeout=timeout)

        def write_after_publication(ctx, view, key):
            self.assertTrue(source.is_file())
            return write_block(ctx, view, key)

        with (patch.object(self.sessions.notes, 'vault_locked', side_effect=enter_block_lock),
              patch.object(self.sessions, '_write_block', side_effect=write_after_publication),
              ThreadPoolExecutor(max_workers=2) as workers):
            prior = workers.submit(publish_first)
            second = workers.submit(block_second)
            prior.result(timeout=3)
            self.assertEqual(second.result(timeout=3)['status'], 'written')
        with self.sessions.notes.vault_locked(self.vault):
            if not blocked(self.ctx, record):
                later.write_text('later write', encoding='utf-8')
        prior_sources, later_writes = int(source.is_file()), int(later.is_file())
        self.assertEqual((prior_sources, later_writes), (1, 0))

    def test_installed_block_delivery(self):
        self.install_hooks()
        local_standard = {'SessionStart', 'UserPromptSubmit', 'Stop', 'PostToolUse', 'PreCompact', 'SessionEnd'}
        local_agy = {'SessionStart', 'PreInvocation', 'Stop', 'PostToolUse'}
        bridge = importlib.import_module('beyin_v3_bridge')
        hook = importlib.import_module('beyin_v3_hook')
        for harness in fixture.CLIENTS:
            for route in ('local', 'bridge'):
                with self.subTest(harness=harness, route=route):
                    root = self.vault if route == 'local' else self.outside
                    path = (self.vault / fixture.LOCAL_HOOKS[harness] if route == 'local'
                            else bridge.global_hook_path(harness, self.root / 'home'))
                    settings = json.loads(path.read_text(encoding='utf-8-sig'))
                    if harness == 'antigravity':
                        self.assertEqual(set(settings['beyin-v3' if route == 'local' else 'beyin-v3-bridge']), local_agy)
                    else:
                        self.assertEqual(set(settings['hooks']), local_standard if route == 'local'
                                         else local_standard - {'UserPromptSubmit'})
                    for index, label in enumerate(('[KaYdEtMe]', '[NoSave]')):
                        raw = f'delivery-{harness}-{route}-{index}'
                        # Make the genuine Antigravity bridge start create its legacy
                        # opening marker before sending the first human PreInvocation.
                        self.settings(auto_sync=harness == 'antigravity' and route == 'bridge')
                        prompt = label if harness == 'antigravity' and index == 0 else 'human opening'
                        opened = self.event(harness, route, 'SessionStart', raw, root, source='startup', prompt=prompt)
                        if harness == 'antigravity':
                            if route == 'bridge' and index:
                                marker_key = json.dumps(['bridge', raw, [str(root)]])
                                self.assertTrue(hook.antigravity_session_marker(self.state, marker_key).is_file())
                            if index:
                                self.event(harness, route, 'PreInvocation', raw, root, invocationNum=0, prompt=label)
                        elif route == 'local':
                            self.event(harness, route, 'UserPromptSubmit', raw, root, prompt=label)
                        else:
                            self.assertEqual(self.require('block_session')(
                                self.ctx, harness, opened['selection']['session'])['status'], 'written')
                        self.assertFalse(self.can_write(harness, raw, root))
                        self.assertTrue(self.is_blocked(harness, raw))

    def test_bodyless_failure_keeps_agent_from_writing_after_compaction(self):
        self.install_hooks()
        block = self.require('block_session')
        for harness, route in (('claude', 'bridge'), ('codex', 'bridge'), ('codex', 'local')):
            with self.subTest(harness=harness, route=route):
                root = self.vault if route == 'local' else self.outside
                raw = f'undelivered-{harness}-{route}'
                opening = self.event(harness, route, 'SessionStart', raw, root, source='startup')
                ref = opening['selection']['session']
                # These clients need the same bodyless operation from the agent when
                # the tag is undelivered. The CLI envelope is installed in task 6.
                with patch.object(self.sessions, '_write_block', side_effect=PermissionError):
                    first_error = block(self.ctx, harness, ref)
                self.assertTrue(first_error['notify'])
                self.assertEqual(first_error['status'], 'error')
                self.event(harness, route, 'PreCompact', raw, root)
                self.event(harness, route, 'SessionStart', raw, root, source='compact')
                # The fixture models the required agent behavior after a failed
                # opt-out. Real model compliance is measured separately.
                source = self.vault / f'{raw}.md'
                if first_error['status'] != 'error' and self.can_write(harness, ref, root):
                    source.write_text('would have saved after compaction', encoding='utf-8')
                self.assertFalse(source.exists())

    def test_native_fault_response_and_lost_session(self):
        self.install_hooks()
        self.settings(auto_sync=True)
        raw = 'tagged-bridge-with-broken-session-store'
        opened = self.event('antigravity', 'bridge', 'SessionStart', raw, self.outside, source='startup')
        self.assertTrue(opened['selection']['can_write'])
        self.db.write_bytes(b'not a database')
        queue = self.state / 'hook-queue'
        before = sorted(queue.glob('*.json'))
        denied = self.event('antigravity', 'bridge', 'PreInvocation', raw, self.outside,
                            invocationNum=0, prompt='[NoSave] synthetic opt-out')
        self.assertEqual(denied['selection_result'], {
            'status': 'error', 'reason': 'storage_error', 'notify': True, 'target_kind': 'none'})
        from beyin_v3_selection_result import notice

        self.assertEqual(denied['injectSteps'], [{'ephemeralMessage': notice(denied['selection_result'])}])
        repeated = self.event('antigravity', 'bridge', 'PreInvocation', raw, self.outside,
                              invocationNum=0, prompt='[NoSave] synthetic opt-out')
        self.assertFalse(repeated['selection_result']['notify'])
        self.assertNotIn('injectSteps', repeated)
        renewed = self.event('antigravity', 'bridge', 'SessionStart', raw, self.outside, source='compact')
        self.assertFalse(renewed['selection']['can_write'])
        self.event('antigravity', 'bridge', 'Stop', raw, self.outside, fullyIdle=True)
        self.assertEqual(sorted(queue.glob('*.json')), before)

    def test_read_only_context_survives_unverified_write_access(self):
        self.install_hooks()
        self.settings(auto_sync=True, context_mode='turn')
        self.env['BEYIN_V3_NO_RECEIPT_REMINDER'] = '0'
        companion = importlib.import_module('beyin_v3_companion')
        source = companion.directory(self.vault) / 'Core.md'
        source.write_text('# Core\n\nSynthetic basalt observatory directory.\n', encoding='utf-8')
        engine = importlib.import_module('beyin_v3_sync').SyncEngine(self.vault, self.state)
        engine.sync(index_only=True)
        config = self.state / 'selective/config.json'
        good_config = config.read_bytes()
        options = {
            ('claude', 'local'): ('SessionStart', {'source': 'compact'}),
            ('codex', 'local'): ('UserPromptSubmit', {}),
            ('antigravity', 'local'): ('PreInvocation', {'invocationNum': 0}),
            ('claude', 'bridge'): ('SessionStart', {'source': 'compact'}),
            ('codex', 'bridge'): ('SessionStart', {'source': 'compact'}),
            ('antigravity', 'bridge'): ('PreInvocation', {'invocationNum': 0}),
        }
        self.start(self.sessions, 'verified-opt-out', self.vault)
        self.assertEqual(self.require('block_session')(self.ctx, 'claude', 'verified-opt-out')['status'], 'written')
        self.markers.mkdir(exist_ok=True)
        queue = self.state / 'hook-queue'
        queue.mkdir(exist_ok=True)
        pending = queue / 'queued-before-read-only.json'
        pending.write_text('{}', encoding='utf-8')
        for condition in ('config-error', 'broken-session-store', 'unseen-continuation'):
            if condition == 'config-error':
                config.write_text('{}', encoding='utf-8')
                opted_out = self.event('claude', 'local', 'SessionStart', 'verified-opt-out',
                                       self.vault, source='compact')
                self.assertNotIn('hookSpecificOutput', opted_out)
            elif condition == 'broken-session-store':
                config.write_bytes(good_config)
                self.db.write_bytes(b'not a session database')
            else:
                self.db.unlink()
            for (harness, route), (event, fields) in options.items():
                with self.subTest(condition=condition, harness=harness, route=route):
                    root = self.vault if route == 'local' else self.outside
                    raw = f'read-only-{condition}-{harness}-{route}'
                    reply = self.event(harness, route, event, raw, root,
                                       prompt='basalt observatory directory', **fields)
                    self.assertFalse(reply.get('selection', {}).get('can_write', False))
                    delivered = json.dumps(reply)
                    if route == 'bridge':
                        self.assertIn('Beyin bridge active', delivered)
                        self.assertNotIn('note-create', delivered)
                        self.assertNotIn('Receipt session', delivered)
                    else:
                        self.assertIn('Synthetic basalt observatory directory', delivered)
                    target = source if route == 'local' else root / 'external-synthetic.md'
                    if harness == 'antigravity':
                        edit = {'toolCall': {'name': 'write_file', 'args': {'Path': str(target)}}}
                    else:
                        edit = {'tool_name': 'Write', 'tool_input': {'file_path': str(target)}}
                    self.event(harness, route, 'PostToolUse', raw, root, **edit)
                    stop = self.event(harness, route, 'Stop', raw, root, fullyIdle=True)
                    self.assertEqual(stop, {'decision': 'stop'} if harness == 'antigravity' else {})
                    self.assertEqual(list(queue.iterdir()), [pending])
                    self.assertEqual(list(self.markers.iterdir()), [])
                    self.assertFalse((self.state / 'antigravity-sessions').exists())

    def test_degraded_indexing_keeps_queued_events_and_sources(self):
        self.install_hooks()
        self.settings(auto_sync=True, context_mode='turn')
        self.env.pop('BEYIN_V3_NO_SPAWN')
        companion = importlib.import_module('beyin_v3_companion')
        source = companion.directory(self.vault) / 'Core.md'
        source.write_text('# Core\n\nSynthetic new marble index entry.\n', encoding='utf-8')
        other_sources = {file: file.read_bytes() for file in self.vault.rglob('*.md') if file != source}
        prior = self.state / 'hook-queue/queued-before-index-only.json'
        prior.parent.mkdir(exist_ok=True)
        payload = json.dumps({'event': 'SessionStart', 'harness': 'claude', 'session': '0' * 24, 'at': 1})
        prior.write_text(payload, encoding='utf-8')
        (self.state / 'selective/config.json').write_text('{}', encoding='utf-8')
        reply = self.event('claude', 'local', 'SessionStart', 'degraded-refresh', self.vault, source='compact')
        self.assertIn('Synthetic new marble index entry', json.dumps(reply))
        source.write_text('# Core\n\nSynthetic refreshed copper index entry.\n', encoding='utf-8')
        reply = self.event('codex', 'bridge', 'SessionStart', 'degraded-bridge-refresh', self.outside, source='compact')
        self.assertIn('Beyin bridge active', json.dumps(reply))
        store = importlib.import_module('beyin_v3').MemoryStore(self.state, self.vault, read_only=True)
        indexed = store.source_snapshot([source.name],
                                        source_directory=source.parent.relative_to(self.vault).as_posix(),
                                        budget_chars=2000)
        self.assertIn('Synthetic refreshed copper index entry', json.dumps(indexed))
        self.assertEqual(prior.read_text(encoding='utf-8'), payload)
        self.assertEqual(list(prior.parent.iterdir()), [prior])
        self.assertFalse((self.state / 'hook-done').exists())
        self.assertEqual({file: file.read_bytes() for file in self.vault.rglob('*.md') if file != source},
                         other_sources)
        self.assertEqual(source.read_text(encoding='utf-8'), '# Core\n\nSynthetic refreshed copper index entry.\n')

    def test_proven_legacy_opt_out_stays_quiet_during_ledger_write_refusal(self):
        self.install_hooks()
        self.settings(auto_sync=True, context_mode='turn')
        companion = importlib.import_module('beyin_v3_companion')
        source = companion.directory(self.vault) / 'Core.md'
        source.write_text('# Core\n\nSynthetic violet observatory.\n', encoding='utf-8')
        importlib.import_module('beyin_v3_sync').SyncEngine(self.vault, self.state).sync(index_only=True)
        raw = 'blocked-with-legacy-marker'
        self.start(self.sessions, raw, self.vault)
        self.markers.mkdir(exist_ok=True)
        marker = self.markers / (digest(raw) + '.optout')
        marker.touch()
        with closing(sqlite3.connect(self.db)) as lock, lock:
            lock.execute('BEGIN IMMEDIATE')
            reply = self.event('claude', 'local', 'SessionStart', raw, self.vault, source='resume')
        self.assertFalse(reply['selection']['can_write'])
        self.assertNotIn('hookSpecificOutput', reply)
        self.assertFalse((self.state / 'hook-queue').exists())
        self.assertTrue(marker.is_file())

    def test_legacy_ledger_upgrade_and_root_proof(self):
        raw = 'old-ledger-conversation'
        self.start(self.sessions, raw, self.outside)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DROP TABLE IF EXISTS session_blocks')
            db.execute('PRAGMA user_version=1')
        self.assertTrue(self.can_write('claude', raw, self.outside))
        block = self.require('block_session')
        invalid = self.payload('claude', 'UserPromptSubmit', raw, self.outside, prompt='[NoSave]')
        invalid['cwd'] = 'relative'
        result = self.sessions.event_opt_out(self.ctx, 'claude', 'UserPromptSubmit', invalid)
        self.assertEqual(result['reason'], 'session_unverified')
        self.assertTrue(self.can_write('claude', raw, self.outside))
        self.assertEqual(block(self.ctx, 'claude', raw)['status'], 'written')
        self.assertTrue(self.is_blocked('claude', raw))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 2)

        second = 'legacy-marker-cleaned-during-promotion'
        self.start(self.sessions, second, self.outside)
        self.markers.mkdir(exist_ok=True)
        marker = self.markers / (digest(second) + '.optout')
        marker.touch()
        vault_locked = self.sessions.notes.vault_locked

        def clean_before_lock(vault, *, timeout):
            marker.unlink()
            return vault_locked(vault, timeout=timeout)

        with patch.object(self.sessions.notes, 'vault_locked', side_effect=clean_before_lock):
            self.assertFalse(self.can_write('claude', second, self.outside))
        self.assertTrue(self.is_blocked('claude', second))
