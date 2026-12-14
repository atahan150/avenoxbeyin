"""Selective sync indexes hand-edited Markdown without publishing legacy work."""
import hashlib
import importlib
import json

from v3_package_helpers import ROOT, install, run_python
from v3_selection_helpers import SelectionCase


def snapshot(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob('*') if path.is_file()}


class SelectionIndexTest(SelectionCase):
    def setup_fixture(self, mode):
        self.ctx = self.context(mode)
        self.vault, self.state = self.ctx.vault, self.ctx.state
        self.sync = importlib.import_module('beyin_v3_sync')
        self.engine = self.sync.SyncEngine(self.vault, self.state)
        self.edited = self.vault / 'Edited.md'
        self.edited.write_bytes(b'# Edited\n\nOriginal synthetic lantern note.\n')
        self.engine.receipt('existing-receipt', 'Existing synthetic observation.', ['Edited.md'], 'manual')
        self.view = self.vault / 'knowledge/v3/outcomes.md'
        self.assertTrue(self.view.is_file())
        self.view.write_bytes(b'<<<<<<< hand-edited synthetic view\n')
        self.homepage = self.vault / 'Homepage.md'
        self.homepage.write_text(self.sync.render(
            {'workspace_homepage': True}, '# Synthetic homepage\n'), encoding='utf-8')
        self.selections = self.state / 'homepage-selections.json'
        self.selections.unlink()  # Model the first sync with an unadopted state.
        self.gaps = self.state / 'receipt-gaps.json'
        self.gaps.write_bytes(b'{"fixture":"unchanged"}')
        self.manual_bytes = {
            'Edited.md': b'# Edited\n\nManual synthetic lantern update.\n',
            'Added.md': b'# Added\n\nNew synthetic compass note.\n',
        }
        for source, raw in self.manual_bytes.items():
            (self.vault / source).write_bytes(raw)
        self.old_content = '# Edited\n\nSuperseded synthetic draft.\n'
        self.entry = self.engine.journal / 'pending.json'
        self.entry.write_text(json.dumps({
            'source': 'Edited.md', 'old_hash': hashlib.sha256(self.manual_bytes['Edited.md']).hexdigest(),
            'kind': 'note', 'content': self.old_content,
        }), encoding='utf-8')
        mutations = importlib.import_module('beyin_v3_mutation')
        mutations.set_enabled(self.state, True)
        queued = mutations.enqueue_mutation(self.state, 'note_create', 'notes/Queued.md',
                                            {'text': 'Old synthetic queued draft.'}, vault=self.vault)
        self.assertEqual(queued['status'], 'pending')
        if mode != 'legacy':
            view = self.selection.set_mode(self.ctx, self.selection.inspect_state(self.ctx), 'on')
            self.assertEqual(view.get('mode'), 'on')
            if mode == 'off':
                view = self.selection.set_mode(self.ctx, view, 'off')
                self.assertEqual(view.get('mode'), 'off')
            elif mode == 'config_error':
                (self.state / 'selective/config.json').write_bytes(b'{broken fixture')
        self.assertEqual(self.selection.inspect_state(self.ctx)['mode'], mode)

    def indexed_bytes(self):
        with self.engine.store._connect() as db:
            rows = [json.loads(payload) for payload, in db.execute('SELECT payload FROM records')]
        indexed = {}
        for row in rows:
            source = row['source']
            if source in self.manual_bytes:
                self.assertEqual(row['source_sha256'], hashlib.sha256((self.vault / source).read_bytes()).hexdigest())
                indexed[source] = row['text'].encode()
        return indexed

    def assert_index_only(self, run):
        vault_before = snapshot(self.vault)
        state_before = self.non_index_state()
        result = run()
        self.assertEqual(result['conflicts'], [])
        indexed = self.indexed_bytes()
        self.assertEqual(indexed, self.manual_bytes)
        vault_after = snapshot(self.vault)
        self.assertEqual(vault_after, vault_before)
        replayed = int(not self.entry.exists() or self.edited.read_bytes() == self.old_content.encode())
        self.assertEqual(replayed, 0)
        self.assertEqual(self.non_index_state(), state_before)
        self.assertFalse((self.vault / 'notes/Queued.md').exists())

    def non_index_state(self):
        return {path: raw for path, raw in snapshot(self.state).items()
                if path != 'memory.sqlite3' and not path.startswith('memory.sqlite3-')}

    def test_manual_sync_pending(self):
        for mode in ('on', 'config_error', 'legacy', 'off'):
            with self.subTest(mode=mode):
                self.setup_fixture(mode)
                if mode in ('on', 'config_error'):
                    before = snapshot(self.vault), self.non_index_state()
                    self.assertEqual(self.engine.sync(recover_views=True),
                                     {'status': 'error', 'reason': 'config_error' if mode == 'config_error'
                                      else 'invalid_request', 'notify': False, 'target_kind': 'none'})
                    self.assertEqual((snapshot(self.vault), self.non_index_state()), before)
                    self.assert_index_only(self.engine.sync)
                else:
                    with self.assertRaisesRegex(ValueError, 'pending source operation'):
                        self.engine.sync(index_only=True)
                    result = self.engine.sync(recover_views=True)
                    self.assertEqual(result['status'], 'succeeded')
                    self.assertEqual(self.edited.read_bytes(), self.old_content.encode())
                    self.assertFalse(self.entry.exists())
                    self.assertEqual(len(result['recovered_views']), 1)
                    self.assertTrue(self.selections.is_file())

    def test_index_only_no_replay(self):
        self.setup_fixture('on')
        for full in (False, True):
            with self.subTest(full=full):
                self.assert_index_only(lambda: self.engine.sync(full=full, index_only=True))
                index_existing = getattr(self.engine, 'index_existing', None)
                if not callable(index_existing):
                    self.fail('Missing SyncEngine.index_existing')
                self.assert_index_only(lambda: index_existing(full=full))

    def test_direct_legacy_helpers(self):
        for mode in ('on', 'config_error'):
            with self.subTest(mode=mode):
                self.setup_fixture(mode)
                before = snapshot(self.vault), self.non_index_state()
                homepages = importlib.import_module('beyin_v3_homepages')
                projections = importlib.import_module('beyin_v3_projections')
                with self.engine.store._connect() as db:
                    self.assertEqual(self.engine._recover(db), ([], []))
                    self.assertEqual(projections.project_receipts(self.engine, db, recover_views=True)['status'],
                                     'error')
                self.assertIsNone(homepages.adopt_existing(self.engine))
                self.assertEqual(homepages.reconcile(self.engine)['updated'], 0)
                with self.assertRaises(self.sync.RevisionConflict):
                    self.engine._intent('Missing.md', None, '# Unapproved synthetic note\n', 'note')
                self.assertEqual((snapshot(self.vault), self.non_index_state()), before)

    def test_cli_sync_and_implicit_reads(self):
        for mode in ('on', 'config_error'):
            with self.subTest(mode=mode):
                self.setup_fixture(mode)
                installed = install(self.vault, self.state, self.env)
                self.assertEqual(installed.returncode, 0)

                def cli(*command, refused=False):
                    call = run_python(self.vault / 'beyin.py', ['--json', *command], ROOT, self.env)
                    result = json.loads(call.stdout)
                    if refused:
                        self.assertIn(call.returncode, (1, 2))
                        self.assertIn(result['reason'], ('config_error', 'invalid_request'))
                    else:
                        self.assertEqual(call.returncode, 0, result)
                    return result

                self.assert_index_only(lambda: cli('sync'))
                self.assert_index_only(lambda: cli('sync', '--full'))
                self.edited.write_bytes(b'# Edited\n\nUnindexed synthetic lantern change.\n')
                before = snapshot(self.vault), self.non_index_state()
                cli('sync', '--recover-views', refused=True)
                cli('recover-views', refused=True)
                for command in (('context', 'lantern'), ('history', 'fixture'), ('recap',), ('journey',)):
                    cli(*command)
                self.assertEqual((snapshot(self.vault), self.non_index_state()), before)
                with self.engine.store._connect() as db:
                    rows = [json.loads(payload) for payload, in db.execute('SELECT payload FROM records')]
                self.assertTrue(any(row['source'] == 'Edited.md' and
                                    row['source_sha256'] == hashlib.sha256(self.manual_bytes['Edited.md']).hexdigest()
                                    for row in rows))
