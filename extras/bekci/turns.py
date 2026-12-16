"""Linux deneyi. Receiver yalnız özel sürücüde, TrialSession yalnız kasa sürecinde.

read_event güvenilir sürücünün özgün olay kaynağıdır. Kanca komutu, ajan
girdisi veya yeniden bağlanılabilir bir adres bu arayüze bağlanmamalı.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial, wraps
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import subprocess
import sys
from threading import Event, RLock
from time import sleep
from weakref import WeakSet

from .contract import RULES, local_evidence, parse_candidate, session_blocked
from .sandbox import Trial

_IDS = {'claude': 'CLAUDE_CODE_SESSION_ID', 'codex': 'CODEX_THREAD_ID',
        'antigravity': 'ANTIGRAVITY_CONVERSATION_ID'}
_SEEN = set()
_SEEN_LOCK = RLock()


def _require(condition):
    if not condition:
        raise PermissionError('session_unverified')


def _pair():
    return socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)


def _send(sock, *fields):
    data = json.dumps(fields, ensure_ascii=False).encode()
    _require(sock.send(data) == len(data))


def _receive(sock):
    data, _, flags, _ = sock.recvmsg(32768)
    _require(data and not flags & socket.MSG_TRUNC)
    return json.loads(data)


@dataclass(frozen=True, eq=False)
class Proof:
    sequence: int
    candidate: bytes
    basis: str
    cancelled: Event


class TrialSession:
    """Özel uç. Açılışı izleyen yetki yalnız bağlı kanal ve tur boyunca geçerli."""

    def __init__(self, trial, channel):
        import beyin_v3_selection_session as sessions
        from beyin_v3_selection_state import Context
        self.sessions = sessions
        self.trial, self.channel = trial, channel
        self.ctx = Context(trial.vault, trial.state, lambda: datetime.now(timezone.utc))
        self.lock = RLock()
        self.sequence = 0
        self.phase = 'prepared'
        self.blocked = False
        self.cancelled = None
        self._proofs = WeakSet()
        self._identity_env = {}

    def _live(self):
        # İşçiler aynı ucu denetler. poll nesnesi eşzamanlı çağrıları kabul etmez.
        poll = select.poll()
        _require(self.channel.fileno() >= 0)
        poll.register(self.channel, select.POLLRDHUP)
        _require(not poll.poll(0))
        self.trial.verify(cwd=Path.cwd())

    def open(self, event):
        harness, identity, root, source = event
        _require(self.phase == 'prepared' and root == str(self.trial.cwd))
        self._live()
        _require(source == 'startup' or (harness == 'claude' and source == 'clear')
                 or (harness == 'antigravity' and source is None))
        self.harness = harness
        self.identity = identity
        os.environ[_IDS[harness]] = identity
        self._identity_env = {name: os.environ.get(name) for names in self.sessions._IDENTITY_ENV.values()
                              for name in names}
        _require(all(not value or name == _IDS[harness] and value == identity
                     for name, value in self._identity_env.items()))
        _require(self.sessions.lookup(self.ctx, harness, identity, closed=True) is None)
        if harness == 'antigravity':
            # observe talep gövdesi bekler. Özgün girdi özel tarafta doğrulandı.
            payload = dict(hookEventName='SessionStart', conversationId=identity,
                           workspacePaths=[root], lastUserInput='verified')
        else:
            payload = dict(hook_event_name='SessionStart', session_id=identity,
                           cwd=root, source=source)
        scope = root if self.trial.cwd != self.trial.project else None
        status = self.sessions.observe(self.ctx, harness, 'SessionStart', payload, bridge_scope=scope)
        _require(status and status.get('binding') and status.get('can_write'))
        self.status = status
        self.phase = 'idle'

    def _revoke(self, phase):
        if self.cancelled is not None:
            self.cancelled.set()
            self.cancelled = None
        self._proofs.clear()
        self.phase = phase

    def begin(self, sequence):
        with self.lock:
            previous = self.phase
            self._revoke('lost')
            self._live()
            _require(previous in ('idle', 'ready') and type(sequence) is int
                     and sequence == self.sequence + 1)
            self.sequence = sequence
            self.phase = 'checking'

    def attest(self, sequence, evidence):
        with self.lock:
            checking = self.phase == 'checking'
            self._revoke('lost')
            _require(checking and type(sequence) is int and sequence == self.sequence
                     and evidence in ('checked', 'no_save'))
            if evidence == 'checked' and not self.blocked:
                self._live()
                self.phase = 'ready'
                self.cancelled = Event()
                return 'ready'
            self.phase = 'idle'
        return self.block()

    def block(self):
        with self.lock:
            self._revoke('idle' if self.phase in ('idle', 'ready', 'checking') else 'lost')
            if self.blocked:
                return 'no_save'
            self.blocked = True
        # Kasa kilidi beklenirken tur kilidi tutulmaz.
        try:
            self._live()
            result = self.sessions.block_session(self.ctx, self.harness, self.status['session'])
            if result['status'] in ('written', 'unchanged'):
                return 'no_save'
        except Exception:
            pass
        return 'warning'

    def check(self, sequence, raw):
        _require(type(raw) is bytes)
        candidate = parse_candidate(raw)
        with self.lock:
            self._live()
            _require(self.phase == 'ready' and type(sequence) is int and sequence == self.sequence)
            cancelled = self.cancelled
        _send(self.channel, 'check', self.identity, sequence, candidate)
        identity, number, digest, basis = _receive(self.channel)
        _require(identity == self.identity and type(number) is int and number == sequence
                 and digest == sha256(raw).hexdigest())
        if basis is None:
            return None
        _require(basis == RULES[candidate['class']].basis)
        proof = Proof(sequence, raw, basis, cancelled)
        with self.lock:
            _require(cancelled is self.cancelled)
            self._proofs.add(proof)
        with self.current(proof):
            return proof

    @contextmanager
    def current(self, proof):
        """Yayın için dıştaki kasa kilidinin içinde, atomik işlem boyunca tut."""
        self._live()
        status = self.sessions.selection_status(self.ctx, self.harness, self.status['session'],
                                                self.trial.cwd)
        with self.lock:
            self._live()
            _require(all(os.environ.get(name) == value for name, value in self._identity_env.items()))
            _require(self.phase == 'ready' and not self.blocked and status == self.status
                     and proof in self._proofs and proof.sequence == self.sequence
                     and proof.cancelled is self.cancelled and not self.cancelled.is_set())
            yield

    def close(self, event):
        with self.lock:
            previous = self.phase
            self._revoke('lost')
            if event == 'lost':
                return
            _require(previous in ('idle', 'ready') or (previous == 'checking' and event == 'SessionEnd'))
            if event in ('Stop', 'PreCompact', 'compact', 'resume', 'finish'):
                self.phase = 'idle'
                return
            _require(event == 'SessionEnd')
            self.phase = 'closed'
        self._live()
        if self.harness == 'antigravity':
            payload = dict(hookEventName=event, conversationId=self.identity)
        else:
            payload = dict(hook_event_name=event, session_id=self.identity)
        self.sessions.observe(self.ctx, self.harness, event, payload)
        record = self.sessions.lookup(self.ctx, self.harness, self.status['session'], closed=True)
        _require(record and record['closed'])


def _serve(trial, channel, reviewer='', client=None):
    controller = None
    if reviewer:
        from . import writer
        from .controller import Controller, fake_review
        from .reviewer import review
        _require(reviewer in ('fake', 'codex'))
        writer.install(trial)
    session = TrialSession(trial, channel)
    try:
        session.open(_receive(channel))
        if reviewer:
            callback = fake_review if reviewer == 'fake' else partial(
                review, binary=client[0], login=client[1])
            controller = Controller(session, callback)
        _send(channel, 'opened')
        while True:
            command, *args = _receive(channel)
            if command == 'begin':
                previous = session.sequence
                session.begin(*args)
                if controller:
                    controller.forget(previous)
                result = 'checking'
            elif command == 'attest':
                result = session.attest(*args)
            elif command == 'block':
                result = session.block()
            elif controller and command == 'stop':
                _require(not args)
                controller.stop()
                result = controller.stopped
            elif controller and command == 'submit':
                sequence, delivery, candidate = args
                result = controller.submit(sequence, delivery, _canonical(candidate))
                del candidate
            elif controller and command == 'result':
                sequence, key = args
                _require(sequence == session.sequence and session.phase == 'ready')
                result = controller.result(sequence, key)
            elif controller and command == 'finish_turn':
                sequence, = args
                _require(sequence == session.sequence and session.phase == 'ready')
                result = (controller.finish_turn(sequence, wait=False),
                          controller.stopped, controller.audit_failed)
            elif not controller and command == 'candidate':
                sequence, candidate = args
                raw = _canonical(candidate)
                proof = session.check(sequence, raw)
                result = proof.basis if proof else None
                del proof, candidate, raw
            elif command == 'close':
                session.close(*args)
                if controller:
                    controller.forget(session.sequence)
                result = session.phase
            else:
                raise PermissionError
            del args
            _send(channel, result)
            if session.phase == 'closed':
                return
    finally:
        session.close('lost')
        if controller:
            controller.shutdown()


def _prepare(fd, entry, project, reviewer=''):
    """Ön kanalda yalnız kök çıkışı ve tek seferlik uç devri var."""
    # Bu giriş yalnız özel yorumlayıcının ana iş parçacığında çalışır.
    # SIGTERM, Trial bağlamından çıkarak kendi geçici alanını temizlesin.
    def stop(signum, frame):
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, stop)
    try:
        with Trial(entry=entry, project=project) as trial:
            with socket.socket(fileno=fd) as prep:
                prep.set_inheritable(False)
                client = _receive(prep) if reviewer == 'codex' else None
                _send(prep, str(trial.cwd))
                data, fds, _, _ = socket.recv_fds(prep, 1, 1, socket.MSG_CMSG_CLOEXEC)
                _require(data == b'+' and len(fds) == 1)
            with socket.socket(fileno=fds[0]) as channel:
                channel.set_inheritable(False)
                os.chdir(trial.cwd)
                os.environ.update(HOME=str(trial.profile), TMPDIR=str(trial.profile))
                sys.path.insert(0, str(trial.scripts))
                _serve(trial, channel, reviewer, client)
    except Exception:
        # Hata içeriği veya konuşma süreç sınırından çıkmaz. EOF yetki kaybıdır.
        return


def _canonical(candidate):
    return json.dumps(candidate, sort_keys=True, ensure_ascii=False).encode()


def _private(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            try:
                _require(self._owner == os.getpid() and not self._closed)
                return method(self, *args, **kwargs)
            except Exception:
                self.shutdown()
                raise PermissionError('session_unverified') from None
    return call


class Receiver:
    """read_event() özgün (teslim sırası veya None, olay) verir.

    Sürücü begin onayından önce teslim etmez. False dönerse o tur attest
    çağrılmaz. Ajan sürecine Python nesnesi verilmez, yalnız tur için ayrılmış
    aday girişinden gelen baytlar o turun submit işlevine aktarılır.
    """

    def __init__(self, harness, read_event, *, entry='local', project='A', reviewer='', codex_home=None):
        _require(reviewer in ('', 'fake', 'codex'))
        _require(codex_home is None or reviewer == 'codex')
        self._login = None if codex_home is None else os.fspath(codex_home)
        self._reviewer = reviewer
        self.stopped = self.audit_failed = False
        _require(harness in _IDS and callable(read_event))
        self.harness, self._read = harness, read_event
        self._owner, self._lock = os.getpid(), RLock()
        self._closed = self._warning = self._blocked = False
        self._sequence = 0
        self._message = self._token = self._opening = None
        self._channel = self._process = None
        self._entry, self._project = entry, project

    @property
    def process(self):
        return self._process

    @_private
    def __enter__(self):
        _require(self.process is None)
        root = Path(__file__).resolve().parents[2]
        code = ('import sys; sys.path.insert(0, sys.argv[1]); '
                'from extras.bekci.turns import _prepare; _prepare(int(sys.argv[2]), *sys.argv[3:])')
        self._prep, child = _pair()
        with child:
            self._process = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', code, root, str(child.fileno()), self._entry,
                 self._project, self._reviewer],
                cwd='/', env={'PATH': '/usr/bin:/bin'}, pass_fds=(child.fileno(),),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._prep.settimeout(135)
        if self._reviewer == 'codex':
            from .reviewer import installed_binary
            _send(self._prep, installed_binary(), self._login)
        self.cwd = Path(_receive(self._prep)[0])
        return self

    def _event(self, expected=None):
        # Sıra, olay gövdesinden değil sürücünün o teslim için ayırdığı zarftan gelir.
        number, data = self._read()
        _require(number is None if expected is None else type(number) is int and number == expected)
        agy = self.harness == 'antigravity'
        name = data['hookEventName' if agy else 'hook_event_name']
        identity = data['conversationId' if agy else 'session_id']
        origin = data.get('origin', 'human')
        if isinstance(origin, dict):
            origin = origin.get('kind')
        _require(origin == 'human' and not any(data.get(k) for k in (
            'no_memory', 'agent_id', 'parent_session_id', 'is_subagent', 'parentConversationId', 'isSubagent')))
        _require(all(data.get(field, name) == name for field in ('hookEventName', 'hook_event_name')))
        _require(all(data.get(field, identity) == identity for field in ('conversationId', 'session_id')))
        _require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}', identity)
                 and identity.lower() not in ('cli', 'unknown', 'owner', 'manual')
                 and not re.fullmatch(r's_[a-f0-9]{32}', identity))
        _require(data.get('workspacePaths' if agy else 'cwd') ==
                 ([str(self.cwd)] if agy else str(self.cwd)))
        _require(data.get('cwd', str(self.cwd)) == str(self.cwd)
                 and data.get('workspacePaths', [str(self.cwd)]) == [str(self.cwd)])
        if self._channel is not None:
            _require(identity == self._identity)
        return name, identity, data

    @_private
    def open(self):
        _require(self._channel is None)
        name, identity, data = self._event()
        _require(name == 'SessionStart')
        source = data.get('source')
        if self.harness == 'antigravity':
            _require(source in (None, 'startup') and 'invocationNum' not in data)
            self._opening = self._human(data['lastUserInput'])
        else:
            _require(not data.get('prompt') and not data.get('lastUserInput'))
            _require(source == 'startup' or (source == 'clear' and self.harness == 'claude'))
        key = self.harness, sha256(identity.encode()).digest()
        with _SEEN_LOCK:
            _require(key not in _SEEN)
            _SEEN.add(key)
        self._identity = identity
        self._channel, child = _pair()
        self._channel.settimeout(10)
        with self._prep, child:
            socket.send_fds(self._prep, [b'+'], [child.fileno()])
        _send(self._channel, self.harness, identity, str(self.cwd), source)
        _require(_receive(self._channel) == ['opened'])
        if self._opening and session_blocked(self._opening):
            self._blocked = True
            self._forget()
            _send(self._channel, 'block')
            result, = _receive(self._channel)
            _require(result in ('no_save', 'warning'))
            self._warning = result == 'warning'

    @staticmethod
    def _human(message):
        _require(type(message) is str and message.strip() and not message.lstrip().startswith(
            ('<', 'Another Claude session sent a message:', 'This is an app-generated request')))
        return message

    def _forget(self):
        self._message = self._token = self._opening = None

    @_private
    def begin(self, sequence, message=None):
        self._token = self._message = None
        _send(self._channel, 'begin', sequence)
        _require(_receive(self._channel) == ['checking'])
        self._sequence = sequence
        if self.harness == 'antigravity' and not self._blocked:
            self._human(message)
            if sequence == 1:
                _require(message == self._opening)
        self._opening = None
        self._message = self._human(message) if message is not None else None
        if self._blocked or (message is not None and session_blocked(message)):
            self._complete(True)
            return False
        return True

    @_private
    def deliver(self, sequence, message):
        """Claude/Codex için insan olayının yerine geçen gerçek sürücü teslimi."""
        _require(self.harness != 'antigravity')
        if self.begin(sequence, message):
            _require(self._message is not None)
            return self._complete(False)

    @_private
    def attest(self, sequence):
        _require(type(sequence) is int and sequence == self._sequence)
        name, _, data = self._event(sequence)
        if self.harness == 'antigravity':
            _require(name == 'PreInvocation' and type(data['invocationNum']) is int
                     and data['invocationNum'] == 0)
            message = self._human(data['lastUserInput'])
        else:
            _require(name == 'UserPromptSubmit')
            message = self._human(data['prompt'])
        if session_blocked(message):
            return self._complete(True)
        _require(self._message is None or self._message == message)
        self._message = message
        return self._complete(False)

    def _complete(self, blocked):
        self._blocked |= blocked
        if self._blocked:
            self._forget()
        _send(self._channel, 'attest', self._sequence, 'no_save' if self._blocked else 'checked')
        result, = _receive(self._channel)
        if self._blocked:
            _require(result in ('no_save', 'warning'))
            self._warning |= result == 'warning'
            return None
        _require(result == 'ready')
        token = self._token = object()

        def submit(raw, delivery=None):
            with self._lock:
                if token is not self._token:
                    return None
                try:
                    candidate = parse_candidate(raw)
                except ValueError:
                    if not self._reviewer:
                        raise
                    return dict(status='error', reason='invalid_request', notify=False, target_kind='none')
                if delivery is not None and (not self._reviewer or type(delivery) is not str
                                             or not re.fullmatch(r'[a-f0-9-]{36}', delivery)):
                    return dict(status='skipped', reason='conflict', notify=False, target_kind='none')
                return self._candidate(candidate, delivery)

        if self._reviewer:
            def result(key):
                with self._lock:
                    if token is self._token and type(key) is str and re.fullmatch(r'[a-f0-9-]{36}', key):
                        return self._query('result', key)
            submit.result = result
        return submit

    @_private
    def _query(self, operation, *args):
        _send(self._channel, operation, self._sequence, *args)
        result, = _receive(self._channel)
        return result

    @_private
    def stop(self):
        """Sürücü başka oturumdan kota işareti aldı. Bu oturumu da durdur."""
        _require(self._reviewer and self._channel is not None)
        _send(self._channel, 'stop')
        _require(_receive(self._channel) == [True])
        self.stopped = True

    def finish_turn(self):
        """Sürücü son yanıtı vermeden önce çağırır. Beklerken olay ucu açık kalır."""
        with self._lock:
            _require(self._reviewer and self._token is not None)
            sequence = self._sequence
            self._forget()
        while True:
            with self._lock:
                _require(sequence == self._sequence)
                results, self.stopped, self.audit_failed = self._query('finish_turn')
                if results is not None:
                    self.finish()
                    return results
            sleep(.02)

    @_private
    def _candidate(self, candidate, delivery):
        # Yasaklı bir alıntıyı aday kılığıyla dahi öbür uca taşıma.
        if local_evidence(self._message, candidate) is None:
            if self._reviewer:
                reason = 'conflict' if delivery is not None else 'transient'
                return dict(status='skipped', reason=reason, notify=False, target_kind='none')
            return None
        if self._reviewer:
            _send(self._channel, 'submit', self._sequence, delivery, candidate)
        else:
            _send(self._channel, 'candidate', self._sequence, candidate)
        reply = _receive(self._channel)
        if self._reviewer and len(reply) == 1:
            _require(reply[0].get('reason') == 'session_unverified')
            return reply[0]
        question, identity, sequence, snapshot = reply
        _require(question == 'check' and identity == self._identity
                 and sequence == self._sequence and snapshot == candidate)
        basis = local_evidence(self._message, snapshot)
        _send(self._channel, identity, sequence, sha256(_canonical(snapshot)).hexdigest(), basis)
        if self._reviewer:
            receipt, = _receive(self._channel)
            _require(isinstance(receipt, dict))
            return receipt
        _require(_receive(self._channel) == [basis])
        return basis

    def take_warning(self):
        with self._lock:
            result, self._warning = self._warning, False
            return result

    @_private
    def finish(self):
        self._forget()
        _send(self._channel, 'close', 'finish')
        _require(_receive(self._channel) == ['idle'])

    @_private
    def close(self):
        self._forget()
        name, _, data = self._event()
        if name == 'SessionStart':
            name = data['source']
            _require(name in ('compact', 'resume'))
        else:
            _require(name in ('Stop', 'PreCompact', 'SessionEnd'))
        _send(self._channel, 'close', name)
        _require(_receive(self._channel) == ['closed' if name == 'SessionEnd' else 'idle'])
        if name == 'SessionEnd':
            self.shutdown()

    def shutdown(self):
        with self._lock:
            self._closed = True
            self._forget()
            for sock in (self._channel, getattr(self, '_prep', None)):
                if sock is not None:
                    sock.close()
            child = self._process
            if self._owner != os.getpid() or child is None or child.returncode is not None:
                return
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()

    def __exit__(self, *exc):
        self.shutdown()
