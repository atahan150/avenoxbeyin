"""Strict contract for the optional ``preference_until`` / ``preference_override`` keys."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unicodedata
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'template/.claude/scripts'))
import beyin_v3_timed as timed  # noqa: E402

NOW = datetime(2026, 12, 13, 21, 0, 0, tzinfo=timezone.utc)  # == 2026-12-14T00:00:00+03:00

VALID = ['2026-12-14T00:00:00Z', '2026-12-14T00:00:00+03:00', '2026-12-14T00:00:00+00:00',
         '2026-12-14T00:00:00.5Z', '2026-12-14T00:00:00.123456-05:00', '2028-02-29T23:59:59+23:59']
INVALID = ['2026-12-14', '2026-12-14 00:00:00Z', '20261214T000000Z', '2026-W51-1T00:00:00Z',
           '2026-12-14T00:00:00+03', '2026-12-14T00:00:00.1234567Z', '2026-12-14T00:00:00',
           '2026-12-14T24:00:00Z', '2026-12-14T23:59:60Z', '2026-12-14T00:00:00-00:00',
           '2026-12-14t00:00:00z', '2026-12-14T00:00:00+24:00', '2026-12-14T00:00:00+03:60',
           '2026-02-30T00:00:00Z', '0001-01-01T00:00:00+01:00', '9999-12-31T23:59:59-01:00',
           '２０２６-12-14T00:00:00Z', '', None, 20261214, True, ['2026-12-14T00:00:00Z']]


class ContractTest(unittest.TestCase):
    def test_strict_grammar_accepts_only_exact_instants(self):
        for value in VALID:
            self.assertIsNotNone(timed.parse_instant(value), value)
        for value in INVALID:
            self.assertIsNone(timed.parse_instant(value), value)

    def test_offsets_compare_as_utc_instants(self):
        a = timed.parse_instant('2026-12-14T00:00:00+03:00')
        self.assertEqual(a, timed.parse_instant('2026-12-13T21:00:00Z'))
        self.assertEqual(a.utcoffset(), timedelta(0))

    def test_boundary_before_equal_after(self):
        rec = {'kind': 'preference', 'source': 'p/t.md', 'preference_until': '2026-12-14T00:00:00+03:00'}
        self.assertEqual(timed.timed_state(rec, NOW - timedelta(microseconds=1)), 'active')
        self.assertEqual(timed.timed_state(rec, NOW), 'expired')
        self.assertEqual(timed.timed_state(rec, NOW + timedelta(seconds=1)), 'expired')

    def test_contract_errors_are_fixed_reasons(self):
        base = {'kind': 'preference', 'source': 'p/t.md', 'preference_until': '2026-12-14T00:00:00Z'}
        cases = [(dict(base, kind='note'), timed.REASON_KIND), ({'source': 'p/t.md', 'preference_until': base['preference_until']}, timed.REASON_KIND),
                 (dict(base, preference_until='2026-12-14'), timed.REASON_UNTIL),
                 ({'kind': 'preference', 'source': 'p/t.md', 'preference_override': 'p/k.md'}, timed.REASON_OVERRIDE_UNTIMED),
                 (dict(base, preference_override='p/t.md'), timed.REASON_SELF)]
        for bad in ('', '/p/k.md', 'p/../k.md', './p/k.md', 'p\\k.md', '[[k]]', 'p/k', ['p/k.md'], 'p//k.md', 7):
            cases.append((dict(base, preference_override=bad), timed.REASON_OVERRIDE))
        for record, reason in cases:
            self.assertEqual(timed.contract_error(record), reason, record)
            self.assertEqual(timed.timed_state(record, NOW - timedelta(days=9)), 'invalid')
        self.assertIsNone(timed.contract_error(dict(base, preference_override='p/K.md')))
        self.assertIsNone(timed.contract_error({'kind': 'preference', 'source': 'p/k.md', 'expires_at': '2001-01-01T00:00:00Z'}))
        self.assertEqual(timed.timed_state({'kind': 'note', 'source': 'n.md'}, NOW), 'untimed')

    def test_override_is_nfc_and_case_sensitive(self):
        base = {'kind': 'preference', 'source': 'p/Tema.md', 'preference_until': '2026-12-14T00:00:00Z'}
        self.assertEqual(timed.contract_error(dict(base, preference_override='p/Tema.md')), timed.REASON_SELF)
        self.assertEqual(timed.contract_error(dict(base, preference_override=unicodedata.normalize('NFD', 'p/Çay.md'),
                                                   source='p/Çay.md')), timed.REASON_SELF)
        self.assertIsNone(timed.contract_error(dict(base, preference_override='p/tema.md')))

    def test_naive_now_is_refused(self):
        with self.assertRaises(ValueError):
            timed.timed_state({'kind': 'note', 'source': 'n.md'}, datetime(2026, 12, 13))


if __name__ == '__main__':
    unittest.main()
