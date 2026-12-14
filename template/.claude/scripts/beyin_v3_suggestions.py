"""Keep unapproved, inferred lessons in the private selection store."""
from contextlib import closing, contextmanager, ExitStack
import json
import os
import secrets
import sqlite3
import stat

import beyin_v3_notes as notes
from beyin_v3_selection import _payload_schema, _scan, _validate, cli_error, evaluate
from beyin_v3_selection_content import _scope_reason, normalize
from beyin_v3_selection_publish import _publication_ref, reconcile_pending
from beyin_v3_selection_result import outcome
from beyin_v3_selection_state import _encode, _hex, inspect_state
from beyin_v3_selection_store import (
    _EPOCH, _MICROSECOND, _RETENTION, _SUGGESTION_SOURCES, StoreError, _microseconds, finish,
    consume_suggestion_requests, open_store, publication_key, purge_suggestions, read_publication, reserve,
)


def _pending(db, ctx, row):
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
    if existing is not None and (existing['destination'] != destination or _pending(db, ctx, existing)):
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


def _visible_rows(db, now, item_id=None):
    where, params = 'expires_at>?', (now,)
    if item_id is not None:
        where += ' AND id=?'
        params += (item_id,)
    active = {row['id']: dict(row) for row in db.execute(
        f'SELECT * FROM suggestions WHERE {where} ORDER BY first_at, id', params)}
    if not active:
        return []
    for row in active.values():
        row['provenance'] = []
        for field in ('first_at', 'last_at', 'edited_at', 'expires_at'):
            if row[field] is not None:
                row[field] = (_EPOCH + row[field] * _MICROSECOND).isoformat().replace('+00:00', 'Z')
    for ident, proof in db.execute(
            'SELECT p.suggestion_id, p.proof FROM suggestion_sources p '
            f'JOIN suggestions s ON p.suggestion_id=s.id WHERE {where} ORDER BY p.proof', params):
        active[ident]['provenance'].append(json.loads(proof))
    return list(active.values())


def _writable(ctx):
    # In particular, do not let a privileged process bypass an intentional
    # read-only vault or create a lock in one just to display suggestions.
    directory = ctx.state / 'selective'
    try:
        for path in (ctx.vault, ctx.state, directory, directory / 'suggestions.sqlite3'):
            info = path.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_reparse_tag', 0)
                    or (os.name != 'nt' and not info.st_mode & 0o200) or not os.access(path, os.W_OK)):
                return False
        return True
    except OSError:
        return False


@contextmanager
def _clean_pool(ctx, view, *, recover=True, background=False):
    # Recovery locks each publication in order before we start a pool transaction.
    with ExitStack() as locks:
        try:
            if recover:
                reconcile_pending(ctx, timeout=0 if background else None, raise_on_timeout=not background)
            vault_lock = notes.vault_locked(ctx.vault, timeout=0.15) if background else notes.vault_locked(ctx.vault)
            locks.enter_context(vault_lock)
        except (notes.NoteConflict, TimeoutError):
            raise StoreError('lock_timeout') from None
        if inspect_state(ctx) != view:
            raise StoreError('conflict')
        with closing(open_store(ctx)) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                now = _microseconds(ctx.now())
                removed = purge_suggestions(db, now)
            yield db, removed


def sweep(ctx, *, background=False) -> int:
    """Reconcile and clean an existing pool without creating selective state."""
    view = inspect_state(ctx)
    if view['mode'] not in ('on', 'off') or view['store'] is None or not _writable(ctx):
        return 0
    with _clean_pool(ctx, view, background=background) as (_, removed):
        return removed


def maintain_pool(ctx):
    """Best-effort cleanup at an existing writable lifecycle entry."""
    try:
        sweep(ctx, background=True)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        pass


def _read(ctx, readonly, item_id=None):
    view = inspect_state(ctx)
    if view['mode'] not in ('on', 'off') or view['store'] is None:
        return []
    if readonly or not _writable(ctx):
        if view['mode'] != 'on':
            return []
        with closing(open_store(ctx, readonly=True)) as db, db:
            db.execute('BEGIN')
            visible = _visible_rows(db, _microseconds(ctx.now()), item_id)
        return visible if inspect_state(ctx) == view else []
    with _clean_pool(ctx, view) as (db, _), db:
        db.execute('BEGIN')
        return _visible_rows(db, _microseconds(ctx.now()), item_id) if view['mode'] == 'on' else []


def rows(ctx, *, readonly=False) -> list[dict]:
    """Read pending lessons for local review."""
    return _read(ctx, readonly)


def detail(ctx, item_id: str, *, readonly=False) -> dict | None:
    """Read one lesson with the same deadline and recovery as the list."""
    if not _hex(item_id, 32):
        raise StoreError('invalid_request')
    return next(iter(_read(ctx, readonly, item_id)), None)


@contextmanager
def _change(ctx, item_id, revision):
    if not _hex(item_id, 32) or type(revision) is not int or not 0 < revision < 2**63:
        raise StoreError('invalid_request')
    view = inspect_state(ctx)
    if view['mode'] != 'on' or not _writable(ctx):
        raise StoreError('config_error')
    with _clean_pool(ctx, view, recover=False) as (db, _), db:
        db.execute('BEGIN IMMEDIATE')
        now = _microseconds(ctx.now())
        row = db.execute('SELECT * FROM suggestions WHERE id=? AND expires_at>?', (item_id, now)).fetchone()
        if row is None:
            raise StoreError('expired')
        if row['revision'] != revision or _pending(db, ctx, row):
            raise StoreError('conflict')
        yield db, row


def edit(ctx, item_id: str, revision: int, text: str) -> dict:
    """Edit the shown revision from the authenticated web action."""
    with _change(ctx, item_id, revision) as (db, row):
        scope = 'global' if row['scope_key'] == 'global' else 'project'
        try:
            _payload_schema('suggest', {'text': text, 'destination': row['destination']}, scope)
            normalized = normalize(text)
            if not normalized:
                raise ValueError
        except ValueError:
            raise StoreError('invalid_request') from None
        reason = _scan(ctx, text)
        if reason is None and scope == 'global':
            reason = _scope_reason(ctx, None, normalized)
        if reason:
            raise StoreError(reason)
        now = _microseconds(ctx.now())
        if row['expires_at'] <= now:
            raise StoreError('expired')
        try:
            changed = db.execute(
                'UPDATE suggestions SET text=?, normalized=?, edited_at=?, revision=revision+1 '
                'WHERE id=? AND revision=? AND expires_at>?',
                (text.strip(), normalized, now, item_id, revision, now))
        except sqlite3.IntegrityError:
            raise StoreError('conflict') from None
        if changed.rowcount != 1:
            raise StoreError('conflict')
        return _visible_rows(db, now, item_id)[0]


def reject(ctx, item_id: str, revision: int) -> None:
    """Discard the shown revision from the authenticated web action."""
    with _change(ctx, item_id, revision) as (db, row):
        now = _microseconds(ctx.now())
        if row['expires_at'] <= now:
            raise StoreError('expired')
        consume_suggestion_requests(db, item_id)
        removed = db.execute('DELETE FROM suggestions WHERE id=? AND revision=? AND expires_at>?',
                             (item_id, revision, now))
        if removed.rowcount != 1:
            raise StoreError('conflict')
