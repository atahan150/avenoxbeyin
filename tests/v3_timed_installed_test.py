"""Offline end-to-end checks through the installed V3 entry point."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest

from v3_package_helpers import inherited_env, install, isolated_env, run_python, snapshot


QUERY = 'calibration bucket color'
PERMANENT = 'notes/permanent.md'
TIMED = 'notes/temporary.md'
TODAY = 'notes/today.md'
INVALID = 'notes/invalid-timed.md'
BAD_UNTIL = '2099-01-01'
REASON = 'preference_until must be an exact timestamp with Z or +HH:MM/-HH:MM'


class InstalledTimedPreferenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='v3-timed-installed-')
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.vault, self.state = root / 'vault', root / 'state'
        self.vault.mkdir()
        self.env = isolated_env(root / 'home')
        self.env.update(BEYIN_UPDATES_OFF='1', TZ='UTC0')
        result = install(self.vault, self.state, self.env)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))

    def cli(self, *args, payload=None):
        result = run_python(self.vault / 'beyin.py', ['--json', *args], self.vault, self.env, payload)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        return json.loads(result.stdout)

    def create_preference(self, source, body, *flags, **metadata):
        return self.cli('note-create', *flags, payload={
            'source': source, 'text': body, 'metadata': dict(metadata, kind='preference'),
        })

    def context(self, *flags):
        result = self.cli('context', *flags, QUERY)
        self.assertNotIn('preference_override', json.dumps(result))
        return result

    def test_installed_commands_end_to_end(self):
        before = datetime.now(timezone.utc)
        today = self.create_preference(TODAY, 'Workshop reminder volume today.',
                                       '--until-today', '--idempotency-key', 'volume-today')
        after = datetime.now(timezone.utc)
        instant = today['preference_until']
        # POSIX honors TZ in the child. Windows uses the system's local zone.
        if hasattr(time, 'tzset'):
            self.assertIn(instant, {f'{(moment + timedelta(days=1)).date()}T00:00:00Z'
                                    for moment in (before, after)})
        else:
            self.assertGreater(datetime.fromisoformat(instant), before)
            self.assertLessEqual(datetime.fromisoformat(instant), after + timedelta(hours=50))
        today_frontmatter = (self.vault / TODAY).read_text(encoding='utf-8').split('---', 2)[1]
        self.assertEqual(json.loads(today_frontmatter)['preference_until'], instant)
        retry = self.create_preference(TODAY, 'Workshop reminder volume today.',
                                       '--until-today', '--idempotency-key', 'volume-today')
        self.assertTrue(retry['idempotent'])
        self.assertEqual(retry['preference_until'], instant)

        legacy = '2001-01-01T00:00:00Z'
        self.create_preference(PERMANENT, f'{QUERY}: blue.', expires_at=legacy)
        legacy_metadata = json.loads((self.vault / PERMANENT).read_text(encoding='utf-8').split('---', 2)[1])
        self.assertEqual(legacy_metadata['expires_at'], legacy)
        self.assertNotIn('preference_until', legacy_metadata)

        lifetime = 5
        deadline = datetime.now(timezone.utc) + timedelta(seconds=lifetime)
        wake_at = time.monotonic() + lifetime + 0.05
        until = deadline.isoformat(timespec='microseconds').replace('+00:00', 'Z')
        self.create_preference(TIMED, f'{QUERY}: green.',
                               preference_until=until, preference_override=PERMANENT)
        note_hashes = snapshot(self.vault / 'notes')
        index = self.state / 'memory.sqlite3'
        indexed_bytes = index.read_bytes()
        active = self.context('--no-sync')
        self.assertEqual({record['source'] for record in active['records']}, {TIMED})
        self.assertEqual(active['records'][0]['preference_until'], until)
        self.assertEqual(active['records'][0]['preference_scope'], 'global')

        time.sleep(max(0, wake_at - time.monotonic()))
        expired = self.context('--no-sync')
        self.assertEqual(expired['source_sync']['reason'], 'explicit_no_sync')
        self.assertEqual({record['source'] for record in expired['records']}, {PERMANENT})
        self.assertEqual(index.read_bytes(), indexed_bytes)
        self.assertEqual(snapshot(self.vault / 'notes'), note_hashes)

        (self.vault / INVALID).write_text(
            f'---\nkind: preference\npreference_until: {BAD_UNTIL}\n---\n{QUERY}: red.\n', encoding='utf-8')
        # Context includes sync warnings when a separate actionable warning degrades the sync.
        (self.vault / 'notes/invalid-frontmatter.md').write_text(
            '---\na: |\n  Unsupported multiline scalar.\n---\nSynthetic note.\n', encoding='utf-8')
        note_hashes = snapshot(self.vault / 'notes')
        sync = self.cli('sync')
        warnings = [warning for warning in sync['warnings'] if warning.get('kind') == 'timed_preference']
        self.assertEqual(warnings, [{'kind': 'timed_preference', 'source': INVALID, 'reason': REASON}])
        agent = self.context()
        self.assertEqual({record['source'] for record in agent['records']}, {PERMANENT})
        agent_warnings = [warning for warning in agent['source_sync']['warnings']
                          if warning.get('kind') == 'timed_preference']
        self.assertEqual(agent_warnings, [{'kind': 'timed_preference', 'count': 1}])
        for hidden in (INVALID, BAD_UNTIL, REASON):
            self.assertNotIn(hidden, json.dumps(agent))
        doctor = self.cli('doctor')
        self.assertEqual(doctor['timed_preferences']['invalid_count'], 1)
        self.assertEqual(doctor['timed_preferences']['invalid'], [{'source': INVALID, 'reason': REASON}])
        self.assertEqual(snapshot(self.vault / 'notes'), note_hashes)

    def test_installed_human_diagnostics(self):
        path = self.vault / INVALID
        path.parent.mkdir(exist_ok=True)
        path.write_text(f'---\nkind: preference\npreference_until: {BAD_UNTIL}\n---\n{QUERY}.\n', encoding='utf-8')
        original = snapshot(self.vault)
        for command in ('sync', 'doctor'):
            with self.subTest(command=command):
                result = run_python(self.vault / 'beyin.py', ['--human', command], self.vault,
                                    inherited_env(**self.env))
                self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
                text = result.stdout.decode('utf-8')
                self.assertIn(INVALID, text)
                self.assertIn('bitiş zamanı geçersiz', text)
                self.assertNotIn(BAD_UNTIL, text)
        self.assertEqual(snapshot(self.vault), original)
