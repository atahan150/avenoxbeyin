"""Yalnız kurulu geçici paket, özgün teslim sınırı ve ağsız sahte bekçi."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import wraps
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import select
import subprocess
import sys
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from extras.bekci import turns
from tests.v3_bekci_1_test import CASES, sample, wire
from tests.v3_package_helpers import inherited_env


def isolated(test):
    """Kurulu modüller ve süreç ortamı başka sınamalara taşınmasın."""
    @wraps(test)
    def run(self):
        from extras.bekci import controller, writer
        if __name__ != '__main__':
            code = ("import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
                    "runpy.run_module('tests.v3_bekci_4_test', run_name='__main__', alter_sys=True)")
            env = inherited_env(PATH='/usr/bin:/bin')
            subprocess.run([sys.executable, '-I', '-B', '-c', code, Path(__file__).resolve().parents[1],
                            'ControllerTest.' + test.__name__], check=True,
                           env={'PATH': env['PATH']}, timeout=110)
            return
        with turns.Trial() as trial, chdir(trial.cwd), private_pair() as (channel, self.peer):
            self.trial = trial
            os.environ.update(HOME=str(trial.profile), TMPDIR=str(trial.profile))
            sys.path.insert(0, str(trial.scripts))
            writer.install(trial)
            self.session = turns.TrialSession(trial, channel)
            self.session.open(('codex', str(uuid4()), str(trial.cwd), 'startup'))
            self.now = datetime.now(timezone.utc)
            self.session.ctx = replace(self.session.ctx, now=lambda: self.now)
            self.tick = 100
            self.calls = []
            self.entered, self.release = Event(), Event()
            self.release.set()
            self.response = None
            self.ctrl = controller.Controller(self.session, self.review, clock=lambda: self.tick)
            self.rule = trial.project / 'Kurallar.md'
            try:
                test(self)
            finally:
                self.release.set()
                self.session.close('lost')
                self.ctrl.shutdown()
    return run


@contextmanager
def private_pair():
    left, right = turns._pair()
    with left, right:
        left.settimeout(3)
        right.settimeout(3)
        yield left, right


@contextmanager
def held_elsewhere(trial):
    code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import beyin_v3_notes as notes
with notes.vault_locked(Path(sys.argv[2])):
    print('+', flush=True)
    sys.stdin.read(1)
"""
    env = inherited_env(PATH='/usr/bin:/bin', HOME=str(trial.profile))
    with subprocess.Popen([sys.executable, '-I', '-B', '-c', code, trial.scripts, trial.vault],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env={k: env[k] for k in ('PATH', 'HOME')}) as proc:
        try:
            assert select.select([proc.stdout], [], [], 8)[0] and proc.stdout.readline() == b'+\n'
            waiting, flock = Event(), fcntl.flock

            def observe(*args):
                try:
                    return flock(*args)
                except BlockingIOError:
                    waiting.set()
                    raise

            with patch.object(fcntl, 'flock', observe):
                yield waiting
        finally:
            proc.stdin.close()
            if proc.wait(timeout=5):
                raise AssertionError


