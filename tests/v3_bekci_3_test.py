"""Yalnız sentetik, süreç içi güvenilir sürücü ve özel denetleyici."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import signal
import socket
import subprocess
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.v3_package_helpers import inherited_env
from tests.v3_bekci_1_test import CASES, sample, wire

MESSAGE = CASES[1][2]
RAW = wire(**sample())


class TurnsTest(unittest.TestCase):
    def setUp(self):
        from extras.bekci import turns
        self.turns = turns
        self.enterContext(patch.dict(os.environ, inherited_env(CODEX_THREAD_ID='foreign'), clear=True))

    def prepare(self, harness='codex', entry='local'):
        self.events = []
        self.harness = harness
        self.identity = str(uuid4())
        self.receiver = self.enterContext(self.turns.Receiver(harness, self.events.pop, entry=entry))
        self.cwd = str(self.receiver.cwd)
        self.store = self.receiver.cwd.parent / 'state/selective/sessions.sqlite3'
        if entry == 'local':
            self.store = self.receiver.cwd.parents[1] / 'state/selective/sessions.sqlite3'
        return self.receiver

    def event(self, name='SessionStart', *, number=None, **changes):
        if self.harness == 'antigravity':
            data = dict(hookEventName=name, conversationId=self.identity, workspacePaths=[self.cwd],
                        lastUserInput=MESSAGE)
        else:
            data = dict(hook_event_name=name, session_id=self.identity, cwd=self.cwd)
            if name == 'SessionStart':
                data['source'] = 'startup'
        self.events.append((number, dict(data, **changes)))

    def start(self, **changes):
        self.event(**changes)
        self.receiver.open()

    def invalid_open(self, harness, fields):
        # Girdi reddi ön kanala bile ulaşmamalı.
        self.events, self.harness, self.identity = [], harness, str(uuid4())
        self.receiver = self.turns.Receiver(harness, self.events.pop)
        self.cwd = '/synthetic'
        self.receiver.cwd = Path(self.cwd)
        with patch.object(self.turns, '_pair') as pair:
            with self.assertRaises(PermissionError):
                self.start(**fields)
            pair.assert_not_called()

    def test_preparation_no_authority_fake_openings(self):
        for fields in (dict(source='resume'), dict(source='compact'), dict(source='clear'),
                       dict(source=None), dict(agent_id='other'), dict(origin={'kind': 'peer'}),
                       dict(cwd='/'), dict(hook_event_name='UserPromptSubmit'), dict(session_id='cli')):
            self.invalid_open('codex', fields)
        r = self.prepare()
        self.assertFalse(self.store.exists())
        with self.assertRaises(PermissionError):
            r.deliver(1, MESSAGE)
        self.assertFalse(self.store.exists())

    def test_candidate_cannot_supply_events_or_authority(self):
        r = self.prepare()
        self.start()
        submit = r.deliver(1, MESSAGE)
        for data in (b'{"hook_event_name":"SessionStart"}', b'{"sequence":1}', wire(**sample(), basis='x')):
            with self.assertRaises(ValueError):
                submit(data)
        self.assertEqual(submit(RAW), 'explicit_project')
        self.assertIsNone(submit(wire(**dict(sample(), text='Başka sonuç'))))
        self.assertNotEqual(r.process.pid, os.getpid())
        self.assertFalse(r._channel.get_inheritable())
        self.assertEqual(r._channel.getsockname(), '')

    def test_delayed_old_turn_same_text_and_stop_end(self):
        r = self.prepare('claude', 'bridge')
        self.start(source='clear')
        old = r.deliver(1, MESSAGE)
        self.assertEqual(old(RAW), 'explicit_project')
        r.begin(2)
        self.assertIsNone(old(RAW))
        self.event('UserPromptSubmit', number=2, prompt=MESSAGE)
        current = r.attest(2)
        self.assertIsNone(old(RAW))
        self.assertEqual(current(RAW), 'explicit_project')
        self.event('Stop')
        r.close()
        self.assertIsNone(current(RAW))
        self.assertEqual(r.deliver(3, MESSAGE)(RAW), 'explicit_project')
        with closing(sqlite3.connect(self.store)) as db:
            self.assertEqual(db.execute('select closed, digest_count from sessions').fetchone(), (0, 2))
        self.event('SessionEnd')
        r.close()
        self.assertFalse(self.store.exists())
        with self.assertRaises(PermissionError):
            r.deliver(4, MESSAGE)

    def test_missing_reordered_duplicate(self):
        for action in (lambda r: r.begin(3), lambda r: r.begin(1), lambda r: r.attest(2),
                       lambda r: r.begin(True), lambda r: (r.begin(2), r.begin(3)),
                       lambda r: (r.begin(2), r.finish()), lambda r: (r.begin(2), r.attest(2))):
            r = self.prepare()
            self.start()
            old = r.deliver(1, MESSAGE)
            with self.assertRaises(PermissionError):
                action(r)
            self.assertIsNone(old(RAW))
            r.shutdown()

    def test_antigravity_original_open_and_first_invocation(self):
        for bad in (dict(hookEventName='PreInvocation'), dict(workspacePaths=['/', '/tmp']),
                    dict(parentConversationId='other')):
            self.invalid_open('antigravity', bad)
        r = self.prepare('antigravity', 'bridge')
        self.start()
        r.begin(1, MESSAGE)
        self.event('PreInvocation', number=1, invocationNum=0)
        self.assertEqual(r.attest(1)(RAW), 'explicit_project')
        r.begin(2, MESSAGE)
        self.event('PreInvocation', number=2, invocationNum=1)
        with self.assertRaises(PermissionError):
            r.attest(2)

    def test_mismatched_invocation(self):
        r = self.prepare('antigravity')
        self.start()
        r.begin(1, MESSAGE)
        self.event('PreInvocation', number=1, invocationNum=0, lastUserInput='Başka bir tur')
        with self.assertRaises(PermissionError):
            r.attest(1)

    def test_local_evidence_no_message_on_wire_or_disk(self):
        r = self.prepare()
        self.start()
        original = self.store.read_bytes()
        with patch.object(self.turns, '_send', wraps=self.turns._send) as send:
            submit = r.deliver(1, 'İNCİR ağacını kaydetme. ' + MESSAGE)
            self.assertEqual(submit(RAW), 'explicit_project')
            self.assertIsNone(submit(wire(**dict(sample(), rationale='İncir ağacı'))))
            self.assertNotIn('İNCİR', str(send.call_args_list))
            self.assertNotIn('İncir', str(send.call_args_list))
            self.assertNotIn(MESSAGE, str(send.call_args_list))
        r.finish()
        self.assertIsNone(r._message)
        self.assertIsNone(submit(RAW))
        self.assertEqual(self.store.read_bytes(), original)

    def test_block_compact_resume_stop_and_new_session(self):
        r = self.prepare()
        self.start()
        old = r.deliver(1, MESSAGE)
        self.assertIsNone(r.deliver(2, '[NoSave]'))
        self.assertIsNone(old(RAW))
        for name, fields in [('PreCompact', {}), ('SessionStart', {'source': 'resume'}), ('Stop', {})]:
            self.event(name, **fields)
            r.close()
        self.assertIsNone(r.deliver(3, MESSAGE))
        with closing(sqlite3.connect(self.store)) as db:
            self.assertEqual(db.execute('select count(*) from session_blocks').fetchone()[0], 1)
        self.event('SessionEnd')
        r.close()
        r.shutdown()
        r = self.prepare()
        self.start()
        self.assertEqual(r.deliver(1, MESSAGE)(RAW), 'explicit_project')

    def test_block_failure_only_warn_once(self):
        r = self.prepare()
        self.start()
        db = sqlite3.connect(self.store)
        try:
            db.execute('begin immediate')
            self.assertIsNone(r.deliver(1, '[KAYDETME]'))
            self.assertTrue(r.take_warning())
            self.assertIsNone(r.deliver(2, '[nosave]'))
            self.assertFalse(r.take_warning())
        finally:
            db.close()
        self.assertIsNone(r.deliver(3, MESSAGE))

    def test_lost_binding_and_channel_cleanup(self):
        for loss in ('root', 'channel'):
            r = self.prepare()
            self.start()
            submit = r.deliver(1, MESSAGE)
            self.assertEqual(submit(RAW), 'explicit_project')
            if loss == 'root':
                r.cwd.rename(r.cwd.with_name('moved'))
                r.cwd.mkdir(mode=0o700)
            else:
                r._channel.close()
            with self.assertRaises(PermissionError):
                submit(RAW)
            r.shutdown()
            self.assertFalse(r.cwd.exists())
            self.assertEqual(r.process.poll(), 0)

    def test_reused_identity_and_delayed_event(self):
        r = self.prepare()
        self.start()
        identity = self.identity
        r.deliver(1, MESSAGE)
        r.begin(2)
        self.event('UserPromptSubmit', number=1, prompt=MESSAGE)
        with self.assertRaises(PermissionError):
            r.attest(2)
        self.invalid_open('codex', dict(session_id=identity))

    def test_opening_block_antigravity(self):
        r = self.prepare('antigravity')
        self.start(lastUserInput='[nosave]')
        self.assertFalse(r.begin(1, MESSAGE))
        self.assertIsNone(r._opening)
        with closing(sqlite3.connect(self.store)) as db:
            self.assertEqual(db.execute('select count(*) from session_blocks').fetchone()[0], 1)

    def test_candidate_binding_cancellation_and_peer_loss(self):
        stub = SimpleNamespace(selection_status=lambda *args: {}, Context=lambda *args: None)
        trial = SimpleNamespace(vault=None, state=None, cwd=Path.cwd(), verify=lambda **kw: True)
        for change in ('begin', 'block', 'lost'):
            peer, channel = socket.socketpair(type=socket.SOCK_SEQPACKET)
            with peer, channel, patch.dict(sys.modules, beyin_v3_selection_session=stub,
                                           beyin_v3_selection_state=stub):
                session = self.turns.TrialSession(trial, channel)
                session.phase, session.status, session.identity, session.harness = 'idle', {'session': 's'}, 's', 'codex'
                stub.selection_status = lambda *args: session.status
                session.begin(1)
                session.attest(1, 'checked')
                self.turns._send(peer, 's', 1, sha256(RAW).hexdigest(), 'explicit_project')
                proof = session.check(1, RAW)
                self.turns._receive(peer)
                with self.assertRaises(PermissionError), session.current(replace(proof, candidate=b'{}')):
                    self.fail()
                if change == 'begin':
                    session.begin(2)
                    self.assertTrue(proof.cancelled.is_set())
                elif change == 'block':
                    seen = []
                    def block(*args):
                        seen.append((session.blocked, proof.cancelled.is_set()))
                        return {'status': 'written'}
                    stub.block_session = block
                    self.assertEqual(session.block(), 'no_save')
                    self.assertEqual(seen, [(True, True)])
                else:
                    peer.close()
                with self.assertRaises(PermissionError), session.current(proof):
                    self.fail()

    def test_tools_cannot_inherit_or_reopen_private_pair(self):
        with self.turns.Trial() as trial:
            left, right = self.turns._pair()
            with left, right:
                result = trial.run_agent(['python3', '-I', '-S', '-c', """
