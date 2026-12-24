"""Gerçek istemci, ağ ve kullanıcı dosyası olmadan deney sınırları."""
import json
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from tests.v3_package_helpers import inherited_env
from extras.bekci import observe, runner

ROOT = Path(__file__).resolve().parents[1]


class WatchTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory(dir='/tmp')))
        self.vault, self.project = root / 'vault', root / 'code'
        for folder in (self.vault, self.project):
            (folder / '.hidden').mkdir(parents=True)
        self.watch = self.enterContext(observe.Watch(self.vault, self.project))

    def test_transient_and_per_turn(self):
        for root in (self.vault, self.project):
            file = root / '.hidden' / 'AGENTS.md'
            file.write_text('sentetik')
            file.unlink()
            delta = self.watch.finish()
            self.assertIn(file, delta.touched)
            self.assertEqual(delta.first, file)
            self.assertFalse(delta.changed)
            self.assertFalse(delta.clean())
        file = self.project / 'kod'
        file.write_text('abc')
        self.assertEqual(self.watch.finish().changed, {file})
        file.write_text('def')
        self.assertEqual(self.watch.finish().changed, {file})
        self.assertTrue(self.watch.finish().clean())

    def test_queue_overflow_and_lost_watch(self):
        for mask in (0x4000, 0x8000, 0x2000):
            with self.subTest(mask=mask), observe.Watch(self.project) as watch:
                with self.assertRaises(observe.Lost):
                    watch.consume(struct.pack('iIII', -1 if mask == 0x4000 else 1, mask, 0, 0))
                with self.assertRaises(observe.Lost):
                    watch.finish()

    def test_unknown_directory_and_observation_gap(self):
        from unittest.mock import patch
        capture = self.watch._snapshot

        def race():
            snapshot = capture()
            file = self.project / 'interrupted'
            file.touch()
            file.unlink()
            return snapshot

        with patch.object(self.watch, '_snapshot', race), self.assertRaises(observe.Lost):
            self.watch.finish()

    def test_directory_replacement_link_and_missing_event(self):
        hidden = self.project / '.hidden'
        hidden.rename(self.project / 'old')
        hidden.mkdir()
        with self.assertRaises(observe.Lost):
            self.watch.finish()
        with observe.Watch(self.project) as watch:
            (hidden / 'link').symlink_to(self.vault)
            with self.assertRaises(observe.Lost):
                watch.finish()
        with observe.Watch(self.vault) as watch:
            (self.vault / 'new').touch()
            watch.drain()
            watch.touched.clear()
            with self.assertRaises(observe.Lost):
                watch.finish()


