"""``note-create --until-today``: the end of the local day, bound to the retry.

Synthetic vault and state in a temporary folder, no network. The zone tests run in a child
process with ``TZ`` set (POSIX only); fixed POSIX rules keep the expected values independent of
the installed tzdata. Every refusal test checks the fixed reason text and that nothing was written.
"""
from contextlib import contextmanager
from datetime import date, datetime, time as clock, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'template/.claude/scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import beyin_v3_notes  # noqa: E402
import beyin_v3_sync  # noqa: E402
import beyin_v3_timed as timed  # noqa: E402
from v3_package_helpers import inherited_env, isolated_env  # noqa: E402

CLI = ROOT / 'scripts/beyin_v3.py'
TIMED_MODULE = ROOT / 'template/.claude/scripts/beyin_v3_timed.py'
CONFLICT = '--until-today cannot be combined with preference_until'
FLAG_ONLY = 'until_today is a command-line flag (--until-today)'
POSIX_TZ = unittest.skipUnless(hasattr(time, 'tzset'), 'POSIX TZ')
PLUS3 = '<+03>-3'

FIXED = [  # POSIX rules: the same result whatever tzdata version is installed
    ('<-05>5<-04>,M3.2.0/0,M11.1.0/1', '2027-03-13T12:00:00-05:00', '2027-03-14T01:00:00-04:00'),  # midnight gap
    ('<-05>5<-04>,M3.2.0/0,M11.1.0/1', '2027-11-06T12:00:00-04:00', '2027-11-07T00:00:00-04:00'),  # midnight twice
    ('<-05>5<-04>,M3.2.0/0,M11.1.0/0:30', '2027-11-06T12:00:00-04:00', '2027-11-07T00:00:00-04:00'),  # date goes back
    ('EET-2EEST,M3.5.0/0,M10.5.0/0', '2027-03-27T12:00:00+02:00', '2027-03-28T01:00:00+03:00'),
    ('EET-2EEST,M3.5.0/0,M10.5.0/0', '2027-10-30T12:00:00+03:00', '2027-10-31T00:00:00+02:00'),
    ('EST5EDT,M3.2.0,M11.1.0', '2027-03-14T00:30:00-05:00', '2027-03-15T00:00:00-04:00'),  # not 24 hours
    (PLUS3, '2026-12-13T23:59:59+03:00', '2026-12-14T00:00:00+03:00'),
    ('UTC0', '2026-12-13T10:00:00+00:00', '2026-12-14T00:00:00Z'),
    ('<+03>-3:00:30', '2026-12-13T20:59:29+00:00', '2026-12-13T20:59:30Z'),
]
NAMED = ['America/Havana', 'Asia/Beirut', 'America/New_York', 'Europe/Istanbul']

# Runs in a child process: loads the module by path, applies TZ, and reports facts about each answer
# that were measured with time.localtime and not with the code under test.
SNIPPET = r'''
import importlib.util, json, sys, time
from datetime import datetime
spec = importlib.util.spec_from_file_location('beyin_v3_timed', sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
time.tzset()
def day(ts):
    lt = time.localtime(ts)
    return [lt.tm_year, lt.tm_mon, lt.tm_mday]
out = []
for text in json.load(sys.stdin):
    now = datetime.fromisoformat(text)
    result = mod.next_local_day_start(now)
    moment = mod.parse_instant(result)
    row = {'now': text, 'result': result, 'valid': moment is not None}
    if moment is not None:
        ts = int(moment.timestamp())
        row.update(today=day(int(now.timestamp())), first=day(ts), before=day(ts - 1),
                   after_now=moment > now)
    out.append(row)
print(json.dumps(out))
'''


def run_zone(zone, nows):
    done = subprocess.run([sys.executable, '-I', '-c', SNIPPET, str(TIMED_MODULE)],
                          input=json.dumps(nows).encode('utf-8'), capture_output=True,
                          env=inherited_env(TZ=zone), timeout=300)
    if done.returncode:
        raise AssertionError(done.stderr.decode('utf-8', 'replace'))
    return json.loads(done.stdout.decode('utf-8'))


