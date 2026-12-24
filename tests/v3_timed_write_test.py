"""Managed writes refuse an invalid timed-preference contract before anything is written.

Synthetic vault and state in a temporary folder, no network. Every refusal test checks the
fixed reason text (never the "new semantic notes belong" source-path message), so a test
cannot pass for the wrong reason.
"""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'template/.claude/scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import beyin_v3_mutation as mutation  # noqa: E402
import beyin_v3_sync  # noqa: E402
import beyin_v3_timed as timed  # noqa: E402
from v3_package_helpers import inherited_env, isolated_env  # noqa: E402

FUTURE = '2099-01-01T00:00:00Z'
CLI = ROOT / 'scripts/beyin_v3.py'
UNTIL_TODAY = 'until_today is a command-line flag (--until-today)'

# (metadata, expected fixed reason); one row per refusal, so no two cases can share a key.
BAD_CONTRACTS = (
    ({'kind': 'note', 'preference_until': FUTURE}, timed.REASON_KIND),
    ({'kind': 'preference', 'preference_until': '2026-12-14'}, timed.REASON_UNTIL),
    ({'kind': 'preference', 'preference_override': 'notes/k.md'}, timed.REASON_OVERRIDE_UNTIMED),
    ({'kind': 'preference', 'preference_until': FUTURE, 'preference_override': 'notes/t.md'}, timed.REASON_SELF),
    ({'kind': 'preference', 'preference_until': FUTURE, 'supersedes': ['notes/k.md']}, timed.REASON_SUPERSEDES),
    ({'kind': 'preference', 'until_today': True}, UNTIL_TODAY),
)


class Vault(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v3-timed-write-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir()
        self.state = self.root / 'runtime'
        self.engine = beyin_v3_sync.SyncEngine(self.vault, self.state)
        self.addCleanup(self.engine.store.close)
        self.store = self.engine.store

    def timed(self, id, text, source, until, **extra):
        """Write the source file, then ingest a preference record for it through the store."""
        path = self.vault / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + '\n', encoding='utf-8')
        record = dict({'id': id, 'kind': 'preference', 'text': text, 'source': source,
                       'preference_until': until}, **extra)
        return self.store.ingest(record)

    def stored_ids(self):
        database = self.state / 'memory.sqlite3'
        if not database.is_file():
            return []
        with closing(sqlite3.connect(str(database))) as db:
            return sorted(row[0] for row in db.execute('SELECT id FROM records'))


