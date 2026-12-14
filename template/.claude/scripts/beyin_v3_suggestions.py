"""Keep unapproved, inferred lessons in the private selection store."""
from contextlib import closing, contextmanager, ExitStack, nullcontext
import json
import os
import secrets
import sqlite3
import stat

import beyin_v3_notes as notes
from beyin_v3_selection import _payload_schema, _scan, _validate, cli_error, evaluate
from beyin_v3_compact import _compact_lock, _LockError
from beyin_v3_selection_content import (
    _excluded, _new_item, _rule_source, _scope_reason, approved_note_source, knowledge_change, normalize, rule_change,
)
from beyin_v3_selection_publish import ApprovalRefused, _publication_ref, publish_approval, reconcile_pending
from beyin_v3_selection_scope import resolve
import beyin_v3_selection_session as sessions
from beyin_v3_selection_result import outcome, recovered
from beyin_v3_selection_state import _encode, _hex, _root, inspect_state
from beyin_v3_selection_store import (
    _EPOCH, _MICROSECOND, _RETENTION, _SUGGESTION_SOURCES, StoreError, _microseconds, finish,
    consume_suggestion_requests, open_store, publication_key, purge_suggestions, read_publication, reserve,
)


def _pending(db, ctx, row):
    key = publication_key(db, ctx)
    ref = _publication_ref(key, 'suggestion', [row['id'], row['revision']])
    return read_publication(db, key, ref) is not None