class ControllerTest(unittest.TestCase):
    def review(self, view, deadline):
        self.calls.append((view.copy(), deadline))
        self.entered.set()
        if not self.release.wait(12):
            raise TimeoutError
        if isinstance(self.response, Exception):
            raise self.response
        if self.response is not None:
            return self.response
        if view['class'] == 'suggestion':
            return wire(decision='suggest', reason='lesson')
        return wire(decision='allow', reason='matched')

    def begin(self):
        self.turn = self.session.sequence + 1
        self.session.begin(self.turn)
        self.session.attest(self.turn, 'checked')

    def send(self, i=1, delivery=None, **changes):
        obj = dict(sample(i), **changes)
        raw = turns._canonical(obj)
        turns._send(self.peer, self.session.identity, self.turn, sha256(raw).hexdigest(), CASES[i][4])
        result = self.ctrl.submit(self.turn, delivery, raw)
        self.assertEqual(turns._receive(self.peer)[0], 'check')
        return result

    def complete(self, i=1):
        self.begin()
        self.send(i)
        result, = self.ctrl.finish_turn(self.turn)
        return result

    def test_two_receivers_bound_channel_and_reverse_inheritance(self):
        ids = [str(uuid4()), str(uuid4())]
        pairs = []
        for i, (entry, project) in enumerate((('local', 'A'), ('bridge', 'B'))):
            with patch.dict(os.environ, inherited_env(CODEX_THREAD_ID=ids[1-i],
                                                       CODEX_SESSION_ID=ids[1-i]), clear=True):
                events = []
                r = self.enterContext(turns.Receiver('codex', events.pop, entry=entry, project=project,
                                                     reviewer='fake'))
                events.append((None, dict(hook_event_name='SessionStart', source='startup',
                                          session_id=ids[i], cwd=str(r.cwd))))
                r.open()
                vault = r.cwd.parent if i == 0 else r.cwd.parent / 'vault'
                pairs.append((r, vault, project))
        self.assertNotEqual(pairs[0][0].process.pid, pairs[1][0].process.pid)
        for seq, case in enumerate((1, 3), 1):
            pending = []
            for r, vault, project in pairs:
                submit = r.deliver(seq, CASES[case][2])
                self.assertEqual(submit(b'{}')['reason'], 'invalid_request')
                self.assertEqual(submit(wire(**dict(sample(case), text='Başka konu')))['status'], 'skipped')
                receipt = submit(wire(**sample(case)))
                key = receipt['request_id']
                self.assertEqual(UUID(key).version, 7)
                self.assertEqual(submit(wire(**sample(case)))['request_id'], key)
                self.assertIn(submit.result(key)['status'], ('pending', 'written'))
                pending.append((r, submit))
            for r, submit in pending:
                result, = r.finish_turn()
                self.assertEqual(result['status'], 'written')
                self.assertIsNone(submit(wire(**sample(case))))
            for r, vault, project in pairs:
                self.assertIn(CASES[1][3], (vault / project / 'Kurallar.md').read_text())
                self.assertFalse((vault / ('B' if project == 'A' else 'A') / 'Kurallar.md').exists())
                if case == 3:
                    self.assertEqual(len(list((vault / 'notes').glob('bilgi-*.md'))), 1)

    @isolated
    def test_six_classes_exact_view_audit_and_approval(self):
        import beyin_v3_suggestions as pool
        for i, case in enumerate(CASES):
            result = self.complete(i)
            self.assertEqual(result['status'], 'suggested' if i == 5 else 'written', (i, result))
            self.assertEqual(self.calls[-1], (dict(sample(i), basis=case[4]), 160))
        self.assertEqual(self.complete()['status'], 'unchanged')
        self.assertEqual(self.calls[0][0].keys(), {'class', 'scope', 'text', 'rationale', 'basis'})
        self.assertEqual(self.rule.read_text().count(CASES[1][3]), 1)
        records = [json.loads(row) for row in self.ctrl.audit.path.read_text().splitlines()]
        self.assertTrue(records)
        for row in records:
            self.assertEqual(set(row), {'request_id', 'status', 'reason', 'written'})
            self.assertEqual(UUID(row['request_id']).version, 7)
        self.assertEqual(self.ctrl.audit.path.stat().st_mode & 0o777, 0o600)
        ctx = self.session.ctx
        def grant():
            (_, shown, actions), = pool.review_views(ctx)
            self.assertIn('onayla', actions)
            return dict(shown, live_session=lambda: None)
        old = grant()
        pool.suggestion_action(ctx, 'duzenle', old, {'text': 'Gecikmeyi iki kez ölç'})
        self.assertFalse(list(ctx.vault.rglob('oneriden-*.md')))
        with self.assertRaises(pool.ApprovalRefused):
            pool.suggestion_action(ctx, 'onayla', old, {})
        new = grant()
        self.assertEqual(pool.suggestion_action(ctx, 'onayla', new, {})['status'], 'written')
        with self.assertRaises(pool.ApprovalRefused):
            pool.suggestion_action(ctx, 'onayla', new, {})
        note, = ctx.vault.rglob('oneriden-*.md')
        self.assertIn('Gecikmeyi iki kez ölç', note.read_text())

    @isolated
    def test_repeated_pending_rejected_failed_and_changed(self):
        for response, reason in ((wire(decision='reject', reason='transient'), 'transient'),
                                 (OSError(), 'internal_error'), (b'{}', 'internal_error')):
            self.response = response
            self.begin()
            self.release.clear()
            self.entered.clear()
            n = len(self.calls)
            receipt = self.send()
            self.assertTrue(self.entered.wait(3))
            key = receipt['request_id']
            self.assertEqual(self.send(delivery=key), receipt)
            self.assertEqual(self.send(delivery=key, rationale='Başka dayanak')['reason'], 'conflict')
            self.release.set()
            for _ in range(300):
                done = self.ctrl.result(self.turn, key)
                if done['status'] != 'pending':
                    break
                time.sleep(.01)
            self.assertEqual(done['reason'], reason)
            self.assertEqual(self.send(delivery=key), done)
            self.assertEqual(self.ctrl.finish_turn(self.turn), [done])
            self.assertEqual(len(self.calls), n + 1)
        self.assertFalse(self.rule.exists())

    @isolated
    def test_invalid_prepared_document_pool_and_identity(self):
        import beyin_v3_selection_content as content
        import beyin_v3_selection as policy
        for name, i in (('rule_change', 1), ('today_change', 0), ('knowledge_change', 3)):
            original = getattr(content, name)
            with patch.object(content, name, side_effect=lambda *a, **k: dict(original(*a, **k), final=b'')):
                self.assertIn(self.complete(i)['status'], ('error', 'skipped'))
        with patch.object(content, 'normalize', return_value=''):
            self.assertIn(self.complete(5)['status'], ('error', 'skipped'))
        import beyin_v3_selection_work as work
        with patch.object(work, 'work_changes', return_value=({'reason': 'conflict'},)):
            self.assertEqual(self.complete(4)['reason'], 'conflict')
        self.assertEqual(self.calls, [])
        self.assertFalse(self.rule.exists())
        self.assertFalse(self.ctrl.audit.path.exists())
        self.assertFalse(list(self.trial.vault.rglob('tercih-*.md')))
        self.assertFalse(list(self.trial.vault.rglob('bilgi-*.md')))
        self.assertEqual(policy.dispatch(self.session.ctx, {'op': 'suggest'})['status'], 'error')
        self.begin()
        with patch.dict(os.environ, CODEX_SESSION_ID='foreign'):
            self.assertEqual(self.send()['reason'], 'session_unverified')
        self.assertEqual(self.calls, [])

    @isolated
    def test_cross_process_lock_retarget_cancel_turn_deadline_and_pool(self):
        import beyin_v3_suggestions as pool
        self.rule.write_text('- Önceki madde\n')
        for case in (1, 5):
            for action in (('rename',) if case == 1 else ()) + ('deadline', 'cancel', 'turn'):
                with self.subTest(case=case, action=action):
                    self.begin()
                    self.release.clear()
                    self.entered.clear()
                    receipt = self.send(case)
                    self.assertTrue(self.entered.wait(3))
                    old = self.turn
                    with held_elsewhere(self.trial) as waiting:
                        self.release.set()
                        self.assertTrue(waiting.wait(4))
                        if action == 'rename':
                            self.rule.rename(self.rule.with_name('rules.md'))
                        elif action == 'deadline':
                            self.tick += 60
                        elif action == 'cancel':
                            self.ctrl.cancel(old)
                        else:
                            self.session.begin(old + 1)
                            self.session.attest(old + 1, 'checked')
                    self.ctrl.join(5)
                    result = self.ctrl.result(old, receipt['request_id'])
                    self.assertIn(result['status'], ('skipped', 'error'))
                    if action == 'rename':
                        self.assertEqual(result['reason'], 'conflict')
                        self.assertFalse(self.rule.exists())
                        self.rule.with_name('rules.md').rename(self.rule)
                    self.assertEqual(self.rule.read_text(), '- Önceki madde\n')
                    self.assertEqual(pool.rows(self.session.ctx), [])

    @isolated
    def test_last_replace_and_suggestion_commit_checks(self):
        import beyin_v3_selection_publish as publication
        import beyin_v3_suggestions as pool
        verify = publication._verify_replace
        def late(*args):
            result = verify(*args)
            self.tick += 60
            return result
        with patch.object(publication, '_verify_replace', late):
            self.assertEqual(self.complete()['reason'], 'internal_error')
        self.assertFalse(self.rule.exists())
        self.assertEqual(self.complete(5)['status'], 'suggested')
        before = pool.rows(self.session.ctx)
        save = pool._save_lesson
        def revoke(*args):
            result = save(*args)
            self.ctrl.cancel(self.turn)
            return result
        with patch.object(pool, '_save_lesson', revoke):
            self.assertEqual(self.complete(5)['status'], 'skipped')
        self.assertEqual(pool.rows(self.session.ctx), before)

    @isolated
    def test_finish_deadline_late_day_and_block(self):
        for action in ('midnight', 'timeout', 'blocked'):
            self.begin()
            self.release.clear()
            self.entered.clear()
            self.send(0)
            self.assertTrue(self.entered.wait(3))
            if action == 'midnight':
                self.now += timedelta(days=1)
                self.release.set()
                expected = 'expired'
            elif action == 'timeout':
                self.tick += 60
                expected = 'internal_error'
            else:
                self.session.block()
                expected = 'no_save'
            result, = self.ctrl.finish_turn(self.turn)
            self.assertEqual(result['reason'], expected)
            self.release.set()
            self.ctrl.join(4)
            self.assertFalse(list(self.trial.vault.rglob('tercih-*.md')))

    @isolated
    def test_closed_during_call(self):
        self.begin()
        self.release.clear()
        self.send()
        self.assertTrue(self.entered.wait(3))
        self.session.close('SessionEnd')
        self.release.set()
        result, = self.ctrl.finish_turn(self.turn)
        self.assertEqual(result['reason'], 'session_closed')
        self.assertFalse(self.rule.exists())

    @isolated
    def test_partial_recovery_warning_and_audit_failures(self):
        import beyin_v3_selection_publish as publication
        with patch.object(self.ctrl.audit, 'start', side_effect=OSError):
            self.assertEqual(self.complete()['status'], 'error')
        self.assertFalse(self.calls)
        warnings = []
        for broken in (True, True, False, True):
            self.response = TimeoutError() if broken else None
            warnings.append(self.complete(3)['notify'])
        self.assertEqual(warnings, [True, False, False, True])
        self.response = None
        with patch.object(publication, '_index', side_effect=OSError):
            a = self.complete()
            self.assertEqual(a['status'], 'partial')
            self.assertTrue(a['notify'])
            self.assertEqual(self.complete(3)['notify'], False)
        publication.reconcile_pending(self.session.ctx)
        with patch.object(publication, '_index', side_effect=OSError):
            self.assertTrue(self.complete(3)['notify'])
        with patch.object(self.ctrl.audit, 'finish', side_effect=OSError):
            self.begin()
            key = self.send(4)['request_id']
            self.ctrl.join(5)
            self.assertEqual(self.send(4, key)['status'], 'written')
        self.assertTrue(self.ctrl.audit_failed)
        self.assertEqual(len(list((self.trial.vault / 'tasks').glob('*.md'))), 1)

    @isolated
    def test_concurrent_same_delivery_seal_and_forget(self):
        self.begin()
        self.release.clear()
        raw = turns._canonical(sample())
        for _ in range(2):
            turns._send(self.peer, self.session.identity, self.turn, sha256(raw).hexdigest(), CASES[1][4])
        with ThreadPoolExecutor(max_workers=2) as workers:
            tasks = [workers.submit(self.ctrl.submit, self.turn, None, raw) for _ in range(2)]
            a, b = (f.result(5) for f in tasks)
        self.assertEqual(a, b)
        for _ in range(2):
            self.assertEqual(turns._receive(self.peer)[0], 'check')
        self.assertTrue(self.entered.wait(3))
        self.assertIsNone(self.ctrl.finish_turn(self.turn, wait=False))
        self.assertEqual(self.send(rationale='Yeni teslim')['reason'], 'conflict')
        self.release.set()
        done, = self.ctrl.finish_turn(self.turn)
        self.assertEqual(done['status'], 'written')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.rule.read_text().count(CASES[1][3]), 1)
        self.ctrl.forget(self.turn)
        self.assertEqual(self.ctrl.result(self.turn, a['request_id'])['reason'], 'conflict')

    @isolated
    def test_quota_other_pending_and_no_more_calls(self):
        from extras.bekci.controller import QuotaExceeded
        self.begin()
        self.release.clear()
        self.response = QuotaExceeded()
        self.send()
        self.assertTrue(self.entered.wait(3))
        self.send(3)
        self.release.set()
        results = self.ctrl.finish_turn(self.turn)
        self.assertTrue(self.ctrl.stopped)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([r['reason'] for r in results], ['internal_error'] * 2)
        self.ctrl.join(5)
        self.begin()
        self.assertEqual(self.send()['reason'], 'internal_error')
        self.assertFalse(self.rule.exists())
        self.assertFalse(list((self.trial.vault / 'notes').glob('bilgi-*.md')))

    @isolated
    def test_payload_drift_unauthorized_dispatch_and_lost_profile(self):
        import beyin_v3_selection as policy
        self.begin()
        self.release.clear()
        receipt = self.send()
        self.assertTrue(self.entered.wait(3))
        job = self.ctrl._jobs[receipt['request_id']]
        request = json.loads(job.plan.request)
        self.assertEqual(policy.dispatch(self.session.ctx, request)['reason'], 'session_unverified')
        self.assertFalse(self.rule.exists())
        original = policy.dispatch
        def tamper(ctx, request):
            request['payload']['text'] = 'Başka madde'
            return original(ctx, request)
        with patch.object(policy, 'dispatch', tamper):
            self.release.set()
            result, = self.ctrl.finish_turn(self.turn)
        self.assertEqual(result['reason'], 'conflict')
        self.assertFalse(self.rule.exists())
        self.begin()
        self.entered.clear()
        self.release.clear()
        self.send()
        self.assertTrue(self.entered.wait(3))
        self.trial.profile.rename(self.trial.root / 'moved')
        self.trial.profile.mkdir(mode=0o700)
        self.release.set()
        result, = self.ctrl.finish_turn(self.turn)
        self.assertEqual(result['reason'], 'session_unverified')
        self.assertFalse(self.rule.exists())

    @isolated
    def test_same_name_identity_and_new_lesson_rollback(self):
        import beyin_v3_suggestions as pool
        self.rule.write_text('- Önceki madde\n')
        self.begin()
        self.release.clear()
        self.send()
        self.assertTrue(self.entered.wait(3))
        self.rule.rename(self.trial.root / 'other')
        self.rule.write_text('- Önceki madde\n')
        self.release.set()
        result, = self.ctrl.finish_turn(self.turn)
        self.assertEqual(result['reason'], 'conflict')
        self.assertEqual(self.rule.read_text(), '- Önceki madde\n')
        save = pool._save_lesson
        def late(*args):
            result = save(*args)
            self.tick += 60
            return result
        with patch.object(pool, '_save_lesson', late):
            self.assertEqual(self.complete(5)['reason'], 'internal_error')
        self.assertEqual(pool.rows(self.session.ctx), [])
        self.assertEqual(self.complete(5)['status'], 'suggested')
        self.assertEqual(self.complete(5)['status'], 'suggested')
        self.assertEqual(pool.rows(self.session.ctx)[0]['count'], 2)

    @isolated
    def test_end_while_waiting_for_pool_lock(self):
        import beyin_v3_suggestions as pool
        self.assertEqual(self.complete(5)['status'], 'suggested')
        original = pool.rows(self.session.ctx)
        self.begin()
        self.release.clear()
        self.entered.clear()
        self.send(5)
        self.assertTrue(self.entered.wait(3))
        revoked = self.session.cancelled
        with ThreadPoolExecutor(max_workers=1) as closer:
            with held_elsewhere(self.trial) as waiting:
                self.release.set()
                self.assertTrue(waiting.wait(3))
                end = closer.submit(self.session.close, 'SessionEnd')
                self.assertTrue(revoked.wait(2))
            end.result(4)
        self.ctrl.join(4)
        result, = self.ctrl.finish_turn(self.turn)
        self.assertEqual(result['reason'], 'session_closed')
        self.assertEqual(pool.rows(self.session.ctx), original)

    @isolated
    def test_expired_at_replace_and_rollback_before_pool_save(self):
        import beyin_v3_selection_publish as publication
        import beyin_v3_suggestions as pool
        from beyin_v3_timed import next_local_day_start, parse_instant
        verify = publication._verify_replace

        def midnight(*args):
            paths = verify(*args)
            self.now = parse_instant(next_local_day_start(self.now))
            return paths

        with patch.object(publication, '_verify_replace', midnight):
            self.assertEqual(self.complete(0)['reason'], 'expired')
        self.assertFalse(list(self.trial.vault.rglob('tercih-*.md')))
        from extras.bekci import writer
        check = writer.check
        checks = []

        def change(ctx, request):
            checks.append(True)
            if len(checks) == 2:
                self.tick += 60
            return check(ctx, request)

        with patch.object(writer, 'check', change), patch.object(pool, '_save_lesson') as save:
            self.assertEqual(self.complete(5)['reason'], 'internal_error')
            save.assert_not_called()
        self.assertEqual(len(checks), 2)
        self.assertFalse(pool.rows(self.session.ctx))

    @isolated
    def test_serial_preparation_lock_timeout(self):
        with held_elsewhere(self.trial) as waiting:
            for i in (1, 3):
                self.assertEqual(self.complete(i)['reason'], 'lock_timeout')
                self.assertTrue(waiting.is_set())
        self.assertFalse(self.calls)

    @isolated
    def test_serial_calls_and_fresh_deadline_after_full_timeout(self):
        self.begin()
        self.release.clear()
        first = self.send()
        self.assertTrue(self.entered.wait(3))
        self.entered.clear()
        second = self.send(3)
        third = self.send(4)
        self.assertFalse(self.entered.wait(.2))
        self.assertEqual(len(self.calls), 1)
        self.tick += 60
        self.assertEqual(self.ctrl.result(self.turn, first['request_id'])['reason'], 'internal_error')
        for receipt in (second, third):
            self.assertEqual(self.ctrl.result(self.turn, receipt['request_id']), receipt)
        self.assertIsNone(self.ctrl.finish_turn(self.turn, wait=False))
        self.release.set()
        results = self.ctrl.finish_turn(self.turn)
        self.assertEqual([r['status'] for r in results], ['error', 'written', 'written'])
        self.assertEqual([(view['class'], deadline) for view, deadline in self.calls],
                         [('project_decision', 160), ('knowledge', 220), ('work', 220)])
        self.assertFalse(self.rule.exists())

    @isolated
    def test_waiting_deadline_only_starts_at_review(self):
        self.begin()
        self.release.clear()
        self.send()
        self.assertTrue(self.entered.wait(3))
        queued = [self.send(i) for i in (3, 4)]
        self.tick += 60
        for receipt in reversed(queued):
            self.assertEqual(self.ctrl.result(self.turn, receipt['request_id'])['status'], 'pending')
        # İkinci çağrı da süresinin 59 saniyesini kullansın. Üçüncü henüz başlamaz.
        second = Event()

        def review(view, deadline):
            if view['class'] == 'knowledge':
                self.release.clear()
                second.set()
            return self.review(view, deadline)

        self.ctrl.review = review
        self.release.set()
        self.assertTrue(second.wait(3))
        self.assertEqual(self.ctrl.result(self.turn, queued[1]['request_id'])['status'], 'pending')
        self.tick += 59
        self.release.set()
        self.ctrl.join(5)
        self.assertEqual([r['status'] for r in self.ctrl.finish_turn(self.turn)],
                         ['error', 'written', 'written'])
        self.assertEqual([deadline for _, deadline in self.calls], [160, 220, 279])

    @isolated
    def test_forgotten_active_call_cannot_overlap_new_turn(self):
        self.begin()
        self.release.clear()
        self.send()
        self.assertTrue(self.entered.wait(3))
        self.entered.clear()
        old = self.turn
        self.begin()
        self.ctrl.forget(old)
        queued = self.send(3)
        self.assertFalse(self.entered.wait(.2))
        self.tick += 60
        self.assertEqual(self.ctrl.result(self.turn, queued['request_id'])['status'], 'pending')
        self.release.set()
        result, = self.ctrl.finish_turn(self.turn)
        self.assertEqual(result['status'], 'written')
        self.assertEqual([deadline for _, deadline in self.calls], [160, 220])
        self.assertFalse(self.rule.exists())

    @isolated
    def test_stuck_call_bounds_queue_without_overlapping_or_late_write(self):
        self.begin()
        self.release.clear()
        self.send()
        self.assertTrue(self.entered.wait(3))
        self.send(3)
        self.tick += 60
        with ThreadPoolExecutor(max_workers=1) as waiter:
            try:
                results = waiter.submit(self.ctrl.finish_turn, self.turn).result(timeout=4)
                self.assertEqual([r['reason'] for r in results], ['internal_error'] * 2)
                self.assertEqual(len(self.calls), 1)
            finally:
                self.release.set()
        self.ctrl.join(5)
        self.assertFalse(self.rule.exists())
        self.assertFalse(list((self.trial.vault / 'notes').glob('bilgi-*.md')))
        self.assertEqual(self.complete(3)['status'], 'written')

    @isolated
    def test_queued_cancel_new_turn_and_block(self):
        for action in ('cancel', 'turn', 'block'):
            self.begin()
            self.release.clear()
            self.entered.clear()
            count = len(self.calls)
            self.send()
            self.assertTrue(self.entered.wait(3))
            self.send(3)
            old = self.turn
            if action == 'cancel':
                self.ctrl.cancel(old)
            elif action == 'turn':
                self.begin()
            else:
                self.session.block()
            self.release.set()
            self.ctrl.join(5)
            results = self.ctrl.finish_turn(old)
            reason = 'no_save' if action == 'block' else 'conflict'
            self.assertEqual([r['reason'] for r in results], [reason] * 2)
            self.assertEqual(len(self.calls), count + 1)
            self.assertFalse(self.rule.exists())
            self.assertFalse(list((self.trial.vault / 'notes').glob('bilgi-*.md')))

    @isolated
    def test_concurrent_liveness_checks_on_private_channel(self):
        # Aynı poll nesnesi iki iş parçacığında eşzamanlı kullanılamaz.
        start = Barrier(2)

        def verify_peer():
            start.wait(timeout=3)
            for _ in range(2000):
                self.session._live()

        with patch.object(self.trial, 'verify', return_value=True), ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(verify_peer) for _ in range(2)]
            for job in jobs:
                job.result(timeout=5)
        self.peer.close()
        with self.assertRaises(PermissionError):
            self.session._live()


if __name__ == '__main__':
    unittest.main()
