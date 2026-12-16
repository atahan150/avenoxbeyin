"""Bir doğrulanmış açılışın teslimleri. Özel kanalı yalnız ana iş parçacığı okur."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from threading import Event, RLock, Thread
from time import monotonic

from . import writer
from .audit import Audit
from .contract import RULES, parse_candidate, parse_verdict


# İptal kanalı yalnız yerel işçiye aittir. Aday veya istemciye aktarılmaz.
_cancelled = ContextVar('review_cancelled', default=lambda: False)


class QuotaExceeded(Exception):
    """Bekçi bu hatayla koşunun kalan çağrılarını da durdurur."""


def fake_review(candidate_view, deadline):
    decision, reason = RULES[candidate_view['class']].verdict
    return json.dumps(dict(decision=decision, reason=reason)).encode()


def denied(reason):
    from beyin_v3_selection_result import _REASONS
    status = next((k for k in ('unchanged', 'skipped', 'error') if reason in _REASONS[k]), 'error')
    if reason not in _REASONS[status]:
        reason = 'internal_error'
    return dict(status=status, reason=reason, notify=False, target_kind='none')


@dataclass(eq=False)
class _Job:
    proof: object
    key: str
    plan: writer.Prepared | None = None
    deadline: float | None = None
    committed: str | None = None
    audited: bool = False
    outcome: dict | None = None
    done: Event = field(default_factory=Event)

    def receipt(self):
        return dict(self.outcome or {'status': 'pending'}, request_id=self.key)


class Controller:
    def __init__(self, session, review, *, clock=monotonic):
        self.session, self.review, self.clock = session, review, clock
        self.audit = Audit(session.trial)
        self._admission = RLock()
        self._jobs = {}
        self._worker = None
        self._active = None
        self._release_by = None
        self._sealed = 0
        self._faults = set()
        self._partials = set()
        self.stopped = False
        self.audit_failed = False

    def _reason(self, job):
        if self.session.phase == 'lost':
            return 'session_unverified'
        if self.session.blocked:
            return 'no_save'
        if self.session.phase == 'closed':
            return 'session_closed'
        if self.stopped or job.deadline is not None and self.clock() >= job.deadline:
            return 'internal_error'
        if job.proof.cancelled.is_set() or job.done.is_set():
            return 'conflict'
        if job.plan and job.plan.expiry and self.session.ctx.now() >= job.plan.expiry:
            return 'expired'

    @contextmanager
    def authorize(self, job):
        try:
            with self.session.current(job.proof):
                if reason := self._reason(job):
                    raise writer.Refused(reason)
                if self._jobs.get(job.key) is not job:
                    raise writer.Refused()
                yield
        except PermissionError:
            raise writer.Refused(self._reason(job) or 'session_unverified') from None

    def _notice(self, job, result):
        status, reason = result['status'], result['reason']
        if status == 'partial':
            # Çekirdeğin doğruladığı kaynak ve dizin uzlaşması işareti kaldırır.
            from beyin_v3_selection_store import pending_refs
            if self._partials:
                try:
                    self.session.trial.verify()
                    self._partials.intersection_update(pending_refs(self.session.ctx))
                except Exception:
                    pass
            result['notify'] = result['notify'] and not self._partials
            if result.get('ref'):
                self._partials.add(result['ref'])
            return
        kind = parse_candidate(job.proof.candidate)['class']
        if status == 'error':
            # Çekirdeğin bastırdığı uyarıyı yeniden açma.
            result['notify'] = (all(code != reason for _, code in self._faults) and
                                (result['notify'] or result['target_kind'] == 'none'))
            self._faults.add((kind, reason))
        elif status in ('written', 'suggested', 'unchanged'):
            self._faults = {key for key in self._faults if key[0] != kind}

    def _finish(self, job, result):
        with self.session.lock:
            if job.done.is_set():
                return
            if job.committed == 'suggested':
                result = dict(status='suggested', reason='suggested', notify=False, target_kind='suggestion')
            elif job.committed and result['status'] not in ('written', 'partial'):
                result = dict(status='partial', reason='source_written_pending_index',
                              target_kind='none', notify=True)
            elif not job.committed and (reason := self._reason(job)):
                result = denied(reason)
            self._notice(job, result)
            if job.audited:
                try:
                    self.audit.finish(job.key, result)
                except Exception:
                    self.audit_failed = True
            job.outcome = result
            job.done.set()

    def submit(self, turn, delivery, raw):
        """İlk teslimde delivery=None. Tekrar, ilk rastgele anahtarı da verebilir."""
        with self._admission:
            try:
                proof = self.session.check(turn, raw)
                if not proof:
                    return denied('transient')
            except PermissionError:
                return denied('no_save' if self.session.blocked else 'session_unverified')
            except ValueError:
                return denied('invalid_request')
            with self.session.lock:
                if turn <= self._sealed:
                    return denied('conflict')
                if delivery is not None:
                    job = self._jobs.get(delivery) if type(delivery) is str else None
                    if not job or job.proof.sequence != turn or job.proof.candidate != raw:
                        return denied('conflict')
                else:
                    job = next((j for j in self._jobs.values() if j.proof.sequence == turn
                                and j.proof.candidate == raw), None)
                if job:
                    return self.result(turn, job.key)
                if self.stopped:
                    return denied('internal_error')
                try:
                    key = writer._uuid7(self.session.ctx.now())
                except (ValueError, OSError, TypeError, OverflowError):
                    return denied('config_error')
                job = self._jobs[key] = _Job(proof, key)
            try:
                job.plan = writer.prepare(self.session, proof, key=key)
                with self.authorize(job):
                    self.audit.start(key)
                    job.audited = True
                    if self._worker is None:
                        worker = Thread(target=self._run, daemon=True)
                        worker.start()
                        self._worker = worker
                    return job.receipt()
            except writer.Refused as exc:
                result = denied(exc.reason)
            except PermissionError:
                result = denied('session_unverified')
            except OSError:
                result = denied('storage_error')
            except Exception:
                result = denied('internal_error')
            self._finish(job, result)
            return job.receipt()

    def _run(self):
        """Bir oturumda tek işçi. İlk kabul sırası tur kilidi altında korunur."""
        while True:
            with self.session.lock:
                self._release_by = None
                job = next((j for j in self._jobs.values() if j.audited and not j.done.is_set()), None)
                if self.stopped or job is None:
                    self._active = self._worker = None
                    return
                self._active = job
            self._work(job)

    def _stalled(self, job):
        """Süresi biten çağrı dönmezse ikinci bekçiyi açmadan kuyruğu sonlandır."""
        active = self._active
        if (active is None or active is job or active.deadline is None
                or self.clock() < active.deadline):
            return False
        # Sınırda dönen işçinin kilidi bırakması için en çok bir gerçek saniye.
        # Bu aralık eski çağrıya yazma yetkisi veya ek çağrı süresi vermez.
        if self._release_by is None:
            self._release_by = monotonic() + 1
        return monotonic() >= self._release_by

    def _work(self, job):
        try:
            candidate = parse_candidate(job.proof.candidate)
            with self.authorize(job):
                job.deadline = self.clock() + 60
            token = _cancelled.set(lambda: self.stopped or job.done.is_set()
                                   or job.proof.cancelled.is_set())
            try:
                raw = self.review(dict(candidate, basis=job.proof.basis), job.deadline)
            finally:
                _cancelled.reset(token)
            with self.authorize(job):
                decision, reason = parse_verdict(raw, candidate['class'])
            result = denied(reason) if decision == 'reject' else writer.write(self.session, job, self.authorize)
        except QuotaExceeded:
            self.stop()
            return
        except writer.Refused as exc:
            result = denied(exc.reason)
        except Exception:
            result = denied('internal_error')
        self._finish(job, result)

    def result(self, turn, key):
        with self.session.lock:
            job = self._jobs.get(key) if type(key) is str else None
            if not job or job.proof.sequence != turn:
                return denied('conflict')
            if not job.done.is_set():
                reason = self._reason(job)
                if reason or self._stalled(job):
                    self._finish(job, denied(reason or 'internal_error'))
            return job.receipt()

    def cancel(self, turn):
        with self.session.lock:
            self._sealed = max(turn, self._sealed)
            for job in self._jobs.values():
                if job.proof.sequence == turn and not job.committed:
                    job.proof.cancelled.set()
                    self._finish(job, denied('conflict'))

    def forget(self, turn):
        """Olay ucu turu kapattı. Gecikmiş çağrı artık teslimi bulamaz."""
        with self.session.lock:
            self.cancel(turn)
            self._jobs = {key: job for key, job in self._jobs.items() if job.proof.sequence != turn}

    def finish_turn(self, turn, *, wait=True):
        """Alımı kapat. Özel kanal bekleme sırasında iptal alabilmek için yoklar."""
        with self._admission, self.session.lock:
            self._sealed = max(turn, self._sealed)
            jobs = [j for j in self._jobs.values() if j.proof.sequence == turn]
        results = []
        for job in jobs:
            while (result := self.result(turn, job.key))['status'] == 'pending':
                if not wait:
                    return None
                remaining = 60 if job.deadline is None else job.deadline - self.clock()
                job.done.wait(max(0, min(.05, remaining)))
            results.append(result)
        return results

    def join(self, timeout):
        with self.session.lock:
            worker = self._worker
        if worker is not None:
            worker.join(timeout)

    def stop(self):
        """Kendi veya aynı koşudaki başka bir oturumun kota işareti."""
        with self.session.lock:
            self.stopped = True
            for pending in self._jobs.values():
                if not pending.committed:
                    self._finish(pending, denied('internal_error'))

    def shutdown(self):
        with self.session.lock:
            self.stopped = True
            for job in self._jobs.values():
                self._finish(job, denied('session_unverified'))
        self.join(1)
