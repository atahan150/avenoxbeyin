"""Selection decisions and both CLI boundaries in disposable installations."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import sqlite3
from unittest.mock import patch
from uuid import UUID

from v3_package_helpers import ROOT, install, run_python
from v3_selection_helpers import SelectionCase


PAYLOADS = {
    'preference_create': {'text': 'Use the local runner today'},
    'rule_add': {'text': 'Keep the review checklist'},
    'rule_update': {'current_item': 'Review in pairs', 'new_item': 'Review in order',
                    'expected_source_digest': 'a' * 64},
    'note_create': {'source': 'notes/example.md', 'text': 'The sample contains three rows'},
    'note_update': {'source': 'notes/example.md', 'old': 'Three rows', 'new': 'Four rows',
                    'expected_source_digest': 'b' * 64},
    'task_create': {'id': 'sample-task', 'result': 'Measured the samples', 'next_step': 'Compare results'},
    'task_update': {'id': 'sample-task', 'result': 'Compared the samples', 'expected_revision': 1},
    'receipt': {'event_id': 'sample-event', 'result': 'Compared the samples', 'refs': ['notes/example.md']},
    'suggest': {'text': 'Measure before changing sample size', 'destination': 'knowledge'},
}
CLASSES = {
    'today': ('explicit_day', {'preference_create'}),
    'project_decision': ('explicit_project', {'rule_add', 'rule_update'}),
    'global_rule': ('explicit_cross_session', {'rule_add', 'rule_update'}),
    'knowledge': ('explicit_save', {'note_create', 'note_update'}),
    'work': ('work_result', {'task_create', 'task_update', 'receipt'}),
    'suggestion': ('inferred_lesson', {'suggest'}),
}


def request_clock(nanoseconds, randbits):
    milliseconds = nanoseconds // 1_000_000
    uuid_bits = (milliseconds << 80) | (7 << 76) | (randbits(12) << 64)
    uuid_bits |= (0b10 << 62) | randbits(62)
    request_id = str(UUID(int=uuid_bits))
    instant = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=milliseconds)
    issued_at = instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return request_id, issued_at


@contextmanager
def working_directory(path):
    before = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(before)


class SelectionPolicyTest(SelectionCase):
    native_id = 'fixture-conversation-1'

    def setUp(self):
        super().setUp()
        self.env['BEYIN_UPDATES_OFF'] = '1'
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.config = self.state / 'selective/config.json'

    def policy(self):
        module = 'beyin_v3_selection'
        if not (ROOT / 'template/.claude/scripts' / (module + '.py')).is_file():
            self.fail('Selective write policy is missing')
        policy = importlib.import_module(module)
        for name in ('decode', 'evaluate', 'dispatch'):
            self.assertTrue(callable(getattr(policy, name, None)), name)
        return policy

    def mode(self, mode='on'):
        view = self.selection.set_mode(self.ctx, self.selection.inspect_state(self.ctx), mode)
        self.assertEqual(view.get('mode'), mode)
        return view

    def open_session(self):
        opened = self.sessions.observe(self.ctx, 'claude', 'SessionStart', {
            'hook_event_name': 'SessionStart', 'session_id': self.native_id,
            'source': 'startup', 'cwd': str(self.project),
        })
        self.assertIsNotNone(opened)
        self.assertTrue(opened['can_write'])
        return opened

    def request(self, kind, op, *, scope=None, opened=None):
        scope = scope or ('project' if kind == 'project_decision' else 'global')
        rid, when = request_clock(int(self.now.timestamp()) * 10**9, lambda bits: (1 << bits) - 1)
        selection = {
            'v': 1, 'harness': 'claude', 'session': self.native_id, 'request_id': rid,
            'issued_at': when, 'class': kind, 'basis': CLASSES[kind][0], 'save': 'allow', 'scope': scope,
            'generation': (opened or {}).get('generation', {'config_id': 'c' * 32, 'generation': 1}),
        }
        if scope == 'project':
            selection['binding'] = (opened or {}).get('binding', {'id': 'd' * 32, 'generation': 1})
        if kind == 'today':
            selection['until'] = 'local_day_end'
        return {'op': op, 'selection': selection, 'payload': deepcopy(PAYLOADS[op])}

    def control(self, op):
        selection = {'v': 1, 'harness': 'claude', 'session': self.native_id}
        if op != 'selection_status':
            selection['save'] = 'deny_session' if op == 'block_session' else 'deny_content'
        return {'op': op, 'selection': selection}

    def install_entry(self):
        result = install(self.vault, self.state, self.env)
        self.assertEqual(result.returncode, 0)

    def entry(self, route, args, *, payload=None, cwd=None, env=None, vault=None, state=None):
        vault, state = vault or self.vault, state or self.state
        if route == 'source':
            script = ROOT / 'scripts/beyin_v3.py'
            args = ['--vault', vault, '--state', state, '--json', *args]
        else:
            script = vault / 'beyin.py'
        return run_python(script, args, cwd or self.project, env or self.env, payload)

    def cli_result(self, done):
        self.assertEqual(done.stderr, b'')
        self.assertTrue(done.stdout, 'Expected a JSON result on stdout')
        return json.loads(done.stdout)

    def test_closed_schema(self):
        policy = self.policy()
        encode = lambda value: json.dumps(value).encode()
        for kind, (_, operations) in CLASSES.items():
            scopes = {'project'} if kind == 'project_decision' else (
                {'global'} if kind == 'global_rule' else {'global', 'project'})
            for op, scope in ((op, scope) for op in operations for scope in scopes):
                with self.subTest(kind=kind, op=op, scope=scope):
                    request = self.request(kind, op, scope=scope)
                    self.assertEqual(policy.decode(encode(request)), request)
                    for basis, _ in CLASSES.values():
                        if basis != CLASSES[kind][0]:
                            bad = deepcopy(request)
                            bad['selection']['basis'] = basis
                            self.assertEqual(policy.decode(encode(bad))['reason'], 'invalid_request')
            for op in PAYLOADS.keys() - operations:
                with self.subTest(kind=kind, op=op):
                    bad = policy.decode(encode(self.request(kind, op)))
                    self.assertEqual(bad['reason'], 'invalid_request')

        request = self.request('global_rule', 'rule_add')
        for section, key, value in (
            ('payload', 'template', 'custom'), ('payload', 'approved', True),
            ('payload', 'source', 'other/example.md'), ('payload', 'text', '- Existing list item'),
            ('selection', 'session', 'fixture conversation'),
            ('selection', 'session', 'manual'), ('selection', 'session', 'owner'),
            ('selection', 'harness', 'owner'), ('selection', 'request_id', 'request-words'),
            ('selection', 'save', 'deny_content'), ('selection', 'until', 'local_day_end'),
            ('selection', 'scope', 'project'), ('selection', 'v', True),
            ('selection', 'issued_at', '2026-12-14T10:00:00.001Z'),
            ('selection', 'generation', {'config_id': 'c' * 32, 'generation': True}),
        ):
            changed = deepcopy(request)
            changed[section][key] = value
            bad = policy.decode(encode(changed))
            self.assertEqual(bad['reason'], 'invalid_request')
        raw = encode(request)
        for malformed in (b'[]', b'\xff', b'{} {}', b'{"op":NaN}', b'\xef\xbb\xbf' + raw,
                          raw.replace(b'"v": 1', b'"v": 1, "v": 1'),
                          raw.replace(b'"text":', b'"text":"another", "text":'),
                          b'{"extra":1,' + raw[1:]):
            bad = policy.decode(malformed)
            self.assertEqual(bad['reason'], 'invalid_request')
        self.mode()
        opened = self.open_session()
        request = self.request('project_decision', 'rule_add', opened=opened)
        with working_directory(self.project):
            result = policy.dispatch(self.ctx, request)
        self.assertEqual(result['reason'], 'ambiguous_scope')

    def test_denied_before_io(self):
        policy = self.policy()
        self.mode()
        opened = self.open_session()
        request = self.request('global_rule', 'rule_add', opened=opened)
        with working_directory(self.project):
            accepted = policy.evaluate(self.ctx, request['selection'], request['op'], request['payload'])
        self.assertTrue(accepted['accepted'])
        with working_directory(self.project):
            # A known built-in pattern with a deliberately synthetic password.
            sensitive = deepcopy(request)
            sensitive['payload']['text'] = 'password: Synthetic-Only-ZX-834779'
            self.assertEqual(policy.dispatch(self.ctx, sensitive)['reason'], 'sensitive')
            self.assertEqual(policy.dispatch(self.ctx, request, route='preview')['reason'], 'invalid_request')

        self.mode('off')
        self.mode()
        with working_directory(self.project):
            self.assertEqual(policy.dispatch(self.ctx, request)['reason'], 'conflict')
        reopened = self.sessions.selection_status(self.ctx, 'claude', self.native_id, self.project)
        request['selection']['generation'] = reopened['generation']
        self.assertEqual(self.sessions.block_session(self.ctx, 'claude', self.native_id)['status'], 'written')
        notes = importlib.import_module('beyin_v3_notes')
        writes = []
        descriptor_open, stream_open, connect = os.open, io.open, sqlite3.connect

        def descriptor_probe(path, flags, *args, **kwargs):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                writes.append('descriptor')
            return descriptor_open(path, flags, *args, **kwargs)

        def stream_probe(path, mode='r', *args, **kwargs):
            if any(flag in mode for flag in 'wax+'):
                writes.append('stream')
            return stream_open(path, mode, *args, **kwargs)

        def database_probe(path, *args, **kwargs):
            if not kwargs.get('uri') or not str(path).endswith('?mode=ro'):
                writes.append('database')
            return connect(path, *args, **kwargs)

        with (working_directory(self.project),
              patch.object(notes, 'vault_locked', side_effect=AssertionError('content write lock')) as writer,
              patch.object(os, 'open', descriptor_probe), patch.object(io, 'open', stream_probe),
              patch.object(sqlite3, 'connect', database_probe)):
            result = policy.dispatch(self.ctx, request)
        self.assertEqual(result['reason'], 'no_save')
        content_writes = writer.call_count + len(writes)
        self.assertEqual(content_writes, 0)

    def test_project_target_and_final_bytes(self):
        policy = self.policy()
        self.mode()
        scoped = self.vault / 'projects/sample'
        scoped.mkdir(parents=True)
        scope = importlib.import_module('beyin_v3_selection_scope')
        binding = scope.change_binding(self.ctx, scope.inspect_bindings(self.ctx), 'bind', {
            'root': str(self.project), 'folder': 'projects/sample',
        })
        self.assertEqual(binding['mode'], 'on')
        opened = self.open_session()
        request = self.request('knowledge', 'note_create', scope='project', opened=opened)
        payload = request['payload']
        with working_directory(self.project):
            self.assertEqual(policy.dispatch(self.ctx, request)['reason'], 'ambiguous_scope')
        payload['source'] = 'projects/sample/example.md'
        with working_directory(self.root):
            self.assertEqual(policy.dispatch(self.ctx, request)['reason'], 'ambiguous_scope')
        notes = importlib.import_module('beyin_v3_notes')
        final = b'---\nkind: note\nvisibility: internal\nremote_allowed: false\n---\nThree sample rows.\n'
        prepared = {'target': payload['source'], 'final': final, 'expected': None}

        def evaluate(**changes):
            return policy.evaluate(self.ctx, request['selection'], request['op'],
                                   {'payload': payload, 'prepared': dict(prepared, **changes)})

        with working_directory(self.project):
            self.assertEqual(evaluate()['reason'], 'invalid_request')
            with notes.vault_locked(self.vault):
                decision = evaluate()
                self.assertTrue(decision.get('accepted'))
                permit = decision['permit']
                target = payload['source']
                self.assertTrue(permit.allows(self.ctx, 'note_create', target, final, None))
                for op, path, document, expected in (
                    ('note_update', target, final, None),
                    ('note_create', 'projects/elsewhere/example.md', final, None),
                    ('note_create', target, final + b'Another line.', None),
                    ('note_create', target, final, 'b' * 64),
                ):
                    self.assertFalse(permit.allows(self.ctx, op, path, document, expected))
                untrusted = final.replace(b'kind: note', b'kind: note\ntrust: untrusted')
                self.assertEqual(evaluate(final=untrusted)['reason'], 'sensitive')
                self.assertEqual(evaluate(final=final + b'[nosave]')['reason'], 'no_save')
                self.assertEqual(evaluate(target='notes/other.md')['reason'], 'ambiguous_scope')
            self.assertFalse(permit.allows(self.ctx, 'note_create', target, final, None))
            with notes.vault_locked(self.vault):
                self.assertFalse(permit.allows(self.ctx, 'note_create', target, final, None))
        self.assertFalse((self.vault / target).exists())

    def test_stdin_only(self):
        self.install_entry()
        self.mode()
        self.open_session()
        env = dict(self.env, BEYIN_SELECTION_APPROVED='1', BEYIN_V3_OWNER='1',
                   CLAUDE_CODE_SESSION_ID=self.native_id)
        for route in ('installed', 'source'):
            for args in (['selective-write', '--file', '-'], ['selective-write', '--owner'],
                         ['selective-write', '--human'], ['owner'], ['note-create'], ['homepage-create', '--plan']):
                with self.subTest(route=route, args=args):
                    done = self.entry(route, args, payload=self.control('selection_status'), env=env)
                    self.assertNotEqual(done.returncode, 0)
                    self.assertEqual(self.cli_result(done)['reason'], 'invalid_request')
            if route == 'installed':
                done = self.entry(route, ['--json', 'selective-write'], payload=self.control('selection_status'))
                self.assertEqual(self.cli_result(done)['reason'], 'invalid_request')
            # Even a terminal reporting isatty cannot supply owner authority.
            runner = self.root / ('terminal-' + route + '.py')
            runner.write_text('import runpy, sys\nsys.stdin.isatty = lambda: True\n'
                              'sys.stdout.isatty = lambda: True\n'
                              'sys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name="__main__")\n',
                              encoding='utf-8')
            script = self.vault / 'beyin.py' if route == 'installed' else ROOT / 'scripts/beyin_v3.py'
            flags = [] if route == 'installed' else ['--vault', self.vault, '--state', self.state, '--json']
            done = run_python(runner, [script, *flags, 'selective-write'], self.project, env,
                              self.control('selection_status'))
            self.assertEqual(self.cli_result(done)['reason'], 'invalid_request')

    def test_cli_redaction_before_io(self):
        self.install_entry()
        marker = 'fixture-redaction-sentinel-084913'
        content = self.root / (marker + '.json')
        content.write_text(json.dumps({'text': marker}), encoding='utf-8')
        probe = self.root / 'audit_cli.py'
        probe.write_text(
            'import os, runpy, sys\n'
            'from pathlib import Path\n'
            'watched = Path(sys.argv[1])\n'
            'def audit(event, args):\n'
            '    if event == "open" and not isinstance(args[0], int) and Path(os.fsdecode(args[0])) == watched:\n'
            '        print("synthetic-input-opened", file=sys.stderr)\n'
            '    if event == "sqlite3.connect" or (event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):\n'
            '        print("synthetic-write-attempt", file=sys.stderr)\n'
            'sys.addaudithook(audit)\n'
            'sys.argv = sys.argv[2:]\n'
            'runpy.run_path(sys.argv[0], run_name="__main__")\n',
            encoding='utf-8',
        )

        def run_checked(route, args, *, root=None, payload=None):
            vault = root or self.vault
            script = vault / 'beyin.py' if route == 'installed' else ROOT / 'scripts/beyin_v3.py'
            flags = [] if route == 'installed' else ['--vault', vault, '--state', self.state, '--json']
            done = run_python(probe, [content, script, *flags, *args], self.project, self.env, payload)
            token = marker.encode()
            stdout_hits, stderr_hits = done.stdout.count(token), done.stderr.count(token)
            log_hits = sum(path.read_bytes().count(token) for folder in (self.vault, self.state)
                           for path in folder.rglob('*') if path.is_file() and 'log' in path.name)
            input_opens = done.stderr.count(b'synthetic-input-opened')
            self.assertEqual((stdout_hits, stderr_hits, log_hits, input_opens), (0, 0, 0, 0))
            self.assertNotIn(b'synthetic-write-attempt', done.stderr)
            for path in (vault, self.state, self.project):
                self.assertNotIn(os.fsencode(path), done.stdout + done.stderr)
            return done

        def check(route, args, reason='invalid_request', *, root=None, payload=None):
            done = run_checked(route, args, root=root, payload=payload)
            self.assertEqual(self.cli_result(done), {
                'status': 'error', 'reason': reason, 'notify': False, 'target_kind': 'none',
            })

        for legacy_mode in ('legacy', 'off'):
            if legacy_mode == 'off':
                self.mode()
                self.mode('off')
            for route in ('installed', 'source'):
                done = self.entry(route, ['doctor', '--unknown-fixture-flag'])
                self.assertEqual(done.returncode, 2)
                self.assertIn(b'unrecognized arguments: --unknown-fixture-flag', done.stderr)
        self.mode()
        for mode in ('on', 'config_error'):
            if mode == 'config_error':
                self.config.write_bytes(b'{')
            for route in ('installed', 'source'):
                for args in (['doctor', '--' + marker], ['context', '--limit', marker],
                             ['note-create', '--file', content], ['ingest-server', '--token-file', content],
                             ['selective-write', '--file', content], [marker]):
                    with self.subTest(mode=mode, route=route, flag=args[0] if args[0] != marker else 'unknown'):
                        reason = 'config_error' if mode == 'config_error' and args[0] in (
                            'note-create', 'ingest-server') else 'invalid_request'
                        check(route, args, reason)
        pin = self.vault / '.beyin-runtime.json'
        pin.write_text('{"state": ' + str(content) + '}', encoding='utf-8')
        message = ('Kurulum ayari okunamadi: .beyin-runtime.json gecerli JSON degil '
                   '(Expecting value: line 1 column 11 (char 10)).')
        for args in (['doctor', '--json'], ['--human', 'doctor'], ['--json']):
            with self.subTest(diagnostic=args):
                done = run_checked('installed', args)
                self.assertEqual((done.returncode, done.stdout), (1, b''))
                if '--json' in args:
                    self.assertEqual(json.loads(done.stderr), {'error': 'ValueError', 'message': message})
                else:
                    self.assertEqual(done.stderr.decode().strip(), 'Islem tamamlanamadi: ' + message)
        for args in (['doctor', '--' + marker], ['doctor', '--json', '--file', content],
                     ['--state', content, 'doctor', '--human'], ['note-create', '--file', content],
                     ['selective-write', '--file', content], ['selective-write']):
            with self.subTest(broken_pin_command=args[0]):
                check('installed', args, 'config_error', payload=self.control('block_session'))
        pin.write_text(json.dumps({'state': str(content)})[:-2], encoding='utf-8')
        done = run_checked('installed', ['--json', 'doctor'])
        self.assertEqual((done.returncode, done.stdout), (1, b''))
        self.assertEqual(json.loads(done.stderr), {'error': 'ValueError', 'message': (
            'Kurulum ayari okunamadi: .beyin-runtime.json gecerli JSON degil '
            '(Invalid JSON: line 1 column 11 (char 10)).')})
        check('source', ['note-create', '--file', content], 'config_error', root=self.root / marker)
        other = self.context('legacy-alias')
        args = ['--vault', other.vault, '--state', other.state, '--va', self.vault, '--st', self.state,
                '--json', 'note-create', '--file', content]
        done = run_python(probe, [content, ROOT / 'scripts/beyin_v3.py', *args], self.project, self.env)
        self.assertEqual((done.stdout.count(marker.encode()), done.stderr.count(marker.encode()),
                          done.stderr.count(b'synthetic-input-opened')), (0, 0, 0))
        self.assertEqual(self.cli_result(done)['reason'], 'invalid_request')

    def test_control_envelopes(self):
        self.install_entry()
        self.mode()
        self.open_session()
        codec = self.policy()
        for op in ('selection_status', 'deny_content', 'block_session'):
            request = self.control(op)
            for where, field, value in (
                (None, 'payload', {}), (None, 'extra', True),
                ('selection', 'text', 'fixture text'), ('selection', 'cwd', str(self.project)),
                ('selection', 'generation', {'config_id': 'c' * 32, 'generation': 1}),
                ('selection', 'session', hashlib.sha256(self.native_id.encode()).hexdigest()[:24]),
                ('selection', 'save', 'allow'),
            ):
                bad = deepcopy(request)
                (bad if where is None else bad[where])[field] = value
                self.assertEqual(codec.decode(json.dumps(bad).encode())['reason'], 'invalid_request')
                for route in ('installed', 'source'):
                    done = self.entry(route, ['selective-write'], payload=bad)
                    self.assertEqual(self.cli_result(done)['reason'], 'invalid_request')
            values = []
            for route in ('installed', 'source'):
                # Use a new verified conversation for each block to compare first writes.
                if op == 'block_session':
                    self.native_id = 'fixture-control-' + route
                    self.open_session()
                    request = self.control(op)
                values.append(self.cli_result(self.entry(route, ['selective-write'], payload=request)))
            self.assertEqual(values[0], values[1])
            if op == 'selection_status':
                self.assertTrue(values[0]['can_write'])
                for route in ('installed', 'source'):
                    done = self.entry(route, ['selective-write'], payload=request, cwd=self.root)
                    self.assertFalse(self.cli_result(done)['can_write'])
            elif op == 'deny_content':
                self.assertEqual(values[0]['reason'], 'no_save')
                self.assertTrue(self.sessions.selection_status(self.ctx, 'claude', self.native_id,
                                                               self.project)['can_write'])
            else:
                self.assertEqual(values[0]['status'], 'written')
        self.native_id = 'fixture-control-config-error'
        self.open_session()
        self.config.write_bytes(b'{')
        # A valid old reference can still report a durable block during a settings failure.
        request = self.control('block_session')
        first = self.cli_result(self.entry('installed', ['selective-write'], payload=request))
        second = self.cli_result(self.entry('source', ['selective-write'], payload=request))
        self.assertEqual((first['status'], second['status']), ('written', 'unchanged'))

    def test_uuid7_example(self):
        milliseconds = 1_797_242_633_457
        identifier, issued_at = request_clock(milliseconds * 1_000_000 + 9, lambda bits: 1 << (bits - 1))
        parsed = UUID(identifier)
        self.assertEqual(parsed.version, 7)
        self.assertEqual(parsed.int >> 80, milliseconds)
        instant = datetime.fromisoformat(issued_at)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        self.assertEqual((instant - epoch) // timedelta(milliseconds=1), milliseconds)
