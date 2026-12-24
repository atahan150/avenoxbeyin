"""Offline checks for owner diagnostics and count-only agent warnings."""
from datetime import datetime, timezone
import json

from v3_doctor_unreadable_notes_test import load_entry
from v3_package_helpers import ROOT, inherited_env, isolated_env, run_python
from v3_timed_write_test import Vault

import beyin_v3 as runtime
import beyin_v3_recap as recap
import beyin_v3_timed as timed
from beyin_v3_projections import is_actionable_sync_warning
from beyin_v3_sync import SyncEngine


CLI = ROOT / 'scripts/beyin_v3.py'
HOOK = ROOT / 'template/.claude/scripts/beyin_v3_hook.py'
NOW = datetime(2026, 12, 13, 21, tzinfo=timezone.utc)
BAD_SOURCE = 'p/bad.md'
# A real date without a time, distinct from the current date in the session header.
BAD_UNTIL = '2000-02-29'
VALID_UNTIL = '2026-12-14T01:00:00+03:00'
INVALID = {'source': BAD_SOURCE, 'reason': timed.REASON_UNTIL}
WARNING = dict(INVALID, kind='timed_preference')


class TimedWarningsTest(Vault):
    def setUp(self):
        super().setUp()
        self.reader = SyncEngine.reader(self.store)
        self.env = inherited_env(**isolated_env(self.root / 'home'), BEYIN_UPDATES_OFF='1')

    def write(self, source, content):
        path = self.vault / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        return path

    def write_bad(self, source=BAD_SOURCE, extra=''):
        return self.write(source, '---\nkind: preference\n'
                          f'preference_until: {BAD_UNTIL}\n{extra}---\nMarti tema.\n')

    def run_json(self, script, *args, payload=None):
        done = run_python(script, ['--vault', self.vault, '--state', self.state, *args],
                          ROOT, self.env, payload=payload)
        self.assertEqual(done.returncode, 0, done.stderr.decode('utf-8', errors='replace'))
        return json.loads(done.stdout)

    def doctor(self):
        return self.run_json(CLI, '--json', 'doctor')

    def assert_timed_warnings(self, result, expected):
        warnings = [w for w in result['warnings'] if w.get('kind') == 'timed_preference']
        self.assertEqual(warnings, expected)

    def test_unquoted_date_note_is_dropped_from_retrieval_and_warned(self):
        path = self.write_bad()
        original = path.read_bytes()
        result = self.engine.sync()
        self.assert_timed_warnings(result, [WARNING])
        self.assertIn(BAD_SOURCE, {r['source'] for r in self.store._records()})
        self.assertNotIn(BAD_SOURCE, self.engine.unreadable_sources)
        self.assertEqual(self.store.retrieve('Marti tema', now=NOW)['records'], [])
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(path.read_bytes(), original)

    def test_timed_warning_is_informational_everywhere(self):
        self.write_bad()
        self.run_json(HOOK, '--harness', 'claude', '--drain-queue')
        health = json.loads((self.state / 'hook-health.json').read_text(encoding='utf-8'))
        sync = health['sync']
        self.assertEqual(sync['status'], 'succeeded')
        self.assert_timed_warnings(sync, [WARNING])
        self.assertEqual(sum(is_actionable_sync_warning(w) for w in sync['warnings']), 0)
        self.assertIsNone(recap._classify_warning_kind(WARNING))

        opening = self.run_json(HOOK, '--harness', 'claude', payload={
            'hook_event_name': 'SessionStart', 'session_id': 'synthetic-timed-start',
        })['hookSpecificOutput']['additionalContext']
        for forbidden in ('needs attention', BAD_SOURCE, BAD_UNTIL, timed.REASON_UNTIL):
            self.assertNotIn(forbidden, opening)

        with self.store._connect() as db:
            summary = recap.collect_daily_summary(self.vault, self.state, self.store, db, {},
                                                  sync, lambda source: True)
        self.assertEqual(summary['unreadable_notes'], [])
        self.assertFalse(summary['partial'])

        entry = load_entry()
        doctor = self.doctor()
        self.assertEqual(doctor['sync_warnings']['count'], 0)
        self.assertEqual(doctor['timed_preferences']['invalid_count'], 1)
        self.assertEqual(doctor['hook-health.json']['sync']['warnings'],
                         [{'kind': 'timed_preference', 'count': 1}])
        self.assertEqual(entry.unreadable_notes_lines(doctor), [])
        self.assertEqual(entry.unreadable_notes_lines({'hook-health.json': health}), [])

    def test_warning_survives_unchanged_second_and_third_sync(self):
        self.write_bad()
        for attempt in range(1, 4):
            with self.subTest(attempt=attempt):
                result = self.engine.sync()
                self.assert_timed_warnings(result, [WARNING])
                self.assertEqual(result['status'], 'succeeded')
                with self.store._connect() as db:
                    signatures = db.execute('SELECT source FROM source_signatures WHERE source = ?',
                                            (BAD_SOURCE,)).fetchall()
                self.assertEqual(signatures, [])

    def test_agent_view_is_count_only(self):
        self.write_bad()
        result = self.engine.sync()
        count_only = {'kind': 'timed_preference', 'count': 1}
        kept, withheld = runtime.agent_sync_warnings(result['warnings'])
        self.assertEqual((kept, withheld), ([count_only], 0))
        created = self.engine.note_create('notes/agent.md', 'Sentetik konu.', {'kind': 'note'})
        self.assertEqual(created['source_sync']['warnings'], [count_only])
        self.assertEqual(created['warnings'], [count_only])
        for payload in (kept, created):
            for forbidden in (BAD_SOURCE, BAD_UNTIL, timed.REASON_UNTIL):
                self.assertNotIn(forbidden, json.dumps(payload))

    def test_owner_human_warnings_are_bounded_and_informational(self):
        entry = load_entry()
        for i in range(21):
            self.write_bad(f'p/bad-{i:02}.md')
        sync = self.engine.sync()
        doctor = self.doctor()
        for command, result in (('sync', sync), ('doctor', doctor)):
            with self.subTest(command=command):
                message = entry.human_result(result, command)
                self.assertEqual(message.count('p/bad-'), 3)
                self.assertIn('+18', message)
                self.assertIn('bitiş zamanı geçersiz', message)
                self.assertNotIn(BAD_UNTIL, message)
        self.assertEqual(sync['status'], 'succeeded')
        self.assertEqual(doctor['sync_status'], 'succeeded')
        self.assertEqual(entry.doctor_attention_count(doctor),
                         entry.doctor_attention_count(dict(doctor, timed_preferences={})))

    def test_human_warnings_do_not_echo_unknown_reasons_or_control_characters(self):
        entry = load_entry()
        item = dict(WARNING, source='p/bad\n\x1b\u202e' + 'x' * 250, reason='raw-input')
        for command, result in (('sync', {'warnings': [item]}),
                                ('doctor', {'timed_preferences': {'invalid_count': 1, 'invalid': [item]}})):
            with self.subTest(command=command):
                message = entry.human_result(result, command)
                self.assertIn('p/bad', message)
                for hidden in ('raw-input', 'p/bad\n', '\x1b', '\u202e', 'x' * 161):
                    self.assertNotIn(hidden, message)
        unavailable = {'status': 'unavailable', 'error': 'raw-input'}
        message = entry.human_result({'timed_preferences': unavailable}, 'doctor')
        self.assertIn('Süreli tercihler denetlenemedi', message)
        self.assertNotIn('raw-input', message)

    def test_timed_counts_coalesce_without_inflating_privacy_frontmatter_count(self):
        self.write_bad()
        self.write_bad('p/private.md', 'private: true\n')
        result = self.engine.sync()
        self.assert_timed_warnings(result, [WARNING, dict(WARNING, source='p/private.md')])
        self.assertEqual(runtime.agent_sync_warnings(result['warnings']),
                         ([{'kind': 'timed_preference', 'count': 2}], 1))
        counted, _ = runtime.agent_sync_warnings(result['warnings'])
        self.assertEqual(runtime.agent_sync_warnings(counted), (counted, 0))

    def test_doctor_lists_from_index_at_call_time(self):
        empty = {'invalid_count': 0, 'invalid': [], 'truncated': False}
        self.engine.sync()
        baseline = self.doctor()
        path = self.write_bad()
        self.assertEqual(self.reader.timed_health(), empty)
        self.engine.sync()
        expected = {'invalid_count': 1, 'invalid': [INVALID], 'truncated': False}
        self.assertEqual(self.reader.timed_health(), expected)

        path.write_text(path.read_text(encoding='utf-8').replace(BAD_UNTIL, VALID_UNTIL),
                        encoding='utf-8')
        doctor = self.doctor()
        self.assertEqual(doctor['timed_preferences'], expected)
        self.assertEqual(doctor['status'], baseline['status'])
        self.assertEqual(doctor['sync_status'], 'succeeded')
        self.assertNotIn(BAD_UNTIL, json.dumps(doctor['timed_preferences']))
        self.assert_timed_warnings(self.engine.sync(), [])
        self.assertEqual(self.reader.timed_health(), empty)

    def test_doctor_health_limits_rows_and_keeps_total(self):
        sources = [f'p/bad-{i:02}.md' for i in range(21)]
        for source in sources:
            self.write_bad(source)
        self.engine.sync()
        health = self.reader.timed_health()
        self.assertEqual(health['invalid_count'], 21)
        self.assertTrue(health['truncated'])
        self.assertEqual(len(health['invalid']), 20)
        self.assertTrue({row['source'] for row in health['invalid']} <= set(sources))
        self.assertEqual(len({row['source'] for row in health['invalid']}), 20)
        self.assertEqual({row['reason'] for row in health['invalid']}, {timed.REASON_UNTIL})

    def test_hand_supersedes_on_valid_timed_note_keeps_note_readable(self):
        self.write('p/old.md', '---\nid: old\nkind: preference\n---\nMarti tema mavi.\n')
        self.write('p/timed.md', '---\nid: temp\nkind: preference\n'
                   f'preference_until: {VALID_UNTIL}\nsupersedes: [p/old.md]\n---\nMarti tema koyu.\n')
        result = self.engine.sync()
        self.assert_timed_warnings(result, [])
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(result['supersedes_issues'], [
            {'id': 'temp', 'source': 'p/timed.md', 'value': 'p/old.md', 'reason': timed.REASON_SUPERSEDES},
        ])
        self.assertIn('süreli tercih başka bir notu emekli edemez', load_entry().human_result(result, 'sync'))
        self.assertEqual(self.reader.timed_health(), {'invalid_count': 0, 'invalid': [], 'truncated': False})
        self.assertEqual({r['id'] for r in self.store.retrieve('Marti tema', now=NOW)['records']},
                         {'old', 'temp'})
