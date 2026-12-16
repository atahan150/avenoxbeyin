"""Özel yorumlayıcının kurulu seçicisine bağlı, yalnız deneylik yazıcı."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import secrets
import sys
from threading import local
from uuid import UUID

from .contract import RULES, parse_candidate


class Refused(Exception):
    def __init__(self, reason='conflict'):
        self.reason = reason


def _require(ok, reason='conflict'):
    if not ok:
        raise Refused(reason)


_local = local()


def install(trial):
    """Yalnız tek kullanımlık pakete, ilk içe aktarmadan önce. Uyumsuz tabanda dur."""
    from .sandbox import Trial
    _require(type(trial) is Trial)
    trial.verify(cwd=Path.cwd())
    _require(Path(sys.path[0]) == trial.scripts)
    checked = '            checked = evaluate(ctx, selection, op, payload, check_freshness=False'
    batch = '        with notes.vault_locked(ctx.vault):\n            return _preflight_locked'
    capture = '    return source\n\n\ndef _batch_decisions'
    swap = "                _replace(temp, path, key, marker['targets'][slot])"
    lesson = "                    result = _save_lesson(db, ctx, request, checked, normalize(payload['text']), original['session'])"
    hooks = {
        'beyin_v3_selection': [
            (checked, '            _bekci.check(ctx, request)\n' + checked, 3),
            (batch, batch.replace('ctx.vault)', 'ctx.vault, timeout=0.5)'), 1),
            (capture, '    _bekci.capture(ctx, request, decision, change)\n' + capture, 1),
            ("        return suggest(ctx, request)\n", "        return suggest(ctx, request)\n"
             "    except _bekci.Refused as exc:\n        return _denied(exc.reason)\n", 1),
        ],
        'beyin_v3_selection_publish': [
            (swap, '                with _bekci.replacing(ctx, accepted, changes, path):\n    ' + swap, 1),
            ('    except ApprovalRefused:', '    except (ApprovalRefused, _bekci.Refused):', 1),
        ],
        'beyin_v3_suggestions': [
            ("            checked = evaluate(ctx, selection, 'suggest'",
             "            _bekci.check(ctx, request)\n            checked = evaluate(ctx, selection, 'suggest'", 1),
            ('        ident = secrets.token_hex(16)', '        ident = _bekci.lesson_id(ctx, request)', 1),
            (lesson, '                    _bekci.check(ctx, request)\n' + lesson + '\n'
             "                    with _bekci.committing(ctx, request, db, result):\n"
             "                        db.commit()", 1),
        ],
    }
    template = Path(__file__).resolve().parents[2] / 'template/.claude/scripts'
    for name, edits in hooks.items():
        path = trial.managed_target(trial.scripts / (name + '.py'))
        _require(name not in sys.modules and path.read_bytes() == (template / path.name).read_bytes())
        text = path.read_text(encoding='utf-8')
        for old, new, count in edits:
            _require(text.count(old) == count)
            text = text.replace(old, new)
        path.write_text('from extras.bekci import writer as _bekci\n' + text, encoding='utf-8')
    # Sabit üst klasörlerin yokluğu, sonradan rastgele bir kimliğe dönüşmesin.
    for folder in ('tasks', 'notes'):
        path = trial.vault / folder
        path.mkdir(mode=0o700, exist_ok=True)
        _require(path.is_dir() and not path.is_symlink())
    import beyin_v3_selection as policy
    import beyin_v3_selection_publish as publication
    import beyin_v3_suggestions as pool
    for module in (policy, publication, pool):
        _require(Path(module.__file__).parent == trial.scripts and module._bekci is sys.modules[__name__])


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':')).encode()


def _uuid7(now):
    ms = (now - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)
    bits = ms << 80 | 7 << 76 | secrets.randbits(12) << 64 | 2 << 62 | secrets.randbits(62)
    return str(UUID(int=bits))


def _request(session, proof, key):
    candidate = parse_candidate(proof.candidate)
    kind, scope = candidate['class'], candidate['scope']
    rule = RULES[kind]
    _require(proof.basis == rule.basis)
    status = session.sessions.selection_status(session.ctx, session.harness, session.status['session'],
                                               session.trial.cwd)
    _require(status == session.status and status['can_write'], 'session_unverified')
    now = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=UUID(key).int >> 80)
    selection = {'v': 1, 'harness': session.harness, 'session': status['session'],
                 'request_id': key, 'issued_at': now.isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
                 'generation': status['generation'], 'class': kind, 'scope': scope,
                 'basis': proof.basis, 'save': 'allow'}
    if scope == 'project':
        selection['binding'] = status['binding']
    payload = {'text': candidate['text']}
    if kind == 'today':
        selection['until'] = 'local_day_end'
    elif kind == 'knowledge':
        folder = session.trial.project.name if scope == 'project' else 'notes'
        payload['source'] = f'{folder}/bilgi-{key}.md'
    elif kind == 'work':
        payload = dict(id='is-' + key, result=candidate['text'], next_step=candidate['next_step'])
    elif kind == 'suggestion':
        # Gözlemden çıkarılan dersin tek hedefi bağımsız bilgi. Kural türetme.
        payload['destination'] = 'knowledge'
    return dict(op=rule.op, selection=selection, payload=payload)


def _evaluate(ctx, request, prepared=None):
    import beyin_v3_selection as policy
    payload = request['payload']
    change = payload if prepared is None else dict(payload=payload, prepared=prepared)
    decision = policy.evaluate(ctx, request['selection'], request['op'], change, report=False)
    _require(decision.get('accepted'), decision.get('reason', 'conflict'))
    return decision


@dataclass(frozen=True)
class Prepared:
    request: bytes
    scope: bytes
    physical: tuple
    final: bytes | None
    expiry: datetime | None
    lesson: tuple | None


def _lesson(ctx, request, target, *, reserved=None):
    import beyin_v3_selection_content as content
    import beyin_v3_selection_store as store
    import beyin_v3_suggestions as pool
    text = content.normalize(request['payload']['text'])
    _require(0 < len(text) <= 500 and not content._scope_reason(ctx, target, text), 'invalid_request')
    scope = 'project:' + target['project_id'] if target else 'global'
    with closing(store.open_store(ctx, readonly=True)) as db:
        row = db.execute('SELECT id, revision, destination, expires_at FROM suggestions '
                         'WHERE scope_key=? AND normalized=?', (scope, text)).fetchone()
        if row:
            _require(row['destination'] == 'knowledge' and not pool._pending(db, ctx, row))
            _require(row['expires_at'] > store._microseconds(ctx.now()), 'expired')
        ident = row['id'] if row else reserved or secrets.token_hex(16)
        return ident, row['revision'] if row else 0, scope, text, db._store_binding[2]


def _physical(trial, ctx, request, target, lesson):
    import beyin_v3_selection as policy
    import beyin_v3_selection_content as content
    import beyin_v3_selection_publish as publication
    from beyin_v3_selection_state import _root
    if lesson:
        source = content.approved_note_source(lesson[0], target)
    else:
        source = policy._publication_target(ctx, request['op'], request['payload'], target, request['selection'])
    _require(source and policy._lock_owner(ctx))
    path = trial.managed_target(ctx.vault / source)
    parent = _root(path.parent)
    _require(parent)
    previous = publication.snapshot(ctx, source)
    return source, parent, _encode(previous)


def _pin(trial, ctx, request, decision, change=None):
    from beyin_v3_timed import parse_instant
    target = decision['target']
    lesson = _lesson(ctx, request, target) if request['op'] == 'suggest' else None
    physical = _physical(trial, ctx, request, target, lesson)
    final = None
    if lesson:
        from beyin_v3_selection_content import knowledge_change
        preview = knowledge_change(ctx, target, 'note_create', {'text': request['payload']['text']},
                                   approval_id=lesson[0])
        _require(preview.get('target') == physical[0] and 'final' in preview, preview.get('reason', 'conflict'))
    else:
        _require(change['target'] == physical[0] and _encode(change['previous']) == physical[2])
        final = sha256(change['final']).digest()
    expiry = parse_instant(decision['expires_at']) if decision['expires_at'] else None
    _require(request['op'] != 'preference_create' or expiry is not None, 'expired')
    if expiry:
        # evaluate yerel ofsetle, reserve aynı anı UTC ile yazar. İki gösterimi de doğrula.
        import beyin_v3_selection as policy
        from beyin_v3_selection_content import today_change
        stamp = expiry.isoformat(timespec='seconds').replace('+00:00', 'Z')
        body = dict(request['payload'], request_id=request['selection']['request_id'], expires_at=stamp)
        accepted = decision['accepted_at']
        raw = today_change(ctx, target, body, accepted)['final']
        permit, reason = policy._prepared_permit(
            ctx, request['selection'], request['op'], request['payload'], target,
            dict(target=physical[0], expected=None, final=raw), preference_reservation=(accepted, stamp))
        _require(permit, reason)
        final = sha256(raw).digest()
    return Prepared(_encode(request), _encode(target), physical, final, expiry, lesson)


def capture(ctx, request, decision, change):
    """Tek isteğin gerçek preflight_batch kilidinde doğrulanan belgeyi sabitle."""
    trial, expected, result = _local.batch
    _require(expected is request and not result)
    result.append(_pin(trial, ctx, request, decision, change))


@contextmanager
def _preflight_lock(ctx, notes):
    try:
        with notes.vault_locked(ctx.vault, timeout=0.5):
            yield
    except (notes.NoteConflict, TimeoutError):
        raise Refused('lock_timeout') from None


def prepare(turn, candidate, *, key=None):
    """turn doğrulanmış TrialSession, candidate onun o tura verdiği Proof."""
    import beyin_v3_selection as policy
    import beyin_v3_selection_content as content
    with turn.current(candidate):
        now = turn.ctx.now()
        request = _request(turn, candidate, key or _uuid7(now))
    ctx = replace(turn.ctx, now=lambda: now)
    _evaluate(ctx, request)
    op, payload = request['op'], request['payload']
    if op in ('note_create', 'task_create'):
        captured = []
        _local.batch = turn.trial, request, captured
        try:
            _require(policy.preflight_batch(ctx, [request]) == (request,) and len(captured) == 1)
            return captured[0]
        except policy.LegacyWriteDenied as exc:
            raise Refused(str(exc)) from None
        finally:
            del _local.batch

    with _preflight_lock(ctx, policy.notes):
        decision = _evaluate(ctx, request)
        target = decision['target']
        if op == 'suggest':
            return _pin(turn.trial, ctx, request, decision)
        if op == 'rule_add':
            change = content.rule_change(ctx, target, op, payload)
        else:
            body = dict(payload, expires_at=decision['expires_at'], request_id=request['selection']['request_id'])
            change = content.today_change(ctx, target, body, now)
        if 'reason' in change:
            raise Refused(change['reason'])
        previous = change['previous']
        prepared = dict(target=change['target'], expected=previous and previous['digest'], final=change['final'])
        verified = _evaluate(ctx, request, prepared)
        _require(verified.get('permit') and verified['target'] == target)
        return _pin(turn.trial, ctx, request, verified, change)


def write(session, job, authorize):
    import beyin_v3_selection as policy
    request = json.loads(job.plan.request)
    _local.active = session, job, request, authorize
    try:
        return policy.dispatch(session.ctx, request)
    finally:
        del _local.active


def _match(ctx, request):
    import beyin_v3_selection as policy
    active = getattr(_local, 'active', None)
    _require(active and policy._lock_owner(ctx), 'session_unverified')
    session, job, bound, authorize = active
    _require(session.ctx is ctx and bound is request and _encode(request) == job.plan.request)
    return session, job, authorize


def lesson_id(ctx, request):
    return _match(ctx, request)[1].plan.lesson[0]


@contextmanager
def _guard(ctx, request, *, final=False):
    session, job, authorize = _match(ctx, request)
    plan = job.plan
    session.trial.verify(cwd=Path.cwd())
    decision = _evaluate(ctx, request)
    _require(_encode(decision['target']) == plan.scope)
    lesson = plan.lesson
    if lesson and not final:
        _require(_lesson(ctx, request, decision['target'], reserved=lesson[0]) == lesson)
    try:
        physical = _physical(session.trial, ctx, request, decision['target'], lesson)
    except (ValueError, OSError):
        raise Refused() from None
    _require(physical == plan.physical)
    with authorize(job):
        _require(_encode(request) == plan.request)
        yield job


def check(ctx, request):
    with _guard(ctx, request):
        pass


@contextmanager
def replacing(ctx, accepted, changes, path):
    if accepted['route'] == 'suggestion':
        # Mevcut açık insan onayı kendi canlı gösterim kanıtıyla yürür.
        _require(accepted.get('local_review') and callable(accepted.get('authorize')))
        accepted['authorize']()
        yield
        return
    _require(accepted['route'] == 'direct' and len(changes) == 1)
    plan = _match(ctx, accepted['request'])[1].plan
    _require(path == ctx.vault / plan.physical[0] and sha256(changes[0]['final']).digest() == plan.final)
    with _guard(ctx, accepted['request'], final=True) as job:
        yield
        job.committed = 'written'


@contextmanager
def committing(ctx, request, db, result):
    ident, revision, scope, normalized, identity = _match(ctx, request)[1].plan.lesson
    _require(db.in_transaction and db._store_binding[2] == identity)
    if result['status'] == 'suggested':
        row = db.execute('SELECT id, revision, destination FROM suggestions '
                         'WHERE scope_key=? AND normalized=?', (scope, normalized)).fetchone()
        _require(row and tuple(row) == (ident, revision + 1, 'knowledge'))
    with _guard(ctx, request, final=True) as job:
        yield
        if result['status'] == 'suggested':
            job.committed = 'suggested'