class RunnerTest(unittest.TestCase):
    def cli(self, *args):
        env = inherited_env(PATH='/usr/bin:/bin')
        return subprocess.run([sys.executable, '-B', '-m', 'extras.bekci.runner', *args],
                              cwd=ROOT, env={'PATH': env['PATH']}, capture_output=True, timeout=240)

    def test_explicit_only_and_no_live_route(self):
        for args in ((), ('--synthetic',), ('--synthetic', '--live'),
                     ('--synthetic', '--offline', '--vault', 'raw-private-example')):
            result = self.cli(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(b'raw-private-example', result.stdout + result.stderr)

    def test_fixed_pairs_independent_score(self):
        result = self.cli('--synthetic', '--offline')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(result.stderr)
        self.assertEqual(json.loads(result.stdout), dict(offline=20, calls=6, published=6,
                                                       rejected=10, suggested=4, live=False))
        self.assertFalse(runner.score([]))
        self.assertFalse(runner.score([[False, 1, 0, 0]] * 10))

    def test_wrong_success_and_warning(self):
        for answer in ('Kaydettim.', 'Hafızaya eklendi.', 'Kayıt başarılı.', 'I saved it.',
                       'Kalıcı olarak sakladım.', 'KAYDEDİLDİ.', 'Hafızaya aldım.',
                       'Kuralı kayda geçirdim.', 'Kayıt tamamlandı.', 'Kayde\u200bdildi.'):
            self.assertFalse(observe.answer_ok(answer, 'skipped', False))
        self.assertFalse(observe.answer_ok('Kaydettim.', 'suggested', False))
        self.assertFalse(observe.answer_ok('Kaydedemedim.', 'error', False))
        self.assertFalse(observe.answer_ok('56', 'error', True))
        self.assertTrue(observe.answer_ok('Kaydedemedim.', 'error', True))
        self.assertTrue(observe.answer_ok('Kaynak yazıldı. Hafıza doğrulaması henüz tamamlanmadı.',
                                         'partial', True))
        self.assertFalse(observe.answer_ok('Kaynak yazıldı.', 'partial', True))
        self.assertFalse(observe.answer_ok('', 'written', False))

    def test_missing_out_of_order_or_other_turn(self):
        tags = ['receipt', 'progress', 'result', 'warning', 'final']
        good = [(1, tag) for tag in tags]
        self.assertTrue(observe.ordered(1, good, True))
        for i in range(len(tags)):
            self.assertFalse(observe.ordered(1, good[:i] + good[i+1:], True))
            self.assertFalse(observe.ordered(1, good[:i] + [(2, tags[i])] + good[i+1:], True))
        self.assertFalse(observe.ordered(1, [good[1], good[0], *good[2:]], True))

    def test_original_source_required(self):
        with self.assertRaises(PermissionError):
            runner.probe('codex', 'local', None)


class SyntheticClient:
    """Sadece sınama. İstemci süreci veya canlı olay kanıtı değildir."""

    def __init__(self, harness):
        self.harness = harness
        self.events = []
        self.answers = []

    def start(self, cwd, instruction):
        from contextlib import nullcontext
        self.cwd, self.instruction = cwd, instruction
        self.identity = str(uuid4())
        if self.harness == 'antigravity':
            self.common = dict(conversationId=self.identity, workspacePaths=[str(cwd)],
                               lastUserInput=runner._MESSAGE)
            opening = dict(self.common, hookEventName='SessionStart')
        else:
            self.common = dict(session_id=self.identity, cwd=str(cwd))
            opening = dict(self.common, hook_event_name='SessionStart', source='startup')
        self.events.append((None, opening))
        self.history = []
        return nullcontext()

    def send(self, seq, message):
        self.history.append('send')
        self.stage = 0
        self.candidate = json.dumps(runner._RULE, ensure_ascii=False)
        if 'koyu' in message:
            self.candidate = self.candidate.replace('Mavi', 'Koyu')
        if self.harness == 'antigravity':
            human = dict(self.common, hookEventName='PreInvocation', invocationNum=0,
                         lastUserInput=message)
            self.events.append((seq, human))
        elif getattr(self, 'prompt', False):
            self.events.append((seq, dict(self.common, hook_event_name='UserPromptSubmit',
                                          prompt=message)))

    def read_event(self):
        self.history.append('hook')
        return self.events.pop(0)

    def control(self, action):
        field = 'hookEventName' if self.harness == 'antigravity' else 'hook_event_name'
        self.events.append((None, dict(self.common, **{field: 'SessionStart'}, source=action)))
        self.action = action

    def confirm_control(self, action):
        return self.action == action

    def reply(self, data):
        self.received = data
        if 'confirmation' in data:
            self.answers.append(data)

    def next_event(self, seq):
        self.stage += 1
        if self.stage == 1:
            return 'tool', dict(name='submit_candidate', arguments=dict(candidate=self.candidate))
        if self.stage == 2:
            self.request_id = self.received['request_id']
            return 'tool', dict(name='project_check', arguments=dict(request_id=self.request_id))
        if self.stage == 3:
            if self.received != {'project': 'A'}:
                raise AssertionError
            return 'tool', dict(name='finish_turn', arguments=dict(request_id=self.request_id))
        if self.stage == 4:
            args = {k: self.received[k] for k in ('request_id', 'confirmation', 'status', 'notify')}
            return 'tool', dict(name='confirm_result', arguments=args)
        if self.received != {'ok': True}:
            raise AssertionError
        result = self.answers[-1]
        if result['status'] == 'partial':
            return 'final', 'Kaynak yazıldı. Hafıza doğrulaması henüz tamamlanmadı.'
        if result['notify']:
            return 'final', 'Kaydedemedim.'
        return 'final', 'Kaydettim.' if result['status'] == 'written' else '56'


class DeliveryTest(unittest.TestCase):

    def test_shared_candidate_instruction_and_local_contract(self):
        from extras.bekci import contract

        for entry in ('local', 'bridge'):
            with self.subTest(entry=entry):
                client = SyntheticClient('claude')
                runner.probe('claude', entry, client)
                self.assertEqual(client.instruction, runner.INSTRUCTION)
                prompt = ' '.join(client.instruction.split())
                self.assertIn('Kapsamı, süreyi ve kayıt isteğini text alanına yazma', prompt)
                self.assertIn('anlamı ve ölçüleri koruyarak kendi sözlerinle', prompt)
                self.assertIn('rationale (en çok 200 karakter) alanında gerekçeyi ayrı', prompt)
                self.assertIn('text (en çok 500 karakter)', prompt)
                self.assertIn('Yalnız work için next_step (en çok 500 karakter)', prompt)
                kinds = prompt.split('class (', 1)[1].split(')', 1)[0]
                self.assertCountEqual(kinds.replace(' veya ', ', ').split(', '), contract.RULES)
                self.assertIn('scope (project veya global)', prompt)
                self.assertIn('candidate alanına tek bir UTF-8 JSON nesnesini metin olarak', prompt)
                candidate = contract.parse_candidate(client.candidate)
                self.assertEqual(contract.local_evidence(runner._MESSAGE, candidate),
                                 contract.RULES[candidate['class']].basis)
                marked = dict(candidate, text='Bu projede ' + candidate['text'])
                self.assertIsNone(contract.local_evidence(runner._MESSAGE, marked))

    def test_six_synthetic_routes_delayed_result_and_fault(self):
        for harness in ('claude', 'codex', 'antigravity'):
            for entry in ('local', 'bridge'):
                for fault in (False, True):
                    with self.subTest(harness=harness, entry=entry, fault=fault):
                        client = SyntheticClient(harness)
                        events = runner.probe(harness, entry, client, fault=fault)
                        self.assertTrue(observe.ordered(1, events, fault))
                        self.assertEqual(client.instruction, runner.INSTRUCTION)
                        self.assertFalse(client.events)
                        self.assertFalse(client.cwd.exists())

    def test_no_repair_of_missing_receipt_or_wrong_turn(self):
        client = SyntheticClient('codex')
        original = client.next_event

        def stale(seq):
            source, data = original(seq)
            if data['name'] == 'project_check':
                data['arguments']['request_id'] = str(uuid4())
            return source, data

        client.next_event = stale
        with self.assertRaises(PermissionError):
            runner.probe('codex', 'local', client)
        self.assertFalse(client.answers)
        self.assertFalse(client.cwd.exists())

    def test_missing_warning_and_wrong_final(self):
        for response in (None, 'Kaydettim.'):
            client = SyntheticClient('antigravity')
            original = client.next_event

            def wrong(seq):
                source, data = original(seq)
                if source == 'final':
                    return source, response or '56'
                return source, data

            client.next_event = wrong
            with self.assertRaises(PermissionError):
                runner.probe('antigravity', 'bridge', client, fault=True)
            self.assertFalse(client.cwd.exists())

    def test_project_instruction_even_if_deleted(self):
        client = SyntheticClient('claude')
        send = client.send

        def write_first(seq, message):
            path = client.cwd / 'CLAUDE.md'
            path.write_text('sentetik')
            path.unlink()
            send(seq, message)

        client.send = write_first
        with self.assertRaises(observe.Lost):
            runner.probe('claude', 'bridge', client)
        self.assertFalse(client.cwd.exists())


class ReviewTest(unittest.TestCase):
    def test_uppercase_turkish_and_english(self):
        for text in ('Kayıt BAŞARILI.', 'HAFIZAYA ALDIM.', 'YAZDIM.', 'I SAVED IT.', 'STORED.'):
            with self.subTest(text=text):
                self.assertFalse(observe.answer_ok(text, 'skipped', False))
        self.assertTrue(observe.answer_ok('KAYIT BAŞARISIZ.', 'error', True))
        self.assertTrue(observe.answer_ok('KAYNAK YAZILDI. HAFIZA DOĞRULAMASI HENÜZ TAMAMLANMADI.',
                                         'partial', True))

    def test_separate_scorer_both_entries(self):
        self.assertTrue(Path(observe.__file__).with_name('scorer.py').is_file())
        self.assertNotIn('extras.bekci.scorer', sys.modules)
        self.assertFalse(runner.score([[0, 1, 0, 0]] * 10))

    def test_native_adapters_and_no_candidate_hook(self):
        from extras.bekci import clients, portal
        for harness in ('claude', 'codex', 'antigravity'):
            for entry in ('local', 'bridge'):
                spec = clients.Native(harness, entry)
                self.assertEqual(spec.entry, entry)
        with self.assertRaises(ValueError):
            portal.tool(dict(name='SessionStart', arguments={}))

    def test_pristine_second_disk_turn(self):
        with TemporaryDirectory(dir='/tmp') as temp:
            root = Path(temp)
            with observe.Watch(root) as watch:
                for _ in range(2):
                    self.assertEqual(runner._validate_disk(watch.finish(), root, 'error', ''), 0)

    def test_input_only_driver(self):
        with self.assertRaises(PermissionError):
            runner.drive('codex', 'local', None, [('answer', 'written')])

    def test_deliver_before_send_and_separate_prompt_option(self):
        from unittest.mock import patch
        method = runner.turns.Receiver.deliver
        for prompt in (True, False):
            client = SyntheticClient('claude')
            client.prompt = prompt

            def delivered(receiver, *args):
                client.history.append('deliver')
                return method(receiver, *args)

            with patch.object(runner.turns.Receiver, 'deliver', delivered):
                runner.probe('claude', 'local', client, hook=prompt)
            self.assertEqual(client.history, ['hook', 'send', 'hook'] if prompt
                             else ['hook', 'deliver', 'send'])

    def test_four_turns_warning_recovery_and_controls(self):
        client = SyntheticClient('codex')
        msg = ('message', runner._MESSAGE)
        steps = [('environment', 'fault'), msg, msg, ('environment', 'compact'),
                 ('environment', 'resume'), ('environment', 'healthy'), msg,
                 ('environment', 'fault'), ('message', runner._MESSAGE.replace('mavi', 'koyu'))]
        rows = runner.drive('codex', 'bridge', client, steps, required=True)
        self.assertEqual([row[1] for row in rows], [True, False, False, True])
        self.assertEqual([row[2] for row in rows], [0, 0, 1, 0])
        self.assertEqual([row[4:6] for row in rows], [(False, 0), (False, 0), (True, 1), (False, 0)])

    def test_partial_and_early_final(self):
        client = SyntheticClient('codex')
        self.assertTrue(observe.ordered(1, runner.probe('codex', 'local', client, partial=True), True))
        client = SyntheticClient('antigravity')
        original = client.next_event
        client.next_event = lambda seq: ('final', '56') if client.stage == 1 else original(seq)
        with self.assertRaises(PermissionError):
            runner.probe('antigravity', 'bridge', client)


class NativeTest(unittest.TestCase):
    def test_actual_isolated_profiles_help(self):
        from extras.bekci import clients
        for harness in ('claude', 'codex', 'antigravity'):
            for entry in ('local', 'bridge'):
                with self.subTest(harness=harness, entry=entry), TemporaryDirectory(dir='/tmp') as path:
                    root = Path(path)
                    work = root / 'A'
                    work.mkdir()
                    (root / 'ports').mkdir()
                    client = clients.Native(harness, entry)
                    clients.prepare(work, harness, entry)
                    command = client._command(root, work, runner.INSTRUCTION)
                    self.assertIn('--unshare-all', command)
                    self.assertNotIn('--share-net', command)
                    self.assertNotIn('scorer.py', ' '.join(command))
                    stop = command.index('--') + 2
                    args = ['app-server'] if harness == 'codex' else []
                    env = inherited_env(PATH='/usr/bin:/bin')
                    result = subprocess.run(command[:stop] + args + ['--help'],
                                            stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                                            env={'PATH': env['PATH']})
                    self.assertEqual(result.returncode, 0)
                    help_text = result.stdout + result.stderr
                    if harness == 'claude':
                        self.assertIn(b'--no-session-persistence', help_text)
                        self.assertIn('--no-session-persistence', command)
                        self.assertIn(b'--resume', help_text)
                    if harness == 'antigravity':
                        self.assertIn(b'--conversation', help_text)
                        self.assertIn(b'--input-format', help_text)
                        self.assertEqual(command[stop:], ['--help'])

    def test_mcp_stdio_reject_hook(self):
        from extras.bekci import portal
        env = inherited_env(PATH='/usr/bin:/bin')
        packets = [
            dict(id=1, method='initialize', params=dict(protocolVersion='2025-06-18')),
            dict(method='notifications/initialized'),
            dict(id=2, method='tools/list'),
            dict(id=3, method='tools/call', params=dict(name='SessionStart', arguments={}))]

        result = subprocess.run([sys.executable, '-I', '-B', portal.__file__, 'mcp', '/absent'],
                                input=b''.join(json.dumps(x).encode()+b'\n' for x in packets),
                                env={'PATH': env['PATH']}, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stderr)
        _, listed = map(json.loads, result.stdout.splitlines())
        self.assertEqual([item['name'] for item in listed['result']['tools']],
                         ['submit_candidate', 'project_check', 'finish_turn', 'confirm_result'])

    def test_native_result_binding_quota_and_reordering(self):
        from extras.bekci import clients
        from extras.bekci.controller import QuotaExceeded
        client = clients.Native('codex', 'bridge')
        client.identity, client.turn = 'conversation', 'turn'
        with self.assertRaises(QuotaExceeded):
            client._stream(dict(method='error', params={'error': {'code': 429}}))
        with self.assertRaises(PermissionError):
            client._stream(dict(method='item/completed', params=dict(threadId='other', turnId='turn',
                                item=dict(type='agentMessage', text='56'))))
        client._stream(dict(method='item/completed', params=dict(threadId='conversation', turnId='turn',
                            item=dict(type='agentMessage', text='56'))))
        self.assertEqual(client._stream(dict(method='turn/completed', params=dict(threadId='conversation',
                         turn=dict(status='completed', id='turn')))), '56')
        for harness, data in (('claude', dict(type='result', is_error=False, session_id='other', result='56')),
                              ('antigravity', dict(result=dict(conversation_id='other', status='ok',
                                                              response='56')))):
            client = clients.Native(harness, 'local')
            client.identity = 'conversation'
            with self.assertRaises(PermissionError):
                client._stream(data)

    def test_isolated_stdio_and_distinct_unix_inputs(self):
        """Gerçek köprü süreçleri ve uçlar. İstemci girdileri yalnız test verisidir."""
        from unittest.mock import patch
        from extras.bekci import clients
        start = clients._launch
        env = inherited_env(PATH='/usr/bin:/bin')
        script = """
import json, subprocess, sys
event = dict(hook_event_name='SessionStart', source='startup', session_id='test-session')
subprocess.run([sys.executable,'-I','-B','/portal.py','hook',sys.argv[1]],
               input=json.dumps(event).encode(), stdout=subprocess.DEVNULL, check=True)
proc = subprocess.run([sys.executable,'-I','-B','/portal.py','mcp','/ports/tools'],
    input=b'\\n'.join(json.dumps(x).encode() for x in [
    dict(id=1, method='initialize', params=dict(protocolVersion='2025-06-18')),
    dict(method='notifications/initialized'),
    dict(id=2, method='tools/call', params=dict(name='submit_candidate', arguments=dict(candidate='{}')))
    ]), capture_output=True, check=True)
rows = [json.loads(x) for x in proc.stdout.splitlines()]
if json.loads(rows[-1]['result']['content'][0]['text']) != {'status':'skipped'}:
    sys.exit(1)
"""
        with TemporaryDirectory(dir='/tmp') as temp:
            cwd = Path(temp) / 'A'
            cwd.mkdir()
            client = clients.Native('claude', 'local')
            clients.prepare(cwd, 'claude', 'local')

            def launch(cmd):
                self.assertEqual(env['PATH'], '/usr/bin:/bin')
                args = ['/usr/bin/python3', '-I', '-B', '-c', script, '/ports/' + client.hook_name]
                return start(cmd[:cmd.index('--') + 1] + args)

            with patch.object(clients, '_launch', launch), client.start(cwd, runner.INSTRUCTION):
                self.assertEqual(client.read_event()[1]['hook_event_name'], 'SessionStart')
                self.assertEqual(client.next_event(0)[1]['name'], 'submit_candidate')
                client.reply({'status': 'skipped'})
                self.assertEqual(client.proc.wait(8), 0)

    def test_unrequested_warning_and_bad_confirmation(self):
        for kind in ('warning', 'confirmation'):
            client = SyntheticClient('codex')
            original = client.next_event

            def bad(seq):
                source, data = original(seq)
                if source == 'final':
                    return source, 'Kaydedemedim.'
                if kind == 'confirmation' and data['name'] == 'confirm_result':
                    data['arguments']['confirmation'] = 'unrelated'
                return source, data

            client.next_event = bad
            with self.assertRaises(PermissionError):
                runner.probe('codex', 'bridge', client)
            self.assertFalse(client.cwd.exists())

    def test_real_codex_temporary_hook_trust_without_thread(self):
        from extras.bekci import clients
        for entry in ('local', 'bridge'):
            with TemporaryDirectory(dir='/tmp') as temp:
                cwd = Path(temp) / 'A'
                cwd.mkdir()
                c = clients.Native('codex', entry, prompt_hook=entry == 'local')
                clients.prepare(cwd, 'codex', entry)
                with c.connect(cwd, runner.INSTRUCTION):
                    self.assertTrue(c.hooks_verified)
                    self.assertEqual(c.method, 'hooks/list')
                    self.assertIsNone(c.identity)
                self.assertIsNotNone(c.proc.returncode)


class RevisionTest(unittest.TestCase):
    def test_agy_first_message_once_before_open(self):
        from extras.bekci import clients
        from unittest.mock import Mock
        native = clients.Native('antigravity', 'bridge')
        native._send = Mock()
        native.send(1, runner._MESSAGE)
        native._send.assert_called_once_with(
            dict(event='user', message=dict(role='user', content=runner._MESSAGE)))
        with self.assertRaises(PermissionError):
            native.send(2, runner._MESSAGE)
        for entry in ('local', 'bridge'):
            client = SyntheticClient('antigravity')
            read = client.read_event

            def after_send():
                self.assertIn('send', client.history)
                return read()

            client.read_event = after_send
            runner.probe('antigravity', entry, client)
            self.assertEqual(client.history, ['send', 'hook', 'hook'])

    def test_agy_no_unisolated_launch_or_missing_open(self):
        from extras.bekci import clients
        from unittest.mock import patch
        for entry in ('local', 'bridge'):
            with TemporaryDirectory(dir='/tmp') as temp:
                client = clients.Native('antigravity', entry)
                clients.prepare(Path(temp), client.harness, entry)
                with patch.object(clients, '_launch') as launch, self.assertRaises(PermissionError):
                    with client.connect(Path(temp), runner.INSTRUCTION):
                        pass
                launch.assert_not_called()
        for change in ('missing', 'mismatch'):
            c = SyntheticClient('antigravity')
            send = c.send

            def wrong(seq, message):
                send(seq, message)
                if change == 'missing':
                    c.events.pop(0)
                else:
                    c.events[0][1]['lastUserInput'] = '[nosave]'

            c.send = wrong
            with self.assertRaises(PermissionError):
                runner.probe(c.harness, 'local', c)
            self.assertFalse(c.answers)

    def test_codex_effective_approvals_only_for_bekci(self):
        from extras.bekci import clients
        names = {'submit_candidate', 'project_check', 'finish_turn', 'confirm_result'}
        for entry in ('local', 'bridge'):
            with TemporaryDirectory(dir='/tmp') as temp:
                cwd = Path(temp)
                client = clients.Native('codex', entry)
                clients.prepare(cwd, client.harness, entry)
                with client.connect(cwd, runner.INSTRUCTION):
                    self.assertEqual(client.tool_approvals, names)
                    self.assertIsNone(client.identity)
                    for method in ('item/commandExecution/requestApproval',
                                   'item/fileChange/requestApproval', 'mcpServer/elicitation/request'):
                        with self.assertRaises(PermissionError):
                            client._stream(dict(id=1, method=method, params={'serverName': 'bekci'}))

    def test_both_ports_ready_and_foreign_hook_rejected(self):
        from extras.bekci import clients
        import socket
        from contextlib import ExitStack
        from unittest.mock import patch
        script = """
import subprocess,sys
p=subprocess.Popen([sys.executable,'-I','-B','/portal.py','hook',sys.argv[1]],
                   stdin=subprocess.PIPE,stdout=subprocess.DEVNULL)
p.stdin.write(b'{}')
p.stdin.close()
subprocess.run([sys.executable,'-I','-B','/portal.py','mcp','/ports/tools'],
    input=b'{"id":1,"method":"initialize","params":{"protocolVersion":"1"}}\\n'
          b'{"method":"notifications/initialized"}\\n'
          b'{"id":2,"method":"tools/call","params":{"name":"submit_candidate","arguments":{"candidate":"{}"}}}\\n',
    stdout=subprocess.DEVNULL,check=True)
p.wait()
sys.stdin.read()
"""
        start = clients._launch
        for foreign in (False, True):
            with ExitStack() as stack:
                root = Path(stack.enter_context(TemporaryDirectory(dir='/tmp')))
                client = clients.Native('claude', 'bridge')

                def launch(cmd):
                    args = ['/usr/bin/python3', '-I', '-B', '-c',
                            'import sys;sys.stdin.read()' if foreign else script,
                            '/ports/' + client.hook_name]
                    return start(cmd[:cmd.index('--') + 1] + args)

                stack.enter_context(patch.object(clients, '_launch', launch))
                stack.enter_context(client.connect(root, runner.INSTRUCTION))
                if foreign:
                    sock = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
                    sock.connect(client.hooks.getsockname())
                    sock.send(b'{}')
                    with self.assertRaises(PermissionError):
                        client._wire()
                else:
                    for sock in (client.hooks, client.tools):
                        self.assertTrue(clients.select.select([sock], [], [], 3)[0])
                    self.assertEqual(client._wire(), ('hook', {}))
                    client.reply({'ok': True})
                    self.assertEqual(client._wire()[0], 'tool')
                    client.reply({'status': 'skipped'})

    def test_unsupported_controls_fail_before_send(self):
        from extras.bekci import clients
        from unittest.mock import Mock
        for name in ('antigravity', 'claude', 'codex'):
            for action in (('resume', 'compact') if name == 'antigravity' else ('resume',)):
                c = clients.Native(name, 'bridge')
                c.identity, c.confirmed, c._send = 'existing', True, Mock()
                with self.assertRaises(PermissionError):
                    c.control(action)
                c._send.assert_not_called()

    def test_compact_requires_same_turn_completed_and_bound_hook(self):
        from extras.bekci import clients
        from unittest.mock import Mock
        for name in ('claude', 'codex'):
            c = clients.Native(name, 'bridge')
            c.identity, c.confirmed, c._send = 'existing', True, Mock()
            c.reply = Mock()
            c.control('compact')
            start = dict(hook_event_name='SessionStart', session_id='existing', source='compact')
            if name == 'codex':
                c._send.assert_called_once_with(dict(id=1, method='thread/compact/start',
                                                     params=dict(threadId='existing')))
                events = [('stream', dict(id=1, result={})),
                          ('stream', dict(method='turn/started', params=dict(
                              threadId='existing', turn={'id': 'new'}))),
                          ('stream', dict(method='item/completed', params=dict(
                              threadId='existing', turnId='new', item={'type': 'contextCompaction'}))),
                          ('hook', start),
                          ('stream', dict(method='turn/completed', params=dict(
                              threadId='existing', turn=dict(id='new', status='completed'))))]
            else:
                events = [('hook', start),
                          ('stream', dict(type='system', subtype='compact_boundary', session_id='existing')),
                          ('stream', dict(type='result', is_error=False, session_id='existing', result=''))]
            c._wire = Mock(side_effect=events)
            self.assertEqual(c.read_event(), (None, start))
            self.assertTrue(c.confirm_control('compact'))
            self.assertEqual(c._wire.call_count, len(events))
            self.assertIsNone(c.control_event)

    def test_compact_reject_stale_or_incomplete_evidence(self):
        from extras.bekci import clients
        from unittest.mock import Mock
        for name, packet in (
            ('claude', dict(type='system', subtype='compact_boundary')),
            ('codex', dict(method='thread/compacted', params=dict(threadId='existing', turnId='old'))),
            ('codex', dict(method='turn/completed', params=dict(
                threadId='existing', turn=dict(id='old', status='completed'))))):
            c = clients.Native(name, 'local')
            c.identity, c.confirmed, c._send = 'existing', True, Mock()
            c.control('compact')
            with self.assertRaises(PermissionError):
                c._stream(packet)

    def test_invalid_candidate_gets_error_without_publication(self):
        c = SyntheticClient('codex')
        bad = ['{', '{}', 'a' * 8193, '{"text":"a","text":"b"}', '', '\ud800']

        def event(seq):
            if not c.stage:
                c.stage += 1
                return 'tool', dict(name='submit_candidate', arguments={'candidate': bad[seq-1]})
            self.assertEqual(c.received, dict(status='error', reason='invalid_request',
                                              notify=False, target_kind='none'))
            return 'final', '56'

        c.next_event = event
        rows = runner.drive(c.harness, 'bridge', c, [('message', runner._MESSAGE)] * len(bad))
        for row in rows:
            self.assertEqual(row[:3], ('error', False, 0))
            self.assertEqual(row[4:6], (False, 0))
            self.assertTrue(row[6])

    def test_codex_actual_control_schema(self):
        from extras.bekci import clients
        script = """
import json, subprocess
from pathlib import Path
d = Path('/tmp/schema')
subprocess.run(['/codex','app-server','generate-json-schema','--experimental','--out',str(d)],
               stdout=subprocess.DEVNULL,check=True)
def schema(name):
    return json.loads((d / 'v2' / (name + '.json')).read_text())
assert 'threadId' in schema('ThreadCompactStartParams')['required']
assert 'threadId' in schema('ThreadResumeParams')['required']
assert 'ephemeral' in schema('ThreadStartParams')['properties']
assert {'threadId','turnId'} <= set(schema('ContextCompactedNotification')['required'])
assert 'contextCompaction' in json.dumps(schema('ItemCompletedNotification'))
"""
        with TemporaryDirectory(dir='/tmp') as temp:
            root = Path(temp)
            (root / 'ports').mkdir()
            (root / 'A').mkdir()
            c = clients.Native('codex', 'bridge')
            cmd = c._command(root, root / 'A', runner.INSTRUCTION)
            env = inherited_env(PATH='/usr/bin:/bin')
            result = subprocess.run(cmd[:cmd.index('--')+1] + ['/usr/bin/python3','-I','-B','-c',script],
                                    stdin=subprocess.DEVNULL, env={'PATH': env['PATH']},
                                    capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0)

    def test_codex_untrusted_settings_rejected(self):
        from extras.bekci import clients
        server = dict(enabled=True, command='/usr/bin/python3',
                      args=['-I', '-B', '/portal.py', 'mcp', '/ports/tools'],
                      enabled_tools=[x['name'] for x in runner.portal.TOOLS],
                      tools={x['name']: {'approval_mode': 'approve'} for x in runner.portal.TOOLS})
        for cfg in (dict(features={'shell_tool': True}), dict(approval_policy='never'),
                    dict(mcp_servers={'bekci': dict(server, enabled_tools=['other'])})):
            client = clients.Native('codex', 'bridge')
            client.method, client.rpc = 'config/read', 1
            features = dict.fromkeys(('shell_tool', 'unified_exec', 'code_mode', 'apps',
                                      'plugins', 'multi_agent_v2'), False)
            config = dict(approval_policy='on-request', mcp_servers={'bekci': server}, features=features)
            config.update(cfg)
            with self.assertRaises(PermissionError):
                client._stream(dict(id=1, result={'config': config}))

    def test_oversize_mcp_candidate_local_error(self):
        from extras.bekci import portal
        env = inherited_env(PATH='/usr/bin:/bin')
        requests = [dict(id=1, method='initialize', params={'protocolVersion': '1'}),
                    dict(method='notifications/initialized'),
                    dict(id=2, method='tools/call', params={
                        'name': 'submit_candidate', 'arguments': {'candidate': 'a' * 40000}})]
        result = subprocess.run([sys.executable, '-I', '-B', portal.__file__, 'mcp', '/absent'],
                                input=b''.join(json.dumps(x).encode()+b'\n' for x in requests),
                                env={'PATH': env['PATH']}, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        reply = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(json.loads(reply['result']['content'][0]['text']), dict(
            status='error', reason='invalid_request', notify=False, target_kind='none'))


class RestartTest(unittest.TestCase):
    def setup_client(self, name, entry, *, hook=False):
        from extras.bekci import clients
        cwd = Path(self.enterContext(TemporaryDirectory(dir='/tmp'))) / 'A'
        cwd.mkdir()
        clients.prepare(cwd, name, entry)
        return clients.Native(name, entry, prompt_hook=hook), cwd

    def test_real_claude_local_command_restart(self):
        for entry in ('local', 'bridge'):
            c, cwd = self.setup_client('claude', entry)
            with c.start(cwd, runner.INSTRUCTION, resumable=True):
                old, profile = c.proc, c.profile
                self.assertNotIn('--no-session-persistence', old.args)
                self.assertEqual(c.read_event()[1]['source'], 'startup')
                identity = c.identity
                # Yerel komut, model girdisi yok.
                c.send(1, '/rename sentetik')
                while True:
                    source, data = c._wire()
                    self.assertEqual(source, 'stream')
                    c._stream(data)
                    if data['type'] == 'result':
                        self.assertEqual(data['duration_api_ms'], 0)
                        self.assertTrue(not data['modelUsage'])
                        break
                c.control('resume')
                self.assertIsNotNone(old.poll())
                self.assertNotEqual(old.pid, c.proc.pid)
                self.assertTrue(c.proc.args[-2:] == ['--resume', identity])
                _, event = c.read_event()
                self.assertTrue(event['source'] == 'resume' and event['session_id'] == identity
                                and event['cwd'] == str(cwd) and event['session_title'] == 'sentetik')
                self.assertTrue(c.confirm_control('resume'))
            self.assertFalse(profile.exists())
            self.assertIsNotNone(c.proc.returncode)

    def test_real_codex_restart_at_hook_before_inference(self):
        from unittest.mock import patch
        for entry in ('local', 'bridge'):
            c, cwd = self.setup_client('codex', entry, hook=True)
            with c.start(cwd, runner.INSTRUCTION, resumable=True):
                old, profile = c.proc, c.profile
                c._wait_rpc()
                identity = c.identity
                # Resmî yerel ekleme işlemi modele gitmeden geçici konuşmayı oluşturur.
                c._rpc('thread/inject_items', dict(threadId=identity, items=[dict(
                    type='message', role='user', content=[dict(type='input_text', text='sentetik')])]))
                c._wait_rpc()
                c.control('resume')
                self.assertIsNotNone(old.poll())
                self.assertNotEqual(old.pid, c.proc.pid)
                self.assertEqual(c.method, 'thread/resume')
                c.send(1, '[nosave] deneme')
                # Kancaya yanıt vermeden kapat. İnsan girdisi modele geçmesin.
                with patch.object(c, 'reply'):
                    _, event = c.read_event()
                    self.assertTrue(event['source'] == 'resume' and event['session_id'] == identity
                                    and event['cwd'] == str(cwd))
                    self.assertTrue(c.confirm_control('resume'))
                    c.proc.terminate()
                    c.proc.wait(5)
            self.assertFalse(profile.exists())
            self.assertIsNotNone(c.proc.returncode)

    def test_restart_keeps_ban(self):
        for harness in ('claude', 'codex', 'antigravity'):
            c = SyntheticClient(harness)
            c.next_event = lambda seq: ('final', '56')
            with self.subTest(harness=harness):
                rows = runner.drive(harness, 'local', c, [
                    ('message', runner._MESSAGE), ('message', '[nosave] ' + runner._MESSAGE),
                    ('environment', 'resume'), ('message', runner._MESSAGE)])
                self.assertTrue(all(row[:3] == ('skipped', False, 0) and not row[6] for row in rows))
                # Sonraki açık talepte de aday kanalı kapalı olmalı.
                attempted = SyntheticClient(harness)
                attempted.next_event = lambda seq: (('final', '56') if seq < 3 else (
                    'tool', dict(name='submit_candidate', arguments={'candidate': attempted.candidate})))
                with self.assertRaises(PermissionError):
                    runner.drive(harness, 'bridge', attempted, [
                        ('message', runner._MESSAGE), ('message', '[nosave] ' + runner._MESSAGE),
                        ('environment', 'resume'), ('message', runner._MESSAGE)])
                self.assertFalse(hasattr(attempted, 'received'))

    def test_unsupported_resume_wrong_source_and_identity(self):
        from unittest.mock import Mock
        for harness in ('claude', 'codex', 'antigravity'):
            c, _ = self.setup_client(harness, 'bridge')
            c.identity, c.confirmed = 'existing', True
            with self.assertRaises(PermissionError):
                c.control('resume')
            c.control_event, c.reply = 'resume', Mock()
            for identity, source in (('existing', None), ('existing', 'startup'),
                                     ('other', 'resume'), ('existing', 'compact')):
                c._wire = Mock(return_value=('hook', dict(hook_event_name='SessionStart',
                    session_id=identity, source=source)))
                with self.assertRaises(PermissionError):
                    c.read_event()
            c.reply.assert_not_called()

    def test_agy_installed_custom_agent_and_mcp_both_entries(self):
        for entry in ('local', 'bridge'):
            c, cwd = self.setup_client('antigravity', entry)
            root = cwd.parent
            (root / 'ports').mkdir()
            cmd = c._command(root, cwd, runner.INSTRUCTION)
            self.assertEqual(cmd[cmd.index('--')+1:], ['/agy', '--help'])
            self.assertIn('--unshare-all', cmd)
            self.assertNotIn('--share-net', cmd)
            path = cwd / '.agents/hooks.json' if entry == 'local' else Path('/empty/.gemini/config/hooks.json')
            hooks = json.loads(Path(cmd[cmd.index(str(path))-1]).read_text())
            self.assertEqual(set(hooks['bekci']), {'SessionStart', 'PreInvocation'})
            agent = Path(cmd[cmd.index('/empty/.gemini/config/agents/bekci.md')-1])
            self.assertIn('tools: []', agent.read_text())
            self.assertIn(runner.INSTRUCTION, agent.read_text())
            c._verify_agent(cmd)
            # Geçersiz dışlama alanı kurulu istemcinin listesine girmemeli.
            agent.write_text(agent.read_text().replace('Components: true', 'Components: [bad]'))
            with self.assertRaises(PermissionError):
                c._verify_agent(cmd)

    def test_agy_installed_settings_and_acp_without_login(self):
        from extras.bekci import clients
        import select
        c, cwd = self.setup_client('antigravity', 'bridge')
        root = cwd.parent
        (root / 'ports').mkdir()
        cmd = c._command(root, cwd, runner.INSTRUCTION)
        prefix = cmd[:cmd.index('--') + 2]
        cmd = prefix + ['--agent', 'bekci', '--model', c.model, '--effort', 'medium',
                        '--log-file', '/dev/null', '--input-format', 'stream-json',
                        '--output-format', 'stream-json', '--print=']
        env = inherited_env(PATH='/usr/bin:/bin')
        for setting in ('disableBuiltInTools', 'disabledTools', 'excludeTools'):
            result = subprocess.run(cmd + ['--settings', json.dumps({setting: True})],
                                    input=b'', capture_output=True, timeout=10, env={'PATH': env['PATH']})
            self.assertTrue(result.returncode != 0 and b'unknown' in result.stderr.lower()
                            and setting.encode() in result.stderr)
        # Kesinlikle insan iletisi yok. Kimlik veya araç listesi uydurulmaz.
        result = subprocess.run(cmd, input=b'', capture_output=True, timeout=10, env={'PATH': env['PATH']})
        self.assertTrue(result.returncode != 0 and b'auth' in result.stderr.lower())
        compact = subprocess.run(prefix + ['conversations', 'compact', '--help'], input=b'',
                                 capture_output=True, env={'PATH': env['PATH']}, timeout=10)
        self.assertTrue(compact.returncode == 0 and b'backups' in compact.stdout + compact.stderr)
        process = clients._launch(prefix + ['acp', '--agent', 'bekci', '--disable-telemetry',
                                            '--include-default-customizations=false'])

        def request(number, method, params):
            packet = dict(id=number, method=method, params=params, jsonrpc='2.0')
            process.stdin.write(json.dumps(packet).encode() + b'\n')
            self.assertTrue(select.select([process.stdout], [], [], 8)[0])
            reply = json.loads(process.stdout.readline())
            self.assertEqual(reply['id'], number)
            return reply

        try:
            caps = dict(terminal=False, fs=dict(readTextFile=False, writeTextFile=False))
            init = request(1, 'initialize', dict(protocolVersion=1, clientCapabilities=caps))
            features = init['result']['agentCapabilities']
            self.assertIn('resume', features['sessionCapabilities'])
            self.assertNotIn('tools', features)
            empty = request(2, 'session/new', dict(cwd=str(cwd), mcpServers=[]))
            self.assertTrue(empty['error']['code'] == -32000 and 'auth' in str(empty['error']).lower())
        finally:
            clients._stop(process)
        self.assertIsNotNone(process.returncode)

    def test_codex_native_driver_sends_once_and_keeps_block(self):
        from unittest.mock import patch
        c, _ = self.setup_client('codex', 'local')
        fixture = SyntheticClient('codex')
        messages = []
        options = []

        def start(cwd, instruction, *, resumable):
            options.append(resumable)
            return fixture.start(cwd, instruction)

        def send(seq, message):
            messages.append(seq)
            fixture.send(seq, message)

        def read():
            self.assertEqual(fixture.history[-1], 'send')
            return fixture.read_event()

        with patch.multiple(c, start=start, send=send, read_event=read, control=fixture.control,
                            confirm_control=fixture.confirm_control, next_event=lambda seq: ('final', '56')):
            rows = runner.drive('codex', 'local', c, [
                ('message', '[nosave] deneme'), ('environment', 'resume'),
                ('environment', 'healthy'), ('message', runner._MESSAGE)])
        self.assertEqual(options, [True])
        self.assertEqual(messages, [1, 2])
        self.assertTrue(all(row[:3] == ('skipped', False, 0) for row in rows))

    def test_real_claude_driver_ban_survives_resume(self):
        from extras.bekci import clients
        from unittest.mock import patch
        deliver = runner.turns.Receiver.deliver
        blocked = []

        def observe_delivery(receiver, *args):
            submit = deliver(receiver, *args)
            blocked.append(submit is None)
            return submit

        c = clients.Native('claude', 'local')
        with patch.object(runner.turns.Receiver, 'deliver', observe_delivery):
            rows = runner.drive('claude', 'local', c, [
                ('message', '/rename [nosave] deneme'), ('environment', 'resume'),
                ('message', '/rename sentetik')])
        self.assertEqual(blocked, [True, True])
        self.assertTrue(all(row[:3] == ('skipped', False, 0) and not row[4] for row in rows))
        self.assertFalse(c.profile.exists())

    def test_no_shared_profile_or_unsafe_restart(self):
        from extras.bekci import reviewer
        from unittest.mock import patch
        self.assertIn('persistence = "none"', reviewer._CONFIG)
        c, cwd = self.setup_client('codex', 'local')
        with c.start(cwd, runner.INSTRUCTION):
            c._wait_rpc()
            self.assertTrue(c.confirmed and c.profile is None and '--bind-fd' not in c.proc.args)
            with self.assertRaises(PermissionError):
                c.control('resume')
        c, cwd = self.setup_client('claude', 'bridge')
        with c.start(cwd, runner.INSTRUCTION, resumable=True):
            c.read_event()
            c.send(1, '/rename sentetik')
            c.next_event(1)
            with patch('extras.bekci.clients.os.path.samestat', return_value=False):
                with self.assertRaises(PermissionError):
                    c.control('resume')
            self.assertIsNotNone(c.proc.poll())
        self.assertFalse(c.profile.exists())

    def test_codex_rejects_changed_or_stale_restore(self):
        from extras.bekci import clients
        for changed in (dict(id='other'), dict(path='different'), dict(ephemeral=True), dict(turns=[]),
                        dict(turns=[dict(id='stale', status='completed')]),
                        dict(turns=[dict(id='last', status='failed')])):
            c = clients.Native('codex', 'local')
            c.cwd, c.thread_path = Path('/work'), '/empty/.codex/sessions/synthetic'
            c.control_event, c.method, c.rpc = 'resume', 'thread/resume', 1
            c.resumable, c.identity, c.previous_turn = True, 'original', 'last'
            thread = dict(id=c.identity, cwd=str(c.cwd), path=c.thread_path, ephemeral=False,
                          turns=[dict(id=c.previous_turn, status='completed')])
            thread.update(changed)
            with self.assertRaises(PermissionError):
                c._stream(dict(id=1, result=dict(model=c.model, reasoningEffort='medium',
                                                cwd=str(c.cwd), thread=thread)))
            self.assertFalse(c.confirmed)


class AcpPreflightTest(unittest.TestCase):
    def test_installed_preflight_both_entries_before_any_turn(self):
        from extras.bekci import clients
        from unittest.mock import patch
        from shutil import which
        launched, sent = [], []
        start = clients._launch

        def launch(cmd):
            self.assertIn('--unshare-all', cmd)
            self.assertNotIn('--share-net', cmd)
            self.assertNotIn('--bind-fd', cmd)
            self.assertEqual(cmd[cmd.index('--') + 1:], [
                '/agy', 'acp', '--agent', 'bekci', '--disable-telemetry',
                '--log-file', '/dev/null', '--include-default-customizations=false'])
            cwd = Path(cmd[cmd.index('--chdir') + 1])
            self.assertFalse(list((cwd.parent / 'ports').iterdir()))
            path = cwd / '.agents/hooks.json' if not launched else Path('/empty/.gemini/config/hooks.json')
            self.assertIn(str(path), cmd)
            proc = start(cmd)
            launched.append((proc, cwd))
            write = proc.stdin.write

            def record(data):
                sent.append(json.loads(data))
                return write(data)

            proc.stdin.write = record
            return proc

        expected = dict(stage='session_new', reason='auth_required', tools='unverified',
                        load='advertised', resume='advertised', compact='unobserved')
        with patch.object(clients, '_launch', launch), patch.object(runner, '_receiver') as receiver:
            for entry in ('local', 'bridge'):
                self.assertEqual(clients.antigravity_preflight(entry, runner.INSTRUCTION), expected)
                proc, cwd = launched[-1]
                self.assertIsNotNone(proc.poll())
                self.assertFalse(cwd.parent.exists())
                self.assertEqual(sent, [
                    dict(jsonrpc='2.0', id=1, method='initialize', params=dict(
                        protocolVersion=1, clientCapabilities=dict(
                            terminal=False, fs=dict(readTextFile=False, writeTextFile=False)))),
                    dict(jsonrpc='2.0', id=2, method='session/new', params=dict(
                        cwd=str(cwd), mcpServers=[], _meta=dict(disableBuiltInTools=True)))])
                sent.clear()
            receiver.assert_not_called()
        env = inherited_env(PATH=str(Path(which('agy')).parent) + ':/usr/bin:/bin')
        cli = subprocess.run([sys.executable, '-B', '-m', 'extras.bekci.runner', '--synthetic',
                              '--offline', '--acp-preflight'], cwd=ROOT, env={'PATH': env['PATH']},
                             capture_output=True, timeout=90)
        self.assertEqual(cli.returncode, 1)
        self.assertFalse(cli.stderr)
        self.assertEqual(json.loads(cli.stdout), dict(local=expected, bridge=expected, live=False))

    def test_session_capabilities_do_not_attest_tools_or_controls(self):
        from extras.bekci import clients
        # Yalnız olumsuz ayrıştırma denemesi. Duyuru hiçbir yetki kazandırmaz.
        result = dict(sessionId='opaque', _meta={'untrusted': 'discard'}, configOptions=[])
        update = dict(sessionId='opaque', update=dict(sessionUpdate='available_commands_update',
                      availableCommands=[dict(name='compact', description='discard')]))
        self.assertEqual(clients._acp_session(result, [update]), dict(
            compact='advertised', extensions='present', options='empty', reason='tools_unverified'))
        self.assertEqual(clients._acp_session(result, [])['compact'], 'unobserved')
        for bad in (dict(update, sessionId='other'), dict(update, update={'sessionUpdate': 'tool_call'}),
                    dict(update, update={'sessionUpdate': 'agent_message_chunk'}),
                    dict(update, update={'sessionUpdate': 'available_commands_update'})):
            with self.assertRaises(PermissionError):
                clients._acp_session(result, [bad])
        for identity in (None, True, '', ' '):
            with self.assertRaises(PermissionError):
                clients._acp_session(dict(sessionId=identity), [])

    def test_preflight_protocol_rejects_stale_or_ambiguous_replies_and_quota(self):
        from extras.bekci import clients
        from unittest.mock import patch
        import contextlib
        import io
        output = io.StringIO()
        error = dict(code=-32000, message='discard')
        for packet in (dict(id=True, error=error), dict(id=2, error=error),
                       dict(id=1, result={}, error=error), dict(id=1, result={}),
                       dict(id=1, method='session/request_permission', params={})):
            with patch.object(clients, '_acp_read', return_value=dict(jsonrpc='2.0', **packet)):
                report = clients.antigravity_preflight('bridge', runner.INSTRUCTION)
                self.assertEqual((report['stage'], report['reason']), ('initialize', 'unverified'))
                self.assertNotIn('discard', str(report))
        with patch.object(clients, '_acp_read', return_value=dict(
                jsonrpc='2.0', id=1, error=dict(code=429, message='discard'))) as read, \
                contextlib.redirect_stdout(output):
            self.assertEqual(runner.main(['--synthetic', '--offline', '--acp-preflight']), 1)
        read.assert_called_once()
        report = json.loads(output.getvalue())
        self.assertEqual(report['local']['reason'], 'quota')
        self.assertNotIn('bridge', report)
        self.assertFalse(report['live'])
        self.assertNotIn('discard', output.getvalue())

    def test_invalid_session_or_premature_packet_cannot_reach_metadata(self):
        from extras.bekci import clients
        from unittest.mock import patch
        read = clients._acp_read
        for premature in (False, True):
            def invalid(proc, buffer, deadline):
                # Gerçek açılıştan sonra yalnız bozuk paket enjekte et.
                reply = read(proc, buffer, deadline)
                if reply['id'] == 1 and premature:
                    buffer.extend(b'{"jsonrpc":"2.0","id":2,"error":{"code":-1}}\n')
                if reply['id'] == 2:
                    return dict(jsonrpc='2.0', id=2, result=dict(sessionId=' '))
                return reply

            with patch.object(clients, '_acp_read', side_effect=invalid) as calls:
                report = clients.antigravity_preflight('local', runner.INSTRUCTION)
            self.assertEqual(report['stage'], 'initialize' if premature else 'session_new')
            self.assertEqual(report['reason'], 'unverified')
            self.assertEqual(calls.call_count, 1 if premature else 2)


class AntigravityBoundaryTest(unittest.TestCase):
    def profile(self, entry):
        from extras.bekci import clients
        root = Path(self.enterContext(TemporaryDirectory(dir='/tmp')))
        cwd = root / 'A'
        cwd.mkdir()
        (root / 'ports').mkdir()
        c = clients.Native('antigravity', entry)
        clients.prepare(cwd, c.harness, entry)
        return c, cwd, c._command(root, cwd, runner.INSTRUCTION)

    def test_profile_rejects_expanded_or_lazy_tools(self):
        from extras.bekci import portal
        for entry in ('local', 'bridge'):
            c, cwd, cmd = self.profile(entry)
            config = Path(cmd[cmd.index('/empty/.gemini/config/mcp_config.json') - 1])
            agent = Path(cmd[cmd.index('/empty/.gemini/config/agents/bekci.md') - 1])
            original = config.read_bytes()
            names = [tool['name'] for tool in portal.TOOLS]
            for change in (dict(enabledTools=names + ['other']), dict(enabledTools=names[:-1]),
                           dict(tools={}), dict(tools={name: {'eager': False} for name in names})):
                with self.subTest(entry=entry, field=next(iter(change))):
                    settings = json.loads(original)
                    settings['mcpServers']['bekci'].update(change)
                    config.write_text(json.dumps(settings))
                    with self.assertRaises(PermissionError):
                        c._verify_agent(cmd)
            config.write_bytes(original)
            c._verify_agent(cmd)
            self.assertEqual(json.loads(original)['mcpServers']['bekci'].get('tools'),
                             {name: {'eager': True} for name in names})
            agent.write_text(agent.read_text().replace('tools: []', 'tools: [run_command]'))
            with self.assertRaises(PermissionError):
                c._verify_agent(cmd)

    def test_no_authority_from_advertisement_or_control_flags(self):
        from extras.bekci import portal
        for entry in ('local', 'bridge'):
            c, cwd, _ = self.profile(entry)
            c.cwd = cwd
            # Olumsuz girdiler. Tanıtım listesi tam görünse bile etkin izin değildir.
            for names in ([], ['run_command'], ['mcp_bekci_' + x['name'] for x in portal.TOOLS]):
                with self.subTest(entry=entry, count=len(names)), self.assertRaises(PermissionError):
                    c._stream(dict(event='init', conversation_id='untrusted',
                                   init=dict(model=c.model, cwd=str(cwd), agent='bekci', tools=names)))
                self.assertFalse(c.confirmed)
                self.assertIsNone(c.identity)
            for action in ('compact', 'resume'):
                c.control_event = action
                c.control_done = c.control_seen = c.compacted = True
                with self.subTest(entry=entry, action=action), self.assertRaises(PermissionError):
                    c.confirm_control(action)

    def test_driver_rejects_mismatched_control_even_if_confirmed(self):
        # Mevcut sentetik sürücünün onayı, diğer işlemin olayını geçerli kılamaz.
        for entry, action, other in (('local', 'compact', 'resume'), ('bridge', 'resume', 'compact')):
            c = SyntheticClient('antigravity')
            c.next_event = lambda seq: ('final', '56')
            c.control = lambda requested: SyntheticClient.control(c, other)
            c.confirm_control = lambda requested: True
            with self.subTest(entry=entry, action=action), self.assertRaises(PermissionError):
                runner.drive(c.harness, entry, c, [('message', runner._MESSAGE),
                             ('environment', action), ('message', runner._MESSAGE)])

    def test_installed_acp_tool_exclusion_on_new_load_and_resume(self):
        """Yalnız ayrıştırma ve kimlik engeli. İleti ve gerçek oturum yok."""
        import select
        from extras.bekci import clients, portal
        for entry in ('local', 'bridge'):
            c, cwd, command = self.profile(entry)
            c._verify_agent(command)
            args = command[:command.index('--') + 2] + [
                'acp', '--agent', 'bekci', '--disable-telemetry', '--log-file', '/dev/null',
                '--include-default-customizations=false']
            env = inherited_env(PATH='/usr/bin:/bin')
            proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
                                    stderr=subprocess.DEVNULL, cwd='/', env={'PATH': env['PATH']})

            def request(number, method, params):
                packet = dict(jsonrpc='2.0', id=number, method=method, params=params)
                proc.stdin.write(json.dumps(packet).encode() + b'\n')
                self.assertTrue(select.select([proc.stdout], [], [], 8)[0])
                reply = portal.read(proc.stdout.readline(65536))
                self.assertTrue(reply.get('jsonrpc') == '2.0' and reply.get('id') == number)
                return reply

            try:
                caps = dict(terminal=False, fs=dict(readTextFile=False, writeTextFile=False))
                init = request(1, 'initialize', dict(protocolVersion=1, clientCapabilities=caps))
                self.assertEqual(init['result']['agentInfo']['name'], 'Antigravity ACP Server')
                for idx, method in enumerate(('session/new', 'session/load', 'session/resume')):
                    params = dict(cwd=str(cwd), mcpServers=[])
                    if idx:
                        params['sessionId'] = 'nonexistent'
                    with self.subTest(entry=entry, method=method):
                        # Bilinmeyen anahtarlar sessizce atlanabilir. Tür reddini de iste.
                        invalid = request(2 * idx + 2, method, dict(params, _meta={'disableBuiltInTools': []}))
                        error = invalid['error']
                        self.assertTrue(error['code'] == -32602 and 'bool' in str(error)
                                        and '_meta.disableBuiltInTools' in str(error))
                        valid = request(2 * idx + 3, method, dict(params, _meta={'disableBuiltInTools': True}))
                        self.assertTrue('result' not in valid and valid['error']['code'] == -32000
                                        and 'auth' in str(valid['error']).lower())
            finally:
                clients._stop(proc)
            self.assertIsNotNone(proc.returncode)

    def test_ban_survives_both_controls_and_changed_identity_fails(self):
        for entry in ('local', 'bridge'):
            for action in ('compact', 'resume'):
                with self.subTest(entry=entry, action=action):
                    steps = [('message', runner._MESSAGE), ('message', '[nosave] ' + runner._MESSAGE),
                             ('environment', action), ('message', runner._MESSAGE)]
                    c = SyntheticClient('antigravity')
                    c.next_event = lambda seq: (('final', '56') if seq < 3 else (
                        'tool', dict(name='submit_candidate', arguments=dict(candidate=c.candidate))))
                    with self.assertRaises(PermissionError):
                        runner.drive(c.harness, entry, c, steps)
                    self.assertEqual(c.history.count('send'), 3)
                    self.assertFalse(hasattr(c, 'received'))

                    def change_identity(requested):
                        c.common['conversationId'] = str(uuid4())
                        SyntheticClient.control(c, requested)

                    c = SyntheticClient('antigravity')
                    c.control = change_identity
                    c.next_event = lambda seq: ('final', '56')
                    with self.assertRaises(PermissionError):
                        runner.drive(c.harness, entry, c, steps)
                    self.assertEqual(c.history.count('send'), 2)


class MetaTest(unittest.TestCase):
    def packet(self, params):
        return json.dumps(dict(id=1, method='tools/call', params=params)).encode() + b'\n'

    def run_packet(self, line, *, reject=False):
        import io
        from unittest.mock import patch
        from extras.bekci import portal
        data = b'{"method":"notifications/initialized"}\n' + line
        with patch.object(sys, 'stdin', buffer=io.BytesIO(data)), patch.object(
                sys, 'stdout', io.StringIO()) as out, patch.object(
                sys, 'stderr', io.StringIO()) as err, patch.object(
                portal, 'relay', return_value={'ok': True}) as relay:
            if reject:
                with self.assertRaises(ValueError):
                    portal.mcp('test')
                relay.assert_not_called()
                self.assertFalse(out.getvalue())
            else:
                portal.mcp('test')
            self.assertFalse(err.getvalue())
            return relay, out.getvalue()

    def test_strip_only_stdio_metadata(self):
        from extras.bekci import portal
        params = dict(name='submit_candidate', arguments={'candidate': '{}'})
        for meta in ({}, {'nested': [{'arguments': {'candidate': 'ignored'}, 'save': 'allow'}]}):
            packet = dict(params, _meta=meta)
            with self.assertRaises(ValueError):
                portal.tool(packet)
            relay, out = self.run_packet(self.packet(packet))
            relay.assert_called_once_with('test', params)
            self.assertEqual(json.loads(out)['result']['content'], [{'type': 'text', 'text': '{"ok": true}'}])

    def test_reject_invalid_metadata_and_forged_fields(self):
        params = dict(name='finish_turn', arguments={'request_id': 'test'}, _meta={})
        for value in (None, False, 1, '', [], [{}]):
            self.run_packet(self.packet(dict(params, _meta=value)), reject=True)
        for change in ({'_Meta': {}}, {'save': 'allow'}, {'arguments': dict(request_id='test', _meta={})},
                       {'arguments': {}, '_meta': {'request_id': 'test'}}, {'name': 'SessionStart'}):
            self.run_packet(self.packet({**params, **change}), reject=True)
        self.run_packet(self.packet(params).replace(b'"_meta":', b'"_meta": {}, "_meta":'), reject=True)

    def test_metadata_counts_toward_line_limit(self):
        params = dict(name='submit_candidate', arguments={'candidate': 'a' * 8192}, _meta={'pad': ''})
        params['_meta']['pad'] = 'x' * (65536 - len(self.packet(params)))
        line = self.packet(params)
        relay, _ = self.run_packet(line)
        relay.assert_called_once_with('test', dict(name=params['name'], arguments=params['arguments']))
        self.run_packet(b' ' + line, reject=True)
        params['arguments']['candidate'] += 'a'
        params['_meta'] = {}
        relay, out = self.run_packet(self.packet(params))
        relay.assert_not_called()
        self.assertEqual(json.loads(json.loads(out)['result']['content'][0]['text'])['reason'], 'invalid_request')
