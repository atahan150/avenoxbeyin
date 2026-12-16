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
        self.events.append((None, dict(self.common, hook_event_name='SessionStart', source=action)))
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
