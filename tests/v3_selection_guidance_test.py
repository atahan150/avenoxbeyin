"""Selective guidance and first-fault delivery in disposable installations."""
from datetime import datetime
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
from unittest.mock import patch
from uuid import UUID
from zipfile import ZipFile

import v3_selection_block_test as block_fixture
import v3_selection_policy_test as policy_fixture
import v3_selection_session_test as session_fixture
import v3_selection_suggest_test as suggestion_fixture
from v3_package_helpers import isolated_env, run_python
from v3_selection_helpers import SelectionCase


CLIENTS = ('claude', 'codex', 'antigravity')
ROUTES = ('local', 'bridge')
PARTIAL = 'Kaynak yazıldı. Hafıza doğrulaması henüz tamamlanmadı.'


class SelectionGuidanceTest(SelectionCase):
    mode = block_fixture.SelectionBlockTest.mode
    session_module = block_fixture.SelectionBlockTest.session_module
    payload = block_fixture.SelectionBlockTest.payload
    installed = block_fixture.SelectionBlockTest.installed
    settings = block_fixture.SelectionBlockTest.settings
    install_hooks = block_fixture.SelectionBlockTest.install_hooks
    event = block_fixture.SelectionBlockTest.event
    bind = block_fixture.SelectionBlockTest.bind
    request = policy_fixture.SelectionPolicyTest.request
    native_id = policy_fixture.SelectionPolicyTest.native_id

    def setUp(self):
        self.base_zip = os.environ.get('BASE_ZIP')
        super().setUp()
        self.outside = self.root / 'outside'
        self.outside.mkdir()
        self.env.update(BEYIN_UPDATES_OFF='1', BEYIN_V3_NO_SPAWN='1')
        self.sessions = self.session_module()
        self.mode()
        (self.vault / 'AGENTS.md').write_text('Synthetic human instructions.\n', encoding='utf-8')
        (self.vault / 'CLAUDE.md').write_text('Synthetic Claude instructions.\n', encoding='utf-8')
        self.install_hooks()
        self.settings(auto_sync=True, context_mode='session')

    def inputs(self):
        for harness in CLIENTS:
            for route in ROUTES:
                root = self.vault if route == 'local' else self.outside
                yield harness, route, root, f'{harness}-{route}-synthetic'

    def documents(self):
        for path in ('AGENTS.md', 'CLAUDE.md', '.agents/skills/beyin/SKILL.md', '.claude/skills/beyin/SKILL.md'):
            yield path, (self.vault / path).read_text(encoding='utf-8')

    def test_guidance_matrix(self):
        cases = (
            ('forbidden source', 'deny_content', None),
            ('recurring objection', 'transient', None),
            ('day preference', 'today', 'preference_create'),
            ('explicit project decision', 'project_decision', 'rule_add'),
            ('explicit general rule', 'global_rule', 'rule_add'),
            ('explicit independent information', 'knowledge', 'note_create'),
            ('concrete result', 'work', 'task_create'),
            ('agent’s independent lesson', 'suggestion', 'suggest'),
            ('user’s suggested experiment', 'transient', None),
            ('inseparable denied words with a result', 'deny_content', None),
            ('independent allowed result alongside discarded content', 'work', 'task_create'),
        )
        for path, text in self.documents():
            with self.subTest(path=path):
                # #361: the router block keeps one line per paragraph, one paragraph per class.
                row = r'^`([a-z_]+)`: ' if path in ('AGENTS.md', 'CLAUDE.md') else r'^\| `([a-z_]+)` \|'
                classes = re.findall(row, text, re.M)
                self.assertEqual(classes[:8], [kind for _, kind, _ in cases[:8]])
        local = self.vault / 'projects/local'
        local.mkdir(parents=True)
        (self.vault / '.beyin-projects.json').write_text('{"folders":{"projects/local":"Local"}}', encoding='utf-8')
        self.bind(self.outside)
        policy = importlib.import_module('beyin_v3_selection')
        for harness, route, root, raw in self.inputs():
            with self.subTest(harness=harness, route=route):
                root = local if route == 'local' else root
                result = self.event(harness, route, 'SessionStart', raw, root, source='startup')
                opened = result['selection']
                self.assertTrue(opened['can_write'])
                self.assertIn('selective-write', self.context_text(result))
                for name, kind, op in cases:
                    with self.subTest(case=name), policy_fixture.working_directory(root):
                        # The fixture supplies the classification. The runtime must accept
                        # authorized classes, never feed a denied body to the writer.
                        if op is None:
                            if kind == 'deny_content':
                                answer = policy.dispatch(self.ctx, {
                                    'op': 'deny_content',
                                    'selection': {'v': 1, 'harness': harness, 'session': opened['session'],
                                                  'save': 'deny_content'},
                                })
                                self.assertEqual((answer['status'], answer['notify']), ('skipped', False))
                            continue
                        request = self.request(kind, op, opened=opened)
                        request['selection'].update(harness=harness, session=opened['session'])
                        self.assertTrue(policy.evaluate(self.ctx, request['selection'], op, request['payload'])['accepted'])

    def test_ordinary_turn_budget(self):
        if not self.base_zip:
            self.skipTest('BASE_ZIP is required for the release baseline comparison')
        baseline = self.context('baseline')
        package = self.root / 'base-package'
        with ZipFile(self.base_zip) as archive:
            archive.extractall(package)
        env = dict(self.env, **isolated_env(self.root / 'base-home'))
        env.update(BEYIN_UPDATES_OFF='1', BEYIN_V3_NO_SPAWN='1')
        installed = run_python(package / 'scripts/install_v3.py',
                               ['--vault', baseline.vault, '--state', baseline.state],
                               self.root, env)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        (baseline.vault / '.beyin-preferences.json').write_text(
            '{"auto_sync":true,"context_mode":"session"}', encoding='utf-8')
        bridge = importlib.import_module('beyin_v3_bridge')
        for harness in CLIENTS:
            installed = run_python(baseline.vault / '.claude/scripts/beyin_v3_bridge.py',
                                   ['--vault', baseline.vault, '--state', baseline.state, '--harness', harness,
                                    '--project-root', self.outside, '--install'], baseline.vault, env)
            self.assertEqual(installed.returncode, 0, installed.stderr)

        def events(vault, home, harness, route):
            path = (vault / session_fixture.LOCAL_HOOKS[harness] if route == 'local'
                    else bridge.global_hook_path(harness, home))
            groups = json.loads(path.read_text(encoding='utf-8-sig'))
            return groups[('beyin-v3' if route == 'local' else 'beyin-v3-bridge')
                          if harness == 'antigravity' else 'hooks']

        probe = self.root / 'probe.py'
        probe.write_text(
            """import json, runpy, sys
counts = dict(commands=0, scans=0, model=0, services=0)
script = sys.argv[1]
sys.path.insert(0, str(__import__('pathlib').Path(script).parent))
sys.argv = sys.argv[1:]
def profile(frame, event, arg):
    if event == 'call' and frame.f_code.co_filename.endswith((
            'beyin_v3_projects.py', 'beyin_v3_bridge.py', 'beyin_v3_selection_scope.py')):
        if frame.f_code.co_name in ('read_project_scopes', 'repo_root', 'resolve_active_project', 'resolve'):
            counts['scans'] += 1
def audit(event, args):
    if event in ('subprocess.Popen', 'os.exec', 'os.posix_spawn', 'os.system'):
        counts['commands'] += 1
    if event == 'socket.connect':
        counts['model'] += 1
    if event == 'socket.bind':
        counts['services'] += 1
sys.addaudithook(audit)
sys.setprofile(profile)
try:
    runpy.run_path(script, run_name='__main__')
finally:
    sys.setprofile(None)
    print(json.dumps(counts), file=sys.stderr)
""", encoding='utf-8')

        def measured(config, event, root, harness, raw, current_env, *, startup=False):
            group = config[event][0]
            argv = bridge.hook_arguments(group.get('hooks', [group])[0]['command'])
            fields = {'source': 'startup'} if startup else {'prompt': 'A generic question'}
            if not startup and harness == 'antigravity':
                fields = {'invocationNum': 0}
            payload = self.payload(harness, event, raw, root, **fields)
            result = run_python(probe, argv[1:], root, current_env, payload)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stderr)

        extra_per_turn = extra_hooks = new_services = model_calls = extra_project_scans = 0
        for harness, route, root, raw in self.inputs():
            base_root = baseline.vault if route == 'local' else root
            base_events = events(baseline.vault, self.root / 'base-home', harness, route)
            current_events = events(self.vault, self.root / 'home', harness, route)
            self.assertEqual({key: len(groups) for key, groups in current_events.items()},
                             {key: len(groups) for key, groups in base_events.items()})
            extra_hooks += len(current_events.keys() - base_events.keys())
            event = 'PreInvocation' if harness == 'antigravity' else 'UserPromptSubmit'
            if event not in base_events:
                continue
            measured(base_events, 'SessionStart', base_root, harness, raw, env, startup=True)
            measured(current_events, 'SessionStart', root, harness, raw, self.env, startup=True)
            before = measured(base_events, event, base_root, harness, raw, env)
            after = measured(current_events, event, root, harness, raw, self.env)
            extra_per_turn += max(0, after['commands'] - before['commands'])
            extra_project_scans += max(0, after['scans'] - before['scans'])
            new_services += after['services']
            model_calls += after['model']
        self.assertEqual((extra_per_turn, extra_hooks, new_services, model_calls), (0, 0, 0, 0))
        self.assertEqual(extra_project_scans, 0)

    @staticmethod
    def context_text(result):
        return result.get('hookSpecificOutput', {}).get('additionalContext', '') + '\n'.join(
            step.get('ephemeralMessage', '') for step in result.get('injectSteps', []))

    def test_reminder_outputs(self):
        prompts = ('note-create with stdin JSON', 'Unlinked lesson', 'learn --review',
                   'missing rule', 'write a receipt', 'knowledge/concepts/NAME.md',
                   'companion-compact', 'Shorten each rule', 'Only edit your own card')
        companion = importlib.import_module('beyin_v3_companion')
        handoff = companion.directory(self.vault) / 'Last-Session.md'
        handoff.write_text(('A historical work result in the fixture.\n' * 200), encoding='utf-8')
        self.env['BEYIN_V3_RECEIPT_REMINDER'] = 'context'
        outputs = []
        for harness, route, root, raw in self.inputs():
            self.event(harness, route, 'SessionStart', raw, root, source='startup')
            scope = json.dumps([str(root), raw]) if route == 'bridge' else raw
            key = hashlib.sha256(scope.encode()).hexdigest()
            marks = self.state / 'receipt-reminders'
            marks.mkdir(exist_ok=True)
            (marks / (key + '.edited')).write_text('{"at":1}', encoding='utf-8')
            (marks / (key + '.pending-receipt')).touch()
            edited = handoff if route == 'local' else root / 'example.md'
            events = [
                ('PostToolUse', raw, {'tool_name': 'Edit', 'tool_input': {'file_path': str(edited)}}),
                ('SessionStart', raw, {'source': 'compact'}),
                ('Stop', raw, {'fullyIdle': True}),
                ('SessionStart', raw + '-new', {'source': 'startup'}),
            ]
            if route == 'local' and harness != 'antigravity':
                events.insert(1, ('UserPromptSubmit', raw, {'prompt': 'An ordinary question'}))
            for event, identity, fields in events:
                result = self.event(harness, route, event, identity, root, **fields)
                self.assertNotIn(result.get('decision'), ('block', 'continue'))
                outputs.append(self.context_text(result))
        unconditional_save_prompts = sum(needle in output for output in outputs for needle in prompts)
        self.assertEqual(unconditional_save_prompts, 0)

    def test_control_examples_and_fallback(self):
        for path, text in self.documents():
            with self.subTest(path=path):
                self.assertIn('python beyin.py selective-write', text)
                for op, save in [('selection_status', None), ('block_session', 'deny_session'),
                                 ('deny_content', 'deny_content')]:
                    matches = re.findall(r'\{"op":"' + op + r'","selection":\{[^\n]+?\}\}', text)
                    copies = 2 if path in ('AGENTS.md', 'CLAUDE.md') else 1
                    self.assertEqual(len(matches), copies, op)
                    expected = {'v': 1, 'harness': 'claude', 'session': '<doğrulanabilir başvuru>'}
                    if save:
                        expected['save'] = save
                    self.assertTrue(all(json.loads(match) == {'op': op, 'selection': expected}
                                        for match in matches))
                if path in ('AGENTS.md', 'CLAUDE.md'):
                    # #361: the router block keeps one line per paragraph, so each language carries
                    # the same assignments as one runnable inline line.
                    examples = re.findall(r'^`(from datetime import datetime, timedelta, timezone; [^`\n]+)`$',
                                          text, re.M)
                    self.assertEqual(len(examples), 2)
                else:
                    code = re.search(r'```python\n(from datetime import datetime, timedelta, timezone\n.*?)```',
                                     text, re.S)
                    self.assertIsNotNone(code)
                    examples = [code[1]]
                for example in examples:
                    values = {}
                    with patch('time.time_ns', return_value=1797242400123000000):
                        exec(example, values)
                    uid = UUID(values['request_id'])
                    self.assertEqual(uid.version, 7)
                    self.assertEqual(uid.int >> 80, int(datetime.fromisoformat(values['issued_at']).timestamp() * 1000))
                    self.assertEqual(uid.int >> 80, 1797242400123)
                    self.assertEqual(values['issued_at'], '2026-12-14T10:00:00.123Z')
                self.assertIn('PreInvocation', text)
                self.assertIn('UserPromptSubmit', text)
        extra = self.vault / '.agents/skills-local/beyin.md'
        extra.parent.mkdir(exist_ok=True)
        extra.write_text('Synthetic local addition.\n', encoding='utf-8')
        skills = importlib.import_module('beyin_v3_skills')
        skills.sync_skills(self.vault, self.state)
        self.assertEqual(extra.read_text(encoding='utf-8'), 'Synthetic local addition.\n')
        self.assertTrue((self.vault / 'AGENTS.md').read_text().startswith('Synthetic human instructions.\n'))
        self.assertTrue((self.vault / 'CLAUDE.md').read_text().startswith('Synthetic Claude instructions.\n'))

        def control(op, harness, session, root):
            text = (self.vault / '.agents/skills/beyin/SKILL.md').read_text(encoding='utf-8')
            lines = text.splitlines()
            example = next(line for line in lines if line.startswith('{"op":"' + op + '"'))
            request = json.loads(example)
            request['selection'].update(harness=harness, session=session)
            response = run_python(self.vault / 'beyin.py', ['selective-write'], root, self.env, request)
            self.assertIn(response.returncode, (0, 1), response.stderr)
            return json.loads(response.stdout)

        missing_tag = {('claude', 'bridge'), ('codex', 'bridge'), ('codex', 'local'),
                       ('antigravity', 'local'), ('antigravity', 'bridge')}
        for harness, route, root, raw in self.inputs():
            with self.subTest(harness=harness, route=route):
                opened = self.event(harness, route, 'SessionStart', raw, root, source='startup')['selection']
                session = opened['session']
                self.assertEqual(control('selection_status', harness, session, root), opened)
                self.assertEqual(control('deny_content', harness, session, root)['status'], 'skipped')
                if (harness, route) not in missing_tag:
                    continue
                # A tag can be undelivered on later Antigravity turns as well.
                blocked = control('block_session', harness, session, root)
                self.assertIn(blocked['status'], ('written', 'unchanged'))
                self.assertFalse(control('selection_status', harness, session, root)['can_write'])

                failed = raw + '-failed-block'
                session = self.event(harness, route, 'SessionStart', failed, root, source='startup')['selection']['session']
                with self.sessions.notes.vault_locked(self.vault):
                    first = control('block_session', harness, session, root)
                self.assertEqual((first['reason'], first['notify']), ('lock_timeout', True))
                self.event(harness, route, 'SessionStart', failed, root, source='compact')
                available = control('selection_status', harness, session, root)
                self.assertTrue(available['can_write'])
                # The installed instructions require the agent to remember a failed block
                # even though the persistence layer still reports write access.
                self.assertIn('özet sonrasında da aynı konuşmada tüm kayıtları bırak', text)
                attempted_writes = [] if first['status'] == 'error' else ['write'] if available['can_write'] else []
                self.assertEqual(attempted_writes, [])


