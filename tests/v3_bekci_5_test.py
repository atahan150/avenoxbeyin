"""Sahte stdio istemcisi. Gerçek giriş, hesap veya ağ kullanılmaz."""
from contextlib import nullcontext
from hashlib import sha256
import json
import fcntl
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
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
import tomllib
assert str(cwd)=='/work' and not list(cwd.iterdir())
assert str(profile)=='/client' and not (profile/'auth.json').exists()
assert not Path('/vault').exists() and not Path('/home/aorus').exists()
assert 'UNRELATED' not in os.environ
cfg=tomllib.loads((profile/'config.toml').read_text())
assert cfg['history']['persistence']=='none' and cfg['analytics']['enabled'] is False
assert cfg['permissions']['bekci']['filesystem'][':root']=='none'
assert cfg['permissions']['bekci']['network']['enabled'] is False
for name in ('shell_tool','unified_exec','hooks','shell_snapshot','multi_agent','multi_agent_v2',
             'apps','plugins','image_generation','memories','view_image'):
    assert cfg['features'][name] is False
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
assert read('account/read')=={'refreshToken':False}
if mode=='quota_rpc': send(id=2,error={'code':429,'message':'synthetic'})
send(id=2,result={'account':{'type':'apiKey' if mode=='account' else 'chatgpt'}})
read('model/list')
send(method='account/rateLimits/updated',params={})
send(id=3,result={'data':[dict(model='gpt-6.3-astra',supportedReasoningEfforts=[
    dict(reasoningEffort='low' if mode=='unsupported' else 'medium')])]})
p = read('thread/start')
assert p['ephemeral'] and not p['allowProviderModelFallback']
assert p['dynamicTools'] == p['environments'] == p['selectedCapabilityRoots'] == []
assert p['approvalPolicy']=='on-request' and p['permissions']=='bekci' and p['useSearchMcp'] is False
assert p['model']=='gpt-6.3-astra' and p['config']['model_reasoning_effort']=='medium'
assert p['cwd']==str(cwd) and p['baseInstructions']
model = dict(model='gpt-6.3-astra', reasoningEffort='medium', modelProvider='openai')
thread = dict(model,id='T',ephemeral=True,turns=[],environments=[],path=None,preview='',
              parentThreadId=None,forkedFromId=None,attachedToThreadId=None,cwd=str(cwd))
result = dict(model,thread=thread,instructionSources=[],approvalPolicy='on-request',activePermissionProfile={'id':'bekci'},
              sandbox={'type':'readOnly','networkAccess':False},cwd=str(cwd))
if mode=='model': result['model']='other'
if mode=='effort': thread['reasoningEffort']='low'
if mode=='missing': del result['reasoningEffort']
if mode=='old': thread['turns']=[{}]
if mode=='fork': thread['forkedFromId']='x'
if mode=='instructions': result['instructionSources']=['x']
if mode=='tools': thread['environments']=[{}]
if mode=='permissions': result['activePermissionProfile']['id']='other'
send(method='thread/started',params={'thread':thread})
send(id=4,result=result)
p=read('turn/start')
assert p['threadId']=='T' and p['model']=='gpt-6.3-astra' and p['effort']=='medium'
assert len(p['input'])==1 and p['input'][0]['type']=='text'
view=json.loads(p['input'][0]['text'])
assert hashlib.sha256(json.dumps(view,sort_keys=True).encode()).hexdigest()=='EXPECTED'
Path('/marker/ready').touch()
if mode=='quota_dict': send(method='error',params={'error':{'codexErrorInfo':{'usageLimitExceeded':{}}}})
if mode=='quota_http': send(id=5,error={'data':{'codexErrorInfo':{'httpConnectionFailed':{'httpStatusCode':429}}}})
if mode=='stderr':
    print('synthetic-private',file=sys.stderr)
    send(id=5,error={'message':'synthetic-private'})

if mode=='hang': time.sleep(15)
if mode=='exit': sys.exit(1)
if mode=='large': print('x'*300000,flush=True)
if mode=='quota':
    send(method='error',params={'error':{'codexErrorInfo':'usageLimitExceeded'},'willRetry':True})
    time.sleep(15)
if mode=='duplicate': print('{"id":3,"id":3,"result":{}}',flush=True)
turn=dict(id='U',status='inProgress',items=[],error=None,itemsView='full')
send(method='thread/status/changed',params={'threadId':'T','status':{'type':'active'}})
send(method='turn/started',params={'threadId':'T','turn':turn})
send(id=5,result={'turn':turn})
if mode=='approve': send(id=8,method='item/commandExecution/requestApproval',params={})
if mode=='changed': send(method='model/changed',params={})
if mode=='tool': send(method='item/started',params={'item':{'type':'commandExecution'}})
if mode=='reroute': send(method='model/rerouted',params={})
answer='{"decision":"allow","reason":"matched"}'
if mode=='bad': answer+='{}'
if mode=='reject': answer='{"decision":"reject","reason":"conflict"}'
user=dict(type='userMessage',id='X',content=p['input'])
reasoning=dict(type='reasoning',id='Y',summary=[],content=[])
agent=dict(type='agentMessage',id='M',text=answer,phase='final_answer')
if mode=='memory': agent['memoryCitation']={}
if mode=='old_input': user['content']=[{'type':'text','text':'other'}]
items=[user,reasoning,agent]
def notify(name, **kwargs):
    send(method=name,params=dict(threadId='T',turnId='U',**kwargs))