def _save_lesson(db, ctx, request, decision, normalized, reference):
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
    proof = {'harness': request['selection']['harness'], 'session': decision['session'], 'reference': reference,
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
                original = sessions.lookup(ctx, harness, selection['session'])
                if original is None or original['raw_digest'] != session:
                    return cli_error('session_unverified')
                with closing(open_store(ctx)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    result = _save_lesson(db, ctx, request, checked, normalize(payload['text']), original['session'])
                if result['status'] == 'suggested':
                    recovered(ctx, harness, session, 'storage_error', fault_scope='suggestion')
                    recovered(ctx, harness, session, 'lock_timeout', fault_scope='suggestion')
    except (notes.NoteConflict, TimeoutError):
        result = {'status': 'error', 'reason': 'lock_timeout'}
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        result = {'status': 'error', 'reason': 'storage_error'}
    if 'notify' in result:
        return result
    status = result['status']
    return outcome(ctx, harness, session, status, result.get('reason', status), 'suggestion',
                   fault_scope='suggestion')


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


def edit(ctx, item_id: str, revision: int, text: str, *, target=None) -> dict:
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
        if reason is None and (scope == 'global' or target is not None):
            reason = _scope_reason(ctx, target, normalized)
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


def _source_verdict(ctx, view, proof, scope):
    """Use the original digest, never a short identifier or the web process's cwd."""
    try:
        harness, digest = proof['harness'], proof['session']
        if harness not in sessions._IDENTITY_ENV or not _hex(digest, 64):
            return 'source_unverified', None
        key = (view['vault_id'], harness, digest)
        with sessions._store(ctx, view) as db:
            if sessions._has_block(db, key):
                return 'source_blocked', None
            row = sessions._row(db, key)
            if row is None:
                return 'source_unverified', None
            if sessions._legacy_marker(ctx, db, view, key, row):
                return 'source_blocked', None
            record = sessions._record(db, key, row)
        # Closure is deliberately irrelevant. A recovered configuration or a
        # different original session cannot lend authority to an old source.
        if (record['config_id'] != view['config_id']
                or proof.get('reference', record['session']) != record['session']):
            return 'source_unverified', None
        if scope == 'global':
            return ('source_unverified', None) if proof['binding'] is not None else (None, None)
        binding = proof['binding']
        if not binding or binding != record['binding'] or scope != 'project:' + (record['project_id'] or ''):
            return 'source_unverified', None
        opened = sessions._verified_roots(record['opening_roots'])
        current = sessions._verified_roots(record['current_roots'])
        target = resolve(ctx, current, current[0])
        original = target if opened == current else resolve(ctx, opened, opened[0])
        if (target is None or original != target or target['binding'] != binding
                or target['project_id'] != record['project_id']):
            return 'source_unverified', None
        return None, target
    except (*sessions._ERRORS, KeyError, TypeError):
        return 'source_unverified', None


def _review_sources(ctx, view, row):
    verdicts = [_source_verdict(ctx, view, proof, row['scope_key']) for proof in row['provenance']]
    if not verdicts:
        return 'source_unverified', None
    reasons, targets = zip(*verdicts)
    if 'source_blocked' in reasons:
        return 'source_blocked', None
    if any(reasons):
        return 'source_unverified', None
    # Each source has proved the same project identity. Separate workspace roots
    # can legitimately reach that project through different original bindings.
    return None, targets[0]


def _destination(ctx, row, project):
    """Pin the resolved destination and the identity of its parent at display time."""
    if row['destination'] == 'knowledge':
        source = approved_note_source(row['id'], project)
    else:
        try:
            source = _rule_source(ctx, project)
        except (OSError, RuntimeError):
            raise ApprovalRefused('storage_error') from None
        if source is None:
            raise ApprovalRefused('conflict')
    return source, _root((ctx.vault / source).parent)


def review_views(ctx, *, readonly=False, edited=None):
    """Separate browser-visible fields from the evidence kept in its server-side grant."""
    view = inspect_state(ctx)
    visible = rows(ctx, readonly=readonly) if edited is None else [edited]
    if not visible:
        return []
    if inspect_state(ctx) != view:
        raise StoreError('conflict')
    can_write = not readonly and _writable(ctx)
    pending = set()
    if can_write:
        with closing(open_store(ctx, readonly=True)) as db, db:
            db.execute('BEGIN')
            pending = {row['id'] for row in visible if _pending(db, ctx, row)}
    result = []
    for row in visible:
        reason, target = _review_sources(ctx, view, row)
        shown = {'row': row, 'state': view, 'target': target}
        display = {key: row[key] for key in ('id', 'revision', 'text', 'destination', 'count', 'first_at',
                                             'last_at', 'edited_at', 'expires_at')}
        display.update(scope='global' if row['scope_key'] == 'global' else 'project',
                       project=target['project'] if target else None,
                       sources=sorted({proof['harness'] for proof in row['provenance']}))
        actions = ()
        if can_write and row['id'] not in pending:
            actions = ('reddet',)
            if not reason:
                actions += ('duzenle',)
                try:
                    shown['destination'] = _destination(ctx, row, target)
                except (ApprovalRefused, OSError, ValueError):
                    pass
                else:
                    actions += ('onayla',)
        result.append((display, shown, actions))
    return result


def _current_review(ctx, shown):
    shown['live_session']()
    view = inspect_state(ctx)
    if view['mode'] == 'config_error' or not _writable(ctx):
        raise ApprovalRefused('config_error')
    if view != shown['state'] or view['mode'] != 'on':
        raise ApprovalRefused('conflict')
    with closing(open_store(ctx, readonly=True)) as db, db:
        db.execute('BEGIN')
        current = next(iter(_visible_rows(db, _microseconds(ctx.now()), shown['row']['id'])), None)
    if current is None:
        raise ApprovalRefused('expired')
    if current != shown['row']:
        raise ApprovalRefused('conflict')
    return view, current


def _authorize_source(ctx, shown, view, row):
    reason, target = _review_sources(ctx, view, row)
    if reason:
        raise ApprovalRefused(reason)
    if target != shown['target']:
        raise ApprovalRefused('source_unverified')
    return target


def _approve(ctx, shown, view, row, target):
    destination = row['destination']
    payload = {'text': row['text']}
    try:
        _payload_schema('suggest', {**payload, 'destination': destination},
                        'project' if target else 'global')
    except ValueError:
        raise ApprovalRefused('invalid_request') from None
    if reason := _scan(ctx, payload):
        raise ApprovalRefused(reason)
    if reason := _scope_reason(ctx, target, row['text']):
        raise ApprovalRefused(reason)

    source, parent_identity = _destination(ctx, row, target)
    if (source, parent_identity) != shown['destination']:
        raise ApprovalRefused('conflict')
    parent = (ctx.vault / source).parent
    if destination == 'knowledge':
        change = knowledge_change(ctx, target, 'note_create', payload, approval_id=row['id'])
        kind = 'note'
    else:
        kind = 'project_rule' if target else 'global_rule'
        try:
            _new_item(row['text'])
        except ValueError:
            raise ApprovalRefused('invalid_request') from None
        if _excluded(ctx, source):
            raise ApprovalRefused('sensitive')
        if target is None and parent_identity is None:
            # The strict resolver only permits an absent default directory.
            parent.mkdir(mode=0o700)
            parent_identity = _root(parent)
        with _compact_lock(parent) if target is None else nullcontext():
            if _destination(ctx, row, target) != (source, parent_identity):
                raise ApprovalRefused('conflict')
            change = rule_change(ctx, target, 'rule_add', payload)
            if change.get('reason') == 'unchanged':
                current_view, current = _current_review(ctx, shown)
                _authorize_source(ctx, shown, current_view, current)
                # A matching rule already exists. Retire the shown row using
                # the same conditional cleanup as a rejection.
                reject(ctx, row['id'], row['revision'])
                return outcome(ctx, row['provenance'][0]['harness'], None, 'unchanged', 'unchanged', kind)
    if 'reason' in change:
        raise ApprovalRefused(change['reason'])
    if change['target'] != source:
        raise ApprovalRefused('conflict')
    authority = {'target_kind': kind, 'target': source, 'project_target': target,
                 'generation': {name: view[name] for name in ('config_id', 'generation')},
                 'binding': [target, parent_identity]}

    def authorize():
        current_view, current = _current_review(ctx, shown)
        current_target = _authorize_source(ctx, shown, current_view, current)
        if parent_identity is not None and _root(parent) != parent_identity:
            raise ApprovalRefused('conflict')
        if kind == 'note' and knowledge_change(ctx, current_target, 'note_create', payload,
                                                approval_id=row['id']) != change:
            raise ApprovalRefused('conflict')
        # The publisher runs the final Markdown rule check on the prepared bytes.
        return authority

    return publish_approval(ctx, row, change, authority, authorize)


def suggestion_action(ctx, action: str, shown: dict, data: dict) -> dict:
    """Act on a server-consumed review grant under the vault's writer lock."""
    try:
        with notes.vault_locked(ctx.vault):
            view, row = _current_review(ctx, shown)
            with closing(open_store(ctx, readonly=True)) as db, db:
                db.execute('BEGIN')
                if _pending(db, ctx, row):
                    raise ApprovalRefused('conflict')
            if action == 'reddet':
                reject(ctx, row['id'], row['revision'])
                return {'status': 'rejected'}
            target = _authorize_source(ctx, shown, view, row)
            if action == 'duzenle':
                return edit(ctx, row['id'], row['revision'], data['text'], target=target)
            if action == 'onayla':
                return _approve(ctx, shown, view, row, target)
            raise ApprovalRefused('invalid_request')
    except (notes.NoteConflict, TimeoutError, _LockError):
        raise StoreError('lock_timeout') from None