@contextmanager
def local_zone(zone):
    """Switch this process's local zone for a block and restore it (POSIX only)."""
    old = os.environ.get('TZ')
    os.environ['TZ'] = zone
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = old
        time.tzset()


def zone_nows(name):
    """UTC instants at three local times of every 2027 day on and around an offset change, and the 1st of each month."""
    zone = ZoneInfo(name)
    days = {date(2027, month, 1) for month in range(1, 13)}
    previous = None
    instant = datetime(2027, 1, 1, tzinfo=timezone.utc)
    while instant < datetime(2028, 1, 1, tzinfo=timezone.utc):
        offset = instant.astimezone(zone).utcoffset()
        if previous is not None and offset != previous:
            local = instant.astimezone(zone).date()
            days.update(local + timedelta(days=step) for step in (-1, 0, 1))
        previous = offset
        instant += timedelta(hours=1)
    nows = []
    for day in sorted(days):
        for moment in (clock(0, 30), clock(12), clock(23, 59, 30)):
            local = datetime.combine(day, moment, zone)
            nows.append(local.astimezone(timezone.utc).isoformat())
    return nows


class Vault(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v3-until-today-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir()
        self.state = self.root / 'runtime'
        self.engine = beyin_v3_sync.SyncEngine(self.vault, self.state)
        self.addCleanup(self.engine.store.close)

    def files(self):
        return sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob('*'))

    def note_metadata(self):
        note = (self.vault / 'notes/t.md').read_text(encoding='utf-8')
        metadata, _ = beyin_v3_sync.parse(note)
        return metadata

    def refuse(self, reason, *args, **kwargs):
        before = self.files()
        with self.assertRaises(ValueError) as caught:
            self.engine.note_create(*args, **kwargs)
        self.assertEqual(str(caught.exception), reason)
        self.assertFalse((self.vault / 'notes/t.md').exists())
        self.assertEqual(self.files(), before)  # no note, journal, backup or idempotency file

    def idempotency_record(self):
        paths = sorted((self.vault / '.beyin-note-write/idempotency').glob('*.json'))
        self.assertEqual(len(paths), 1, self.files())
        return json.loads(paths[0].read_text(encoding='utf-8'))


