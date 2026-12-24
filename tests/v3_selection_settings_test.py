"""The local settings preview is read-only and confirms one exact operation."""
from contextlib import closing, contextmanager
import hashlib
import http.client
import json
import re
import subprocess
import sys
from threading import Thread
import time
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZipFile

from v3_package_helpers import build_package, run_python
from v3_selection_helpers import SelectionCase
import v3_selection_approval_test as approval
from v3_selection_policy_test import working_directory
from v3_web_test import web

import beyin_v3_mutation as mutation
import beyin_v3_selection as policy
import beyin_v3_selection_scope as scope


class SelectionSettingsTest(SelectionCase):
    native_id = approval.SelectionApprovalTest.native_id
    mode = approval.SelectionApprovalTest.mode
    open_session = approval.SelectionApprovalTest.open_session
    request = approval.SelectionApprovalTest.request
    envelope = approval.SelectionApprovalTest.envelope
    send = approval.SelectionApprovalTest.send
    suggestion = approval.SelectionApprovalTest.suggestion
    add = approval.SelectionApprovalTest.add
    notes = approval.SelectionApprovalTest.notes
    login = approval.SelectionApprovalTest.login
    write_headers = approval.SelectionApprovalTest.write_headers
    http = approval.SelectionApprovalTest.http
    stop_server = approval.SelectionApprovalTest.stop_server
    suggestions = approval.SelectionApprovalTest.view
    publish = approval.SelectionApprovalTest.post

    def setUp(self):
        super().setUp()
        self.policy, self.scope = policy, scope
        self.sessions = approval.sessions
        self.sequence = 0
        self.project = self.root / 'outside'
        self.folder = self.vault / 'Specimen'
        self.project.mkdir()
        self.folder.mkdir()
        self.config = self.state / 'selective/config.json'
        self.marker = self.vault / '.beyin-note-write/selective.json'
        self.enterContext(patch.object(policy, 'cli_context', return_value=self.ctx))
        self.server = web.WebServer(0, web.Core(self.vault, self.state))
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.host = f'127.0.0.1:{self.server.port}'
        self.cookie, self.csrf = self.login()

    def snapshot(self):
        seen = {}
        for path in self.root.rglob('*'):
            info = path.lstat()
            digest = None
            if path.is_file() and path.name != 'store-key.bin':
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            seen[path.relative_to(self.root)] = (info.st_ino, info.st_size, info.st_mtime_ns,
                                                 info.st_ctime_ns, digest)
        return seen

    def state_view(self):
        response, body = self.http('GET', '/api/secici/durum', {'Cookie': self.cookie})
        self.assertEqual(response.status, 200, 'Selective settings state endpoint is missing')
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        return json.loads(body)

    def post(self, action, data, headers=None):
        headers = self.write_headers(self.cookie, self.csrf) if headers is None else headers
        response, body = self.http('POST', '/api/secici/' + action, headers, body=data)
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        return response.status, json.loads(body)

    def prepare(self, action, **fields):
        status, prepared = self.post(action, {'view': self.state_view()['view'], **fields})
        self.assertEqual(status, 200)
        return prepared

    def confirm(self, action, prepared):
        return self.post(action, {'token': prepared['token']})

    def test_prepare_confirm(self):
        initial = self.state_view()
        self.assertEqual(initial['mode'], 'legacy')
        before = self.snapshot()
        self.assertEqual(self.post('mod', {'view': initial['view'], 'mode': 'off'})[0], 409)
        prepare = {'view': initial['view'], 'mode': 'on'}
        prepared = self.prepare('mod', mode='on')
        self.assertEqual(prepared['result']['mode'], 'on')
        after_prepare = self.snapshot()
        self.assertEqual(after_prepare, before)
        token = {'token': prepared['token']}
        for action, data in (('mod', prepare), ('mod', token)):
            for headers, expected in (
                (self.write_headers(self.cookie, self.csrf, Origin='http://127.0.0.1:1'), 403),
                (self.write_headers('invalid', self.csrf), 401),
                (self.write_headers(self.cookie, 'invalid'), 403),
            ):
                with self.subTest(confirm=data is token, expected=expected):
                    self.assertEqual(self.post(action, data, headers)[0], expected)
                    self.assertEqual(self.snapshot(), before)
        with patch.object(self.server, 'read_only', True):
            self.assertEqual(self.post('mod', prepare)[0], 403)
            self.assertEqual(self.post('mod', token)[0], 403)
        self.assertEqual(self.post('mod', token, self.write_headers(*self.login()))[0], 409)
        self.assertEqual(self.post('mod', dict(token, mode='off'))[0], 400)
        self.assertEqual(self.post('kurtar', token)[0], 409)
        self.assertEqual(self.snapshot(), before)
        status, current = self.confirm('mod', prepared)
        self.assertEqual(status, 200)
        mode_after_confirm = current['mode']
        self.assertEqual(mode_after_confirm, 'on')
        self.assertEqual(current, self.state_view())
        self.assertEqual(self.confirm('mod', prepared)[0], 409)

    def test_stale_first_enable_does_not_create_vault_state(self):
        prepared = self.prepare('mod', mode='on')
        self.config.parent.mkdir(mode=0o700)
        before = self.snapshot()
        self.assertEqual(self.confirm('mod', prepared)[0], 409)
        self.assertEqual(self.snapshot(), before)

    def test_recover_race(self):
        self.mode()
        self.config.unlink()
        broken = self.state_view()
        self.assertEqual(broken['mode'], 'config_error')
        self.assertEqual(broken['generation'], 1)
        self.assertFalse(broken['config_readable'])
        self.assertTrue(broken['marker_readable'])
        for path in (self.config, self.marker):
            with self.subTest(side=path.name):
                before = self.snapshot()
                prepared = self.prepare('kurtar', mode='on')
                self.assertEqual(self.snapshot(), before)
                old = path.read_bytes() if path.exists() else b''
                path.write_bytes(old + b' ')
                changed = self.snapshot()
                code, _ = self.confirm('kurtar', prepared)
                self.assertEqual(code, 409)
                self.assertEqual(self.snapshot(), changed)
        self.assertEqual(self.confirm('kurtar', self.prepare('kurtar', mode='on'))[0], 200)

    def test_bind_race(self):
        self.mode()
        fields = {'root': str(self.project), 'folder': self.folder.name}
        other = self.root / 'another'
        other.mkdir()
        for change, path in (('root', self.project), ('target', self.folder),
                             ('table', None), ('generation', None)):
            with self.subTest(change=change):
                before = self.snapshot()
                prepared = self.prepare('bagla', **fields)
                self.assertEqual(prepared['result'], fields)
                self.assertEqual(self.snapshot(), before)
                if path is not None:
                    path.rename(path.with_name(path.name + '-old'))
                    path.mkdir()
                elif change == 'table':
                    current = scope.inspect_bindings(self.ctx)
                    self.assertEqual(scope.change_binding(
                        self.ctx, current, 'bind', dict(fields, root=str(other)))['mode'], 'on')
                else:
                    self.mode()
                changed = self.snapshot()
                code, _ = self.confirm('bagla', prepared)
                self.assertEqual(code, 409)
                self.assertEqual(self.snapshot(), changed)
        status, current = self.confirm('bagla', self.prepare('bagla', **fields))
        self.assertEqual(status, 200)
        row = next(item for item in current['bindings'] if item['root'] == str(self.project))
        fields = {key: row[key] for key in ('id', 'generation')}
        before = self.snapshot()
        prepared = self.prepare('ayir', **fields)
        self.assertEqual(prepared['result'], row)
        self.assertEqual(self.snapshot(), before)
        status, current = self.confirm('ayir', prepared)
        self.assertEqual(status, 200)
        self.assertNotIn(row, current['bindings'])
        self.config.unlink()
        self.marker.unlink()
        before = self.snapshot()
        code, _ = self.post('kurtar', {'view': self.state_view()['view'], 'mode': 'on'})
        self.assertEqual(code, 503)
        self.assertEqual(self.snapshot(), before)

    def test_mode_rechecks_binding_revision_inside_lock(self):
        self.mode()
        code, _ = self.confirm('bagla', self.prepare('bagla', root=str(self.project), folder=self.folder.name))
        self.assertEqual(code, 200)
        prepared = self.prepare('mod', mode='off')
        table = self.config.with_name('bindings.json')
        marker, config = self.marker.read_bytes(), self.config.read_bytes()
        vault_locked = self.selection.notes.vault_locked

        @contextmanager
        def changed_table(vault):
            with vault_locked(vault) as local:
                # An outside replacement with the same bytes is still a new revision.
                self.selection._publish(table, table.read_bytes())
                yield local

        with patch.object(self.selection.notes, 'vault_locked', changed_table):
            self.assertEqual(self.confirm('mod', prepared)[0], 409)
        self.assertEqual(self.config.read_bytes(), config)
        self.assertEqual(self.marker.read_bytes(), marker)
        self.assertEqual(self.state_view()['mode'], 'on')

    def test_recover_keeps_only_verified_bindings(self):
        original = self.mode()
        original_fields = {'root': str(self.project), 'folder': self.folder.name}
        code, _ = self.confirm('bagla', self.prepare('bagla', **original_fields))
        self.assertEqual(code, 200)
        other = self.root / 'another'
        other.mkdir()
        other_fields = dict(original_fields, root=str(other))
        code, current = self.confirm('bagla', self.prepare('bagla', **other_fields))
        self.assertEqual(code, 200)
        kept = [row for row in current['bindings'] if row['root'] == str(other)]
        self.project.rename(self.root / 'former-project')
        self.project.mkdir()
        for path in (self.config, self.marker):
            path.write_text(json.dumps(dict(json.loads(path.read_bytes()), generation=None)))
        broken = self.state_view()
        self.assertIsNone(broken['generation'])
        before = self.snapshot()
        prepared = self.prepare('kurtar', mode='off')
        self.assertEqual(prepared['result'], {'mode': 'off', 'bindings': kept})
        self.assertEqual(self.snapshot(), before)
        code, repaired = self.confirm('kurtar', prepared)
        self.assertEqual(code, 200)
        self.assertEqual(repaired['bindings'], kept)
        self.assertEqual(repaired['mode'], 'off')
        self.assertEqual(repaired['generation'], 1)
        self.assertEqual(repaired['bindings_generation'], current['bindings_generation'] + 1)
        actual = self.selection.inspect_state(self.ctx)
        self.assertEqual(actual['vault_id'], original['vault_id'])
        self.assertNotEqual(actual['config_id'], original['config_id'])

    def test_off_on(self):
        self.mode()
        self.open_session()
        self.add()
        mutation.set_enabled(self.state, True)
        queued = self.envelope('note_create', {'source': 'notes/queued.md', 'text': 'Synthetic queue specimen'})
        with working_directory(self.project):
            self.assertEqual(policy.enqueue_selected(self.ctx, 'note_create', queued)['status'], 'queued')
        replay = (self.selection.inspect_state(self.ctx)['vault_id'], 'claude', queued['selection']['request_id'])
        stale = self.suggestion('Review the previous specimen')
        old, = self.suggestions()
        self.assertIn('onayla', old['tokens'])
        self.assertEqual(self.confirm('mod', self.prepare('mod', mode='off'))[0], 200)
        rows = self.suggestions()
        self.assertEqual(rows, [])
        self.assertEqual(policy.replay_selected(self.ctx, replay)['reason'], 'no_save')
        self.assertEqual(self.confirm('mod', self.prepare('mod', mode='on'))[0], 200)
        auto_published = len(list(self.vault.rglob('*.md')))
        self.assertEqual(auto_published, 0)
        self.assertEqual(self.send(stale)['reason'], 'conflict')
        self.assertEqual(policy.replay_selected(self.ctx, replay)['reason'], 'conflict')
        self.assertFalse((self.vault / 'notes/queued.md').exists())
        self.assertEqual(self.publish('onayla', old)[0], 409)
        current, = self.suggestions()
        self.assertEqual(current['id'], old['id'])
        self.assertEqual(self.publish('onayla', current)[0], 200)
        self.assertEqual(len(self.notes()), 1)


