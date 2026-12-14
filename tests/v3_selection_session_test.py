"""Native session evidence and selective authority in disposable installations."""
import hashlib
import importlib
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import patch

from v3_package_helpers import ROOT, install, run_python
from v3_selection_helpers import SelectionCase


CLIENTS = ('claude', 'codex', 'antigravity')
LOCAL_HOOKS = dict(claude='.claude/settings.local.json', codex='.codex/hooks.json',
                   antigravity='.agents/hooks.json')


class SelectionSessionTest(SelectionCase):
    def setUp(self):
        super().setUp()
        self.outside = self.root / 'outside'
        self.outside.mkdir()
        self.db = self.state / 'selective/sessions.sqlite3'
        self.env.update(BEYIN_UPDATES_OFF='1', BEYIN_V3_NO_RECEIPT_REMINDER='1')

    def session_module(self):
        name = 'beyin_v3_selection_session'
        if not (ROOT / 'template/.claude/scripts' / (name + '.py')).is_file():
            self.fail('Selective session interface is missing')
        return importlib.import_module(name)

    def mode(self, mode='on', *, recover=False):
        view = self.selection.set_mode(self.ctx, self.selection.inspect_state(self.ctx), mode, recover=recover)
        self.assertEqual(view.get('mode'), mode)
        return view

    def install_hooks(self):
        result = install(self.vault, self.state, self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.vault / '.beyin-preferences.json').write_text(
            '{"auto_sync":false,"context_mode":"off"}', encoding='utf-8')
        bridge = self.vault / '.claude/scripts/beyin_v3_bridge.py'
        for harness in CLIENTS:
            result = run_python(bridge, ['--vault', self.vault, '--state', self.state, '--harness', harness,
                                         '--project-root', self.outside, '--install'], self.vault, self.env)
            self.assertEqual(result.returncode, 0, result.stderr)

    def installed(self, harness, route, event, payload, *, env=None):
        bridge = importlib.import_module('beyin_v3_bridge')
        if route == 'bridge':
            hook_file = bridge.global_hook_path(harness, self.root / 'home')
        else:
            hook_file = self.vault / LOCAL_HOOKS[harness]
        hooks = json.loads(hook_file.read_text(encoding='utf-8-sig'))
        if harness == 'antigravity':
            group = hooks['beyin-v3-bridge' if route == 'bridge' else 'beyin-v3'][event][0]
        else:
            group = hooks['hooks'][event][0]
        cmd = group.get('hooks', [group])[0]['command']
        argv = bridge.hook_arguments(cmd)
        result = run_python(argv[1], argv[2:], self.vault, self.env if env is None else env, payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def payload(self, harness, event, raw, root, **fields):
        if harness == 'antigravity':
            return dict(hookEventName=event, conversationId=raw, workspacePaths=[str(root)],
                        lastUserInput='synthetic input', **fields)
        return dict(hook_event_name=event, session_id=raw, cwd=str(root), **fields)

    def start(self, module, raw, root, *, harness='claude', bridge_scope=None):
        return module.observe(self.ctx, harness, 'SessionStart',
                              self.payload(harness, 'SessionStart', raw, root, source='startup'),
                              bridge_scope=bridge_scope)

    def bind(self, root, folder='projects/example'):
        scope = importlib.import_module('beyin_v3_selection_scope')
        (self.vault / folder).mkdir(parents=True, exist_ok=True)
        view = scope.change_binding(self.ctx, scope.inspect_bindings(self.ctx), 'bind',
                                    {'root': str(root), 'folder': folder})
        self.assertEqual(view.get('mode'), 'on')
        return view['bindings'][-1]

    def test_native_start_matrix(self):
        self.install_hooks()
        self.mode()
        for harness in CLIENTS:
            for route in ('local', 'bridge'):
                with self.subTest(harness=harness, route=route):
                    root = self.vault if route == 'local' else self.outside
                    if harness == 'antigravity':
                        events = [('SessionStart', {}), ('PreInvocation', {'invocationNum': 0}),
                                  ('PreInvocation', {'invocationNum': 1}), ('SessionStart', {})]
                    else:
                        events = [('SessionStart', {'source': source})
                                  for source in ('startup', 'resume', 'compact', 'startup')]
                    results = []
                    for index, (event, fields) in enumerate(events):
                        raw = f'{harness}-{route}-conversation-{index}'
                        payload = self.payload(harness, event, raw, root, **fields)
                        if index == 3:
                            if harness == 'antigravity':
                                payload['lastUserInput'] = ''
                            else:
                                payload['agent_id'] = 'internal-agent'
                        result = self.installed(harness, route, event, payload)
                        metadata = result.get('selection', {})
                        self.assertNotIn(raw, json.dumps(metadata))
                        self.assertNotIn(str(root), json.dumps(metadata))
                        results.append(metadata.get('can_write', False))
                    self.assertEqual(results, [True, False, False, False])

    def test_preinvocation_is_not_start(self):
        self.install_hooks()
        self.mode()
        for route, root in (('local', self.vault), ('bridge', self.outside)):
            for fields in ({'invocationNum': 0}, {'invocationNum': 1}, {}):
                raw = f'preinvocation-{route}-{len(fields)}-{fields.get("invocationNum")}'
                payload = self.payload('antigravity', 'PreInvocation', raw, root, **fields)
                result = self.installed('antigravity', route, 'PreInvocation', payload)
                self.assertFalse(result.get('selection', {}).get('can_write', False))
        self.assertFalse(self.db.exists())
        module = self.session_module()
        for raw in ('preinvocation-local-1-0', 'preinvocation-bridge-1-0'):
            self.assertFalse(module.selection_status(self.ctx, 'antigravity', raw, self.vault)['can_write'])

    def test_short_collision(self):
        self.mode()
        module = self.session_module()
        for raw in ('first-conversation', 'second-conversation'):
            self.start(module, raw, self.vault)
        # Inject the otherwise infeasible 96-bit collision at the persisted digest boundary.
        first, second = (hashlib.sha256(raw.encode()).hexdigest()
                         for raw in ('first-conversation', 'second-conversation'))
        short = 'f' * 24
        vault_id = self.selection.inspect_state(self.ctx)['vault_id']
        with closing(sqlite3.connect(self.db)) as store, store:
            store.executemany('INSERT INTO session_digests VALUES (?, ?, ?, ?)',
                              [(vault_id, 'claude', digest,
                                short + digit * 40) for digest, digit in ((first, '1'), (second, '2'))])
            store.execute('UPDATE sessions SET digest_count=2 WHERE vault_id=? AND harness=?', (vault_id, 'claude'))
        for raw in (short, 'forged-conversation', '', None, 'cli', 'manual', 'unknown',
                    json.dumps(['scope', 'first-conversation'])):
            self.assertIsNone(module.lookup(self.ctx, 'claude', raw))
        with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID='second-conversation'):
            self.assertIsNone(module.lookup(self.ctx, 'claude', 'first-conversation'))
        module.observe(self.ctx, 'claude', 'SessionEnd', {'hook_event_name': 'SessionEnd',
                                                         'session_id': 'second-conversation'})
        self.assertIsNotNone(module.lookup(self.ctx, 'claude', short))
        self.assertIsNone(module.lookup(self.ctx, 'claude', 'second-conversation'))
        self.assertIsNotNone(module.lookup(self.ctx, 'claude', 'second-conversation', closed=True))
        self.start(module, 'second-conversation', self.vault)
        self.assertIsNone(module.lookup(self.ctx, 'claude', 'second-conversation'))

    def test_status_without_context(self):
        self.install_hooks()
        self.mode()
        grant = self.bind(self.outside)
        module = self.session_module()
        raw = 'known-bridge-conversation'
        payload = self.payload('claude', 'SessionStart', raw, self.outside, source='startup')
        opened = self.installed('claude', 'bridge', 'SessionStart', payload)['selection']
        self.assertEqual(opened['binding'], {key: grant[key] for key in ('id', 'generation')})
        self.assertEqual(self.db.read_bytes().find(raw.encode()), -1)
        old_generation = opened['generation']
        ref = opened['session']
        before = self.db.read_bytes()
        self.assertEqual(module.selection_status(self.ctx, 'claude', ref, self.outside), opened)
        self.assertEqual(self.db.read_bytes(), before)
        scoped = hashlib.sha256(json.dumps([str(self.outside), raw]).encode()).hexdigest()[:24]
        self.assertEqual(module.lookup(self.ctx, 'claude', scoped), module.lookup(self.ctx, 'claude', raw))

        self.mode('off')
        self.assertFalse(module.selection_status(self.ctx, 'claude', ref, self.outside)['can_write'])
        self.mode()
        current = module.selection_status(self.ctx, 'claude', ref, self.outside)
        self.assertTrue(current['can_write'])
        self.assertEqual(current['binding'], opened['binding'])
        new_generation = current['generation']
        self.assertNotEqual(new_generation, old_generation)
        old_request_valid = old_generation == new_generation and current['can_write']
        self.assertFalse(old_request_valid)

        (self.state / 'selective/config.json').write_text('{}', encoding='utf-8')
        self.mode(recover=True)
        self.assertFalse(module.selection_status(self.ctx, 'claude', ref, self.outside)['can_write'])
        self.db.unlink()
        resumed = dict(payload, source='resume')
        self.assertFalse(self.installed('claude', 'bridge', 'SessionStart', resumed)['selection']['can_write'])
        self.assertFalse(self.db.exists())
        self.assertTrue(self.start(module, 'new-after-store-loss', self.outside)['can_write'])

    def test_root_change_and_new_binding_do_not_extend_grant(self):
        self.mode()
        module = self.session_module()
        raw = 'conversation-before-binding'
        self.start(module, raw, self.outside)
        self.bind(self.outside)
        self.assertTrue(module.selection_status(self.ctx, 'claude', raw, self.outside)['can_write'])
        self.assertNotIn('binding', module.selection_status(self.ctx, 'claude', raw, self.outside))

        raw = 'conversation-after-binding'
        opened = self.start(module, raw, self.outside, bridge_scope='before')
        child = self.outside / 'subfolder'
        child.mkdir()
        self.assertEqual(module.selection_status(self.ctx, 'claude', raw, child)['binding'], opened['binding'])
        nested = child / 'nested'
        (nested / '.git').mkdir(parents=True)
        self.assertNotIn('binding', module.selection_status(self.ctx, 'claude', raw, nested))
        self.assertFalse(module.selection_status(self.ctx, 'claude', raw, self.vault)['can_write'])

        for event, root, scope in (('Stop', child, 'after'), ('PreCompact', nested, 'nested')):
            module.observe(self.ctx, 'claude', event, self.payload('claude', event, raw, root), bridge_scope=scope)
        self.assertTrue(module.selection_status(self.ctx, 'claude', raw, nested)['can_write'])
        self.assertNotIn('binding', module.selection_status(self.ctx, 'claude', raw, nested))
        for scope in ('before', 'after', 'nested'):
            alias = hashlib.sha256(json.dumps([scope, raw]).encode()).hexdigest()[:24]
            self.assertEqual(module.lookup(self.ctx, 'claude', alias), module.lookup(self.ctx, 'claude', raw))

    def test_rebinding_and_directory_replacement(self):
        self.mode()
        module = self.session_module()
        scope = importlib.import_module('beyin_v3_selection_scope')
        binding = self.bind(self.outside)
        raw = 'original-project-conversation'
        self.assertIn('binding', self.start(module, raw, self.outside))
        removed = scope.change_binding(self.ctx, scope.inspect_bindings(self.ctx), 'unbind',
                                       {key: binding[key] for key in ('id', 'generation')})
        self.assertEqual(removed.get('mode'), 'on')
        self.bind(self.outside)
        self.assertNotIn('binding', module.selection_status(self.ctx, 'claude', raw, self.outside))
        fresh = 'conversation-after-rebinding'
        self.assertIn('binding', self.start(module, fresh, self.outside))
        self.outside.rename(self.root / 'previous-root')
        self.outside.mkdir()
        self.assertFalse(module.selection_status(self.ctx, 'claude', fresh, self.outside)['can_write'])

    def test_bridge_closes_a_known_session_after_root_loss(self):
        self.install_hooks()
        self.mode()
        module = self.session_module()
        raw = 'conversation-with-deleted-root'
        start = self.payload('codex', 'SessionStart', raw, self.outside, source='startup')
        for fields in ({'no_memory': True}, {'cwd': ''}):
            answer = self.installed('codex', 'bridge', 'SessionStart', dict(start, **fields))
            self.assertFalse(answer.get('selection', {}).get('can_write', False))
        answer = self.installed('codex', 'bridge', 'SessionStart', start,
                                env=dict(self.env, BEYIN_V3_SKIP='1'))
        self.assertFalse(answer.get('selection', {}).get('can_write', False))
        self.assertIsNone(module.lookup(self.ctx, 'codex', raw))
        self.assertTrue(self.installed('codex', 'bridge', 'SessionStart', start)['selection']['can_write'])
        self.outside.rmdir()
        self.installed('codex', 'bridge', 'SessionEnd', self.payload('codex', 'SessionEnd', raw, self.outside))
        self.assertIsNone(module.lookup(self.ctx, 'codex', raw))
        self.assertTrue(module.lookup(self.ctx, 'codex', raw, closed=True)['closed'])

    def test_competing_native_starts_do_not_move_existing_authority(self):
        self.mode()
        module = self.session_module()
        raw = 'same-native-conversation'
        barrier = Barrier(2, timeout=3)

        def open_at(root):
            barrier.wait()
            return self.start(module, raw, root)['can_write']

        with ThreadPoolExecutor(max_workers=2) as executor:
            opened = list(executor.map(open_at, (self.vault, self.outside)))
        self.assertEqual(sum(opened), 1)
        for root, authorized in zip((self.vault, self.outside), opened):
            self.assertEqual(module.selection_status(self.ctx, 'claude', raw, root)['can_write'], authorized)

    def test_incomplete_digest_history_cannot_authorize(self):
        self.mode()
        module = self.session_module()
        raw = 'bridge-with-missing-history'
        opened = self.start(module, raw, self.outside, bridge_scope='first-project')
        self.assertTrue(opened['can_write'])
        with closing(sqlite3.connect(self.db)) as store, store:
            store.execute('DELETE FROM session_digests WHERE raw_digest<>digest')
        self.assertFalse(module.selection_status(self.ctx, 'claude', opened['session'], self.outside)['can_write'])

    def test_interrupted_first_opening_can_be_retried(self):
        self.mode()
        module = self.session_module()
        self.db.touch(mode=0o600)
        self.assertFalse(module.selection_status(self.ctx, 'claude', 'new-conversation', self.vault)['can_write'])
        self.assertEqual(self.db.stat().st_size, 0)
        self.assertTrue(self.start(module, 'new-conversation', self.vault)['can_write'])

    def test_start_requires_original_event_and_complete_roots(self):
        self.mode()
        module = self.session_module()
        def status(harness, raw):
            return module.selection_status(self.ctx, harness, raw, self.vault)['can_write']
        for harness in CLIENTS:
            raw = f'{harness}-without-root'
            payload = self.payload(harness, 'SessionStart', raw, self.vault, source='startup')
            payload.update(cwd='relative', workspacePaths=[str(self.vault), 'relative'])
            module.observe(self.ctx, harness, 'SessionStart', payload)
            self.assertFalse(status(harness, raw))
        for harness in ('claude', 'codex'):
            raw = f'{harness}-clear'
            payload = self.payload(harness, 'SessionStart', raw, self.vault, source='clear')
            module.observe(self.ctx, harness, 'SessionStart', payload)
            self.assertEqual(status(harness, raw), harness == 'claude')
        agy = self.payload('antigravity', 'SessionStart', 'ambiguous-antigravity', self.vault, invocationNum=0)
        for payload in (dict(agy, session_id='another-conversation'),
                        {key: value for key, value in agy.items() if key != 'hookEventName'}):
            module.observe(self.ctx, 'antigravity', 'SessionStart', payload)
            self.assertFalse(status('antigravity', agy['conversationId']))
        for payload in ({'cwd': str(self.vault), 'source': 'startup'},
                        {'cwd': str(self.vault), 'hook_event_name': 'SessionStart'},
                        {'cwd': str(self.vault), 'hook_event_name': 'PreCompact', 'source': 'startup'}):
            module.observe(self.ctx, 'claude', 'SessionStart', dict(payload, session_id='undocumented'))
            self.assertFalse(status('claude', 'undocumented'))
        for extra in ({'no_memory': True}, {'origin': {'kind': 'coordinator'}}):
            payload = self.payload('claude', 'SessionStart', 'disabled', self.vault, source='startup', **extra)
            module.observe(self.ctx, 'claude', 'SessionStart', payload)
            self.assertFalse(status('claude', 'disabled'))
