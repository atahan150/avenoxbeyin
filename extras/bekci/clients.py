"""Yalıtılmış resmî istemcilerin yerel protokolleri. Ağ ve kullanıcı profili yok."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import select
import secrets
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from . import portal, reviewer
from .controller import QuotaExceeded


_MODELS = {'claude': 'claude-sonnet-5-5', 'codex': 'gpt-6.3-astra',
           'antigravity': 'gemini-4-neon-medium'}
_DIR = {'claude': '.claude', 'codex': '.codex', 'antigravity': '.agents'}
_HOME = {'claude': '/empty/.claude', 'codex': '/empty/.codex',
         'antigravity': '/empty/.gemini/config'}


def _check(ok):
    if not ok:
        raise PermissionError('client_unverified')


def prepare(cwd, harness, entry):
    """Salt okunur proje bağından önce boş bağlama noktası hazırla."""
    if entry == 'local':
        folder = cwd / _DIR[harness]
        folder.mkdir(mode=0o700)
        name = 'settings.local.json' if harness == 'claude' else 'hooks.json'
        (folder / name).touch(mode=0o600, exist_ok=False)


def _listener(stack, path):
    sock = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
    sock.bind(str(path))
    sock.listen(1)
    return sock


def _launch(command):
    return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=0, cwd='/', env={})


def _stop(proc):
    proc.stdin.close()
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    finally:
        proc.stdout.close()


class Native:
    """Sürücüye özel. Araç isteği hiçbir durumda kanca olarak okunmaz."""

    def __init__(self, harness, entry, *, prompt_hook=False):
        _check(harness in _MODELS and entry in ('local', 'bridge'))
        self.harness, self.entry = harness, entry
        self.model, self.prompt_hook = _MODELS[harness], prompt_hook
        self.sequence = self.rpc = 0
        self.identity = self.pending = self.turn = self.control_event = None
        self.buffer = b''
        self.hook_name = secrets.token_hex(20)
        self.confirmed = False
        self.replied = 0

    def _profile(self, root, cwd, instruction):
        name = self.harness
        home = _HOME[name]
        location = str(cwd / _DIR[name]) if self.entry == 'local' else home
        mcp = dict(command='/usr/bin/python3', args=['-I', '-B', '/portal.py', 'mcp', '/ports/tools'])
        handler = dict(type='command', command='/usr/bin/python3 -I -B /portal.py hook /ports/' + self.hook_name,
                       timeout=10)
        hooks = {'SessionStart': [{'hooks': [handler]}]}
        if self.prompt_hook:
            hooks['UserPromptSubmit'] = [{'hooks': [handler]}]
        files = {}

        def add(path, data):
            dest = root / str(len(files))
            dest.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')
            files[dest] = path

        if name == 'claude':
            add(location + ('/settings.local.json' if self.entry == 'local' else '/settings.json'),
                dict(hooks=hooks))
            add('/mcp.json', {'mcpServers': {'bekci': mcp}})
            args = ['/claude', '-p', '--model', self.model, '--effort', 'medium',
                    '--input-format', 'stream-json', '--output-format', 'stream-json',
                    '--verbose', '--include-hook-events', '--no-session-persistence',
                    '--tools', '', '--allowedTools', 'mcp__bekci__*', '--permission-mode', 'dontAsk',
                    '--strict-mcp-config', '--mcp-config', '/mcp.json',
                    '--append-system-prompt', instruction]
        elif name == 'codex':
            add(location + '/hooks.json', dict(hooks=hooks))
            config = reviewer._CONFIG.replace('hooks = false', 'hooks = true')
            config += ('\n[projects.' + json.dumps(str(cwd)) + ']\ntrust_level = "trusted"\n'
                       '[mcp_servers.bekci]\ncommand = "/usr/bin/python3"\n'
                       'required = true\nargs = ' + json.dumps(mcp['args']) + '\n')
            add(home + '/config.toml', config)
            args = ['/codex', 'app-server', '--stdio', '--strict-config']
        else:
            add(location + '/hooks.json', {'bekci': {'SessionStart': [handler],
                                                     'PreInvocation': [handler]}})
            add(home + '/GEMINI.md', instruction)
            add(home + '/mcp_config.json', {'mcpServers': {'bekci': mcp}})
            args = ['/agy', '--model', self.model, '--effort', 'medium', '--add-dir', str(cwd),
                    '--input-format', 'stream-json', '--output-format', 'stream-json',
                    '--log-file', '/dev/null', '--print-timeout', '135s', '--print=']
        return files, args

    def _command(self, root, cwd, instruction):
        files, args = self._profile(root, cwd, instruction)
        binary = (reviewer.installed_binary() if self.harness == 'codex'
                  else str(Path(shutil.which(args[0][1:])).resolve(strict=True)))
        cmd = ['/usr/bin/bwrap', '--unshare-user', '--unshare-all', '--disable-userns',
               '--die-with-parent', '--new-session', '--cap-drop', 'ALL', '--clearenv',
               '--setenv', 'HOME', '/empty', '--setenv', 'CODEX_HOME', '/empty/.codex',
               '--setenv', 'PATH', '/usr/bin:/bin', '--setenv', 'GOMAXPROCS', '2',
               '--setenv', 'TOKIO_WORKER_THREADS', '2', '--setenv', 'RAYON_NUM_THREADS', '2',
               '--setenv', 'CLAUDE_CODE_DISABLE_AUTO_MEMORY', '1',
               '--ro-bind', '/usr/lib', '/usr/lib', '--symlink', 'usr/lib', '/lib',
               '--symlink', 'usr/lib', '/lib64', '--symlink', 'usr/bin', '/bin',
               '--ro-bind', '/usr/bin/python3', '/usr/bin/python3',
               '--ro-bind', '/usr/bin/sh', '/usr/bin/sh', '--ro-bind', binary, args[0],
               '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp', '--tmpfs', '/empty',
               '--ro-bind', str(cwd), str(cwd), '--chdir', str(cwd),
               '--ro-bind', str(root / 'ports'), '/ports',
               '--ro-bind', str(Path(portal.__file__).resolve()), '/portal.py']
        for source, dest in files.items():
            cmd += ['--ro-bind', str(source), dest]
        return cmd + ['--remount-ro', '/', '--', *args]

    @contextmanager
    def connect(self, cwd, instruction):
        _check(not hasattr(self, 'proc') and cwd.is_absolute())
        self.cwd = cwd
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory(dir='/tmp', prefix='bekci-client-')))
            (root / 'ports').mkdir(mode=0o700)
            self.hooks = _listener(stack, root / 'ports' / self.hook_name)
            self.tools = _listener(stack, root / 'ports/tools')
            # İstemci araç kanalı yalnız kendi sabit adını bilir.
            (root / 'ports').chmod(0o100)
            stack.callback((root / 'ports').chmod, 0o700)
            command = self._command(root, cwd, instruction)
            if self.harness == 'codex':
                # İlk süreç yalnız bizim ürettiğimiz geçici kancaların özetini alır.
                config = Path(command[command.index('/empty/.codex/config.toml') - 1])
                self.proc = _launch(command)
                try:
                    expected = self._hooks(verify=False)
                finally:
                    _stop(self.proc)
                self.buffer = b''
                with config.open('a', encoding='utf-8') as out:
                    for key, digest in expected:
                        out.write('\n[hooks.state.' + json.dumps(key) + ']\ntrusted_hash = '
                                  + json.dumps(digest) + '\n')
            self.proc = _launch(command)
            stack.callback(_stop, self.proc)
            self.deadline = monotonic() + 30
            try:
                if self.harness == 'codex':
                    _check(self._hooks(verify=True) == expected)
                    self.hooks_verified = True
                yield
            finally:
                if self.pending is not None:
                    self.pending.close()

    def _hooks(self, *, verify):
        self.deadline = monotonic() + 15
        self._rpc('initialize', dict(clientInfo=dict(name='bekci', title='Bekci', version='1'),
                                     capabilities=dict(experimentalApi=True)))
        self._wait_rpc()
        self._send({'method': 'initialized'})
        self._rpc('hooks/list', dict(cwds=[str(self.cwd)]))
        self._wait_rpc()
        rows = self.hook_list
        _check(len(rows) == 1 and not rows[0]['errors'])
        source = (self.cwd / '.codex' if self.entry == 'local' else Path(_HOME['codex'])) / 'hooks.json'
        hooks = rows[0]['hooks']
        names = {'sessionStart', 'userPromptSubmit'} if self.prompt_hook else {'sessionStart'}
        _check(len(hooks) == len(names) and {h['eventName'] for h in hooks} == names)
        for h in hooks:
            _check(h['sourcePath'] == str(source) and h['enabled'] and h['currentHash']
                   and (not verify or h['trustStatus'] == 'trusted'))
        return sorted((h['key'], h['currentHash']) for h in hooks)

    @contextmanager
    def start(self, cwd, instruction):
        with self.connect(cwd, instruction):
            if self.harness == 'codex':
                self._rpc('thread/start', dict(cwd=str(cwd), model=self.model, ephemeral=True,
                          developerInstructions=instruction, allowProviderModelFallback=False,
                          config={'model_reasoning_effort': 'medium'}))
            yield

    def _send(self, body):
        data = json.dumps(body).encode() + b'\n'
        _check(self.proc.stdin.write(data) == len(data))

    def _rpc(self, method, params):
        self.rpc += 1
        self._send(dict(id=self.rpc, method=method, params=params))
        self.method = method

    def _wait_rpc(self):
        while self.replied != self.rpc:
            source, data = self._wire()
            _check(source == 'stream' and self._stream(data) is None)

    def send(self, seq, message):
        _check(seq == self.sequence + 1 and self.identity and not self.pending)
        if self.harness == 'codex':
            self._wait_rpc()
        self.sequence, self.deadline, self.turn = seq, monotonic() + 150, None
        self.answer = None
        if self.harness == 'codex':
            self._rpc('turn/start', dict(threadId=self.identity, model=self.model, effort='medium',
                                         input=[dict(type='text', text=message)]))
        else:
            field = 'event' if self.harness == 'antigravity' else 'type'
            self._send({field: 'user', 'message': {'role': 'user', 'content': message}})

    def _wire(self):
        while True:
            remaining = self.deadline - monotonic()
            _check(remaining > 0 and len(self.buffer) <= 1048576)
            if b'\n' in self.buffer:
                line, self.buffer = self.buffer.split(b'\n', 1)
                return 'stream', portal.read(line)
            ready = select.select([self.proc.stdout, self.hooks, self.tools], [], [], remaining)[0]
            _check(ready)
            if self.proc.stdout in ready:
                data = os.read(self.proc.stdout.fileno(), 65536)
                _check(data)
                self.buffer += data
                continue
            _check(len(ready) == 1 and self.pending is None)
            self.pending, _ = ready[0].accept()
            self.pending.settimeout(min(5, remaining))
            data, _, flags, _ = self.pending.recvmsg(32768)
            _check(data and not flags & socket.MSG_TRUNC)
            return ('hook' if ready[0] is self.hooks else 'tool'), portal.read(data)

    def reply(self, result):
        data = json.dumps(result).encode()
        with self.pending as channel:
            _check(channel.send(data) == len(data))
        self.pending = None

    def read_event(self):
        while True:
            source, data = self._wire()
            if source == 'stream':
                _check(self._stream(data) is None)
                continue
            _check(source == 'hook')
            name = data.get('hook_event_name', data.get('hookEventName'))
            identity = data.get('session_id', data.get('conversationId'))
            if self.identity is None:
                _check(name == 'SessionStart' and identity)
                self.identity = identity
            _check(identity == self.identity)
            if self.control_event:
                _check(name == 'SessionStart' and data.get('source') == self.control_event)
                self.control_seen = True
            seq = self.sequence if name in ('UserPromptSubmit', 'PreInvocation') else None
            self.reply({'ok': True})
            return seq, data

    def _init(self, identity):
        _check(identity and self.identity in (None, identity))
        self.identity = identity
        self.confirmed = True
        if self.control_event == 'resume':
            self.resumed = True

    def _stream(self, data):
        if self.harness == 'codex':
            return self._codex(data)
        if self.harness == 'claude':
            if data.get('type') == 'rate_limit_event' and data['rate_limit_info']['status'] == 'rejected':
                raise QuotaExceeded
            _check(data.get('session_id', self.identity) == self.identity or self.identity is None)
            if data.get('subtype') == 'init':
                _check(data['model'].split('[')[0] == self.model)
                self._init(data['session_id'])
            if data.get('subtype') == 'compact_boundary':
                self.compacted = True
            if data['type'] == 'result':
                _check(self.confirmed and data.get('session_id') == self.identity and data.get('is_error') is False)
                return data['result']
        else:
            if 'init' in data:
                _check(data['init']['model'] == self.model and data['init']['cwd'] == str(self.cwd))
                self._init(data['conversation_id'])
            if 'step_update' in data and data['step_update'].get('step_type') in ('COMPACT', 'compact'):
                self.compacted = True
            if 'result' in data:
                result = data['result']
                if reviewer._quota(result.get('error')):
                    raise QuotaExceeded
                _check(self.confirmed and result['conversation_id'] == self.identity and not result.get('error')
                       and result['status'] in ('success', 'completed', 'ok', 'SUCCESS'))
                return result['response']

    def _codex(self, data):
        method, params = data.get('method'), data.get('params', {})
        if method == 'error' or 'error' in data:
            if reviewer._quota(data):
                raise QuotaExceeded
            raise PermissionError('client_error')
        _check(method not in ('model/changed', 'model/rerouted'))
        if 'id' in data:
            _check(not method and data['id'] == self.rpc and self.replied < self.rpc)
            self.replied = self.rpc
            result = data['result']
            if self.method == 'hooks/list':
                self.hook_list = result['data']
            if self.method in ('thread/start', 'thread/resume'):
                _check(result['model'] == self.model and result['reasoningEffort'] == 'medium'
                       and result['cwd'] == str(self.cwd))
                identity = result['thread']['id']
                _check(self.identity in (None, identity))
                self._init(identity)
                self.resumed = self.method == 'thread/resume'
            if self.method == 'turn/start':
                self.turn = result['turn']['id']
            return
        if 'threadId' in params:
            _check(self.identity in (None, params['threadId']))
        if method == 'thread/compacted':
            self.compacted = True
        if method == 'item/completed' and params['item']['type'] == 'agentMessage':
            _check(self.turn and params['turnId'] == self.turn)
            self.answer = params['item']['text']
        if method == 'turn/completed':
            _check(self.turn and params['turn']['id'] == self.turn
                   and params['turn']['status'] == 'completed' and self.answer)
            return self.answer

    def next_event(self, seq):
        _check(seq == self.sequence)
        while True:
            source, data = self._wire()
            if source == 'tool':
                portal.tool(data)
                return source, data
            if source == 'hook':
                # Sonraki araç döngüleri yeni insan turu sayılmaz.
                _check(self.harness == 'antigravity' and data['hookEventName'] == 'PreInvocation'
                       and data['conversationId'] == self.identity
                       and type(data['invocationNum']) is int and data['invocationNum'] > 0)
                self.reply({'ok': True})
                continue
            answer = self._stream(data)
            if answer is not None:
                return 'final', answer

    def control(self, action):
        _check(action in ('compact', 'resume') and self.identity)
        self.control_event, self.deadline = action, monotonic() + 60
        self.control_seen = self.compacted = self.resumed = False
        if self.harness == 'codex':
            self._rpc('thread/compact/start' if action == 'compact' else 'thread/resume',
                      dict(threadId=self.identity))
        else:
            field = 'event' if self.harness == 'antigravity' else 'type'
            self._send({field: 'user', 'message': {'role': 'user', 'content': '/' + action}})

    def confirm_control(self, action):
        _check(self.control_event == action and self.control_seen)
        self.control_event = None
        # Eksik ikinci kanıtı başarılı sayma.
        while not (self.compacted if action == 'compact' else self.resumed):
            source, data = self._wire()
            _check(source == 'stream')
            self._stream(data)
        return True
