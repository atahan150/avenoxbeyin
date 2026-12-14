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
import atexit, builtins, io, json, os, socket, sqlite3, subprocess, sys
from unittest import mock

CHANNELS = ('file', 'path', 'sqlite', 'subprocess')


class Probe:
    def __init__(self, needles):
        self.needles = {name: needle.encode('utf-8') for name, needle in needles.items()}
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

        def refused(sock, address, *args):
            if sock.family != getattr(socket, 'AF_UNIX', None):
                probe.network += 1
                raise OSError('network refused by the write probe')
            return real_socket_connect(sock, address, *args)
        real_socket_connect = socket.socket.connect
        self._patch(socket.socket, 'connect', refused)
        self._patch(socket.socket, 'connect_ex', lambda sock, address: refused(sock, address) or 0)

        class Updater:
            def find_spec(self, name, path=None, target=None):
                if name != 'beyin_v3_update':
                    return None
                from importlib.machinery import PathFinder
                spec = PathFinder.find_spec(name, path)
                if spec is None:
                    return None
                execute = spec.loader.exec_module

                def exec_module(module):
                    execute(module)
                    module._download = probe.downloader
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
        return {'hits': self.hits, 'network': self.network, 'download': download}


def child(directory):
    probe = Probe(json.loads(os.environ['BEYIN_V3_PROBE_NEEDLES'])).install()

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


