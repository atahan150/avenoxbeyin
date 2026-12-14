"""Keep unapproved, inferred lessons in the private selection store."""
from contextlib import closing
import json
import secrets
import sqlite3

import beyin_v3_notes as notes
from beyin_v3_selection import _validate, cli_error, evaluate
from beyin_v3_selection_content import normalize
from beyin_v3_selection_publish import _publication_ref
from beyin_v3_selection_result import outcome
from beyin_v3_selection_state import _encode, inspect_state
from beyin_v3_selection_store import (
    _EPOCH, _MICROSECOND, _RETENTION, _SUGGESTION_SOURCES, StoreError, _microseconds, finish,
    open_store, publication_key, purge_suggestions, read_publication, reserve,
)


def _merge_conflicts(db, ctx, row, destination):
    if row['destination'] != destination:
        return True
    key = publication_key(db, ctx)
    ref = _publication_ref(key, 'suggestion', [row['id'], row['revision']])
    return read_publication(db, key, ref) is not None


def _save_lesson(db, ctx, request, decision, normalized):
    target = decision['target']
    reservation = reserve(db, ctx, request, 'suggestion', target or {})
    if not reservation.get('accepted'):
        return reservation

    now = _microseconds(reservation['accepted_at'])
    scope = 'global' if target is None else 'project:' + target['project_id']
    payload = request['payload']
    destination = payload['destination']
    existing = db.execute(
        'SELECT id, revision, destination FROM suggestions WHERE scope_key=? AND normalized=?',
        (scope, normalized)).fetchone()
    if existing is not None and _merge_conflicts(db, ctx, existing, destination):
        db.execute('DELETE FROM requests WHERE vault_id=? AND harness=? AND request_id=?', reservation['key'])
        return {'status': 'skipped', 'reason': 'conflict'}

    if existing is None:
        ident = secrets.token_hex(16)
        db.execute(
            """INSERT INTO suggestions (id, revision, text, normalized, scope_key, destination,
                                        count, first_at, last_at, expires_at)
               VALUES (?, 1, ?, ?, ?, ?, 1, ?, ?, ?)""",
            (ident, payload['text'].strip(), normalized, scope, destination, now, now, now + _RETENTION))
    else:
        ident = existing['id']
        updated = db.execute(
            'UPDATE suggestions SET count=count+1, revision=revision+1, last_at=max(last_at, ?) '
            'WHERE id=? AND revision=? AND expires_at>?', (now, ident, existing['revision'], now))
        if updated.rowcount != 1:
            raise StoreError
    # A version 1 store created before the pool shipped gains this table on its first admission.
    db.execute(_SUGGESTION_SOURCES)
    proof = {'harness': request['selection']['harness'], 'session': decision['session'],
             'binding': target['binding'] if target else None}
    db.execute('INSERT INTO suggestion_sources VALUES (?, ?) ON CONFLICT DO NOTHING',
               (ident, _encode(proof).decode('ascii')))
    db.execute('UPDATE requests SET suggestion_id=? WHERE vault_id=? AND harness=? AND request_id=?',
               (ident, *reservation['key']))
    finish(db, reservation['key'], 'suggested')
    return {'status': 'suggested', 'reason': 'suggested'}


def suggest(ctx, request: dict) -> dict:
    """Admit a lesson and its idempotency record in one vault-locked transaction."""
    try:
        _validate(request)
        if request['op'] != 'suggest':
            return cli_error()
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return cli_error()
    selection, payload = request['selection'], request['payload']
    decision = evaluate(ctx, selection, 'suggest', payload, check_freshness=False)
    if not decision.get('accepted'):
        return decision
    harness, session = selection['harness'], decision['session']
    try:
        with notes.vault_locked(ctx.vault):
            checked = evaluate(ctx, selection, 'suggest', payload, check_freshness=False)
            if not checked.get('accepted'):
                return checked
            if (checked['session'], checked['target']) != (session, decision['target']):
                result = {'status': 'skipped', 'reason': 'conflict'}
            else:
                with closing(open_store(ctx)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    result = _save_lesson(db, ctx, request, checked, normalize(payload['text']))
    except (notes.NoteConflict, TimeoutError):
        result = {'status': 'error', 'reason': 'lock_timeout'}
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        result = {'status': 'error', 'reason': 'storage_error'}
    status = result['status']
    return outcome(ctx, harness, session, status, result.get('reason', status), 'suggestion')


def _visible_rows(db, now):
    active = {row['id']: dict(row) for row in db.execute(
        'SELECT * FROM suggestions WHERE expires_at>? ORDER BY first_at, id', (now,))}
    if not active:
        return []
    for row in active.values():
        row['provenance'] = []
        for field in ('first_at', 'last_at', 'edited_at', 'expires_at'):
            if row[field] is not None:
                row[field] = (_EPOCH + row[field] * _MICROSECOND).isoformat().replace('+00:00', 'Z')
    for ident, proof in db.execute(
            'SELECT p.suggestion_id, p.proof FROM suggestion_sources p '
            'JOIN suggestions s ON p.suggestion_id=s.id WHERE s.expires_at>? ORDER BY p.proof', (now,)):
        active[ident]['provenance'].append(json.loads(proof))
    return list(active.values())


def rows(ctx, *, readonly=False) -> list[dict]:
    """Read pending lessons for local review, purging expiry when writes are allowed."""
    view = inspect_state(ctx)
    if view['mode'] not in ('on', 'off') or view['store'] is None:
        return []
    if readonly:
        if view['mode'] != 'on':
            return []
        with closing(open_store(ctx, readonly=True)) as db, db:
            db.execute('BEGIN')
            visible = _visible_rows(db, _microseconds(ctx.now()))
        return visible if inspect_state(ctx) == view else []
    with notes.vault_locked(ctx.vault):
        if inspect_state(ctx) != view:
            return []
        with closing(open_store(ctx)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            now = _microseconds(ctx.now())
            purge_suggestions(db, now)
            return _visible_rows(db, now) if view['mode'] == 'on' else []