class NextLocalDayStartTest(unittest.TestCase):
    @POSIX_TZ
    def test_fixed_rules(self):
        for zone, now, expected in FIXED:
            with self.subTest(zone=zone, now=now):
                row = run_zone(zone, [now])[0]
                self.assertEqual(row['result'], expected)
                self.assertTrue(row['valid'])
                self.assertEqual(row['before'], row['today'])

    @POSIX_TZ
    def test_named_zones_first_instant(self):
        for name in NAMED:
            with self.subTest(zone=name):
                try:
                    nows = zone_nows(name)
                except ZoneInfoNotFoundError:
                    self.skipTest('missing tzdata: ' + name)
                rows = run_zone(name, nows)
                self.assertEqual(len(rows), len(nows))
                for row in rows:
                    with self.subTest(now=row['now']):
                        self.assertTrue(row['valid'], row['result'])
                        self.assertNotIn('-00:00', row['result'])
                        self.assertTrue(row['after_now'])
                        today = date(*row['today'])
                        self.assertEqual(date(*row['first']), today + timedelta(days=1))
                        self.assertEqual(date(*row['before']), today)

    def test_naive_now_is_refused(self):
        with self.assertRaises(ValueError):
            timed.next_local_day_start(datetime(2026, 12, 13, 10, 0))

    @POSIX_TZ
    def test_without_tm_gmtoff_the_offset_is_derived(self):
        """A platform whose struct_time has no tm_gmtoff gets the same answer."""
        real = time.localtime
        with local_zone(PLUS3):
            with mock.patch.object(timed.time, 'localtime', lambda ts: tuple(real(ts))):
                got = timed.next_local_day_start(datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(got, '2026-12-14T00:00:00+03:00')


class UntilTodayWriteTest(Vault):
    NOW = datetime(2026, 12, 13, 20, 59, tzinfo=timezone.utc)  # 23:59 at +03:00

    def create(self, meta=None, text='Koyu.', **kwargs):
        return self.engine.note_create('notes/t.md', text, dict({'kind': 'preference'}, **(meta or {})),
                                       **kwargs)

    @POSIX_TZ
    def test_writes_exact_instant_to_note_and_result(self):
        with local_zone(PLUS3):
            out = self.create(until_today=True, now=self.NOW)
        self.assertEqual(out['preference_until'], '2026-12-14T00:00:00+03:00')
        self.assertEqual(self.note_metadata()['preference_until'], out['preference_until'])
        self.assertIsNotNone(timed.parse_instant(out['preference_until']))

    def test_explicit_end_is_returned_and_replayed_without_flag(self):
        metadata = {'preference_until': '2099-01-01T00:00:00Z'}
        out = self.create(metadata, idempotency_key='k1')
        self.assertEqual(out['preference_until'], '2099-01-01T00:00:00Z')
        replay = self.create(metadata, idempotency_key='k1')
        self.assertTrue(replay['idempotent'])
        self.assertEqual(replay['preference_until'], out['preference_until'])
        plain = self.engine.note_create('notes/p.md', 'Düz.', {'kind': 'preference'})
        self.assertNotIn('preference_until', plain)

    def test_conflict_with_explicit_until_writes_nothing(self):
        self.refuse(CONFLICT, 'notes/t.md', 'Koyu.', {'kind': 'preference', 'preference_until': '2099-01-01T00:00:00Z'},
                    until_today=True)
        self.refuse(CONFLICT, 'notes/t.md', 'Koyu.', {'kind': 'preference', 'preference_until': 'bozuk'},
                    until_today=True, idempotency_key='k1')

    def test_early_check_sees_the_computed_instant(self):
        """The flag fills preference_until before the contract check, so a timed target link is valid."""
        self.engine.note_create('notes/tema.md', 'Açık.', {'kind': 'preference'})
        out = self.create({'preference_override': 'notes/tema.md'}, until_today=True, now=self.NOW)
        self.assertIsNotNone(timed.parse_instant(out['preference_until']))
        self.assertNotIn('preference_override', json.dumps(out))
        metadata = self.note_metadata()
        self.assertEqual(metadata['preference_until'], out['preference_until'])
        self.assertEqual(metadata['preference_override'], 'notes/tema.md')

    def test_flagged_bad_contracts_are_refused_before_any_write(self):
        cases = (
            ({'kind': 'note'}, timed.REASON_KIND),
            ({'kind': 'preference', 'preference_override': 'notes/t.md'}, timed.REASON_SELF),
            ({'kind': 'preference', 'preference_override': '../x.md'}, timed.REASON_OVERRIDE),
            ({'kind': 'preference', 'supersedes': ['k']}, timed.REASON_SUPERSEDES),
            ({'kind': 'preference', 'until_today': True}, FLAG_ONLY),
        )
        for meta, reason in cases:
            with self.subTest(meta=meta):
                (self.vault / 'notes/t.md').unlink(missing_ok=True)  # a wrongly accepted case must not mask the next
                self.refuse(reason, 'notes/t.md', 'Koyu.', dict(meta), until_today=True, now=self.NOW)

    def test_unflagged_requests_keep_their_contract(self):
        """Without the flag nothing is computed: an override without an expiry is still refused."""
        self.refuse(timed.REASON_OVERRIDE_UNTIMED, 'notes/t.md', 'Koyu.',
                    {'kind': 'preference', 'preference_override': 'notes/k.md'})
        self.refuse(timed.REASON_KIND, 'notes/t.md', 'Koyu.', {'kind': 'note', 'preference_until': '2099-01-01T00:00:00Z'})

    def test_unflagged_fingerprint_is_unchanged(self):
        meta = {'kind': 'preference'}
        self.engine.note_create('notes/t.md', 'Koyu.', dict(meta), idempotency_key='k1')
        saved = self.idempotency_record()
        legacy = beyin_v3_notes._request_digest({'operation': 'note-create', 'source': 'notes/t.md',
                                                 'text': 'Koyu.', 'metadata': meta})
        self.assertEqual(saved['request_sha256'], legacy)

    @POSIX_TZ
    def test_flagged_fingerprint_binds_the_intent_not_the_instant(self):
        meta = {'kind': 'preference'}
        with local_zone(PLUS3):
            self.engine.note_create('notes/t.md', 'Koyu.', dict(meta), idempotency_key='k1',
                                    until_today=True, now=self.NOW)
        saved = self.idempotency_record()
        expected = beyin_v3_notes._request_digest({'operation': 'note-create', 'source': 'notes/t.md',
                                                   'text': 'Koyu.', 'metadata': meta, 'until_today': True})
        self.assertEqual(saved['request_sha256'], expected)
        self.assertIn('preference_until', saved)  # the journal keeps the written value

    @POSIX_TZ
    def test_retry_returns_saved_instant_after_midnight(self):
        with local_zone(PLUS3):
            out1 = self.engine.note_create('notes/t.md', 'Koyu.', {'kind': 'preference'}, idempotency_key='k1',
                                           until_today=True, now=self.NOW)
            out2 = self.engine.note_create('notes/t.md', 'Koyu.', {'kind': 'preference'}, idempotency_key='k1',
                                           until_today=True, now=datetime(2026, 12, 14, 22, 0, tzinfo=timezone.utc))
            fresh = timed.next_local_day_start(datetime(2026, 12, 14, 22, 0, tzinfo=timezone.utc))
        self.assertEqual(out1['preference_until'], '2026-12-14T00:00:00+03:00')
        self.assertEqual(out2['preference_until'], out1['preference_until'])
        self.assertNotEqual(fresh, out1['preference_until'])  # a recomputation would have moved the end
        self.assertTrue(out2['idempotent'])
        mismatch = 'idempotency_key already used for a different request'
        with self.assertRaisesRegex(ValueError, mismatch):  # the intent changed
            self.engine.note_create('notes/t.md', 'Koyu.', {'kind': 'preference', 'preference_until': out1['preference_until']},
                                    idempotency_key='k1')
        with self.assertRaisesRegex(ValueError, mismatch):  # the content changed
            self.engine.note_create('notes/t.md', 'Açık.', {'kind': 'preference'}, idempotency_key='k1',
                                    until_today=True)
        self.assertEqual(beyin_v3_notes._bytes(self.vault / 'notes/t.md').count(b'preference_until'), 1)

    @POSIX_TZ
    def test_interrupted_write_replays_the_pending_instant(self):
        """The pending journal holds the value, so a retry after an interrupted seal answers the same."""
        with local_zone(PLUS3):
            with mock.patch.object(beyin_v3_notes, '_seal_idempotency', side_effect=OSError('interrupted')):
                with self.assertRaisesRegex(OSError, 'interrupted'):
                    self.create(idempotency_key='k2', until_today=True, now=self.NOW)
            note = self.vault / 'notes/t.md'
            written = note.read_bytes()
            prior = self.idempotency_record()
            self.assertEqual(prior['state'], 'pending')
            self.assertEqual(prior['preference_until'], '2026-12-14T00:00:00+03:00')
            out2 = self.engine.note_create('notes/t.md', 'Koyu.', {'kind': 'preference'}, idempotency_key='k2',
                                           until_today=True, now=datetime(2026, 12, 15, 22, 0, tzinfo=timezone.utc))
        self.assertEqual(out2['preference_until'], prior['preference_until'])
        self.assertTrue(out2['idempotent'])
        self.assertEqual(note.read_bytes(), written)
        self.assertEqual(self.idempotency_record()['state'], 'committed')

    @POSIX_TZ
    def test_retry_without_the_note_recomputes_when_nothing_was_written(self):
        with local_zone(PLUS3):
            with mock.patch.object(self.engine, '_intent', side_effect=OSError('interrupted')):
                with self.assertRaisesRegex(OSError, 'interrupted'):
                    self.create(idempotency_key='k2', until_today=True, now=self.NOW)
            self.assertFalse((self.vault / 'notes/t.md').exists())
            self.assertEqual(self.idempotency_record()['state'], 'pending')
            result = self.create(idempotency_key='k2', until_today=True,
                                 now=datetime(2026, 12, 14, 12, tzinfo=timezone.utc))
        self.assertEqual(result['preference_until'], '2026-12-15T00:00:00+03:00')
        self.assertNotIn('idempotent', result)


@POSIX_TZ
class UntilTodayCliTest(Vault):
    def setUp(self):
        super().setUp()
        self.env = inherited_env(**isolated_env(self.root / 'home'), BEYIN_UPDATES_OFF='1', TZ=PLUS3)
        self.request = self.root / 'request.json'

    def run_cli(self, payload, *flags):
        self.request.write_text(json.dumps(payload), encoding='utf-8')
        return subprocess.run([sys.executable, str(CLI), '--vault', str(self.vault), '--state', str(self.state),
                               '--json', 'note-create', '--file', str(self.request), *flags],
                              capture_output=True, env=self.env, timeout=120)

    def payload(self, **extra):
        return dict({'source': 'notes/t.md', 'text': 'Koyu tema.', 'metadata': {'kind': 'preference'}}, **extra)

    def refused(self, result, message=None):
        self.assertEqual(result.returncode, 1, result.stderr.decode('utf-8', 'replace'))
        self.assertEqual(result.stdout.strip(), b'')
        if message is not None:
            self.assertEqual(json.loads(result.stderr.decode('utf-8').strip())['message'], message)
        self.assertFalse((self.vault / 'notes/t.md').exists())

    def test_cli_until_today_writes_exact_instant(self):
        before = datetime.now(timezone.utc)
        result = self.run_cli(self.payload(), '--until-today')
        after = datetime.now(timezone.utc)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        out = json.loads(result.stdout.decode('utf-8'))
        written = self.note_metadata()['preference_until']
        self.assertTrue(written.endswith('T00:00:00+03:00'), written)
        self.assertEqual(out['preference_until'], written)
        moment = timed.parse_instant(written)
        self.assertIsNotNone(moment)
        self.assertTrue(before < moment <= after + timedelta(hours=24))

    def test_cli_without_flag_is_unchanged(self):
        result = self.run_cli(self.payload())
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        self.assertNotIn('preference_until', json.loads(result.stdout.decode('utf-8')))
        self.assertNotIn('preference_until', self.note_metadata())

    def test_until_today_conflicts_with_explicit_until(self):
        payload = self.payload(metadata={'kind': 'preference', 'preference_until': '2099-01-01T00:00:00Z'})
        self.refused(self.run_cli(payload, '--until-today'), CONFLICT)

    def test_until_today_json_field_is_refused(self):
        self.refused(self.run_cli(self.payload(until_today=True)), FLAG_ONLY)
        self.refused(self.run_cli(self.payload(until_today=False)), FLAG_ONLY)
        self.refused(self.run_cli(self.payload(until_today=True), '--until-today'), FLAG_ONLY)

    def test_until_today_in_metadata_is_refused(self):
        self.refused(self.run_cli(self.payload(metadata={'kind': 'preference', 'until_today': True}), '--until-today'),
                     FLAG_ONLY)

    def test_cli_retry_keeps_the_saved_instant(self):
        first = self.run_cli(self.payload(), '--until-today', '--idempotency-key', 'k1')
        again = self.run_cli(self.payload(), '--until-today', '--idempotency-key', 'k1')
        self.assertEqual(first.returncode, 0, first.stderr.decode('utf-8', 'replace'))
        self.assertEqual(again.returncode, 0, again.stderr.decode('utf-8', 'replace'))
        one, two = (json.loads(done.stdout.decode('utf-8')) for done in (first, again))
        self.assertEqual(two['preference_until'], one['preference_until'])
        self.assertTrue(two['idempotent'])


if __name__ == '__main__':
    unittest.main()
