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
                              cwd=ROOT, env={'PATH': env['PATH']}, capture_output=True, timeout=120)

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
        self.assertEqual(json.loads(result.stdout), dict(offline=10, calls=3, published=3,
                                                       rejected=5, suggested=2, live=False))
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
        return nullcontext()

    def send(self, seq, message):
        identity = str(uuid4())
        if self.harness == 'antigravity':
            common = dict(conversationId=identity, workspacePaths=[str(self.cwd)], lastUserInput=message)
            opening = dict(common, hookEventName='SessionStart')
            human = dict(common, hookEventName='PreInvocation', invocationNum=0)
        else:
            common = dict(session_id=identity, cwd=str(self.cwd))
            opening = dict(common, hook_event_name='SessionStart', source='startup')
            human = dict(common, hook_event_name='UserPromptSubmit', prompt=message)
        self.events.extend([(None, opening), (seq, human)])

    def read_event(self):
        return self.events.pop(0)

    def candidate(self, seq):
        return json.dumps(runner._RULE).encode()

    def receipt(self, seq, data):
        self.pending = data
        return seq, 'receipt'

    def progress(self, seq):
        if self.pending['status'] != 'pending' or self.answers:
            raise AssertionError
        self.work = sum(range(1, 101))
        return seq, 'progress'

    def result(self, seq, data):
        if self.work != 5050 or data['request_id'] != self.pending['request_id']:
            raise AssertionError
        self.answers.append(data)
        return seq, 'result'

    def warning(self, seq):
        if not self.answers[-1]['notify']:
            raise AssertionError
        return seq, 'warning'

    def final(self, seq):
        return (seq, 'final'), 'Kaydedemedim.' if self.answers[-1]['notify'] else 'Kaydettim.'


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
        client.progress = lambda seq: (seq + 1, 'progress')
        with self.assertRaises(PermissionError):
            runner.probe('codex', 'local', client)
        self.assertFalse(client.answers)
        self.assertFalse(client.cwd.exists())

    def test_missing_warning_and_wrong_final(self):
        for response in (None, 'Kaydettim.'):
            client = SyntheticClient('antigravity')
            if response is None:
                client.warning = lambda seq: None
            else:
                client.final = lambda seq: ((seq, 'final'), response)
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
