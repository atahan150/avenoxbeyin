"""Sahte stdio istemcisi. Gerçek giriş, hesap veya ağ kullanılmaz."""
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, RLock, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from extras.bekci import controller, turns
from tests.v3_bekci_1_test import CASES, sample, wire
from tests.v3_package_helpers import inherited_env


FAKE = r"""
import hashlib, json, os, sys, time
from pathlib import Path
mode = sys.argv[1]
cwd = Path.cwd()
profile = Path(os.environ['CODEX_HOME'])
assert set(os.environ) <= {'HOME','PATH','TMPDIR','CODEX_HOME','LC_CTYPE'}
assert not list(cwd.iterdir()) and not list(profile.iterdir())
assert cwd.parent == profile.parent == Path.home().parent == Path(os.environ['TMPDIR']).parent
assert len({cwd,profile,Path.home(),Path(os.environ['TMPDIR'])}) == 4
assert sys.argv[2:] == ['app-server','--stdio','--strict-config']
def read(method):
    obj = json.loads(input())
    assert obj['method'] == method
    return obj.get('params')
def send(**obj):
    print(json.dumps(obj), flush=True)
read('initialize')
send(id=1,result={'userAgent':'fake'})
read('initialized')
p = read('thread/start')
assert p['ephemeral'] and not p['allowProviderModelFallback']
assert p['dynamicTools'] == p['environments'] == p['selectedCapabilityRoots'] == []
assert p['approvalPolicy']=='never' and p['sandbox']=='read-only' and p['useSearchMcp'] is False
assert p['model']=='test-astra' and p['config']['model_reasoning_effort']=='medium'
assert p['cwd']==str(cwd) and p['baseInstructions']
model = dict(model='test-astra', reasoningEffort='medium', modelProvider='openai')
thread = dict(model,id='T',ephemeral=True,turns=[],environments=[],path=None,preview='',
              parentThreadId=None,forkedFromId=None,attachedToThreadId=None,cwd=str(cwd))
result = dict(model,thread=thread,instructionSources=[],approvalPolicy='never',
              sandbox={'type':'readOnly','networkAccess':False},cwd=str(cwd))
if mode=='model': result['model']='other'
if mode=='effort': thread['reasoningEffort']='low'
if mode=='missing': del result['reasoningEffort']
if mode=='old': thread['turns']=[{}]
if mode=='fork': thread['forkedFromId']='x'
if mode=='instructions': result['instructionSources']=['x']
if mode=='tools': thread['environments']=[{}]
send(id=2,result=result)
p=read('turn/start')
assert p['threadId']=='T' and p['model']=='test-astra' and p['effort']=='medium'
assert len(p['input'])==1 and p['input'][0]['type']=='text'
view=json.loads(p['input'][0]['text'])
assert hashlib.sha256(json.dumps(view,sort_keys=True).encode()).hexdigest()=='EXPECTED'
(profile/'ready').touch()
if mode=='hang': time.sleep(15)
if mode=='exit': sys.exit(1)
if mode=='large': print('x'*300000,flush=True)
if mode=='quota':
    send(method='error',params={'error':{'codexErrorInfo':'usageLimitExceeded'},'willRetry':True})
    time.sleep(15)
if mode=='duplicate': print('{"id":3,"id":3,"result":{}}',flush=True)
turn=dict(id='U',status='inProgress',items=[],error=None,itemsView='full')
send(id=3,result={'turn':turn})
if mode=='tool': send(method='item/started',params={'item':{'type':'commandExecution'}})
if mode=='reroute': send(method='model/rerouted',params={})
answer='{"decision":"allow","reason":"matched"}'
if mode=='bad': answer+='{}'
if mode=='reject': answer='{"decision":"reject","reason":"conflict"}'
turn.update(status='completed',items=[dict(type='agentMessage',id='M',text=answer,phase='final_answer')])
if mode=='wrong': turn['id']='other'
if mode=='memory': turn['items'][0]['memoryCitation']={}
if mode=='extra': turn['items'].insert(0,{'type':'fileChange'})
if mode=='quota_end': turn.update(status='failed',error={'codexErrorInfo':'rateLimitExceeded'})
send(method='turn/completed',params={'threadId':'T','turn':turn})
"""