class InstalledSelectionSettingsTest(SelectionCase):
    def command(self, ctx, *args):
        return run_python(ctx.vault / 'beyin.py', [*args, '--json'], ctx.vault, self.env)

    @contextmanager
    def open_web(self, ctx):
        start = [sys.executable, str(ctx.vault / 'beyin.py'), 'web', 'ac', '--no-browser']
        running = ctx.state / 'web' / web.RUNNING
        self.assertFalse(running.exists())
        with subprocess.Popen(start, cwd=ctx.vault, env=self.env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as server:
            try:
                deadline = time.monotonic() + 15
                while not running.exists():
                    self.assertIsNone(server.poll(), 'Installed web ac exited before starting the server')
                    self.assertLess(time.monotonic(), deadline, 'Installed web ac did not start')
                    time.sleep(0.05)
                status = self.command(ctx, 'web', 'durum')
                self.assertEqual(status.returncode, 0)
                running_view = json.loads(status.stdout)
                self.assertEqual(running_view['durum'], 'calisiyor')
                launch = self.command(ctx, 'web', 'ac', '--no-browser')
                self.assertEqual(launch.returncode, 0)
                address = urlsplit(json.loads(launch.stdout)['adres'])
                self.assertEqual(address.hostname, '127.0.0.1')
                self.assertEqual(address.port, running_view['port'])
                yield address
                stop = self.command(ctx, 'web', 'durdur')
                self.assertEqual(stop.returncode, 0)
                self.assertEqual(json.loads(stop.stdout)['durum'], 'durduruldu')
                self.assertEqual(server.wait(timeout=10), 0)
                self.assertFalse(running.exists())
                status = self.command(ctx, 'web', 'durum')
                self.assertEqual(status.returncode, 0)
                self.assertEqual(json.loads(status.stdout)['durum'], 'calismiyor')
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait(timeout=5)

    def request(self, address, method, path, *, data=None, headers=None):
        with closing(http.client.HTTPConnection('127.0.0.1', address.port, timeout=5)) as connection:
            sent = {'Host': address.netloc}
            sent.update(headers or {})
            if data is not None:
                sent['Content-Type'] = 'application/json'
            connection.request(method, path, json.dumps(data) if data is not None else None, sent)
            response = connection.getresponse()
            return response, response.read()

    def check_browser(self, address, mode, action, pair, *, confirm):
        endpoint = '/api/secici/' + action
        launch_path = address.path + '?' + address.query
        response, _ = self.request(address, 'GET', launch_path)
        self.assertEqual(response.status, 303)
        cookie = response.getheader('Set-Cookie')
        self.assertTrue(cookie and 'HttpOnly' in cookie and 'SameSite=Strict' in cookie,
                        'Missing protected browser session cookie')
        response, _ = self.request(address, 'GET', launch_path)
        self.assertEqual(response.status, 401)
        cookie = {'Cookie': cookie.split(';')[0]}
        response, page = self.request(address, 'GET', '/', headers=cookie)
        self.assertEqual(response.status, 200)
        csrf = re.search(rb'name="beyin-csrf" content="([^"]+)"', page)
        self.assertIsNotNone(csrf)
        response, body = self.request(address, 'GET', '/api/secici/durum', headers=cookie)
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(body)['mode'], mode)
        target = 'off' if mode == 'on' else 'on'
        data = {'view': json.loads(body)['view'], 'mode': target}
        same_origin = {'Origin': 'http://' + address.netloc}
        valid = dict(cookie, **same_origin, **{'X-Beyin-CSRF': csrf.group(1).decode()})
        before = pair()
        for headers, expected in ((same_origin, 401), (dict(cookie, **same_origin), 403),
                                  (dict(valid, Origin='http://127.0.0.1:1'), 403)):
            response, _ = self.request(address, 'POST', endpoint, data=data, headers=headers)
            self.assertEqual(response.status, expected)
        response, body = self.request(address, 'POST', '/api/gorev', data={}, headers=valid)
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(body)['reason'], 'session_unverified')
        response, body = self.request(address, 'POST', endpoint, data=data, headers=valid)
        self.assertEqual(response.status, 200)
        token = {'token': json.loads(body)['token']}
        response, _ = self.request(address, 'POST', endpoint, data=token, headers=same_origin)
        self.assertEqual(response.status, 401)
        self.assertTrue(pair() == before, 'Preview or rejected request modified settings')
        if confirm:
            response, body = self.request(address, 'POST', endpoint, data=token, headers=valid)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(body)['mode'], target)
            self.assertTrue(pair() != before, 'Confirmed settings operation did not update the pair')

    def test_installed_web_in_restricted_modes(self):
        self.env['BEYIN_UPDATES_OFF'] = '1'
        bundle = self.root / 'bundle'
        package = build_package(self.root / 'runtime.zip', '3.0.1', self.env)
        with ZipFile(package) as archive:
            archive.extractall(bundle)
        installer = bundle / 'scripts/install_v3.py'
        for mode, action in (('on', 'mod'), ('config_error', 'kurtar')):
            with self.subTest(mode=mode):
                ctx = self.context(mode)
                result = run_python(installer, ['--vault', ctx.vault, '--state', ctx.state,
                                                '--version', '3.0.1'], bundle, self.env)
                self.assertEqual(result.returncode, 0, 'Synthetic package installation failed')
                current = self.selection.inspect_state(ctx)
                active = self.selection.set_mode(ctx, current, 'on')
                self.assertEqual(active['mode'], 'on')
                config = ctx.state / 'selective/config.json'
                marker = ctx.vault / '.beyin-note-write/selective.json'
                if mode == 'config_error':
                    config.write_bytes(b'{')
                self.assertEqual(self.selection.inspect_state(ctx)['mode'], mode)

                def pair():
                    return config.read_bytes(), marker.read_bytes()

                for command in ('update', 'rollback', 'recover'):
                    result = self.command(ctx, command)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(json.loads(result.stdout)['reason'], 'invalid_request')
                with self.open_web(ctx) as address:
                    self.check_browser(address, mode, action, pair, confirm=False)
                self.assertEqual(self.selection.inspect_state(ctx)['mode'], mode)
                with self.open_web(ctx) as address:
                    self.check_browser(address, mode, action, pair, confirm=True)
                self.assertEqual(self.selection.inspect_state(ctx)['mode'], 'off' if mode == 'on' else 'on')