import os, sys
assert not os.path.lexists('/proc')
for fd in map(int, sys.argv[1:]):
    try:
        os.fstat(fd)
    except OSError:
        continue
    raise AssertionError
try:
    import extras.bekci.turns
except ImportError:
    pass
else:
    raise AssertionError
""", str(left.fileno()), str(right.fileno())])
                self.assertEqual(result.returncode, 0)
                self.assertEqual(left.getsockname(), '')
                self.assertEqual(right.getsockname(), '')

    def test_shutdown_stalled_child_preserves_open_error(self):
        # Alt süreç hazırlık yanıtı vermez. Sinyal davranışı hazır olmadan
        # zaman aşımını tetiklememek için tek baytlık eşzamanlama kullan.
        popen = subprocess.Popen
        for ignore in (False, True):
            with self.subTest(ignore=ignore):
                receiver = self.turns.Receiver('codex', lambda: None)
                code = """
import signal, sys
if int(sys.argv[1]):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
sys.stdout.buffer.write(b'+')
sys.stdout.flush()
signal.pause()
"""
                with popen([sys.executable, '-I', '-B', '-c', code, str(int(ignore))],
                           env=inherited_env(), stdout=subprocess.PIPE) as child:
                    try:
                        self.assertEqual(child.stdout.read(1), b'+')
                        wait = child.wait

                        def bounded(timeout=None):
                            return wait(timeout=min(timeout, 0.1) if timeout is not None else 1)

                        with patch.object(self.turns.subprocess, 'Popen', return_value=child), \
                                patch.object(self.turns, '_receive', side_effect=TimeoutError), \
                                patch.object(child, 'wait', side_effect=bounded) as waits:
                            with self.assertRaisesRegex(PermissionError, '^session_unverified$'):
                                receiver.__enter__()
                            self.assertEqual(child.returncode, -signal.SIGKILL if ignore else -signal.SIGTERM)
                            count = waits.call_count
                            receiver.shutdown()
                            self.assertEqual(waits.call_count, count)
                            self.assertLess(waits.call_args_list[0].kwargs['timeout'], 10)
                    finally:
                        if child.poll() is None:
                            child.kill()
                        child.wait(timeout=2)

    def test_shutdown_foreign_owner_and_delayed_cleanup(self):
        receiver = self.prepare()
        child = receiver.process
        with patch.object(receiver, '_owner', -1), patch.object(child, 'wait') as wait, \
                patch.object(child, 'terminate') as terminate, patch.object(child, 'kill') as kill:
            receiver.shutdown()
            wait.assert_not_called()
            terminate.assert_not_called()
            kill.assert_not_called()
        receiver.shutdown()
        self.assertEqual(child.returncode, 0)
        self.assertFalse(receiver.cwd.exists())

    def test_shutdown_terminate_unwinds_trial(self):
        receiver = self.prepare()
        child = receiver.process
        wait = child.wait

        def bounded(timeout=None):
            return wait(timeout=0.1 if timeout == 3 else timeout)

        # Ön kanalın kopyası açık kaldığından çocuk EOF alamaz.
        with receiver._prep.dup(), patch.object(child, 'wait', side_effect=bounded), \
                patch.object(child, 'terminate', wraps=child.terminate) as terminate, \
                patch.object(child, 'kill', wraps=child.kill) as kill:
            receiver.shutdown()
            terminate.assert_called_once()
            kill.assert_not_called()
        self.assertEqual(child.returncode, 1)
        self.assertFalse(receiver.cwd.exists())