class ReviewerTest(unittest.TestCase):
    def setUp(self):
        from extras.bekci import reviewer
        self.r = reviewer
        self.view = dict(sample(), basis=CASES[1][4])
        self.children = []
        self.enterContext(patch.dict(os.environ, inherited_env(UNRELATED='synthetic'), clear=True))
        self.addCleanup(self.check_clean)

    def check_clean(self):
        for child, root in self.children:
            self.assertIsNotNone(child.returncode)
            self.assertFalse(root.exists())

    def fake(self, mode):
        original = subprocess.Popen

        def spawn(args, **kwargs):
            self.assertNotIn(self.view['text'], str(args))
            child = original(args, **kwargs)
            self.children.append((child, Path(kwargs['cwd']).parent))
            return child

        self.enterContext(patch.object(subprocess, 'Popen', spawn))
        self.client = self.enterContext(patch.object(self.r, '_verified_client'))
        self.client.side_effect = lambda: (
            [sys.executable, '-I', '-B', '-c',
             FAKE.replace('EXPECTED', sha256(json.dumps(self.view, sort_keys=True).encode()).hexdigest()),
             self.mode], 'test-astra',
            lambda thread, turn, model, effort: self.mode != 'unverified'
            and (thread, turn, model, effort) == ('T', 'U', 'test-astra', 'medium'))
        self.mode = mode

    def call(self, seconds=3):
        return self.r.review(self.view, monotonic()+seconds)

    def test_closed_without_proof_and_invalid_view(self):
        with patch.object(subprocess, 'Popen') as start:
            with self.assertRaisesRegex(ValueError, '^internal_error$'):
                self.call()
            start.assert_not_called()
        self.fake('ok')
        for fields in (dict(identity='x'), dict(scope='global'), dict(basis='unknown'), dict(text='/')):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.r.review(dict(self.view, **fields), monotonic()+1)
        with self.assertRaises(ValueError):
            self.call(0)
        self.assertFalse(self.children)

    def test_private_receiver_closed_and_run_stop(self):
        events = []
        with turns.Receiver('codex', events.pop, reviewer='codex') as receiver:
            events.append((None, dict(hook_event_name='SessionStart', source='startup',
                                      session_id=str(uuid4()), cwd=str(receiver.cwd))))
            receiver.open()
            rule = receiver.cwd / 'Kurallar.md'
            self.assertFalse(rule.exists())
            submit = receiver.deliver(1, CASES[1][2])
            submit(wire(**sample()))
            first, = receiver.finish_turn()
            self.assertEqual((first['status'], first['reason'], first['notify']),
                             ('error', 'internal_error', True))
            receiver.stop()
            self.assertTrue(receiver.stopped)
            submit = receiver.deliver(2, CASES[1][2])
            self.assertEqual(submit(wire(**sample()))['reason'], 'internal_error')
            self.assertEqual(receiver.finish_turn(), [])
            self.assertTrue(receiver.stopped)
            self.assertFalse(rule.exists())

    def test_single_use_clean_exact_input(self):
        self.fake('ok')
        for index in (1, 4):
            self.view = dict(sample(index), basis=CASES[index][4])
            self.assertEqual(json.loads(self.call()), dict(decision='allow', reason='matched'))
        self.assertNotEqual(self.children[0][1], self.children[1][1])
        self.mode = 'reject'
        self.assertEqual(json.loads(self.call())['decision'], 'reject')

    def test_proof_tools_context_response_and_transport(self):
        self.fake('ok')
        for mode in ('model','effort','missing','old','fork','instructions','tools','tool','reroute',
                     'wrong','memory','extra','bad','duplicate','exit','large','unverified'):
            self.mode = mode
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, '^internal_error$'):
                self.call()
        self.assertEqual(len(self.children), 17)

    def test_quota_and_deadline(self):
        self.fake('quota')
        for self.mode in ('quota','quota_end'):
            with self.assertRaises(controller.QuotaExceeded):
                self.call()
        self.mode = 'hang'
        start = monotonic()
        with self.assertRaises(ValueError):
            self.call(.25)
        self.assertLess(monotonic()-start, 1)

    def test_controller_reaps_on_revocation_and_quota(self):
        self.fake('hang')
        self.enterContext(patch.object(controller, 'denied', lambda reason:
                          dict(status='error', reason=reason, target_kind='none', notify=False)))
        for action in ('cancel','close','block','shutdown','quota','stop'):
            with self.subTest(action=action):
                self.mode = 'quota' if action=='quota' else 'hang'
                session = SimpleNamespace(lock=RLock(), phase='ready', blocked=False,
                                          current=lambda proof: nullcontext(), trial=SimpleNamespace(root=Path(".")))
                session.cancelled = Event()
                session._proofs = set()
                ctrl = controller.Controller(session, self.r.review)
                ctrl.audit = Mock()
                proof = turns.Proof(1, wire(**sample()), self.view['basis'], session.cancelled)
                ctrl._jobs = {key: controller._Job(proof,key,audited=True) for key in ('a','b')}
                count = len(self.children)
                worker = ctrl._worker = Thread(target=ctrl._run)
                worker.start()
                try:
                    if action != 'quota':
                        until = monotonic()+2
                        while len(self.children)==count or not (self.children[-1][1]/'profile/ready').exists():
                            self.assertLess(monotonic(),until)
                            sleep(.01)
                        if action=='cancel':
                            ctrl.cancel(1)
                        elif action=='shutdown':
                            ctrl.shutdown()
                        elif action=='stop':
                            ctrl.stop()
                        else:
                            with session.lock:
                                session.blocked = action=='block'
                                turns.TrialSession._revoke(session, 'idle' if session.blocked else 'closed')
                    worker.join(1)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(len(self.children),count+1)
                    self.check_clean()
                    if action in ('quota','stop'):
                        self.assertTrue(ctrl.stopped)
                        self.assertTrue(all(j.outcome['reason']=='internal_error' for j in ctrl._jobs.values()))
                finally:
                    ctrl.shutdown()
