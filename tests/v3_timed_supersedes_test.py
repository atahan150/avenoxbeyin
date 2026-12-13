"""Hand-written timed notes never retire a permanent preference."""
from datetime import datetime, timedelta, timezone

from v3_timed_write_test import Vault
import beyin_v3 as runtime
import beyin_v3_audit as audit
import beyin_v3_lint as lint
from beyin_v3_sync import SyncEngine
import beyin_v3_timed as timed


UNTIL = '2026-12-14T00:00:00+03:00'
END = datetime(2026, 12, 13, 21, tzinfo=timezone.utc)
BEFORE = END - timedelta(seconds=1)
AFTER = END + timedelta(seconds=1)
PERMANENT = 'p/k.md'
REPLACEMENT = 'p/t.md'


def lint_retired_sources(vault):
    """The public lint index maps retired sources to withheld paths in this two-note fixture."""
    return set(lint.build_vault_index(vault)['withheld_by_rel'].values())


def audit_candidate_paths(vault, state):
    """A targeted audit accepts each scanned candidate unless retirement removed it."""
    paths = set()
    for candidate in audit.scan_audit_candidates(vault, state=state):
        path = candidate['path']
        try:
            report = audit.audit_memory(vault, state=state, target_file=path)
        except ValueError as error:
            if str(error) != 'audit target is retired by supersedes':
                raise
        else:
            paths.add(report['target'])
    return paths


class TimedSupersedesTest(Vault):
    def setUp(self):
        super().setUp()
        (self.vault / 'p').mkdir()
        (self.vault / PERMANENT).write_text(
            '---\nid: k\nkind: preference\nstatus: active\ncreated_at: 2026-12-12\n---\n'
            'Marti sunumunda tema ve renk paleti mavi olsun.\n', encoding='utf-8')
        self.reader = SyncEngine.reader(self.store)

    def write_replacement(self, metadata, refs=PERMANENT):
        (self.vault / REPLACEMENT).write_text(
            '---\nid: t\nkind: preference\nstatus: active\ncreated_at: 2026-12-13\n'
            f'{metadata}\nsupersedes: [{refs}]\n---\n'
            'Marti sunumunda tema ve renk paleti koyu olsun.\n', encoding='utf-8')
        result = self.engine.sync()
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual({record['id'] for record in self.store._records()}, {'k', 't'})
        return result

    def retrieved_ids(self, now):
        result = self.store.retrieve('Marti tema', now=now, limit=10)
        return {record['id'] for record in result['records']}

    def test_timed_supersedes_diagnoses_every_reference_without_retiring_any_target(self):
        result = self.write_replacement(f'preference_until: {UNTIL}',
                                        refs=f'{PERMANENT}, {REPLACEMENT}, missing.md')
        expected = [
            {'id': 't', 'source': REPLACEMENT, 'value': ref, 'reason': timed.REASON_SUPERSEDES}
            for ref in (PERMANENT, REPLACEMENT, 'missing.md')
        ]
        retired, dead = runtime.resolve_supersedes(self.store._records())
        self.assertEqual(retired, set())
        self.assertEqual(dead, expected)
        self.assertEqual(result['supersedes_issues'], expected)
        self.assertEqual(self.reader.supersedes_health(),
                         {'dead_count': 3, 'dead': expected, 'truncated': False})

    def test_permanent_preference_is_read_before_at_and_after_expiry(self):
        self.write_replacement(f'preference_until: {UNTIL}')
        for now, expected in ((BEFORE, {'k', 't'}), (END, {'k'}), (AFTER, {'k'})):
            with self.subTest(now=now):
                self.assertEqual(self.retrieved_ids(now), expected)

    def test_invalid_timed_note_stays_indexed_without_hiding_its_target(self):
        for metadata in ('preference_until: 2026-12-14', f'preference_override: {PERMANENT}'):
            with self.subTest(metadata=metadata):
                self.write_replacement(metadata)
                self.assertEqual(self.retrieved_ids(BEFORE), {'k'})
                self.assertEqual(lint_retired_sources(self.vault), set())
                self.assertEqual(audit_candidate_paths(self.vault, self.state), {PERMANENT, REPLACEMENT})

    def test_lint_keeps_the_permanent_target(self):
        self.write_replacement(f'preference_until: {UNTIL}')
        self.assertEqual(lint_retired_sources(self.vault), set())

    def test_audit_keeps_both_notes_and_compares_the_pair(self):
        self.write_replacement(f'preference_until: {UNTIL}')
        self.assertEqual(audit_candidate_paths(self.vault, self.state), {PERMANENT, REPLACEMENT})
        report = audit.audit_memory(self.vault, state=self.state, min_shared=3)
        self.assertEqual(report['notes_scanned'], 2)
        self.assertEqual(report['pairs_compared'], 1)
        self.assertEqual([finding['type'] for finding in report['findings']], ['near_duplicate'])

    def test_untimed_replacement_still_retires_its_target(self):
        self.write_replacement('expires_at: 2001-01-01T00:00:00Z')
        self.assertEqual(runtime.resolve_supersedes(self.store._records()), ({'k'}, []))
        self.assertEqual(self.retrieved_ids(AFTER), {'t'})
        self.assertEqual(self.reader.supersedes_health(),
                         {'dead_count': 0, 'dead': [], 'truncated': False})
        self.assertEqual(lint_retired_sources(self.vault), {PERMANENT})
        self.assertEqual(audit_candidate_paths(self.vault, self.state), {REPLACEMENT})
