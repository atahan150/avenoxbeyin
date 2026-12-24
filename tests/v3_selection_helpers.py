"""Disposable homes and a fixed clock for the selective recording tests."""
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import time_ns
import unittest
from unittest.mock import patch

from v3_package_helpers import ROOT, clean_environ, inherited_env, isolated_env

# The bounded local run passes its budget to every test module process. Read it
# once at import: SelectionCase later clears os.environ for each test.
BUDGET_VARIABLE = 'BEYIN_V3_TEST_MAX_ACTIVE'
SELECTION_MAX_ACTIVE = 2
_BUDGET = os.environ.get(BUDGET_VARIABLE)


def max_active(default, budget=None):
    """Concurrent participants a race fixture may start: its own count, capped by the budget."""
    raw = _BUDGET if budget is None else budget
    if raw is None:
        return default
    if not raw.isdigit() or int(raw) < 2:
        raise ValueError(BUDGET_VARIABLE + ' must be an integer of at least 2')
    return min(default, int(raw))


def shares(total, workers):
    """Split total calls over workers without changing the number of calls."""
    return [total // workers + (index < total % workers) for index in range(workers)]


class SelectionCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.enterContext(clean_environ())
        self.enterContext(patch.dict(os.environ, isolated_env(self.root / 'home'), clear=True))
        self.env = inherited_env()
        self.now = datetime(2026, 12, 14, 10, tzinfo=timezone.utc)
        runtime = ROOT / 'template/.claude/scripts'
        name = 'beyin_v3_selection_state'
        if not (runtime / (name + '.py')).is_file():
            self.fail('Selective state interface is missing')
        self.enterContext(patch.object(sys, 'path', [str(runtime), *sys.path]))
        self.selection = importlib.import_module(name)
        for member in ('Context', 'inspect_state', 'set_mode'):
            if not callable(getattr(self.selection, member, None)):
                self.fail('Missing selective state interface: ' + member)
        self.ctx = self.context('fixture')
        self.vault, self.state = self.ctx.vault, self.ctx.state

    def context(self, name):
        base = self.root / name
        vault, state = base / 'vault', base / 'state'
        vault.mkdir(parents=True)
        state.mkdir(mode=0o700)
        return self.selection.Context(vault, state, lambda: self.now)


def tree_bytes(root):
    """Include empty directories so a refused operation cannot hide setup work."""
    return {path.relative_to(root).as_posix(): None if path.is_dir() else path.read_bytes()
            for path in root.rglob('*')}


def content_rows(store):
    with store._connect() as db:
        return tuple(tuple(db.execute(f'SELECT * FROM {table} ORDER BY 1'))
                     for table in ('records', 'events', 'receipts'))


def side_effects(before, after, old_rows, new_rows, copies, temps, remote_calls):
    paths = {path for path in before.keys() | after.keys() if before.get(path, ...) != after.get(path, ...)}
    inbox = sum('inbox' in path.casefold() or 'yakala' in path.casefold() for path in paths)
    db_rows = sum(len(set(new) - set(old)) + len(set(old) - set(new))
                  for old, new in zip(old_rows, new_rows))
    return len(paths) - inbox, db_rows, inbox, copies, temps, remote_calls


# First-write observer. The same source runs in this process and, through a generated
# sitecustomize, in installed child processes. It keeps channel counts, never content.
PROBE_SOURCE = r'''
import atexit, builtins, http.client, io, json, os, socket, sqlite3, subprocess, sys
from unittest import mock

CHANNELS = ('file', 'path', 'sqlite', 'subprocess', 'outbound')


class Probe:
    def __init__(self, needles, flagged=None):
        self.needles = {name: needle.encode('utf-8') for name, needle in needles.items()}
        # A synthetic value the local secret scanner reports as a secret, instead of a real pattern.
        self.flagged = flagged
        self.flagged_hits = 0
        self.hits = {name: dict.fromkeys(CHANNELS, 0) for name in needles}
        self.network = 0
        self.downloader = mock.Mock(side_effect=AssertionError('download'))
        self._undo = []

    def see(self, channel, data):
        if isinstance(data, str):
            data = data.encode('utf-8', 'surrogatepass')
        elif isinstance(data, (list, tuple)):
            data = b'\0'.join(os.fsencode(part) if isinstance(part, (str, bytes, os.PathLike))
                              else str(part).encode() for part in data)
        elif isinstance(data, os.PathLike):
            data = os.fsencode(data)
        elif not isinstance(data, (bytes, bytearray, memoryview)):
            return
        data = bytes(data)
        for name, needle in self.needles.items():
            if needle in data:
                self.hits[name][channel] += 1

    def _patch(self, owner, name, value):
        self._undo.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def install(self):
        probe = self
        real_open, real_write = io.open, os.write

        class Writer:
            def __init__(self, handle):
                object.__setattr__(self, '_handle', handle)

            def write(self, data):
                probe.see('file', data)
                return self._handle.write(data)

            def writelines(self, lines):
                lines = list(lines)
                for line in lines:
                    probe.see('file', line)
                return self._handle.writelines(lines)

            def __enter__(self):
                self._handle.__enter__()
                return self

            def __exit__(self, *exc):
                return self._handle.__exit__(*exc)

            def __iter__(self):
                return iter(self._handle)

            def __getattr__(self, name):
                return getattr(self._handle, name)

        def opened(file, mode='r', *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            probe.see('path', file if not isinstance(file, int) else b'')
            return Writer(handle) if any(flag in mode for flag in 'wax+') else handle

        def written(fd, data):
            probe.see('file', data)
            return real_write(fd, data)

        for owner in (builtins, io):
            self._patch(owner, 'open', opened)
        self._patch(os, 'write', written)
        for name in ('replace', 'rename', 'link', 'symlink'):
            real = getattr(os, name)
            def moved(src, dst, *args, _real=real, **kwargs):
                probe.see('path', [src, dst])
                return _real(src, dst, *args, **kwargs)
            self._patch(os, name, moved)

        real_connect, real_connection = sqlite3.connect, sqlite3.Connection

        class Traced(real_connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.set_trace_callback(lambda statement: probe.see('sqlite', statement))

        def connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            connection.set_trace_callback(lambda statement: probe.see('sqlite', statement))
            return connection
        self._patch(sqlite3, 'connect', connect)
        self._patch(sqlite3, 'Connection', Traced)

        real_popen = subprocess.Popen

        class Popen(real_popen):
            def __init__(self, args, *rest, **kwargs):
                probe.see('subprocess', args if isinstance(args, (list, tuple)) else [args])
                super().__init__(args, *rest, **kwargs)

            def communicate(self, input=None, *rest, **kwargs):
                if input is not None:
                    probe.see('subprocess', input)
                return super().communicate(input, *rest, **kwargs)
        self._patch(subprocess, 'Popen', Popen)

        # Outbound input: request lines, headers and bodies, and raw socket payloads,
        # counted before the connection is refused.
        real_request = http.client.HTTPConnection.request

        def outbound_request(connection, method, url, body=None, headers={}, **kwargs):
            probe.see('outbound', [method, url, connection.host, *map(str, dict(headers).items())])
            if body is not None and not hasattr(body, 'read'):
                probe.see('outbound', body)
            return real_request(connection, method, url, body, headers, **kwargs)
        self._patch(http.client.HTTPConnection, 'request', outbound_request)
        for name in ('send', 'sendall', 'sendto'):
            real_send = getattr(socket.socket, name)

            def sent(sock, data, *args, _real=real_send):
                # A loopback reply of the local web server is not an outbound send.
                try:
                    local = sock.getpeername()[0] in ('127.0.0.1', '::1')
                except (OSError, IndexError, TypeError):
                    local = False
                if sock.family != getattr(socket, 'AF_UNIX', None) and not local:
                    probe.see('outbound', data)
                return _real(sock, data, *args)
            self._patch(socket.socket, name, sent)

        def refused(sock, address, *args):
            if sock.family != getattr(socket, 'AF_UNIX', None):
                probe.network += 1
                raise OSError('network refused by the write probe')
            return real_socket_connect(sock, address, *args)
        real_socket_connect = socket.socket.connect
        self._patch(socket.socket, 'connect', refused)
        self._patch(socket.socket, 'connect_ex', lambda sock, address: refused(sock, address) or 0)

        def flag(module):
            real_redact = module.redact

            def redact(text, *args, **kwargs):
                if probe.flagged and isinstance(text, str) and probe.flagged in text:
                    probe.flagged_hits += 1
                    return text.replace(probe.flagged, '[REDACTED]'), 1
                return real_redact(text, *args, **kwargs)
            module.redact = redact

        class Updater:
            def find_spec(self, name, path=None, target=None):
                if name not in ('beyin_v3_update', 'beyin_v3_secrets'):
                    return None
                from importlib.machinery import PathFinder
                spec = PathFinder.find_spec(name, path)
                if spec is None:
                    return None
                execute = spec.loader.exec_module

                def exec_module(module):
                    execute(module)
                    if name == 'beyin_v3_update':
                        module._download = probe.downloader
                    else:
                        flag(module)
                spec.loader.exec_module = exec_module
                return spec
        sys.meta_path.insert(0, Updater())
        self._undo.append((sys, 'meta_path', None))
        return self

    def uninstall(self):
        while self._undo:
            owner, name, value = self._undo.pop()
            if owner is sys and name == 'meta_path':
                sys.meta_path[:] = [finder for finder in sys.meta_path if type(finder).__name__ != 'Updater']
            else:
                setattr(owner, name, value)

    def report(self):
        try:
            self.downloader.assert_not_called()
            download = 'not_called'
        except AssertionError:
            download = 'called'
        return {'hits': self.hits, 'network': self.network, 'download': download,
                'flagged': self.flagged_hits}


def child(directory):
    probe = Probe(json.loads(os.environ['BEYIN_V3_PROBE_NEEDLES']),
                  os.environ.get('BEYIN_V3_PROBE_FLAGGED')).install()

    def save():
        probe.uninstall()
        target = os.path.join(directory, 'counts-%d.json' % os.getpid())
        with open(target, 'w', encoding='utf-8') as handle:
            json.dump(probe.report(), handle)
    atexit.register(save)
'''


def _probe_namespace():
    namespace = {'__name__': 'v3_write_probe'}
    exec(compile(PROBE_SOURCE, 'v3_write_probe', 'exec'), namespace)
    return namespace


@contextmanager
def probe_writes(root: Path, marker: str):
    """Count first copies of marker in this process: writes, moves, SQLite, subprocesses.

    root names the folder whose remaining files are scanned on exit, so a deleted
    temporary copy is visible as a write hit without a matching file hit.
    """
    probe = _probe_namespace()['Probe']({'marker': marker}).install()
    result = {'hits': None, 'files': 0, 'network': 0}
    try:
        yield result
    finally:
        probe.uninstall()
        report = probe.report()
        result.update(hits=report['hits']['marker'], network=report['network'], download=report['download'],
                      files=scan(Path(root), {'marker': marker})['marker'])


def scan(root, needles):
    """Count files under root that contain each needle, including SQLite side files."""
    counts = dict.fromkeys(needles, 0)
    encoded = {name: needle.encode('utf-8') for name, needle in needles.items()}
    for path in Path(root).rglob('*'):
        if path.is_file() and not path.is_symlink():
            data = path.read_bytes()
            for name, needle in encoded.items():
                counts[name] += needle in data
    return counts


def probe_environment(directory: Path, needles: dict, env: dict, flagged=None) -> dict:
    """Environment whose Python children record first copies into directory.

    flagged names a harmless synthetic value that the children's local secret scanner
    then reports as a secret. No real secret pattern is used.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'sitecustomize.py').write_text(
        PROBE_SOURCE + f'\nchild({str(directory)!r})\n', encoding='utf-8')
    existing = env.get('PYTHONPATH')
    result = {**env, 'PYTHONPATH': os.pathsep.join(filter(None, [str(directory), existing])),
              'BEYIN_V3_PROBE_NEEDLES': json.dumps(needles)}
    if flagged:
        result['BEYIN_V3_PROBE_FLAGGED'] = flagged
    return result


def probe_counts(directory: Path, needles: dict) -> dict:
    """Sum and remove the child reports. Only counts and fixed states are returned."""
    total = {name: dict.fromkeys(('file', 'path', 'sqlite', 'subprocess', 'outbound'), 0) for name in needles}
    network, download, processes, flagged = 0, 'not_called', 0, 0
    for report in sorted(directory.glob('counts-*.json')):
        data = json.loads(report.read_text(encoding='utf-8'))
        report.unlink()
        processes += 1
        network += data['network']
        flagged += data.get('flagged', 0)
        download = 'called' if data['download'] == 'called' else download
        for name, channels in data['hits'].items():
            for channel, count in channels.items():
                total[name][channel] += count
    return {'hits': total, 'network': network, 'download': download, 'processes': processes,
            'flagged': flagged}


# Section 6 entries reached through the installed commands. Each gets its own marker.
_LEGACY_ENTRIES = (
    ('note_preference', ['note-create'], lambda m: {'source': 'knowledge/pref.md', 'text': m,
                                                     'metadata': {'kind': 'preference'}}),
    ('note_knowledge', ['note-create'], lambda m: {'source': 'notes/plain.md', 'text': m}),
    ('note_edit', ['note-edit'], lambda m: {'source': 'notes/probe-human.md', 'expected_sha256': '0' * 64,
                                            'edits': [{'old': 'Human line', 'new': m}]}),
    ('task_create', ['task-create'], lambda m: {'id': 'probe-task', 'title': m, 'result': m}),
    ('task_update', ['task-update'], lambda m: {'id': 'probe-human-task', 'expected_revision': 1,
                                                'changes': {'result': m}}),
    ('receipt', ['receipt', '--harness', 'claude'], lambda m: {'event_id': 'probe-receipt', 'summary': m,
                                                                  'refs': ['notes/plain.md']}),
    ('checkpoint', ['checkpoint'], lambda m: {'session_goal': m, 'card': m, 'learning': [m]}),
    ('ingest', ['ingest'], lambda m: {'text': m, 'source': 'probe'}),
    ('observation', ['observation', 'add', '--session', 'a' * 24, '--kind', 'correction',
                     '--text', '{m}', '--quote', '{m}'], None),
    ('learning', ['learn', '--stage', '{m}', '--session', 'a' * 24], None),
    ('chat_trace', ['chat-trace', '--harness', 'claude', '--session', 'b' * 24, '--text', '{m}'], None),
)
# Old browser writes of the local web interface, refused in selective mode.
_WEB_ENTRIES = (
    ('web_task', '/api/gorev', lambda m: {'baslik': m, 'sorumlu': 'ben'}),
    ('web_status', '/api/gorev/durum', lambda m: {'id': m, 'revizyon': 1, 'durum': 'done'}),
    ('web_compact', '/api/hafiza/sikistir', lambda m: {'not': m}),
)


def _marker(name):
    import secrets
    return f'Zx23{name.replace("_", "")}{secrets.token_hex(6)}'


def _installed_web(vault, state, server_env, env, posts):
    """Start the installed web interface, log in, send posts and stop it. Return statuses."""
    from contextlib import closing
    import http.client
    import re
    import subprocess
    import sys
    import time
    from urllib.parse import urlsplit
    from v3_package_helpers import run_python

    running = state / 'web' / 'running.json'

    def command(*args):
        done = run_python(vault / 'beyin.py', [*args, '--json'], vault, env)
        if done.returncode != 0:
            raise AssertionError('installed web command failed: ' + args[-1])
        return json.loads(done.stdout)

    def request(address, method, path, data=None, headers=None):
        with closing(http.client.HTTPConnection('127.0.0.1', address.port, timeout=10)) as connection:
            sent = {'Host': address.netloc, **(headers or {})}
            if data is not None:
                sent['Content-Type'] = 'application/json'
            connection.request(method, path, json.dumps(data) if data is not None else None, sent)
            response = connection.getresponse()
            return response, response.read()

    statuses = []
    start = [sys.executable, str(vault / 'beyin.py'), 'web', 'ac', '--no-browser']
    with subprocess.Popen(start, cwd=vault, env=server_env, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as server:
        try:
            deadline = time.monotonic() + 20
            while not running.exists():
                if server.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError('installed web interface did not start')
                time.sleep(0.05)
            address = urlsplit(command('web', 'ac', '--no-browser')['adres'])
            response, _ = request(address, 'GET', address.path + '?' + address.query)
            cookie = {'Cookie': response.getheader('Set-Cookie').split(';')[0]}
            _, page = request(address, 'GET', '/', headers=cookie)
            csrf = re.search(rb'name="beyin-csrf" content="([^"]+)"', page).group(1).decode()
            headers = dict(cookie, Origin='http://' + address.netloc, **{'X-Beyin-CSRF': csrf})
            for path, body in posts:
                response, raw = request(address, 'POST', path, body, headers)
                statuses.append((response.status, json.loads(raw).get('reason')))
            command('web', 'durdur')
            server.wait(timeout=15)
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)
    return statuses


def exercise_installed(vault: Path, state: Path, env: dict) -> dict:
    """Drive section 6 entries through the installed vault in selective mode.

    The caller has enabled the mode. Every entry gets a distinct harmless marker. Only
    counts and fixed states are returned, never paths, markers or command output.
    """
    import tempfile
    import v3_selection_policy_test as fixtures
    from v3_package_helpers import run_python

    selection = importlib.import_module('beyin_v3_selection_state')
    sessions = importlib.import_module('beyin_v3_selection_session')
    ctx = selection.Context(vault, state, lambda: datetime.now(timezone.utc))
    if selection.inspect_state(ctx)['mode'] != 'on':
        raise AssertionError('exercise_installed needs an enabled selective installation')
    with tempfile.TemporaryDirectory(prefix='probe-', dir=state.parent) as work:
        return _exercise(vault, state, env, Path(work), ctx, sessions, fixtures, run_python)


def _exercise(vault, state, env, work, ctx, sessions, fixtures, run_python):
    probe, project = work / 'probe', work / 'outside'
    project.mkdir()
    names = [name for name, *_ in _LEGACY_ENTRIES] + [name for name, *_ in _WEB_ENTRIES]
    names += ['blocked_prompt', 'blocked_note', 'blocked_queue', 'flagged', 'control', 'lesson']
    markers = {name: _marker(name) for name in names}
    # Human sources the old edit commands would change, written before the probe starts.
    (vault / 'notes').mkdir(exist_ok=True)
    (vault / 'notes/probe-human.md').write_text('# Human\n\nHuman line\n', encoding='utf-8')
    # A client transcript that predates the run. It is counted, never opened.
    transcript = Path(env['HOME']) / '.claude/projects/probe/transcript.jsonl'
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_bytes(b'{"preexisting": true}\n')
    before = transcript.stat()
    child_env = probe_environment(probe, markers, env, flagged=markers['flagged'])
    outputs, exits, statuses = [], {}, {}

    def run(name, script, args, payload=None, cwd=vault):
        done = run_python(script, args, cwd, child_env, payload)
        outputs.append(done.stdout + done.stderr)
        exits[name] = done.returncode
        try:
            reply = json.loads(done.stdout)
            statuses[name] = ((reply.get('status'), reply.get('reason')) if isinstance(reply, dict)
                              else (None, None))
        except ValueError:
            statuses[name] = (None, None)
        return done

    entry = vault / 'beyin.py'
    for name, args, payload in _LEGACY_ENTRIES:
        marker = markers[name]
        args = [arg.replace('{m}', marker) for arg in args]
        run(name, entry, ['--json', *args], payload(marker) if payload else None)

    def session(native):
        opened = sessions.observe(ctx, 'claude', 'SessionStart', {
            'hook_event_name': 'SessionStart', 'session_id': native, 'source': 'startup', 'cwd': str(project)})
        if not (opened and opened['can_write']):
            raise AssertionError('Synthetic session did not open')
        return sessions.selection_status(ctx, 'claude', native, project)

    def envelope(native, kind, op, payload, opened):
        rid, when = fixtures.request_clock(time_ns(), lambda bits: int.from_bytes(os.urandom(8)) % (1 << bits))
        request = {'op': op, 'payload': payload, 'selection': {
            'v': 1, 'harness': 'claude', 'session': native, 'request_id': rid, 'issued_at': when,
            'class': kind, 'basis': fixtures.CLASSES[kind][0], 'save': 'allow', 'scope': 'global',
            'generation': opened['generation']}}
        return request

    blocked = 'probe-blocked-conversation'
    opened = session(blocked)
    hook = vault / '.claude/scripts/beyin_v3_hook.py'
    run('blocked_prompt', hook, ['--vault', vault, '--state', state, '--harness', 'claude'],
        {'hook_event_name': 'UserPromptSubmit', 'session_id': blocked, 'cwd': str(project),
         'prompt': '[kaydetme] ' + markers['blocked_prompt']}, cwd=project)
    run('blocked_note', entry, ['selective-write'], envelope(blocked, 'knowledge', 'note_create', {
        'source': 'notes/blocked.md', 'text': markers['blocked_note']}, opened), cwd=project)
    queued = envelope(blocked, 'knowledge', 'note_create', {
        'source': 'notes/blocked-queue.md', 'text': markers['blocked_queue']}, opened)
    # The selective queue is open, so only the session block refuses the queued write.
    run('queue_enable', entry, ['mutation-queue', '--enable'], cwd=project)
    run('blocked_queue', entry, ['mutation-queue', '--enqueue', '--file', '-'],
        dict(queued, action='note_create'), cwd=project)
    allowed = 'probe-allowed-conversation'
    granted = session(allowed)
    # Positive controls: an allowed write lands, and the synthetic scanner hit is refused.
    run('control', entry, ['selective-write'], envelope(allowed, 'knowledge', 'note_create', {
        'source': 'notes/probe-control.md', 'text': markers['control']}, granted), cwd=project)
    run('flagged', entry, ['selective-write'], envelope(allowed, 'knowledge', 'note_create', {
        'source': 'notes/probe-flagged.md', 'text': 'Synthetic value ' + markers['flagged']}, granted),
        cwd=project)
    run('lesson', entry, ['selective-write'], envelope(allowed, 'suggestion', 'suggest', {
        'text': markers['lesson'], 'destination': 'knowledge'}, granted), cwd=project)
    web = _installed_web(vault, state, child_env, env,
                         [(path, body(markers[name])) for name, path, body in _WEB_ENTRIES])

    counted = probe_counts(probe, markers)
    vault_hits, state_hits = scan(vault, markers), scan(state, markers)
    pool = [path for path in state.rglob('suggestions.sqlite3*') if path.is_file()]
    pool_hits = sum(markers['lesson'].encode() in path.read_bytes() for path in pool)
    outside_pool = state_hits['lesson'] - pool_hits
    output_hits = {name: sum(marker.encode() in out for out in outputs) for name, marker in markers.items()}

    def first_copies(name, channels=CHANNELS_ALL):
        return sum(counted['hits'][name][channel] for channel in channels)

    forbidden = [name for name in markers if name not in ('lesson', 'control')]
    after = transcript.stat()
    return {
        'entries': len(markers),
        'exits': exits,
        'statuses': statuses,
        'web': web,
        'probe_processes': counted['processes'],
        'control_first_copies': first_copies('control', ('file', 'path')),
        'control_files': vault_hits['control'],
        'flagged_scanner_hits': counted['flagged'],
        'blocked_hits': sum(vault_hits[name] + state_hits[name] + output_hits[name] + first_copies(name)
                            for name in forbidden),
        'outbound': sum(counted['hits'][name]['outbound'] for name in markers),
        'lesson_pool': pool_hits,
        'lesson_elsewhere': vault_hits['lesson'] + outside_pool + output_hits['lesson'],
        'network': counted['network'],
        'download': counted['download'],
        'independent_logs': 1,
        'independent_logs_changed': int((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)),
    }


CHANNELS_ALL = ('file', 'path', 'sqlite', 'subprocess', 'outbound')