class SuggestionNoticeTest(SelectionCase):
    fixture = suggestion_fixture.SelectionSuggestTest
    native_id = fixture.native_id
    mode = fixture.mode
    open_session = fixture.open_session
    request = fixture.request
    envelope = fixture.envelope
    send = fixture.send
    suggestion = fixture.suggestion

    def setUp(self):
        super().setUp()
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.sequence = 0
        self.policy = importlib.import_module("beyin_v3_selection")
        self.sessions = importlib.import_module("beyin_v3_selection_session")
        self.mode()
        self.open_session()

    def test_notice_text(self):
        results = importlib.import_module('beyin_v3_selection_result')
        notice = getattr(results, 'notice', None)
        self.assertTrue(callable(notice), 'Missing shared notice renderer')
        fault = {'status': 'error', 'reason': 'config_error', 'target_kind': 'project_rule'}
        shown = [notice(dict(fault, notify=notify)) for notify in (True, False)]
        self.assertEqual(shown, ['Çalışma tamamlandı. Hafıza ayarlarında sorun olduğu için proje kararını kaydedemedim.', ''])
        partial = {'status': 'partial', 'reason': 'source_written_pending_index', 'notify': True, 'target_kind': 'note'}
        self.assertEqual(notice(partial), PARTIAL)
        self.assertEqual(notice(dict(partial, notify=False)), '')
        self.assertIn('bekliyor', notice({'status': 'queued', 'reason': 'queued', 'notify': False, 'target_kind': 'task'}))
        self.assertIn('henüz onaylanmadı', notice({'status': 'suggested', 'reason': 'suggested', 'notify': False,
                                                'target_kind': 'suggestion'}))

    def test_suggestion_recovers_only_after_successful_admission(self):
        suggestions = importlib.import_module('beyin_v3_suggestions')
        notices = []
        for fails in (True, True, False, True):
            with patch.object(suggestions, '_save_lesson', side_effect=OSError) if fails else patch.object(
                    suggestions, '_save_lesson', wraps=suggestions._save_lesson):
                result = self.send(self.suggestion())
            self.assertEqual(result['status'], 'error' if fails else 'suggested')
            notices.append(int(result['notify']))
        self.assertEqual(notices, [1, 0, 0, 1])

    def test_suggestion_keeps_fault_from_reservation(self):
        suggestions = importlib.import_module('beyin_v3_suggestions')
        reserve = suggestions.reserve
        request = self.suggestion()
        results = importlib.import_module('beyin_v3_selection_result')
        record = self.sessions.lookup(self.ctx, 'claude', self.native_id)

        def fail_while_reserving(*args, **kwargs):
            fault = results.outcome(self.ctx, 'claude', record['raw_digest'],
                                    'error', 'config_error', 'suggestion')
            with patch.object(self.policy, 'evaluate', return_value=fault):
                return reserve(*args, **kwargs)

        with patch.object(suggestions, 'reserve', side_effect=fail_while_reserving):
            result = self.send(request)
        self.assertEqual(result['reason'], 'config_error')
        self.assertTrue(result['notify'])