class TimedWriteTest(Vault):
    def test_note_create_refuses_bad_contract_without_writing(self):
        for meta, reason in BAD_CONTRACTS:
            with self.subTest(meta=meta):
                (self.vault / 'notes/t.md').unlink(missing_ok=True)  # a wrongly accepted case must not mask the next
                before = sorted(path.relative_to(self.vault).as_posix() for path in self.vault.rglob('*'))
                with self.assertRaises(ValueError) as caught:
                    self.engine.note_create('notes/t.md', 'Bugün koyu tema.', dict(meta))
                self.assertEqual(str(caught.exception), reason)
                self.assertFalse((self.vault / 'notes/t.md').exists())
                after = sorted(path.relative_to(self.vault).as_posix() for path in self.vault.rglob('*'))
                self.assertEqual(after, before)  # no note, journal, backup or idempotency file

    def test_note_create_accepts_valid_and_missing_target(self):
        out = self.engine.note_create('notes/t.md', 'Bugün koyu tema.', {'kind': 'preference', 'preference_until': FUTURE,
                                                                      'preference_override': 'notes/yok.md'})
        self.assertEqual(out['status'], 'succeeded')
        text = (self.vault / 'notes/t.md').read_text(encoding='utf-8')
        self.assertIn('preference_until', text)
        self.assertIn('preference_override', text)

    def test_legacy_fields_still_write(self):
        self.engine.note_create('notes/e.md', 'Eski alan.', {'kind': 'preference', 'expires_at': '2001-01-01T00:00:00Z'})
        self.assertIn('expires_at', (self.vault / 'notes/e.md').read_text(encoding='utf-8'))

    def test_note_edit_refuses_result_with_bad_contract(self):
        created = self.engine.note_create('notes/t.md', 'Bugün koyu tema.', {'kind': 'preference', 'preference_until': FUTURE})
        raw = (self.vault / 'notes/t.md').read_bytes()
        with self.assertRaisesRegex(ValueError, re.escape(timed.REASON_UNTIL)):
            self.engine.note_edit({'source': 'notes/t.md', 'expected_sha256': created['sha256'],
                                   'edits': [{'old': FUTURE, 'new': '2026-12-14'}]})
        self.assertEqual((self.vault / 'notes/t.md').read_bytes(), raw)
        ok = self.engine.note_edit({'source': 'notes/t.md', 'expected_sha256': created['sha256'],
                                    'edits': [{'old': 'koyu', 'new': 'açık'}]})
        self.assertNotEqual(ok.get('status'), 'conflict')
        self.assertIn('açık', (self.vault / 'notes/t.md').read_text(encoding='utf-8'))

    def test_note_edit_refuses_new_source_with_bad_contract(self):
        content = '---\nkind: preference\npreference_until: 2026-12-14\n---\nBugün koyu tema.\n'
        with self.assertRaisesRegex(ValueError, re.escape(timed.REASON_UNTIL)):
            self.engine.note_edit({'source': 'notes/n.md', 'expected_sha256': None, 'content': content})
        self.assertFalse((self.vault / 'notes/n.md').exists())

    def test_note_edit_leaves_plain_and_legacy_notes_alone(self):
        created = self.engine.note_create('notes/e.md', 'Eski alan.', {'kind': 'preference',
                                                                     'expires_at': '2001-01-01T00:00:00Z'})
        out = self.engine.note_edit({'source': 'notes/e.md', 'expected_sha256': created['sha256'],
                                     'edits': [{'old': 'Eski', 'new': 'Yeni'}]})
        self.assertNotEqual(out.get('status'), 'conflict')
        self.assertIn('Yeni alan.', (self.vault / 'notes/e.md').read_text(encoding='utf-8'))

    def test_store_ingest_and_update_refuse(self):
        with self.assertRaisesRegex(ValueError, re.escape(timed.REASON_UNTIL)):
            self.timed('t1', 'Koyu tema.', 'p/t1.md', '2026-12-14')
        with self.assertRaisesRegex(ValueError, re.escape(timed.REASON_SUPERSEDES)):
            self.timed('t2', 'Koyu tema.', 'p/t2.md', FUTURE, supersedes=['k'])
        self.assertEqual(self.stored_ids(), [])

    def test_store_ingest_accepts_valid_and_update_refuses_bad_result(self):
        self.timed('t3', 'Koyu tema.', 'p/t3.md', FUTURE)
        self.assertEqual(self.stored_ids(), ['t3'])
        with self.assertRaisesRegex(ValueError, re.escape(timed.REASON_UNTIL)):
            self.store.update_task('t3', 1, {'preference_until': '2026-12-14'})
        with closing(sqlite3.connect(str(self.state / 'memory.sqlite3'))) as db:
            stored = json.loads(db.execute("SELECT payload FROM records WHERE id='t3'").fetchone()[0])
        self.assertEqual((stored['revision'], stored['preference_until']), (1, FUTURE))
        updated = self.store.update_task('t3', 1, {'preference_until': '2099-02-01T00:00:00Z'})
        self.assertEqual(updated['revision'], 2)

    def test_scanner_path_still_indexes_invalid_hand_note(self):
        # _validate (sync scanner) is unchanged: a hand-written bad note stays indexed.
        path = self.vault / 'notes/hand.md'
        path.parent.mkdir()
        path.write_text('---\nkind: preference\npreference_until: 2026-12-14\n---\nEl notu.\n', encoding='utf-8')
        self.engine.sync()
        self.assertEqual(len(self.stored_ids()), 1)

    def test_managed_task_update_refuses_hand_written_timed_fields(self):
        path = self.vault / 'tasks/hand.md'
        path.parent.mkdir()
        meta = dict(id='hand', kind='task', revision=1, status='active', preference_until=FUTURE)
        path.write_text(f'---\n{json.dumps(meta)}\n---\nSentetik görev.\n', encoding='utf-8')
        original = path.read_bytes()
        self.engine.sync()
        self.assertEqual(self.stored_ids(), ['hand'])
        with self.assertRaisesRegex(ValueError, re.escape(timed.REASON_KIND)):
            self.engine.update_task('hand', 1, {'status': 'waiting'})
        self.assertEqual(path.read_bytes(), original)