def probe_environment(directory: Path, needles: dict, env: dict) -> dict:
    """Environment whose Python children record first copies into directory."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'sitecustomize.py').write_text(
        PROBE_SOURCE + f'\nchild({str(directory)!r})\n', encoding='utf-8')
    existing = env.get('PYTHONPATH')
    return {**env, 'PYTHONPATH': os.pathsep.join(filter(None, [str(directory), existing])),
            'BEYIN_V3_PROBE_NEEDLES': json.dumps(needles)}


def probe_counts(directory: Path, needles: dict) -> dict:
    """Sum and remove the child reports. Only counts and fixed states are returned."""
    total = {name: dict.fromkeys(('file', 'path', 'sqlite', 'subprocess'), 0) for name in needles}
    network, download, processes = 0, 'not_called', 0
    for report in sorted(directory.glob('counts-*.json')):
        data = json.loads(report.read_text(encoding='utf-8'))
        report.unlink()
        processes += 1
        network += data['network']
        download = 'called' if data['download'] == 'called' else download
        for name, channels in data['hits'].items():
            for channel, count in channels.items():
                total[name][channel] += count
    return {'hits': total, 'network': network, 'download': download, 'processes': processes}


# Section 6 entries reached through the installed commands. Each gets its own marker.
_LEGACY_ENTRIES = (
    ('note_preference', ['note-create'], lambda m: {'source': 'knowledge/pref.md', 'text': m,
                                                     'metadata': {'kind': 'preference'}}),
    ('note_knowledge', ['note-create'], lambda m: {'source': 'notes/plain.md', 'text': m}),
    ('task_create', ['task-create'], lambda m: {'id': 'probe-task', 'title': m, 'result': m}),
    ('receipt', ['receipt', '--harness', 'claude'], lambda m: {'event_id': 'probe-receipt', 'summary': m,
                                                                  'refs': ['notes/plain.md']}),
    ('checkpoint', ['checkpoint'], lambda m: {'session_goal': m, 'card': m, 'learning': [m]}),
    ('ingest', ['ingest'], lambda m: {'text': m, 'source': 'probe'}),
    ('observation', ['observation', 'add', '--session', 'a' * 24, '--kind', 'correction',
                     '--text', '{m}', '--quote', '{m}'], None),
    ('learning', ['learn', '--stage', '{m}', '--session', 'a' * 24], None),
    ('chat_trace', ['chat-trace', '--harness', 'claude', '--session', 'b' * 24, '--text', '{m}'], None),
)


def _marker(name):
    import secrets
    return f'Zx23{name.replace("_", "")}{secrets.token_hex(6)}'


def exercise_installed(vault: Path, state: Path, env: dict) -> dict:
    """Drive section 6 entries through the installed vault in selective mode.

    The caller has enabled the mode. Every entry gets a distinct harmless marker. Only
    counts and fixed states are returned, never paths, markers or command output.
    """
    import v3_selection_policy_test as fixtures
    from v3_package_helpers import run_python

    selection = importlib.import_module('beyin_v3_selection_state')
    sessions = importlib.import_module('beyin_v3_selection_session')
    ctx = selection.Context(vault, state, lambda: datetime.now(timezone.utc))
    if selection.inspect_state(ctx)['mode'] != 'on':
        raise AssertionError('exercise_installed needs an enabled selective installation')
    import tempfile
    work = Path(tempfile.mkdtemp(prefix='probe-', dir=state.parent))
    probe, project = work / 'probe', work / 'outside'
    project.mkdir()
    markers = {name: _marker(name) for name, *_ in _LEGACY_ENTRIES}
    markers.update({name: _marker(name) for name in ('blocked_prompt', 'blocked_note', 'lesson')})
    # A client transcript that predates the run. It is counted, never opened.
    transcript = Path(env['HOME']) / '.claude/projects/probe/transcript.jsonl'
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_bytes(b'{"preexisting": true}\n')
    before = transcript.stat()
    child_env = probe_environment(probe, markers, env)
    outputs, codes = [], []

    def run(script, args, payload=None, cwd=vault):
        done = run_python(script, args, cwd, child_env, payload)
        outputs.append(done.stdout + done.stderr)
        codes.append(done.returncode)
        return done

    entry = vault / 'beyin.py'
    for name, args, payload in _LEGACY_ENTRIES:
        marker = markers[name]
        args = [arg.replace('{m}', marker) for arg in args]
        run(entry, ['--json', *args], payload(marker) if payload else None)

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
    run(hook, ['--vault', vault, '--state', state, '--harness', 'claude'],
        {'hook_event_name': 'UserPromptSubmit', 'session_id': blocked, 'cwd': str(project),
         'prompt': '[kaydetme] ' + markers['blocked_prompt']}, cwd=project)
    run(entry, ['selective-write'], envelope(blocked, 'knowledge', 'note_create', {
        'source': 'notes/blocked.md', 'text': markers['blocked_note']}, opened), cwd=project)
    allowed = 'probe-allowed-conversation'
    run(entry, ['selective-write'], envelope(allowed, 'suggestion', 'suggest', {
        'text': markers['lesson'], 'destination': 'knowledge'}, session(allowed)), cwd=project)

    counted = probe_counts(probe, markers)
    vault_hits, state_hits = scan(vault, markers), scan(state, markers)
    pool = [path for path in state.rglob('suggestions.sqlite3*') if path.is_file()]
    pool_hits = sum(markers['lesson'].encode() in path.read_bytes() for path in pool)
    outside_pool = state_hits['lesson'] - pool_hits
    output_hits = {name: sum(marker.encode() in out for out in outputs) for name, marker in markers.items()}

    def first_copies(name):
        return sum(counted['hits'][name].values())

    forbidden = [name for name in markers if name != 'lesson']
    after = transcript.stat()
    result = {
        'entries': len(markers),
        'nonzero_exits': sum(code != 0 for code in codes),
        'probe_processes': counted['processes'],
        'blocked_hits': sum(vault_hits[name] + state_hits[name] + output_hits[name] + first_copies(name)
                            for name in forbidden),
        'lesson_pool': pool_hits,
        'lesson_elsewhere': vault_hits['lesson'] + outside_pool + output_hits['lesson'],
        'network': counted['network'],
        'download': counted['download'],
        'independent_logs': 1,
        'independent_logs_changed': int((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)),
    }
    return result
