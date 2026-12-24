"""Single-item selective rules in disposable vaults."""
from contextlib import closing
from datetime import timedelta
import errno
import hashlib
import importlib
import json
import subprocess
import sys
import unicodedata
from unittest.mock import patch

from v3_package_helpers import ROOT, install, run_python
from v3_selection_helpers import SelectionCase
import v3_selection_policy_test as fixtures


class SelectionRulesTest(SelectionCase):
    native_id = fixtures.SelectionPolicyTest.native_id
    mode = fixtures.SelectionPolicyTest.mode
    open_session = fixtures.SelectionPolicyTest.open_session
    request = fixtures.SelectionPolicyTest.request

    def setUp(self):
        super().setUp()
        self.policy = importlib.import_module('beyin_v3_selection')
        self.sessions = importlib.import_module('beyin_v3_selection_session')
        self.companion = importlib.import_module('beyin_v3_companion')
        self.notes = importlib.import_module('beyin_v3_notes')
        self.publication = importlib.import_module('beyin_v3_selection_publish')
        self.scope = importlib.import_module('beyin_v3_selection_scope')
        self.project = self.root / 'outside'
        self.project.mkdir()
        self.mode()
        self.open_session()
        self.sequence = 0
        self.env['PYTHONPATH'] = str(ROOT / 'template/.claude/scripts')
        self.env['BEYIN_UPDATES_OFF'] = '1'

    def bind(self, name):
        self.project = self.root / ('outside-' + name)
        self.project.mkdir()
        folder = self.vault / 'projects' / name
        folder.mkdir(parents=True)
        view = self.scope.inspect_bindings(self.ctx)
        result = self.scope.change_binding(self.ctx, view, 'bind', {
            'root': str(self.project), 'folder': folder.relative_to(self.vault).as_posix(),
        })
        self.assertEqual(result['mode'], 'on')
        self.native_id = 'synthetic-rules-' + name
        self.open_session()
        return folder

    def envelope(self, payload, *, scope='global', op='rule_add'):
        with fixtures.working_directory(self.project):
            opened = self.sessions.selection_status(self.ctx, 'claude', self.native_id, self.project)
        kind = 'project_decision' if scope == 'project' else 'global_rule'
        request = self.request(kind, op, opened=opened)
        self.sequence += 1
        identity, issued = fixtures.request_clock(int(self.now.timestamp()) * 10**9, lambda bits: self.sequence)
        request['selection'].update(request_id=identity, issued_at=issued)
        request['payload'] = payload
        return request

    def dispatch(self, request):
        with fixtures.working_directory(self.project):
            return self.policy.dispatch(self.ctx, request)

    def add(self, text, **kwargs):
        return self.dispatch(self.envelope({'text': text}, **kwargs))

    def update(self, current, new, digest):
        return self.dispatch(self.envelope({
            'current_item': current, 'new_item': new, 'expected_source_digest': digest,
        }, op='rule_update'))

    def second_process(self, request, *, alongside=None):
        code = """
from datetime import datetime
import json, sys
from pathlib import Path
from beyin_v3_selection import dispatch
from beyin_v3_selection_state import Context
ctx = Context(Path(sys.argv[1]), Path(sys.argv[2]), lambda: datetime.fromisoformat(sys.argv[3]))
print(json.dumps(dispatch(ctx, json.load(sys.stdin))))
"""
        args = [sys.executable, '-c', code, self.vault, self.state, self.now.isoformat()]
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, cwd=self.project, env=self.env) as process:
            try:
                if alongside is None:
                    out, error = process.communicate(json.dumps(request), timeout=20)
                else:
                    process.stdin.write(json.dumps(request))
                    process.stdin.close()
                    process.stdin = None
                    alongside()
                    out, error = process.communicate(timeout=20)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        self.assertEqual(process.returncode, 0, error)
        return json.loads(out)

    def test_published_replay_while_index_stays_broken(self):
        """§9-10: a published rule replays as partial, without a second write, until the index heals."""
        sync = importlib.import_module('beyin_v3_sync')
        rules = self.vault / self.companion.DEFAULT_DIRECTORY / 'Kurallar.md'
        self.assertEqual(self.add('Keep the base rule.')['status'], 'written')
        broken = (sync.SyncEngine, 'index_existing')
        added = self.envelope({'text': 'Inspect the replay sample.'})
        updated = lambda: self.envelope({  # noqa: E731 - digest of the file as each case finds it
            'current_item': 'Keep the base rule.', 'new_item': 'Keep the revised base rule.',
            'expected_source_digest': hashlib.sha256(rules.read_bytes()).hexdigest()}, op='rule_update')
        for label, make in (('rule_update', updated), ('rule_add', lambda: added)):
            with self.subTest(label):
                request = make()
                with patch.object(*broken, side_effect=OSError(errno.ENOSPC, '')):
                    first = self.dispatch(request)
                    data, identity = rules.read_bytes(), rules.stat().st_ino
                    second = self.dispatch(request)
                self.assertEqual((first['status'], first['reason'], first['notify']),
                                 ('partial', 'source_written_pending_index', True))
                self.assertEqual((second['status'], second['reason'], second['notify']),
                                 ('partial', 'source_written_pending_index', False))
                self.assertEqual((rules.read_bytes(), rules.stat().st_ino), (data, identity))
                # The next access settles the healed marker first (reconcile_pending), as for other sources.
                self.assertEqual(self.dispatch(request)['status'], 'unchanged')
                self.assertEqual(list(importlib.import_module('beyin_v3_selection_store').pending_refs(self.ctx)), [])
                self.assertEqual(self.dispatch(request)['status'], 'unchanged')
                self.assertEqual((rules.read_bytes(), rules.stat().st_ino), (data, identity))
        self.assertEqual(rules.read_text(encoding='utf-8').count('Inspect the replay sample.'), 1)
        self.assertIn('Keep the revised base rule.', rules.read_text(encoding='utf-8'))

    def test_rule_targets(self):
        fallback = self.vault / self.companion.DEFAULT_DIRECTORY
        with patch.object(self.companion, 'directory', side_effect=PermissionError):
            self.assertEqual(self.add('Inspect the map.')['status'], 'error')
        self.assertFalse(fallback.exists())
        self.assertEqual(self.add('Inspect the map.')['status'], 'written')
        self.assertTrue((fallback / 'Kurallar.md').is_file())
        left, right = (self.vault / name for name in ('Example Companion', 'Example Echo'))
        left.mkdir()
        right.mkdir()
        self.assertEqual(self.add('Check the sample.')['reason'], 'ambiguous_scope')
        self.assertFalse((left / 'Kurallar.md').exists())
        self.assertFalse((right / 'Kurallar.md').exists())

        items_per_project = []
        for name, filename in (('Amber', 'Kurallar.md'), ('Blue', '.rules.md'), ('Green', 'rules.md')):
            with self.subTest(filename=filename):
                folder = self.bind(name)
                path = folder / filename
                if name != 'Amber':
                    path.write_bytes(b'# Rules\n')
                request = self.envelope({'text': 'Check the sample.'}, scope='project')
                different_id = self.envelope({'text': 'Check the sample.'}, scope='project')
                responses = []
                child = self.second_process(different_id, alongside=lambda: responses.append(self.dispatch(request)))
                self.assertCountEqual([responses[0]['status'], child['status']], ['written', 'unchanged'])
                self.assertEqual(self.second_process(request)['status'], 'unchanged')
                count = len(list(self.notes._rule_lines(path.read_text(encoding='utf-8'))))
                if name != 'Green':
                    items_per_project.append(count)
                self.assertEqual(count, 1)
                self.assertEqual(list(folder.glob('*.md')), [path])
        self.assertEqual(items_per_project, [1, 1])
        (folder / 'Kurallar.md').write_bytes(b'# Rules\n')
        self.assertEqual(self.add('Check a different sample.', scope='project')['reason'], 'ambiguous_scope')

    def test_update_one_item(self):
        folder = self.vault / 'Sample Companion'
        folder.mkdir()
        path = folder / 'Kurallar.md'
        original = ('\ufeff# Kurallar\r\n\r\n~~~md\r\n- Ölç `A`, sonra kayıt.\r\n~~~\r\n'
                    '1) **2026-12-13 ·** Ölç\t A, sonra kayıt.  \r\n'
                    '+ Ölç A, sonra kayıt!\r\n'
                    '* ölç A, sonra kayıt.\r\n')
        path.write_bytes(original.encode())
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        current = unicodedata.normalize('NFD', 'Ölç A, sonra kayıt.')
        self.assertEqual(self.update(current, 'Ölç A, sonra kayıt!', digest)['reason'], 'conflict')
        self.assertEqual(self.update(current, 'Ölç `B`, sonra kayıt.', '0' * 64)['reason'], 'conflict')
        self.assertEqual(self.update('Bulunmayan madde', 'Başka madde.', digest)['reason'], 'conflict')
        for bad in ('', '  ', '-', 'Bir\r\n- İki', '---', '- İki', '~~~md'):
            with self.subTest(bad=bad):
                self.assertEqual(self.update(current, bad, digest)['reason'], 'invalid_request')
        self.assertEqual(self.update(current, '  Ölç  A, sonra kayıt.  ', digest)['status'], 'unchanged')
        self.assertEqual(path.read_bytes(), original.encode())
        request = self.envelope({'current_item': current, 'new_item': 'Ölç `B`, sonra kayıt.',
                                 'expected_source_digest': digest}, op='rule_update')
        self.assertEqual(self.dispatch(request)['status'], 'written')
        self.assertEqual(self.second_process(request)['status'], 'unchanged')
        expected = original.replace('Ölç\t A, sonra kayıt.  ', 'Ölç `B`, sonra kayıt.  ')
        self.assertEqual(path.read_bytes(), expected.encode())
        changed_items = sum(a != b for a, b in zip(original.splitlines(), expected.splitlines()))
        self.assertEqual(changed_items, 1)
        path.write_bytes((original + '- Ölç A, sonra kayıt.\r\n').encode())
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(self.update(current, 'Yeni kural.', digest)['reason'], 'conflict')

    def test_add_and_repeat_rules_with_inline_markers(self):
        folder = self.vault / 'Sample Companion'
        folder.mkdir()
        path = folder / 'Kurallar.md'
        path.write_bytes(b'# Kurallar\n')
        rules = (
            'Compare a + b.',
            'Compare a - b.',
            'Compare a * b.',
            'Follow step 1. before validation.',
            'Follow step 1) before validation.',
            'Use the heading 2026-12-11 · Daily.',
            'Use the heading 2026-12-12 · Daily.',
            'Keep the label **2026-12-11 ·** Daily.',
        )
        for rule in rules:
            with self.subTest(rule=rule):
                request = self.envelope({'text': rule})
                result = self.dispatch(request)
                self.assertEqual(result['status'], 'written', result)
                self.assertEqual(self.dispatch(request)['status'], 'unchanged')
                self.assertEqual(self.add(rule)['status'], 'unchanged')
        self.assertEqual(path.read_text(encoding='utf-8').splitlines(), [
            '# Kurallar', *(f'- **{self.now.date().isoformat()} ·** {rule}' for rule in rules)
        ])

    def test_update_preserves_number_date_and_inline_markers(self):
        folder = self.vault / 'Sample Companion'
        folder.mkdir()
        path = folder / 'Kurallar.md'
        current = 'Compare a + b and keep 2026-12-11 · Daily.'
        replacement = 'Compare a * c in step 1) and keep **2026-12-12 ·** Daily.'
        original = (
            f'7) **2026-12-13 ·** {current}\n'
            '8. 2026-12-10 · Compare a - b and keep 2026-12-11 · Daily.\n'
        )
        path.write_bytes(original.encode())
        request = self.envelope({
            'current_item': current,
            'new_item': replacement,
            'expected_source_digest': hashlib.sha256(path.read_bytes()).hexdigest(),
        }, op='rule_update')
        result = self.dispatch(request)
        self.assertEqual(result['status'], 'written', result)
        self.assertEqual(self.dispatch(request)['status'], 'unchanged')
        self.assertEqual(self.add(replacement)['status'], 'unchanged')
        self.assertEqual(path.read_bytes(), original.replace(current, replacement).encode())

    def test_custom_companion_readers(self):
        from beyin_v3_recap import _collect_over_limit_files
        from beyin_v3_sync import SyncEngine
        from beyin_v3_triage import triage

        companion = self.vault / 'Sample Echo'
        companion.mkdir()
        path = companion / 'Kurallar.md'
        path.write_text('# Kurallar\n' + ''.join(
            f'- Alıştırma {i} için kapsamlı sentetik çözüm adımları.\n' for i in range(500)
        ), encoding='utf-8')
        text = 'Compare the sample maps.'
        self.assertEqual(self.add(text)['status'], 'written')
        self.assertFalse((self.vault / self.companion.DEFAULT_DIRECTORY).exists())
        store = SyncEngine(self.vault, self.state).store
        opening = self.companion.context(store, 8000, '', 'claude')
        self.assertIn(text, opening)
        scanned = triage(self.vault, self.state, now=self.now.timestamp())['companion']
        self.assertEqual(scanned['rules_count'], 501)
        def allowed(source):
            return source == 'Sample Echo/Kurallar.md'

        items, _ = _collect_over_limit_files(self.vault, self.state, store, allowed)
        self.assertEqual([item['path'] for item in items], ['Kurallar.md'])
        self.assertEqual(items[0]['chars'], len(path.read_text(encoding='utf-8')))

    def test_final_rule_scope(self):
        companion = self.vault / 'Sample Companion'
        companion.mkdir()
        folder = self.bind('Amber')
        self.bind('Blue')
        self.project = self.root / 'outside-Amber'
        self.native_id = 'synthetic-rules-Amber'
        with patch.object(self.publication, '_replace', wraps=self.publication._replace) as replacement:
            for scope, text in (
                ('global', 'Inspect the map. [scope: Amber]'),
                ('project', 'Inspect the map. Kapsam: Blue.'),
                ('project', 'Inspect the map. [kapsam: Amber, Blue]'),
                ('project', 'Inspect the map. [scope: Amber] [kapsam: herkes]'),
            ):
                self.assertEqual(self.add(text, scope=scope)['reason'], 'ambiguous_scope')
            publish = self.publication.publish

            def changed_markdown(ctx, accepted, changes):
                final = changes[0]['final'].rstrip(b'\n') + b' [scope: Blue]\n'
                return publish(ctx, accepted, (dict(changes[0], final=final),))

            with patch.object(self.publication, 'publish', changed_markdown):
                self.assertEqual(self.add('Inspect the map.', scope='project')['reason'], 'ambiguous_scope')
            source_writes = replacement.call_count
        self.assertEqual(source_writes, 0)
        self.assertFalse((companion / 'Kurallar.md').exists())
        self.assertFalse((folder / 'Kurallar.md').exists())
        for scope, text in (
            ('global', 'Inspect the map.'),
            ('global', 'Compare the samples. [scope: all]'),
            ('project', 'Check the local result.'),
            ('project', 'Inspect the map. [scope: AMBER]'),
        ):
            self.assertEqual(self.add(text, scope=scope)['status'], 'written')

    def test_installed_rule_entry(self):
        result = install(self.vault, self.state, self.env)
        self.assertEqual(result.returncode, 0)
        runner = self.root / 'installed-clock.py'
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
        request = self.envelope({'text': 'Compare the synthetic maps.'})
        args = [self.vault / 'beyin.py', self.now.isoformat()]
        for expected in ('written', 'unchanged'):
            done = run_python(runner, args, self.project, self.env, request)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)['status'], expected)
        self.assertEqual(self.dispatch(request)['status'], 'unchanged')

    def test_approval_final_scope(self):
        from beyin_v3_selection_store import _microseconds, open_store

        companion = self.vault / 'Sample Companion'
        companion.mkdir()
        source = 'Sample Companion/Kurallar.md'
        request = self.envelope({'text': 'Approved synthetic result.', 'destination': 'global_rule'})
        request['op'] = 'suggest'
        request['selection'].update({'class': 'suggestion', 'basis': 'inferred_lesson'})
        item = 'a' * 32
        with self.notes.vault_locked(self.vault), closing(open_store(self.ctx)) as db, db:
            db.execute('INSERT INTO suggestions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                       (item, 1, request['payload']['text'], 'synthetic', 'global', 'global_rule',
                        1, 1, 1, None, _microseconds(self.now + timedelta(days=30))))

        def authorize():
            return {'generation': request['selection']['generation'], 'target_kind': 'global_rule',
                    'target': source, 'binding': None}

        accepted = {'route': 'suggestion', 'request': request, 'approval': (item, 1), 'authorize': authorize}
        with fixtures.working_directory(self.project):
            bad = {'target': source, 'previous': None, 'final': b'- Approved synthetic result. [scope: Amber]\n'}
            self.assertEqual(self.publication.publish(self.ctx, accepted, (bad,))['reason'], 'ambiguous_scope')
            self.assertFalse((self.vault / source).exists())
            good = dict(bad, final=b'- Approved synthetic result.\n')
            self.assertEqual(self.publication.publish(self.ctx, accepted, (good,))['status'], 'written')
