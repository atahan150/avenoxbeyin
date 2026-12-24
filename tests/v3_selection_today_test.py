"""Day boundaries and automatic reads in disposable vaults."""
from contextlib import closing, contextmanager, redirect_stdout
from datetime import datetime, timezone
import importlib
import errno
import io
from itertools import chain, repeat
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest.mock import DEFAULT, patch

from v3_package_helpers import install, run_python
from v3_selection_helpers import SelectionCase
import v3_selection_policy_test as fixtures


DAY_CHILD = os.environ.get('BEYIN_TEST_DAY_CHILD') == '1'


def instant(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


@contextmanager
def local_clock(zone):
    if hasattr(time, 'tzset'):
        try:
            with patch.dict(os.environ, {'TZ': zone}):
                time.tzset()
                yield
        finally:
            time.tzset()
    else:
        def localtime(moment):
            summer = (instant('2026-03-28T22:00:00').timestamp() <= moment
                      < instant('2026-10-24T21:00:00').timestamp())
            offset = 10800 if zone == 'UTC-3' or summer else 7200
            return time.gmtime(moment + offset)

        with patch.object(time, 'localtime', localtime):
            yield


class SelectionTodayTest(SelectionCase):
    mode = fixtures.SelectionPolicyTest.mode
    open_session = fixtures.SelectionPolicyTest.open_session
    request = fixtures.SelectionPolicyTest.request

    def setUp(self):
        super().setUp()
        self.policy = importlib.import_module('beyin_v3_selection')
        self.content = importlib.import_module('beyin_v3_selection_content')
        self.scope = importlib.import_module('beyin_v3_selection_scope')
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.timed = importlib.import_module('beyin_v3_timed')
        self.sync = importlib.import_module('beyin_v3_sync')
        self.companion = importlib.import_module('beyin_v3_companion')
        self.mode()
        self.sequence = 0

    def open_workspace(self, name, folder=None):
        self.project = self.root / name
        self.project.mkdir()
        if folder:
            (self.vault / folder).mkdir(parents=True)
            self.bind(self.project, folder)
        self.native_id = 'conversation-' + name
        return self.project, self.native_id, self.open_session()

    def bind(self, root, folder):
        result = self.scope.change_binding(self.ctx, self.scope.inspect_bindings(self.ctx), 'bind',
                                           {'root': str(root), 'folder': folder})
        self.assertEqual(result['mode'], 'on')

    def envelope(self, opened, *, issued=None, project=False, override=None):
        request = self.request('today', 'preference_create', scope='project' if project else 'global', opened=opened)
        self.sequence += 1
        rid, stamp = fixtures.request_clock(int((issued or self.now).timestamp()) * 10**9,
                                            lambda bits: self.sequence)
        request['selection'].update(request_id=rid, issued_at=stamp)
        request['payload'] = {'text': 'Daily ceramic spindle'}
        if override:
            request['payload']['preference_override'] = override
        return request

    def dispatch(self, request):
        with fixtures.working_directory(self.project):
            return self.policy.dispatch(self.ctx, request)

    def test_midnight(self):
        if hasattr(time, 'tzset') and not DAY_CHILD:
            env = dict(self.env, BEYIN_TEST_DAY_CHILD='1')
            run = subprocess.run([sys.executable, str(Path(__file__).resolve()),
                                  'SelectionTodayTest.test_midnight'], env=env,
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            return
        with local_clock('UTC-3'):
            _, _, opened = self.open_workspace('day')
            self.now = instant('2026-12-14T21:01:00')
            yesterday = self.envelope(opened, issued=instant('2026-12-14T20:59:00'))
            result = self.dispatch(yesterday)
            status, reason = result['status'], result['reason']
            self.assertEqual((status, reason), ('skipped', 'expired'))
            self.assertEqual(list(self.vault.rglob('tercih-*.md')), [])

            request = self.envelope(opened)
            with patch.object(time, 'localtime', side_effect=OSError):
                broken = self.dispatch(request)
            self.assertEqual((broken['status'], broken['reason']), ('skipped', 'expired'))
            self.assertEqual(list(self.vault.rglob('tercih-*.md')), [])
            self.assertEqual(self.dispatch(request)['status'], 'written')
            source, = self.vault.glob('notes/tercih-*.md')
            before = source.read_bytes()
            record, _ = self.sync.parse(before.decode())
            boundary = instant('2026-12-15T21:00:00')
            self.assertEqual(self.timed.parse_instant(record['preference_until']), boundary)
            active = [self.timed.timed_state(record, instant('2026-12-15T' + stamp)) == 'active'
                      for stamp in ('20:59:59', '21:00:00', '21:00:01')]
            self.assertEqual(active, [True, False, False])
            self.now = instant('2026-12-15T20:59:59')
            self.assertEqual(self.dispatch(request)['status'], 'unchanged')
            self.now = boundary
            repeated = self.dispatch(request)
            self.assertEqual((repeated['status'], repeated['reason']), ('skipped', 'expired'))
            self.assertEqual(source.read_bytes(), before)

        with local_clock('STD-2DST,M3.5.0/0,M10.5.0/0'):
            self.assertEqual(self.timed.parse_instant(self.timed.next_local_day_start(
                instant('2026-03-28T18:00:00'))), instant('2026-03-28T22:00:00'))
            self.assertEqual(self.timed.parse_instant(self.timed.next_local_day_start(
                instant('2026-10-24T18:00:00'))), instant('2026-10-24T22:00:00'))

    def test_published_replay_while_index_stays_broken(self):
        """§9-10: a published preference replays as partial, without a second write, until the index heals."""
        _, _, opened = self.open_workspace('replay')
        request = self.envelope(opened)
        with patch.object(self.sync.SyncEngine, 'index_existing', side_effect=OSError(errno.ENOSPC, '')):
            first = self.dispatch(request)
            source, = self.vault.glob('notes/tercih-*.md')
            data, identity = source.read_bytes(), source.stat().st_ino
            second = self.dispatch(request)
        self.assertEqual((first['status'], first['reason'], first['notify']),
                         ('partial', 'source_written_pending_index', True))
        self.assertEqual((second['status'], second['reason'], second['notify']),
                         ('partial', 'source_written_pending_index', False))
        self.assertEqual((source.read_bytes(), source.stat().st_ino), (data, identity))
        # The next access settles the healed marker first (reconcile_pending), as for other sources.
        self.assertEqual(self.dispatch(request)['status'], 'unchanged')
        self.assertEqual(list(importlib.import_module('beyin_v3_selection_store').pending_refs(self.ctx)), [])
        self.assertEqual(self.dispatch(request)['status'], 'unchanged')
        self.assertEqual((source.read_bytes(), source.stat().st_ino), (data, identity))
        self.assertEqual(len(list(self.vault.rglob('tercih-*.md'))), 1)

    def test_queue_keeps_first_deadline(self):
        from beyin_v3_selection_publish import _transaction, publish
        from beyin_v3_selection_store import finish, reserve
        from v3_selection_policy_test import working_directory
        from beyin_v3_notes import vault_locked

        root, _, opened = self.open_workspace('queue')
        self.now = instant('2026-12-14T19:00:00')
        request = self.envelope(opened)
        (self.vault / 'notes').mkdir()
        with working_directory(root), local_clock('UTC-3'), vault_locked(self.vault):
            with _transaction(self.ctx) as (db, _):
                accepted = reserve(db, self.ctx, request, 'queue', {})
                self.assertTrue(accepted['accepted'])
                finish(db, accepted['key'], 'queued')
        payload = dict(request['payload'], request_id=request['selection']['request_id'],
                       expires_at=accepted['expires_at'])
        change = self.content.today_change(self.ctx, None, payload, accepted['accepted_at'])
        queued = {'route': 'queue', 'request': request}
        self.now = instant('2026-12-14T20:00:00')
        with working_directory(root), local_clock('UTC-9'):
            self.assertEqual(publish(self.ctx, queued, (change,))['status'], 'written')
            path = self.vault / change['target']
            metadata, _ = self.sync.parse(path.read_text())
            self.assertEqual(metadata['preference_until'], '2026-12-14T21:00:00Z')
            self.assertEqual(publish(self.ctx, queued, (change,))['status'], 'unchanged')
            self.now = instant('2026-12-14T21:00:00')
            result = publish(self.ctx, queued, (change,))
            self.assertEqual((result['status'], result['reason']), ('skipped', 'expired'))
            self.assertEqual(path.read_bytes(), change['final'])

    def test_same_day_retry_reports_storage_error(self):
        import beyin_v3_selection_store as store

        _, _, opened = self.open_workspace('storage-retry')
        self.now = instant('2026-12-14T10:00:00')
        request = self.envelope(opened)
        with local_clock('UTC-3'):
            self.assertEqual(self.dispatch(request)['status'], 'written')
        source, = self.vault.glob('notes/tercih-*.md')
        original = source.read_bytes()
        self.now = instant('2026-12-14T10:06:00')
        open_store = store.open_store

        def deny_cleanup(action, table, *_):
            if action == sqlite3.SQLITE_DELETE and table == 'requests':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def restricted_store(ctx, *, readonly=False):
            db = open_store(ctx, readonly=readonly)
            if not readonly:
                db.set_authorizer(deny_cleanup)
            return db

        with patch.object(store, 'open_store', side_effect=restricted_store):
            errors = [self.dispatch(request) for _ in range(2)]
        self.assertEqual([(r['status'], r['reason'], r['notify']) for r in errors],
                         [('error', 'storage_error', True), ('error', 'storage_error', False)])
        with patch.object(time, 'localtime', side_effect=AssertionError):
            self.assertEqual(self.dispatch(request)['status'], 'unchanged')
        self.assertEqual(list(self.vault.glob('notes/tercih-*.md')), [source])
        self.assertEqual(source.read_bytes(), original)

    def test_clock_conversion_errors_skip_without_writing(self):
        from beyin_v3_selection_store import open_store

        _, _, opened = self.open_workspace('clock-error')
        database = self.state / 'selective/suggestions.sqlite3'
        before = database.read_bytes()
        expected = {'status': 'skipped', 'reason': 'expired', 'notify': False,
                    'target_kind': 'preference'}
        with local_clock('UTC-3'):
            for module, name in ((time, 'localtime'), (self.timed, 'next_local_day_start')):
                for error in (OSError, ValueError, OverflowError, TypeError):
                    with self.subTest(operation=name, error=error.__name__):
                        real = getattr(module, name)
                        request = self.envelope(opened)
                        # Fail only at first acceptance. A second wall-clock check would
                        # see a working clock and incorrectly change the result.
                        failures = chain((error(),), repeat(DEFAULT))
                        with patch.object(module, name, side_effect=failures, wraps=real) as clock:
                            self.assertEqual(self.dispatch(request), expected)
                            self.assertEqual(clock.call_count, 1)
            self.assertEqual(list(self.vault.rglob('tercih-*.md')), [])
            self.assertEqual(database.read_bytes(), before)
            self.assertFalse((database.parent / 'faults.sqlite3').exists())
            with closing(open_store(self.ctx, readonly=True)) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM requests').fetchone()[0], 0)

    def test_installed_global_request(self):
        installed = install(self.vault, self.state, dict(self.env, BEYIN_UPDATES_OFF='1'))
        self.assertEqual(installed.returncode, 0)
        root, _, opened = self.open_workspace('installed')
        request = self.envelope(opened)
        runner = self.root / 'installed-day.py'
        runner.write_text("""
from datetime import datetime
from pathlib import Path
import runpy
import sys

entry = Path(sys.argv[1])
stamp = datetime.fromisoformat(sys.argv[2])
sys.path.insert(0, str(entry.parent / '.claude/scripts'))
import beyin_v3_selection as policy
policy.cli_context = lambda vault, state: policy.Context(vault, state, lambda: stamp)
sys.argv = [str(entry), 'selective-write']
runpy.run_path(str(entry), run_name='__main__')
""", encoding='utf-8')
        result = run_python(runner, [self.vault / 'beyin.py', self.now.isoformat()], root, self.env, request)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'written')
        self.assertEqual(self.dispatch(request)['status'], 'unchanged')
        source, = self.vault.glob('notes/tercih-*.md')
        metadata, _ = self.sync.parse(source.read_text(encoding='utf-8'))
        self.assertEqual(metadata['kind'], 'preference')
        self.assertNotIn('project_id', metadata)

    def test_auto_scope(self):
        a = 'projects/left/Twin'
        b = 'projects/right/Twin'
        alpha, session_a, opened_a = self.open_workspace('alpha', a)
        beta, session_b, opened_b = self.open_workspace('beta', b)
        copy, session_copy, _ = self.open_workspace('copy')
        permanent = f'{a}/preference.md'
        (self.vault / permanent).write_text('---\nkind: preference\nproject: Twin\n---\nPermanent ceramic spindle\n')
        denied = self.dispatch(self.envelope(opened_b, project=True, override=permanent))
        self.assertEqual((denied['status'], denied['reason']), ('skipped', 'ambiguous_scope'))
        self.project, self.native_id = alpha, session_a
        with local_clock('UTC-3'):
            self.assertEqual(self.dispatch(self.envelope(opened_a, project=True, override=permanent))['status'],
                             'written')
        source, = (self.vault / a).glob('tercih-*.md')
        record, _ = self.sync.parse(source.read_text())
        target = self.scope.resolve(self.ctx, (alpha,), alpha)
        self.assertEqual(record.get('project_id'), target['project_id'])
        self.assertNotIn('supersedes', record)
        from beyin_v3_projections import render
        with local_clock('UTC-3'), fixtures.working_directory(alpha), self.policy.notes.vault_locked(self.vault):
            request = self.envelope(opened_a, project=True)
            selection = request['selection']
            location = f"{a}/tercih-{selection['request_id']}.md"
            expiry = self.timed.next_local_day_start(self.now)
            payload = dict(request['payload'], request_id=selection['request_id'], expires_at=expiry)
            change = self.content.today_change(self.ctx, target, payload, self.now)
            canonical, body = self.sync.parse(change['final'].decode())
            for metadata, reason in (({k: v for k, v in canonical.items() if k != 'project_id'}, 'ambiguous_scope'),
                                     (dict(canonical, supersedes=permanent), 'conflict')):
                raw = render(metadata, body).encode('utf-8')
                prepared = {'target': location, 'expected': None, 'final': raw}
                decision = self.policy.evaluate(self.ctx, selection, request['op'],
                                                {'payload': request['payload'], 'prepared': prepared})
                self.assertEqual((decision['status'], decision['reason']), ('skipped', reason))
                self.assertFalse((self.vault / location).exists())
        (self.vault / a / 'legacy.md').write_text(
            f'---\nkind: preference\npreference_until: {record["preference_until"]}\n---\nLegacy ceramic spindle\n')
        forged = self.vault / a / 'mismatched.md'
        forged.write_text('\n'.join(('---', json.dumps(dict(record, project_id='0' * 64)), '---',
                                    'Forged ceramic spindle', '')))
        (self.vault / a / 'due.md').write_text(
            '---\nkind: task\nstatus: active\ndue_at: 2026-12-14\ntitle: Alpha bridge work\n---\nFixture\n')
        (self.vault / b / 'due.md').write_text(
            '---\nkind: task\nstatus: active\ndue_at: 2026-12-14\ntitle: Beta bridge work\n---\nFixture\n')

        for folder, marker in ((a, 'Alpha ceramic spindle'), (b, 'Beta ceramic spindle')):
            (self.vault / folder / 'Kurallar.md').write_text(f'# Rules\n- {marker}\n')
        companion = self.vault / self.companion.DEFAULT_DIRECTORY
        companion.mkdir()
        (companion / 'Kurallar.md').write_text(
            '# Rules\n- Common baseline\n- Common tagged [scope: global]\n'
            '- Shared alpha [scope: projects/left/Twin]\n  Alpha continuation.\n'
            '- Ambiguous entry [scope: Twin]\n  Ambiguous continuation.\n'
            '- Missing entry [scope: Missing]\n- Broken entry [scope:]\n'
            '- Conflicting entry [scope: projects/left/Twin, projects/right/Twin]\n')
        self.check_readers((alpha, session_a), (beta, session_b), (copy, session_copy))

    def check_readers(self, alpha, beta, copy):
        build_scope = getattr(self.content, 'automatic_scope', None)
        self.assertTrue(callable(build_scope), 'Missing automatic scope interface')
        from beyin_v3 import MemoryStore
        from beyin_v3_bridge import project_context
        from beyin_v3_continuity import _path, remember, resolve
        from beyin_v3_passage import context_for as passages
        from beyin_v3_triage import scan_companion
        import beyin_v3_hook as hook

        self.sync.SyncEngine(self.vault, self.state).sync()
        store = MemoryStore(self.state, self.vault)
        query = 'ceramic spindle'
        a_record = next(r for r in store._records() if r['source'] == 'projects/left/Twin/Kurallar.md')

        def options(workspace):
            root, reference = workspace
            session = {'session_id': reference, 'cwd': str(root)}
            return {'now': self.now, 'timed_project': build_scope(self.ctx, 'claude', session)}

        def read(workspace):
            opts = options(workspace)
            scope = opts['timed_project']
            opening = self.companion.context(store, 12000, 'fixture', 'claude', query, rules_project='Twin', **opts)
            suggested = self.companion.project_rule_record(store, 'Twin', **opts)
            note = store.context_for('claude', query, **opts)
            passage = passages(store, 'claude', query, **opts)
            continued, _ = resolve(store, 'claude', 'continuation', 'göster', {}, budget_chars=4000,
                                   timed_now=self.now, timed_project=scope)
            reminder = scope.rules('- Reminder [scope: projects/left/Twin]\n  Reminder continuation.')
            block = project_context(self.vault, self.state, 'foreign-id', 'Twin', today_iso='2026-12-14',
                                    selection_scope=scope)
            return opening, str(suggested), str(note), str(passage), str(continued), reminder, block

        def hook_opening(workspace):
            root, reference = workspace
            event = {'session_id': reference, 'cwd': str(root), 'project': 'Twin',
                     'hook_event_name': 'SessionStart', 'source': 'resume'}
            argv = ['hook', '--vault', str(self.vault), '--state', str(self.state), '--harness', 'claude']
            output = io.StringIO()
            with (patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', io.StringIO(json.dumps(event))),
                  patch.dict(os.environ, {'BEYIN_V3_NO_SPAWN': '1'}), redirect_stdout(output)):
                hook.main()
            response = json.loads(output.getvalue())
            return response.get('hookSpecificOutput', {}).get('additionalContext', '')

        remember(store, 'claude', 'continuation', query, {'records': [a_record]})
        positive = read(alpha)
        self.assertIn('Alpha ceramic spindle', positive[0])
        self.assertIn('Alpha ceramic spindle', positive[1])
        self.assertIn('Daily ceramic spindle', positive[2])
        self.assertIn('Daily ceramic spindle', positive[3])
        self.assertIn('Legacy ceramic spindle', positive[3])
        self.assertIn('Alpha ceramic spindle', positive[4])
        self.assertIn('Reminder continuation', positive[5])
        self.assertIn('Alpha bridge work', positive[6])
        self.assertNotIn('Beta bridge work', positive[6])
        self.assertIn('Shared alpha', hook_opening(alpha))
        self.assertNotIn('Forged ceramic spindle', str(positive))
        daily_row = next(r for r in store._records() if Path(r['source']).name.startswith('tercih-'))
        remember(store, 'claude', 'ephemeral', query, {'records': [daily_row]},
                 timed_project=options(alpha)['timed_project'])
        anchor = _path(store, 'claude', 'ephemeral')
        self.assertTrue(anchor is None or not anchor.exists())
        self.assertTrue(self.content.visible_for_session(self.ctx, a_record,
                        {'harness': 'claude', 'session_id': alpha[1], 'cwd': str(alpha[0])}))
        self.assertFalse(self.content.visible_for_session(self.ctx, a_record,
                         {'harness': 'hermes', 'session_id': alpha[1], 'cwd': str(alpha[0])}))
        self.assertEqual(scan_companion(self.vault, self.state)['rules_count'], 2)

        other_project_hits = 0
        stale = options(alpha)['timed_project']
        for workspace in (beta, copy, alpha):
            if workspace == alpha:
                target = self.scope.resolve(self.ctx, (alpha[0],), alpha[0])
                view = self.scope.inspect_bindings(self.ctx)
                detached = self.scope.change_binding(self.ctx, view, 'unbind', target['binding'])
                self.assertEqual(detached['mode'], 'on')
                self.bind(alpha[0], 'projects/right/Twin')
                self.assertIsNone(stale.record_scope(a_record))
            views = (*read(workspace), hook_opening(workspace))
            other_project_hits += sum(any(marker in view for marker in (
                'Alpha ceramic spindle', 'Daily ceramic spindle', 'Shared alpha', 'Reminder continuation',
                'Legacy ceramic spindle', 'Alpha bridge work',
            )) for view in views)
            self.assertIn('Common baseline', views[0])
            self.assertIn('Common tagged', views[0])
            for marker in ('Ambiguous entry', 'Ambiguous continuation', 'Missing entry', 'Conflicting entry', 'Broken entry'):
                self.assertNotIn(marker, views[0])
        self.assertEqual(other_project_hits, 0)

        self.assertIn('Daily ceramic spindle', str(store.context_for('claude', query, now=self.now)))
        recap = importlib.import_module('beyin_v3_recap')
        allowed = recap.source_filter(self.vault, self.state)
        with store._connect() as db:
            daily = next((self.vault / 'projects/left/Twin').glob('tercih-*.md')).relative_to(self.vault).as_posix()
            receipt = {'items': [{'summary': 'Daily ceramic spindle', 'refs': [daily]}]}
            summary = recap.collect_daily_summary(self.vault, self.state, store, db, receipt, {}, allowed)
        summary_hits = str(summary).count('Daily ceramic spindle')
        self.assertEqual(summary_hits, 0)


if __name__ == '__main__':
    import unittest
    unittest.main()