class BatchIngestTest(Vault):
    def setUp(self):
        super().setUp()
        self.env = inherited_env(**isolated_env(self.root / 'home'), BEYIN_UPDATES_OFF='1')

    def record(self, index, **extra):
        source = f'p/b{index}.md'
        path = self.vault / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'Toplu kayıt {index}.\n', encoding='utf-8')
        return dict({'id': f'batch-{index}', 'kind': 'preference', 'text': f'Toplu kayıt {index}.',
                     'source': source}, **extra)

    def ingest(self, payload):
        return subprocess.run(
            [sys.executable, str(CLI), '--vault', str(self.vault), '--state', str(self.state), '--json', 'ingest'],
            input=json.dumps(payload).encode('utf-8'), capture_output=True, env=self.env, timeout=120)

    def refused(self, result):
        self.assertEqual(result.returncode, 1, result.stderr.decode('utf-8', 'replace'))
        self.assertEqual(result.stdout.strip(), b'')
        return json.loads(result.stderr.decode('utf-8').strip())

    def test_batch_ingest_is_atomic_with_timed_record(self):
        result = self.ingest([self.record(0, preference_until=FUTURE),
                              self.record(1, preference_until='2026-12-14')])
        error = self.refused(result)
        self.assertEqual(error['message'], timed.REASON_UNTIL)
        self.assertEqual(error['failed_index'], 1)
        self.assertEqual(error['written_ids'], [])
        self.assertEqual(self.stored_ids(), [])

    def test_batch_ingest_bad_fifth_record_writes_none_of_the_first_four(self):
        records = [self.record(index, preference_until=FUTURE) for index in range(4)]
        records.append(self.record(4, preference_until=FUTURE, supersedes=['batch-0']))
        error = self.refused(self.ingest(records))
        self.assertEqual(error['message'], timed.REASON_SUPERSEDES)
        self.assertEqual(error['failed_index'], 4)
        self.assertEqual(error['written_ids'], [])
        self.assertEqual(self.stored_ids(), [])

    def test_single_ingest_refuses_and_valid_batch_is_stored(self):
        error = self.refused(self.ingest(self.record(0, preference_until='2026-12-14')))
        self.assertEqual(error['message'], timed.REASON_UNTIL)
        self.assertEqual(self.stored_ids(), [])
        ok = self.ingest([self.record(1, preference_until=FUTURE), self.record(2)])
        self.assertEqual(ok.returncode, 0, ok.stderr.decode('utf-8', 'replace'))
        self.assertEqual(self.stored_ids(), ['batch-1', 'batch-2'])


class QueueTest(Vault):
    def test_queue_refuses_cli_flag_at_both_levels(self):
        mutation.set_enabled(self.state, True)
        for payload in (
            {'text': 'Koyu.', 'until_today': True, 'metadata': {'kind': 'preference'}},
            {'text': 'Koyu.', 'until_today': False},
            {'text': 'Koyu.', 'metadata': {'kind': 'preference', 'until_today': True}},
            {'text': 'Koyu.', 'metadata': {'kind': 'preference', 'until_today': None}},
        ):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, re.escape(UNTIL_TODAY)):
                    mutation.enqueue_mutation(self.state, 'note_create', 'notes/q.md', payload, vault=self.vault)
        self.assertEqual(mutation.list_mutations(self.state), [])

    def test_replay_revalidates_old_flag_entries_before_writing(self):
        mutation.set_enabled(self.state, True)
        # Simulate old queue entries, bypassing today's admission check.
        for name in ('top', 'nested'):
            payload = {'text': 'Koyu.', 'metadata': {'kind': 'preference'}}
            (payload if name == 'top' else payload['metadata'])['until_today'] = True
            mutation._enqueue_mutation(self.state, 'note_create', f'notes/{name}.md', payload)
        result = mutation.replay_mutations(self.vault, self.state, self.engine)
        self.assertEqual((result['failed'], result['applied']), (2, 0))
        self.assertEqual([m['error'] for m in mutation.list_mutations(self.state, status='failed')],
                         ['ValueError: ' + UNTIL_TODAY] * 2)
        self.assertFalse(list(self.vault.rglob('*.md')))
        self.assertEqual(self.stored_ids(), [])

    def test_queue_refuses_before_enqueue(self):
        mutation.set_enabled(self.state, True)
        bad = {'text': 'Koyu.', 'metadata': {'kind': 'preference', 'preference_until': '2026-12-14'}}
        with self.assertRaisesRegex(ValueError, re.escape(timed.REASON_UNTIL)):
            mutation.enqueue_mutation(self.state, 'note_create', 'notes/q.md', bad, vault=self.vault)
        self.assertEqual(mutation.list_mutations(self.state), [])
        good = {'text': 'Koyu.', 'metadata': {'kind': 'preference', 'preference_until': FUTURE}}
        mutation.enqueue_mutation(self.state, 'note_create', 'notes/q.md', good, vault=self.vault)
        self.assertEqual(len(mutation.list_mutations(self.state)), 1)
        self.assertEqual(mutation.replay_mutations(self.vault, self.state, self.engine)['applied'], 1)
        self.assertIn(FUTURE, (self.vault / 'notes/q.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