for item in items:
    notify('item/started',item=item)
    if item is reasoning: notify('item/reasoning/textDelta',itemId='Y',delta='x')
    if item is agent: notify('item/agentMessage/delta',itemId='M',delta=answer)
    notify('item/completed',item=item)
if mode=='extra': items.insert(0,{'type':'fileChange'})
counts=dict(inputTokens=42,outputTokens=15,totalTokens=57)
if mode!='unverified': notify('thread/tokenUsage/updated',tokenUsage=dict(total=counts,last=counts))
turn.update(status='completed',items=items)
if mode=='empty': turn.update(items=[],itemsView='notLoaded')
if mode=='wrong': turn['id']='other'
if mode=='quota_end': turn.update(status='failed',error={'codexErrorInfo':'rateLimitExceeded'})
send(method='turn/completed',params={'threadId':'T','turn':turn})
assert read('account/usage/read')=={'threadId':'T'}
group=dict(counts,model='gpt-6.3-astra',reasoningEffort='medium')
if mode=='usage_model': group['model']='other'
if mode=='usage_effort': group['reasoningEffort']=None
if mode=='usage_count': group['outputTokens']=14
if mode=='late': send(method='model/rerouted',params={})
send(id=6,result={'threadUsage':dict(threadId='T',groups=[group])})
if mode=='after': send(method='model/rerouted',params={})
if mode=='failed': sys.exit(2)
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
            self.assertEqual(args[0], '/usr/bin/bwrap')
            self.assertIn('--unshare-all', args)
            self.assertIn('--die-with-parent', args)
            self.assertNotIn('--share-net', args)
            self.assertNotIn('--ro-bind-fd', args)
            self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
            self.assertTrue(kwargs['start_new_session'])
            self.assertNotIn(self.view['text'], str(kwargs['env']))
            root = Path(kwargs['cwd']).parent
            marker = root / 'marker'
            marker.mkdir()
            fake = FAKE.replace('EXPECTED', sha256(json.dumps(self.view, sort_keys=True).encode()).hexdigest())
            # Sadece bu sınamada sahte istemci ve hazır işareti için bağlar.
            args = args[:args.index('--remount-ro')] + [
                '--ro-bind','/usr','/usr','--symlink','usr/lib','/lib64','--symlink','usr/lib','/lib',
                '--bind',str(marker),'/marker','--remount-ro','/','--','/usr/bin/python3','-I','-B','-c',fake,self.mode,
                *args[-3:]]
            child = original(args, **kwargs)
            self.children.append((child, root))
            return child

        self.enterContext(patch.object(subprocess, 'Popen', spawn))
        self.mode = mode

    def call(self, seconds=3):
        return self.r.review(self.view, monotonic()+seconds)

    def test_closed_without_proof_and_invalid_view(self):
        with patch.object(self.r, 'installed_binary', side_effect=PermissionError), patch.object(subprocess, 'Popen') as start:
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

    def test_login_binding_metadata_only_and_no_arbitrary_binary(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            login = root / 'synthetic'
            login.mkdir()
            (login / 'auth.json').touch(mode=0o600)
            with self.assertRaises(ValueError):
                with self.r._launcher(root, '/bin/false', login):
                    pass
            with self.r._launcher(root, self.r.installed_binary(), login) as (command, fds):
                fd, = fds
                self.assertTrue(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_PATH)
                self.assertNotIn(str(login), str(command))
                self.assertIn('--share-net', command)
                # Hiçbir ağ veya ana makine yapılandırmasını bağlamadan boş işareti sına.
                args = command[:command.index('--share-net')]
                args.extend(['--ro-bind', '/usr', '/usr', '--symlink', 'usr/lib', '/lib64',
                             '--symlink', 'usr/lib', '/lib', '--remount-ro', '/', '--',
                             '/usr/bin/python3', '-I', '-B', '-c',
                             "import os; assert os.path.isfile('/client/auth.json'); "
                             "assert os.statvfs('/client/auth.json').f_flag & os.ST_RDONLY"])
                env = inherited_env(PATH='/usr/bin')
                subprocess.run(args, env={'PATH': env['PATH']}, pass_fds=fds, check=True, timeout=5,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_real_offline_launcher_no_login(self):
        seen = []
        original = self.r._Channel.rpc

        def record(channel, number, method, **params):
            reply = original(channel, number, method, **params)
            seen.append(method)
            if method == 'account/read':
                self.assertIsNone(reply['account'])
            return reply

        with patch.object(self.r._Channel, 'rpc', record), self.assertRaisesRegex(ValueError, '^internal_error$'):
            self.call(8)
        self.assertEqual(seen, ['initialize','account/read'])

    def test_interleaved_lifecycle_and_usage(self):
        self.fake('empty')
        self.assertEqual(json.loads(self.call())['decision'], 'allow')
        for self.mode in ('usage_model','usage_effort','usage_count','late','after','failed','approve',
                          'permissions','account','unsupported','changed','old_input','stderr'):
            with self.subTest(mode=self.mode), self.assertRaisesRegex(ValueError, '^internal_error$') as error:
                self.call()
            self.assertIsNone(error.exception.__context__)

    def test_structured_quota(self):
        self.fake('quota_dict')
        for self.mode in ('quota_dict','quota_rpc','quota_http'):
            with self.subTest(mode=self.mode), self.assertRaises(controller.QuotaExceeded):
                self.call()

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
                self.mode = 'quota_http' if action=='quota' else 'hang'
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
                        while len(self.children)==count or not (self.children[-1][1]/'marker/ready').exists():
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
