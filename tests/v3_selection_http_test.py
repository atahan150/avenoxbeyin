"""Selective recording gates at the loopback HTTP boundary."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import http.client
import importlib
import io
import json
import sys
import threading
from unittest.mock import patch

from v3_web_test import WebFixture, web
from v3_selection_helpers import tree_bytes
from beyin_v3_selection import cli_context
from beyin_v3_selection_state import inspect_state, set_mode


class SelectionHTTPTest(WebFixture):
    def reply(self, method, path, headers=None, **kwargs):
        response, body = self.request(method, path, headers, **kwargs)
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        return response.status, json.loads(body)

    def test_legacy_posts(self):
        cookie, csrf = self.login()
        headers = self.write_headers(cookie, csrf)
        ctx = cli_context(self.vault, self.state)
        self.assertEqual(set_mode(ctx, inspect_state(ctx), mode='on')['mode'], 'on')
        existing = {'id': self.public_task['id'], 'revizyon': self.public_task['revision'], 'durum': 'done'}
        requests = (
            ('/api/gorev', {'baslik': 'Yeni görev', 'sorumlu': 'ben'}),
            ('/api/gorev/durum', existing),
            ('/api/esitle', {}),
            ('/api/hafiza/sikistir', {}),
        )
        pending = self.state / 'markdown-journal' / 'bekleyen.json'
        pending.write_text('{"sentetik":true}', encoding='utf-8')
        for mode in ('on', 'config_error'):
            with self.subTest(mode=mode):
                if mode == 'config_error':
                    (self.state / 'selective/config.json').write_text('{}', encoding='utf-8')
                self.write('notes/yeni.md', f'---\ntitle: Sentetik {mode}\n---\nElle düzenlenen kaynak.\n')
                before = tree_bytes(self.vault)
                with (patch.object(web.tempfile, 'mkstemp', wraps=web.tempfile.mkstemp) as temporary,
                      patch('beyin_v3_sync.SyncEngine._recover') as recover,
                      patch('beyin_v3_selection_publish.reconcile_pending') as reconcile):
                    replies = [self.reply('POST', path, headers, body=data) for path, data in requests]
                recover.assert_not_called()
                reconcile.assert_not_called()
                codes = [status for status, _ in replies]
                temp_requests = sum(str(call.kwargs.get('prefix', '')).startswith('istek-')
                                    for call in temporary.call_args_list)
                self.assertEqual(codes, [403, 403, 200, 403])
                self.assertEqual(temp_requests, 0)
                self.assertEqual([data['reason'] for status, data in replies if status == 403],
                                 ['session_unverified'] * 3)
                self.assertEqual(tree_bytes(self.vault), before)
                self.assertEqual(pending.read_text(encoding='utf-8'), '{"sentetik":true}')
                self.assertIn(f'Sentetik {mode}', json.dumps(self.core.search(f'Sentetik {mode}')))

    def test_memory_view_reads_while_on(self):
        """A damaged setting still permits the same read-only plan for the bound vault."""
        cookie, csrf = self.login()
        companion = self.vault / 'Companion'
        companion.mkdir(exist_ok=True)
        (companion / 'Last-Session.md').write_text('# Last Session\n\n' + '- Sentetik satir.\n' * 900,
                                                  encoding='utf-8')
        status, baseline = self.reply('GET', '/api/hafiza', {'Cookie': cookie})
        self.assertEqual(status, 200)
        self.assertTrue(baseline['dosyalar'])
        ctx = cli_context(self.vault, self.state)
        self.assertEqual(set_mode(ctx, inspect_state(ctx), mode='on')['mode'], 'on')
        config = self.state / 'selective/config.json'
        for mode in ('on', 'config_error'):
            if mode == 'config_error':
                config.write_text('{}', encoding='utf-8')
            self.assertEqual(inspect_state(ctx)['mode'], mode)
            before = tree_bytes(self.vault), tree_bytes(self.state)
            with (patch('beyin_v3_sync.SyncEngine._recover') as recover,
                  patch('beyin_v3_selection_publish.reconcile_pending') as reconcile):
                status, data = self.reply('GET', '/api/hafiza', {'Cookie': cookie})
                self.assertEqual((status, data), (200, baseline))
                headers = self.write_headers(cookie, csrf)
                status, data = self.reply('POST', '/api/hafiza/sikistir', headers, body={})
                self.assertEqual((status, data['reason']), (403, 'session_unverified'))
            recover.assert_not_called()
            reconcile.assert_not_called()
            self.assertEqual((tree_bytes(self.vault), tree_bytes(self.state)), before)
        config.write_text(json.dumps({'vault_id': '0' * 64}), encoding='utf-8')
        status, data = self.reply('GET', '/api/hafiza', {'Cookie': cookie})
        self.assertEqual((status, data['reason']), (503, 'config_error'))

    def test_mode_changes_before_legacy_write_lock(self):
        ctx = cli_context(self.vault, self.state)
        headers = self.write_headers(*self.login())

        writer_lock = self.core._writer_lock

        @contextmanager
        def change_mode_then_lock():
            self.assertEqual(set_mode(ctx, inspect_state(ctx), 'on')['mode'], 'on')
            with writer_lock():
                yield

        with (patch.object(self.core, '_writer_lock', side_effect=change_mode_then_lock),
              patch.object(self.core, '_run_json_file') as first_copy):
            status, data = self.reply('POST', '/api/gorev', headers, body={'baslik': 'Yeni görev', 'sorumlu': 'ben'})
        self.assertEqual((status, data['reason']), (403, 'session_unverified'))
        first_copy.assert_not_called()

    def test_off_keeps_legacy_successes(self):
        ctx = cli_context(self.vault, self.state)
        self.assertEqual(set_mode(ctx, inspect_state(ctx), 'on')['mode'], 'on')
        self.assertEqual(set_mode(ctx, inspect_state(ctx), 'off')['mode'], 'off')
        headers = self.write_headers(*self.login())
        status, data = self.reply('POST', '/api/gorev', headers, body={'baslik': 'Yeni görev', 'sorumlu': 'ben'})
        self.assertEqual((status, data['durum']), (200, 'olusturuldu'))
        task = data['gorev']
        body = {'id': task['id'], 'revizyon': task['revizyon'], 'durum': 'done'}
        status, data = self.reply('POST', '/api/gorev/durum', headers, body=body)
        self.assertEqual((status, data['durum']), (200, 'guncellendi'))
        status, data = self.reply('POST', '/api/esitle', headers, body={})
        self.assertEqual((status, data['durum']), (200, 'succeeded'))
        status, data = self.reply('POST', '/api/hafiza/sikistir', headers, body={})
        self.assertEqual((status, data['durum']), (200, 'within_limit'))

    def test_http_redaction(self):
        cookie, csrf = self.login()
        headers = self.write_headers(cookie, csrf)
        marker = 'SENTETIK-ISTEK-AYRINTISI'
        stdout, stderr = io.StringIO(), io.StringIO()
        replies = []

        def embedded_failure(*args, **kwargs):
            print(marker)
            print(marker, file=sys.stderr)
            return {'error': 'NovelError', 'message': marker}, 1

        with redirect_stdout(stdout), redirect_stderr(stderr):
            for exc in (web.WebError(409, marker), RuntimeError(marker)):
                with patch.object(self.core, 'create_task', side_effect=exc):
                    replies.append(self.reply('POST', '/api/gorev', headers, body={'baslik': marker}))
            with patch.object(self.core, 'runtime_changed', side_effect=RuntimeError(marker)):
                replies.append(self.reply('POST', '/api/gorev', headers, body={}))
            with patch.object(self.core.cli, 'main', side_effect=embedded_failure):
                replies.append(self.reply('POST', '/api/esitle', headers, body={}))
            with patch.object(web.Handler, 'setup', side_effect=RuntimeError(marker)):
                with self.assertRaises(ConnectionError):
                    self.request('GET', '/api/durum')
        codes = [(status, data.get('reason', data.get('mesaj'))) for status, data in replies]
        unexpected = codes[1]
        leaks = sum(marker in channel for channel in (str(replies), stdout.getvalue(), stderr.getvalue()))
        self.assertEqual(unexpected, (500, 'internal_error'))
        self.assertEqual(leaks, 0)
        self.assertEqual(codes, [(409, 'conflict')] + [(500, 'internal_error')] * 3)

    def test_action_token(self):
        name = 'beyin_v3_selection_web'
        if importlib.util.find_spec(name) is None:
            self.fail('Web action-token interface is missing')
        action_tokens = importlib.import_module(name)
        action = '/api/oneriler/onayla'
        view = {'id': 'ornek', 'revision': 2}
        shown = dict(view)
        clock = 1000.0
        other_vault = self.vault.parent / 'other' / self.vault.name
        other_vault.mkdir(parents=True)
        with patch.object(web.time, 'monotonic', side_effect=lambda: clock):
            session = self.server.new_session()
            other = self.server.new_session()
            token = action_tokens.issue(self.server, session, action, view)
            with self.assertRaises(action_tokens.ActionError):
                action_tokens.consume(self.server, other, action, token)
            with self.assertRaises(action_tokens.ActionError):
                action_tokens.consume(self.server, session, '/api/oneriler/reddet', token)
            with patch.object(self.core, 'vault', other_vault):
                with self.assertRaises(action_tokens.ActionError):
                    action_tokens.consume(self.server, session, action, token)
            view['revision'] += 1
            clock += 299
            self.assertEqual(action_tokens.consume(self.server, session, action, token), shown)
            token = action_tokens.issue(self.server, session, action, view)
            clock += 300
            with self.assertRaisesRegex(action_tokens.ActionError, '^expired$'):
                action_tokens.consume(self.server, session, action, token)
            token = action_tokens.issue(self.server, session, action, view)
            barrier = threading.Barrier(2, timeout=5)

            def consume():
                barrier.wait()
                try:
                    action_tokens.consume(self.server, session, action, token)
                    return 1
                except action_tokens.ActionError:
                    return 0

            with ThreadPoolExecutor(max_workers=2) as workers:
                self.assertEqual(sum(workers.map(lambda _: consume(), range(2))), 1)
            token = action_tokens.issue(self.server, session, action, view)
            with patch.object(self.core, 'runtime_changed', return_value=True):
                with self.assertRaisesRegex(action_tokens.ActionError, '^runtime_changed$'):
                    action_tokens.consume(self.server, session, action, token)
            clock = self.server.sessions[session].expires - 1
            token = action_tokens.issue(self.server, session, action, view)
            clock += 1
            with self.assertRaisesRegex(action_tokens.ActionError, '^session_unverified$'):
                action_tokens.consume(self.server, session, action, token)
            evicted = self.server.new_session()
            token = action_tokens.issue(self.server, evicted, action, view)
            for _ in range(web.MAX_SESSIONS):
                self.server.new_session()
            self.assertNotIn(evicted, self.server.sessions)
            with self.assertRaisesRegex(action_tokens.ActionError, '^session_unverified$'):
                action_tokens.consume(self.server, evicted, action, token)

    def test_guard_matrix(self):
        cookie, csrf = self.login()
        headers = self.write_headers(cookie, csrf)
        bearer = {'Authorization': 'Bearer ' + self.server.token}
        body = {'baslik': 'Engellenen görev', 'sorumlu': 'ben'}
        cases = (
            (dict(headers, Host='invalid.example'), 403),
            (self.write_headers(None, csrf), 401),
            (bearer, 401),
            (dict(headers, Origin=f'http://localhost:{self.server.port}'), 403),
            (dict(headers, **{'Sec-Fetch-Site': 'cross-site'}), 403),
            (self.write_headers(cookie, None), 403),
        )
        with patch.object(self.core, 'create_task', wraps=self.core.create_task) as create:
            for request_headers, status in cases:
                with self.subTest(status=status, headers=sorted(request_headers)):
                    self.assertEqual(self.reply('POST', '/api/gorev', request_headers, body=body)[0], status)
            for path in ('/api/oneriler', '/api/secici/durum'):
                self.assertEqual(self.reply('GET', path, bearer)[0], 401)
                self.assertEqual(self.reply('GET', path)[0], 401)
                self.assertEqual(self.reply('GET', path + '?token=sentetik', {'Cookie': cookie})[0], 400)
            self.assertEqual(self.reply('POST', '/api/oneriler/onayla', headers, raw=b'{"id":1,"id":2}')[0], 400)
            for raw in (b'{"durum":1,"durum":2}', b'{"x":{"key":1,"key":2}}', b'{"x":NaN}'):
                self.assertEqual(self.reply('POST', '/api/gorev', headers, raw=raw)[0], 400)
            for header in ('Origin', 'Content-Type', 'X-Beyin-CSRF', 'Content-Length'):
                with self.subTest(duplicate=header):
                    sent = dict(headers, Host=self.host, **{'Content-Length': '2'})
                    connection = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=5)
                    try:
                        connection.putrequest('POST', '/api/gorev', skip_host=True)
                        for key, value in sent.items():
                            connection.putheader(key, value)
                        connection.putheader(header, sent[header])
                        connection.endheaders(b'{}')
                        response = connection.getresponse()
                        self.assertEqual(response.status, 403 if header in ('Origin', 'X-Beyin-CSRF')
                                         else 415 if header == 'Content-Type' else 400)
                        response.read()
                    finally:
                        connection.close()
            with patch.object(self.server, 'read_only', True):
                self.assertEqual(self.reply('POST', '/api/gorev', headers, body=body)[0], 403)
                self.assertEqual(self.reply('POST', '/api/oneriler/onayla', headers, body={})[0], 403)
            with patch.object(self.core, 'runtime_changed', return_value=True), patch.object(self.server, 'stop_soon'):
                self.assertEqual(self.reply('POST', '/api/gorev', headers, body=body)[0], 409)
            mutations = create.call_count
        self.assertEqual(mutations, 0)
