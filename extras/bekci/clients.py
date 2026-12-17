"""Yalıtılmış resmî istemcilerin yerel protokolleri. Ağ ve kullanıcı profili yok."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import select
import secrets
import shutil
import socket
import struct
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


def _check_peer(channel, proc, role, path):
    """Soket adını bilmek yetmez. Yalnız bu bwrap'ın doğrudan geçidini al."""
    pid, uid, _ = struct.unpack('3i', channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    _check(uid == os.getuid() and pid > 0 and proc.poll() is None)

    def parent(current):
        status = (current / 'status').read_text()
        return Path('/proc') / str(int(status.split('PPid:')[1].split()[0]))

    peer = Path('/proc') / str(pid)
    client = parent(peer)
    if role == 'hook' and (client / 'exe').readlink() == Path('/usr/bin/sh'):
        client = parent(client)
    init = parent(client)
    _check(parent(init) == Path('/proc') / str(proc.pid)
           and (init / 'exe').readlink() == Path('/usr/bin/bwrap')
           and (client / 'exe').readlink() == Path(proc.args[proc.args.index('--') + 1])
           and (peer / 'exe').readlink() == Path('/usr/bin/python3'))
    argv = ['/usr/bin/python3', '-I', '-B', '/portal.py', role, path, '']
    _check((peer / 'cmdline').read_bytes().split(b'\0') == [os.fsencode(x) for x in argv])


def _launch(command):
    fds = (int(command[command.index('--bind-fd') + 1]),) if '--bind-fd' in command else ()
    return subprocess.Popen(command, pass_fds=fds, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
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


def _acp_read(proc, buffer, deadline):
    """Tek sınırlı satır. Yarım paket sessiz bekleme sayılmaz."""
    while b'\n' not in buffer:
        remaining = deadline - monotonic()
        if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
            _check(not buffer)
            return None
        data = os.read(proc.stdout.fileno(), 65536)
        _check(data and len(buffer) + len(data) <= 1048576)
        buffer.extend(data)
    line, _, rest = buffer.partition(b'\n')
    buffer[:] = rest
    return portal.read(line)


def _acp_session(result, updates):
    """Kurulu NewSessionResult ve aynı oturumun bildirimleri. Yalnız tanı."""
    identity = result.get('sessionId')
    _check(type(identity) is str and identity.strip())
    meta, options = result.get('_meta', {}), result.get('configOptions', [])
    _check(type(meta) is dict and type(options) is list)
    compact = 'unobserved'
    for params in updates:
        _check(type(params) is dict and params.get('sessionId') == identity)
        update = params.get('update')
        _check(type(update) is dict)
        kind = update.get('sessionUpdate')
        if kind == 'available_commands_update':
            commands = update.get('availableCommands')
            _check(type(commands) is list and all(
                type(c) is dict and type(c.get('name')) is str and c['name'].strip()
                and type(c.get('description')) is str for c in commands))
            compact = ('advertised' if any(c['name'] == 'compact' for c in commands)
                       else 'not_advertised')
        elif kind == 'config_option_update':
            options = update.get('configOptions')
            _check(type(options) is list)
        else:
            # İleti, araç, izin ve bilinmeyen bildirimler ön kontrolü keser.
            _check(kind in ('session_info_update', 'current_mode_update', 'usage_update'))
    # _meta serbest bir sözlük. Ayar seçenekleri ve eğik çizgi komutları
    # etkin araç envanteri veya tamamlanmış işlem kanıtı değildir.
    return dict(compact=compact, extensions='present' if meta else 'empty',
                options='present' if options else 'empty', reason='tools_unverified')


def _acp_exchange(proc, cwd, report):
    """Aynı stdio bağlantısında yalnız initialize ve session/new gönder."""
    buffer, updates = bytearray(), []
    caps = dict(terminal=False, fs=dict(readTextFile=False, writeTextFile=False))
    requests = (
        ('initialize', dict(protocolVersion=1, clientCapabilities=caps)),
        ('session/new', dict(cwd=str(cwd), mcpServers=[], _meta=dict(disableBuiltInTools=True))),
    )
    for number, (method, params) in enumerate(requests, 1):
        report['stage'] = 'initialize' if number == 1 else 'session_new'
        packet = dict(jsonrpc='2.0', id=number, method=method, params=params)
        data = json.dumps(packet).encode() + b'\n'
        _check(proc.stdin.write(data) == len(data))
        deadline = monotonic() + 15
        result = None
        while True:
            reply = _acp_read(proc, buffer, deadline)
            if reply is None:
                _check(result is not None)
                report.update(_acp_session(result, updates))
                return
            if reviewer._quota(reply):
                raise QuotaExceeded
            _check(reply.get('jsonrpc') == '2.0')
            if 'method' in reply:
                _check(number == 2 and set(reply) == {'jsonrpc', 'method', 'params'}
                       and reply['method'] == 'session/update' and len(updates) < 32)
                updates.append(reply['params'])
                continue
            _check(result is None and type(reply.get('id')) is int and reply['id'] == number)
            if 'error' in reply:
                error = reply['error']
                _check(set(reply) == {'jsonrpc', 'id', 'error'} and not updates
                       and type(error) is dict and type(error.get('code')) is int)
                report['reason'] = ('auth_required' if error['code'] == -32000
                                    and error.get('message') == 'Authentication required' else 'rpc_error')
                return
            _check(set(reply) == {'jsonrpc', 'id', 'result'} and type(reply['result']) is dict)
            result = reply['result']
            if number == 1:
                _check(not buffer and type(result.get('protocolVersion')) is int and result['protocolVersion'] == 1
                       and result['agentInfo']['name'] == 'Antigravity ACP Server')
                features = result['agentCapabilities']
                session = features['sessionCapabilities']
                _check(type(session) is dict and features.get('session_capabilities', session) == session)
                for key in ('loadSession', 'load_session'):
                    _check(key not in features or features[key] is ('load' in session))
                for action in ('load', 'resume'):
                    _check(action not in session or type(session[action]) is dict)
                    report[action] = 'advertised' if action in session else 'not_advertised'
                break
            # Komut duyurusu yanıttan önce veya sonra gelebilir. Sessizlik
            # komut yokluğu sayılmaz. Oturumu başka bir istekte kullanma.
            _acp_session(result, updates)
            report['stage'] = 'session_metadata'
            deadline = monotonic() + 1


def antigravity_preflight(entry, instruction):
    """Bağımsız ön kontrol. Dışarıya oturum, süreç veya yetki döndürmez."""
    report = dict(stage='profile', reason='unverified', tools='unverified',
                  load='unobserved', resume='unobserved', compact='unobserved')
    try:
        client = Native('antigravity', entry)
        with TemporaryDirectory(dir='/tmp', prefix='bekci-client-') as directory:
            root = Path(directory)
            cwd = root / 'A'
            cwd.mkdir()
            prepare(cwd, client.harness, entry)
            # Yalnız yapılandırma. Kanca ve aday alıcısı dinlemiyor.
            (root / 'ports').mkdir()
            command = client._command(root, cwd, instruction)
            client._verify_agent(command)
            report['stage'] = 'launch'
            proc = _launch(command[:command.index('--') + 2] + [
                'acp', '--agent', 'bekci', '--disable-telemetry', '--log-file', '/dev/null',
                '--include-default-customizations=false'])
            try:
                _acp_exchange(proc, cwd, report)
            finally:
                _stop(proc)
    except QuotaExceeded:
        report['reason'] = 'quota'
    except Exception:
        report['reason'] = 'unverified'
    return report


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
        self.profile = None
        self.resumable = False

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

        names = [item['name'] for item in portal.TOOLS]
        if name == 'claude':
            add(location + ('/settings.local.json' if self.entry == 'local' else '/settings.json'),
                dict(hooks=hooks))
            add('/mcp.json', {'mcpServers': {'bekci': mcp}})
            args = ['/claude', '-p', '--model', self.model, '--effort', 'medium',
                    '--input-format', 'stream-json', '--output-format', 'stream-json',
                    '--verbose', '--include-hook-events',
                    '--tools', '', '--allowedTools', ','.join('mcp__bekci__' + t for t in names),
                    '--permission-mode', 'dontAsk',
                    '--strict-mcp-config', '--mcp-config', '/mcp.json',
                    '--append-system-prompt', instruction]
            if not self.resumable:
                args.append('--no-session-persistence')
        elif name == 'codex':
            add(location + '/hooks.json', dict(hooks=hooks))
            config = reviewer._CONFIG.replace('hooks = false', 'hooks = true')
            config += ('\n[projects.' + json.dumps(str(cwd)) + ']\ntrust_level = "trusted"\n'
                       '[mcp_servers.bekci]\ncommand = "/usr/bin/python3"\n'
                       'required = true\nargs = ' + json.dumps(mcp['args']) + '\n'
                       'enabled_tools = ' + json.dumps(names) + '\n')
            for tool in names:
                config += f'[mcp_servers.bekci.tools.{tool}]\napproval_mode = "approve"\n'
            add(home + '/config.toml', config)
            args = ['/codex', 'app-server', '--stdio', '--strict-config']
        else:
            _check(not self.prompt_hook)
            hooks['PreInvocation'] = [{'hooks': [handler]}]
            add(location + '/hooks.json', {'bekci': hooks})
            # Her araç ayrı sunulsun. Genel call_mcp_tool yönlendiricisini isteme.
            mcp.update(enabledTools=names, tools={tool: {'eager': True} for tool in names})
            add(home + '/mcp_config.json', {'mcpServers': {'bekci': mcp}})
            add(home + '/agents/bekci.md',
                '---\nname: bekci\ndescription: Sentetik deney\nmainAgent: true\nsubagent: false\n'
                'excludeDefaultComponents: true\ntools: []\ninheritMcp: true\n---\n# Deney\n' + instruction)
            # Listeleme araç ve kanca ayrıntılarını vermiyor.
            self._agent_files = {src: (dst, src.lstat(), src.read_bytes()) for src, dst in files.items()}
            # Doğrulanamayan profilden konuşma başlatan bir komut üretme.
            args = ['/agy', '--help']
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
        if self.resumable:
            target = {'claude': '/empty/.claude/projects', 'codex': '/empty/.codex/sessions'}[self.harness]
            cmd += ['--bind-fd', str(self.profile_fd), target]
        for source, dest in files.items():
            cmd += ['--ro-bind', str(source), dest]
        return cmd + ['--remount-ro', '/', '--', *args]

    def _verify_agent(self, command):
        # Kurulu ayrıştırıcıya aynı salt okunur tanımları göster. Liste bir araç
        # envanteri değildir, tek başına gerçek konuşma açma izni vermez.
        prefix = command[:command.index('--') + 2]
        _check(self.harness == 'antigravity' and len(self._agent_files) == 3)
        for source, (target, original, content) in self._agent_files.items():
            current = source.lstat()
            _check(prefix.count(target) == 1 and os.path.samestat(current, original)
                   and current.st_size == len(content) and source.read_bytes() == content)
            pos = prefix.index(target)
            _check(prefix[pos-2:pos] == ['--ro-bind', str(source)])
        for args, expected in ((['agent'], [b'bekci']),
                               (['mcp', 'list'], b'NAME TYPE STATUS COMMAND/URL bekci stdio enabled '
                                b'/usr/bin/python3 -I -B /portal.py mcp /ports/tools'.split())):
            result = subprocess.run(prefix + args, stdin=subprocess.DEVNULL,
                                    capture_output=True, cwd='/', env={}, timeout=10)
            _check(result.returncode == 0 and not result.stderr and result.stdout.split() == expected)

    def _temporary_profile(self, stack):
        # Yalnız konuşma alt dizini yeniden bağlanır. Başlangıç ayarları ve
        # kimlik bilgileri için her süreçte yine boş bir ev kullanılır.
        _check(any(line.split()[4] == '/dev/shm' and ' - tmpfs ' in line
                   for line in Path('/proc/self/mountinfo').read_text().splitlines()))
        self.profile = Path(stack.enter_context(TemporaryDirectory(dir='/dev/shm', prefix='bekci-run-')))
        self.profile_fd = os.open(self.profile, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, self.profile_fd)

    @contextmanager
    def connect(self, cwd, instruction, *, resumable=False):
        _check(not hasattr(self, 'proc') and cwd.is_absolute())
        if resumable:
            self.check_control('resume')
        self.resumable = resumable
        self.cwd = cwd
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory(dir='/tmp', prefix='bekci-client-')))
            (root / 'ports').mkdir(mode=0o700)
            self.hooks = _listener(stack, root / 'ports' / self.hook_name)
            self.tools = _listener(stack, root / 'ports/tools')
            # Adın gizliliğine güvenilmez. Her bağlantıda göndereni doğrula.
            (root / 'ports').chmod(0o100)
            stack.callback((root / 'ports').chmod, 0o700)
            if resumable:
                self._temporary_profile(stack)
            command = self.command = self._command(root, cwd, instruction)
            if self.harness == 'antigravity':
                self._verify_agent(command)
                # Özel ajanı tanıması etkin araçları doğrulamaz. Kurulu ACP
                # istemcisi oturum açmadan bu bilgiyi vermiyor.
                raise PermissionError('agent_tools_unverified')
            if self.harness == 'codex':
                # İlk süreç yalnız bizim ürettiğimiz geçici kancaların özetini alır.
                config = Path(command[command.index('/empty/.codex/config.toml') - 1])
                self.proc = _launch(command)
                try:
                    self.expected = self._hooks(verify=False)
                finally:
                    _stop(self.proc)
                self.buffer = b''
                with config.open('a', encoding='utf-8') as out:
                    for key, digest in self.expected:
                        out.write('\n[hooks.state.' + json.dumps(key) + ']\ntrusted_hash = '
                                  + json.dumps(digest) + '\n')
            self.proc = _launch(command)
            stack.callback(lambda: _stop(self.proc))
            self.deadline = monotonic() + 30
            try:
                if self.harness == 'codex':
                    _check(self._hooks(verify=True) == self.expected)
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
        self._rpc('config/read', dict(cwd=str(self.cwd)))
        self._wait_rpc()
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
    def start(self, cwd, instruction, *, resumable=False):
        with self.connect(cwd, instruction, resumable=resumable):
            if self.harness == 'codex':
                self._rpc('thread/start', dict(cwd=str(cwd), model=self.model, ephemeral=not resumable,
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
        first = self.harness == 'antigravity' and seq == 1 and self.identity is None
        if self.harness == 'codex':
            self._wait_rpc()
        continuing = (self.control_event == 'resume' and self.harness == 'codex'
                      and not self.control_sent)
        _check(seq == self.sequence + 1 and (first or self.identity)
               and not self.pending and (not self.control_event or continuing))
        if continuing:
            self.control_sent = True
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
            _check(self.pending is None)
            # İki uç hazırsa önce kanca. Diğer bağlantı kendi kuyruğunda kalır.
            hook = self.hooks in ready
            listener = self.hooks if hook else self.tools
            self.pending, _ = listener.accept()
            self.pending.settimeout(min(5, remaining))
            role = 'hook' if hook else 'mcp'
            _check_peer(self.pending, self.proc, role, '/ports/' + (self.hook_name if hook else 'tools'))
            data, _, flags, _ = self.pending.recvmsg(32768)
            _check(data and not flags & socket.MSG_TRUNC)
            return ('hook' if hook else 'tool'), portal.read(data)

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
                self.check_control(self.control_event)
                _check(name == 'SessionStart' and data.get('source') == self.control_event)
                if self.control_event == 'resume':
                    _check(data.get('cwd') == str(self.cwd) and not self.control_seen)
                self.control_seen = True
            seq = self.sequence if name in ('UserPromptSubmit', 'PreInvocation') else None
            self.reply({'ok': True})
            return seq, data

    def _init(self, identity):
        _check(identity and self.identity in (None, identity))
        self.identity = identity
        self.confirmed = True

    def _stream(self, data):
        if self.harness == 'codex':
            return self._codex(data)
        if self.harness == 'claude':
            if data.get('type') == 'rate_limit_event' and data['rate_limit_info']['status'] == 'rejected':
                raise QuotaExceeded
            _check(data.get('session_id', self.identity) == self.identity or self.identity is None)
            if self.control_event == 'resume' and data.get('hook_event') == 'SessionStart':
                _check(data['type'] == 'system' and data.get('session_id') == self.identity)
                if data['subtype'] == 'hook_started':
                    _check(data.get('hook_id') and self.resume_hook is None)
                    self.resume_hook = data['hook_id']
                elif data['subtype'] == 'hook_response':
                    _check(self.control_seen and self.resume_hook and data.get('hook_id') == self.resume_hook
                           and data.get('exit_code') == 0 and data.get('outcome') == 'success')
                    self.control_done = True
            if data.get('subtype') == 'init':
                _check(data['model'].split('[')[0] == self.model)
                self._init(data['session_id'])
            if data.get('subtype') == 'compact_boundary':
                _check(self.control_event == 'compact' and data.get('type') == 'system'
                       and data.get('session_id') == self.identity and not self.compacted)
                self.compacted = True
            if data['type'] == 'result':
                _check(self.confirmed and data.get('session_id') == self.identity and data.get('is_error') is False)
                if self.control_event:
                    _check(self.compacted and self.control_seen)
                    self.control_done = True
                    return
                return data['result']
        else:
            # init.tools istemci derlemesinin tanıtımıdır. Aynı dört adı
            # taşısa bile etkin oturumun yetkisini veya geri yüklemeyi göstermez.
            if reviewer._quota(data):
                raise QuotaExceeded
            raise PermissionError('agent_tools_unverified')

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
            if self.method == 'config/read':
                config = result['config']
                servers = config['mcp_servers']
                _check(config['approval_policy'] == 'on-request' and set(servers) == {'bekci'})
                _check(all(config.get('features', {}).get(k) is False for k in (
                    'shell_tool', 'unified_exec', 'code_mode', 'apps', 'plugins', 'multi_agent_v2')))
                server = servers['bekci']
                names = {item['name'] for item in portal.TOOLS}
                _check(server['command'] == '/usr/bin/python3' and server['enabled'] is True
                       and server['args'] == ['-I', '-B', '/portal.py', 'mcp', '/ports/tools']
                       and set(server['enabled_tools']) == names
                       and server['tools'] == {t: {'approval_mode': 'approve'} for t in names})
                self.tool_approvals = names
            if self.method == 'hooks/list':
                self.hook_list = result['data']
            if self.method in ('thread/start', 'thread/resume'):
                _check(result['model'] == self.model and result['reasoningEffort'] == 'medium'
                       and result['cwd'] == str(self.cwd))
                thread = result['thread']
                identity = thread['id']
                _check(thread['ephemeral'] is (not self.resumable) and thread['cwd'] == str(self.cwd))
                if self.method == 'thread/resume':
                    _check(self.control_event == 'resume' and identity == self.identity
                           and thread['path'] == self.thread_path and self.thread_path)
                    if self.previous_turn:
                        last = thread['turns'][-1] if thread['turns'] else {}
                        _check(last.get('id') == self.previous_turn and last.get('status') == 'completed')
                    self.control_done = True
                elif self.resumable:
                    self.thread_path = thread['path']
                    _check(self.thread_path and Path(self.thread_path).is_relative_to('/empty/.codex/sessions')
                           and '..' not in Path(self.thread_path).parts)
                self._init(identity)
            if self.method == 'turn/start':
                self.turn = result['turn']['id']
            return
        if 'threadId' in params:
            _check(self.identity in (None, params['threadId']))
        if self.control_event == 'compact' and method == 'turn/started':
            _check(params.get('threadId') == self.identity and not self.turn
                   and params['turn']['id'] and params['turn']['id'] != self.previous_turn)
            self.turn = params['turn']['id']
        if method == 'thread/compacted' or (method == 'item/completed'
                                            and params['item']['type'] == 'contextCompaction'):
            _check(self.control_event == 'compact' and params.get('threadId') == self.identity
                   and self.turn and params['turnId'] == self.turn)
            self.compacted = True
        if self.control_event == 'compact' and method == 'turn/completed':
            _check(self.compacted and self.control_seen and self.turn
                   and params.get('threadId') == self.identity
                   and params['turn']['id'] == self.turn and params['turn']['status'] == 'completed')
            self.control_done = True
            return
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

    def check_control(self, action):
        _check(action in ('compact', 'resume') and self.harness in ('claude', 'codex'))

    def control(self, action):
        self.check_control(action)
        _check(self.identity and self.confirmed and not self.control_event
               and self.pending is None and self.rpc == self.replied)
        if action == 'resume':
            _check(self.resumable and self.profile is not None)
        self.control_event, self.deadline = action, monotonic() + 60
        self.control_seen = self.compacted = self.control_done = False
        self.previous_turn, self.turn = self.turn, None
        if action == 'resume':
            self._restart()
        elif self.harness == 'codex':
            self._rpc('thread/compact/start', dict(threadId=self.identity))
        else:
            self._send({'type': 'user', 'message': {'role': 'user', 'content': '/compact'}})

    def _restart(self):
        old = self.proc
        _stop(old)
        _check(old.poll() is not None and os.path.samestat(self.profile.lstat(), os.fstat(self.profile_fd)))
        self.buffer, self.confirmed, self.control_sent = b'', False, False
        command = self.command.copy()
        if self.harness == 'claude':
            self.resume_hook = None
            command += ['--resume', self.identity]
        self.proc = _launch(command)
        _check(self.proc.pid != old.pid)
        if self.harness == 'codex':
            _check(self._hooks(verify=True) == self.expected)
            self._rpc('thread/resume', dict(threadId=self.identity))
        self.deadline = monotonic() + 60

    def confirm_control(self, action):
        self.check_control(action)
        _check(action == self.control_event and self.control_seen)
        while not self.control_done or self.rpc != self.replied:
            source, data = self._wire()
            _check(source == 'stream' and self._stream(data) is None)
        if action == 'compact':
            _check(self.compacted)
        elif self.harness == 'codex':
            _check(self.confirmed and self.control_sent and self.turn and self.turn != self.previous_turn)
        # Claude ilk kullanıcı iletisinde modeli ayrıca doğrulamalı. Kanca
        # sonucu tek başına yeni sürecin modelini onaylamaz.
        self.control_event = None
        return True
