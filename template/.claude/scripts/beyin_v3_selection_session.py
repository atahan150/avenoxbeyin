"""Selective recording authority established by a client's native lifecycle events."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

import beyin_v3_notes as notes
from beyin_v3_kapi import fs_id
from beyin_v3_projects import canonical_directory
from beyin_v3_selection_result import outcome, recovered
from beyin_v3_selection_scope import _absolute_root, _within, resolve
from beyin_v3_selection_state import _digest, _directory, _encode, _hex, _root, inspect_state

_IDENTITY_ENV = {'claude': ('CLAUDE_CODE_SESSION_ID',),
                 'codex': ('CODEX_THREAD_ID', 'CODEX_SESSION_ID'),
                 'antigravity': ('ANTIGRAVITY_CONVERSATION_ID',)}
_LIFECYCLE = ('SessionStart', 'SessionEnd', 'PreCompact', 'Stop')
_OPT_OUT_EVENTS = {'claude': ('UserPromptSubmit',), 'codex': ('UserPromptSubmit',),
                   'antigravity': ('SessionStart', 'PreInvocation')}
_NATIVE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}')
_SHORT = re.compile(r'[0-9a-f]{24}', re.IGNORECASE)
_REFERENCE = re.compile(r's_[0-9a-f]{32}')
_ERRORS = (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error, notes.NoteConflict)
_BLOCK_SCHEMA = '''CREATE TABLE session_blocks (
    vault_id TEXT NOT NULL, harness TEXT NOT NULL, raw_digest TEXT NOT NULL,
    PRIMARY KEY (vault_id, harness, raw_digest)
) WITHOUT ROWID'''
_SCHEMA = (
    '''CREATE TABLE sessions (
        vault_id TEXT NOT NULL, harness TEXT NOT NULL, raw_digest TEXT NOT NULL,
        session TEXT NOT NULL UNIQUE, config_id TEXT NOT NULL, closed INTEGER NOT NULL,
        opening_roots TEXT NOT NULL, current_roots TEXT NOT NULL,
        project_id TEXT, binding_id TEXT, binding_generation INTEGER, digest_count INTEGER NOT NULL,
        PRIMARY KEY (vault_id, harness, raw_digest)
    )''',
    '''CREATE TABLE session_digests (
        vault_id TEXT NOT NULL, harness TEXT NOT NULL, raw_digest TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY (vault_id, harness, digest, raw_digest),
        FOREIGN KEY (vault_id, harness, raw_digest) REFERENCES sessions (vault_id, harness, raw_digest)
    )''',
    'CREATE INDEX session_digests_by_session ON session_digests (vault_id, harness, raw_digest)',
    _BLOCK_SCHEMA,
)


class _Unverified(ValueError):
    pass


def _native_id(value):
    return (isinstance(value, str) and _NATIVE_ID.fullmatch(value) is not None
            and not _REFERENCE.fullmatch(value) and value.lower() not in ('cli', 'manual', 'owner', 'unknown'))


def _hash(value):
    return _digest(value.encode('utf-8'))


def _environment_agrees(harness, digest):
    return all(_native_id(value) and _hash(value) == digest
               for key in _IDENTITY_ENV[harness] if (value := os.environ.get(key)))


def _file_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1
            or getattr(info, 'st_reparse_tag', 0)
            or (os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise ValueError
    return info.st_dev, info.st_ino


@contextmanager
def _store(ctx, view, *, write=False, create=False, blocks=False):
    directory = ctx.state / 'selective'
    if (not view.get('selective') or _root(ctx.state) != view['roots']['state']
            or _directory(directory) != view['selective']):
        raise ValueError
    if os.name == 'posix':
        info = directory.lstat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError
    path = directory / 'sessions.sqlite3'
    identity = _file_identity(path)
    if identity is None:
        if not create:
            yield None
            return
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            info = os.fstat(descriptor)
            identity = info.st_dev, info.st_ino
        finally:
            os.close(descriptor)
    for suffix in ('-journal', '-wal', '-shm'):
        _file_identity(path.with_name(path.name + suffix))
    mode = 'rw' if write else 'ro'
    connection = sqlite3.connect(f'{path.as_uri()}?mode={mode}', uri=True, timeout=0.15)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA trusted_schema=OFF')
        connection.execute('PRAGMA foreign_keys=ON')
        connection.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version == 0 and path.stat().st_size == 0:
            if not create:
                # An interrupted first opening may have reserved the file but committed no rows.
                yield None
                return
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute('PRAGMA user_version=2')
        elif version == 1 and blocks:
            connection.execute(_BLOCK_SCHEMA)
            connection.execute('PRAGMA user_version=2')
        elif version not in (1, 2):
            raise ValueError
        with connection:
            yield connection
            if (_file_identity(path) != identity or _directory(directory) != view['selective']
                    or _root(ctx.state) != view['roots']['state']):
                raise ValueError
    finally:
        connection.close()
    if create:
        notes._fsync_parent(path)


def _root_proof(paths):
    # The private ledger keeps the canonical spellings to recheck every workspace,
    # including those other than the command's cwd. Responses carry only opaque references.
    canonical = (canonical_directory(path) for path in paths)
    roots = {str(root): fs_id(root) for root in canonical}
    if not roots or not all(roots.values()):
        raise ValueError
    return _encode(roots).decode('ascii')


def _native_roots(harness, payload):
    values = payload.get('workspacePaths') if harness == 'antigravity' else [payload.get('cwd')]
    if not isinstance(values, list) or not values:
        raise ValueError
    return tuple(_absolute_root(value) for value in values)


def _verified_roots(proof):
    roots = tuple(_absolute_root(path) for path in json.loads(proof))
    if _root_proof(roots) != proof:
        raise ValueError
    return roots


def _row(connection, key):
    if connection is None:
        return None
    return connection.execute('SELECT * FROM sessions WHERE vault_id=? AND harness=? AND raw_digest=?', key).fetchone()


def _matching_digest(connection, view, harness, session, closed):
    base = (view['vault_id'], harness)
    if _SHORT.fullmatch(session):
        prefix = session.lower()
        rows = connection.execute('''SELECT DISTINCT s.raw_digest FROM session_digests d
            JOIN sessions s USING (vault_id, harness, raw_digest)
            WHERE d.vault_id=? AND d.harness=? AND d.digest BETWEEN ? AND ?
            AND (? OR s.closed=0) LIMIT 2''', (*base, prefix + '0' * 40, prefix + 'f' * 40, closed)).fetchall()
        return rows[0]['raw_digest'] if len(rows) == 1 else None
    if _REFERENCE.fullmatch(session):
        row = connection.execute('SELECT raw_digest FROM sessions WHERE vault_id=? AND harness=? AND session=?',
                                 (*base, session)).fetchone()
        return row['raw_digest'] if row else None
    return _hash(session)


def _record(connection, key, row):
    record = dict(row)
    record['closed'] = bool(row['closed'])
    record['digests'] = tuple(alias['digest'] for alias in connection.execute(
        'SELECT digest FROM session_digests WHERE vault_id=? AND harness=? AND raw_digest=? ORDER BY digest', key))
    if (key[2] not in record['digests'] or len(record['digests']) != row['digest_count']
            or not all(_hex(digest, 64) for digest in record['digests'])):
        raise ValueError
    record['binding'] = ({'id': row['binding_id'], 'generation': row['binding_generation']}
                         if row['binding_id'] is not None else None)
    return record


def _lookup(ctx, view, harness, session, closed=False, *, strict=False):
    if (not isinstance(harness, str) or harness not in _IDENTITY_ENV or not view.get('vault_id')
            or not (_native_id(session) or isinstance(session, str) and _REFERENCE.fullmatch(session))):
        return None
    try:
        with _store(ctx, view) as connection:
            if connection is None:
                return None
            digest = _matching_digest(connection, view, harness, session, closed)
            if digest is None or not _environment_agrees(harness, digest):
                return None
            key = (view['vault_id'], harness, digest)
            row = _row(connection, key)
            if row is None or (not closed and (row['closed'] or row['config_id'] != view['config_id'])):
                return None
            return _record(connection, key, row)
    except _ERRORS:
        if strict:
            raise
        return None


def lookup(ctx, harness, session, *, closed=False):
    """Resolve a raw identity, opaque reference or unique receipt prefix in this vault.

    The closed lookup also serves historical opt-outs. It must never grant a write.
    """
    return _lookup(ctx, inspect_state(ctx), harness, session, closed)


def _has_block(connection, key):
    return (connection is not None and connection.execute('PRAGMA user_version').fetchone()[0] == 2
            and connection.execute('SELECT 1 FROM session_blocks WHERE vault_id=? AND harness=? AND raw_digest=?',
                                   key).fetchone() is not None)


def _write_block(ctx, view, key):
    # Caller holds the vault lock and has rechecked the vault and identity.
    with _store(ctx, view, write=True, create=True, blocks=True) as connection:
        return bool(connection.execute('INSERT INTO session_blocks VALUES (?, ?, ?) ON CONFLICT DO NOTHING',
                                       key).rowcount)


def _legacy_marker(ctx, connection, view, key, row):
    from beyin_v3_hook import reminder_opt_out
    folder = ctx.state / 'receipt-reminders'
    digests = _record(connection, key, row)['digests']
    for digest in digests:
        if reminder_opt_out(folder, digest, strict=True):
            return digest
    ambiguous = False
    for prefix in sorted({digest[:24] for digest in digests}):
        if not reminder_opt_out(folder, prefix, strict=True):
            continue
        if _matching_digest(connection, view, key[1], prefix, True) == key[2]:
            return prefix
        ambiguous = True
    if ambiguous:
        raise _Unverified  # A short marker cannot be attributed to either conversation.
    return None


def _blocked(ctx, view, key, *, missing):
    with _store(ctx, view) as connection:
        if _has_block(connection, key):
            return True
        row = _row(connection, key)
        if row is None:
            return missing
        marker = _legacy_marker(ctx, connection, view, key, row)
        if marker is None:
            return False
    # Recheck the marker's attribution under the publication lock. A cleanup
    # after observation does not undo the opt-out that the marker proved.
    try:
        with notes.vault_locked(ctx.vault, timeout=0.15):
            if inspect_state(ctx) != view:
                raise _Unverified
            with _store(ctx, view) as connection:
                if _has_block(connection, key):
                    return True
                row = _row(connection, key)
                if row is None:
                    raise _Unverified
                digests = _record(connection, key, row)['digests']
                if _SHORT.fullmatch(marker):
                    if _matching_digest(connection, view, key[1], marker, True) != key[2]:
                        raise _Unverified
                elif marker not in digests:
                    raise _Unverified
            _write_block(ctx, view, key)
    except _Unverified:
        raise
    except _ERRORS:
        pass  # A failed migration does not undo the opt-out already observed for this event.
    return True


def blocked(ctx, record: dict) -> bool:
    """Refresh a session's durable opt-out, denying publication on uncertainty."""
    view = inspect_state(ctx)
    try:
        key = (record['vault_id'], record['harness'], record['raw_digest'])
        if key[0] != view['vault_id'] or not view.get('vault_id') or key[1] not in _IDENTITY_ENV:
            return True
        return _blocked(ctx, view, key, missing=True)
    except (*_ERRORS, KeyError):
        return True


def _status(view):
    generation = ({'config_id': view['config_id'], 'generation': view['generation']}
                  if view['config_id'] is not None else None)
    return {'mode': view['mode'], 'generation': generation, 'can_write': False}


def _selection_status(ctx, view, record, cwd):
    result = _status(view)
    if record is None or cwd is None:
        return result
    try:
        directory = canonical_directory(_absolute_root(str(cwd)))
        roots = _verified_roots(record['current_roots'])
        if not any(_within(directory, root) for root in roots):
            return result
        binding = record['binding']
        if binding is not None:
            try:
                opened = _verified_roots(record['opening_roots'])
            except _ERRORS:
                opened = ()
            target = resolve(ctx, roots, directory) if opened else None
            original = (resolve(ctx, opened, opened[0]) if target and opened != roots else target)
            if all(t and t['project_id'] == record['project_id'] and t['binding'] == binding
                   for t in (target, original)):
                result['binding'] = binding
        can_write = view['mode'] == 'on' and not blocked(ctx, record)
        if inspect_state(ctx) != view or _root_proof(roots) != record['current_roots']:
            return _status(inspect_state(ctx))
        result.update(session=record['session'], can_write=can_write)
    except _ERRORS:
        return _status(view)
    return result


def selection_status(ctx, harness, session, cwd: Path) -> dict:
    """Refresh metadata without creating a session, moving a root or granting a new project."""
    view = inspect_state(ctx)
    if not isinstance(session, str) or _SHORT.fullmatch(session):
        return _status(view)
    return _selection_status(ctx, view, _lookup(ctx, view, harness, session), cwd)


def _human_event(harness, native, payload):
    if (payload.get('no_memory') is True or os.environ.get('BEYIN_V3_SKIP') == '1'
            or os.environ.get('BEYIN_V3_INTERNAL')
            or any(payload.get(field) for field in ('agent_id', 'parent_session_id', 'is_subagent',
                                                     'parentConversationId', 'isSubagent'))):
        return False
    from beyin_v3_hook import (HARNESS_SYNTHETIC_PROMPT_PREFIXES, SYNTHETIC_ORIGIN_KINDS,
                               _antigravity_nonhuman_turn, antigravity_abnormal_stop, prompt_text)
    origin = payload.get('origin')
    kind = origin.get('kind') if isinstance(origin, dict) else origin
    if isinstance(kind, str) and (kind in SYNTHETIC_ORIGIN_KINDS or kind in ('subagent', 'worker')):
        return False
    message = payload.get('lastUserInput') if harness == 'antigravity' else prompt_text(payload)
    if (kind != 'human' and isinstance(message, str)
            and message.lstrip().startswith(HARNESS_SYNTHETIC_PROMPT_PREFIXES)):
        return False
    if harness == 'antigravity':
        if any(payload.get(field, native) != native for field in ('hookEventName', 'hook_event_name')):
            return False
        if native == 'SessionStart':
            supplied = payload.get('hookEventName', payload.get('hook_event_name'))
            return supplied == native and isinstance(message, str) and bool(message.strip())
        if native == 'PreInvocation':
            return (type(payload.get('invocationNum')) is int and payload['invocationNum'] == 0
                    and isinstance(message, str) and bool(message.strip())
                    and not _antigravity_nonhuman_turn(payload, native))
        if native == 'Stop':
            return (payload.get('fullyIdle') is True and not antigravity_abnormal_stop(payload)
                    and not _antigravity_nonhuman_turn(payload, native))
        return True
    return payload.get('hook_event_name') == native and os.environ.get('BEYIN_MODEL_RUNNER') != 'antigravity'


def _event_identity(harness, payload):
    native_field, other_field = ('conversationId', 'session_id') if harness == 'antigravity' else ('session_id', 'conversationId')
    raw = payload.get(native_field)
    if (not _native_id(raw) or payload.get(other_field, raw) != raw
            or not _environment_agrees(harness, _hash(raw))):
        return None
    return raw


def event_opt_out(ctx, harness, native, payload, *, known_root=False):
    """Handle a tag delivered by a native adapter before it normalizes the event."""
    if native not in _OPT_OUT_EVENTS.get(harness, ()):
        return None
    from beyin_v3_hook import has_opt_out, prompt_text
    text = payload.get('lastUserInput') if harness == 'antigravity' else prompt_text(payload)
    if not has_opt_out(text) or not _human_event(harness, native, payload):
        return None
    raw = _event_identity(harness, payload)
    if raw is None:
        return None
    view = inspect_state(ctx)
    if view['mode'] == 'legacy':
        return None
    if known_root:
        # A bridge with a detached grant may still block its established session.
        # Unrelated sessions running the global hook have no authority in this vault.
        try:
            if not view.get('vault_id'):
                return None
            with _store(ctx, view) as connection:
                row = _row(connection, (view['vault_id'], harness, _hash(raw)))
            if row is None or _root_proof(_native_roots(harness, payload)) != row['current_roots']:
                return None
        except _ERRORS:
            return None
    return block_session(ctx, harness, raw, native_event=(native, payload, known_root))


def event_access(ctx, harness, payload):
    """Choose normal, blocked or read-only handling for an original hook event."""
    view = inspect_state(ctx)
    if view['mode'] == 'legacy':
        return 'normal'
    restricted = view['mode'] != 'off'
    raw = _event_identity(harness, payload)
    if raw is None or not view.get('vault_id'):
        return 'read_only' if restricted else 'normal'
    try:
        blocked_event = _blocked(ctx, view, (view['vault_id'], harness, _hash(raw)), missing=None)
    except _ERRORS:
        return 'read_only'
    if blocked_event:
        return 'blocked'
    if view['mode'] == 'config_error' or (blocked_event is None and restricted):
        return 'read_only'
    return 'normal'


def block_session(ctx, harness, session, *, native_event=None) -> dict:
    """Persist an opt-out from a native adapter or a verified, bodyless session request."""
    view = inspect_state(ctx)
    identity = None
    fault_scope = None
    try:
        if view['mode'] == 'legacy':
            return outcome(ctx, harness, None, 'skipped', 'no_save', 'none')
        if not view.get('vault_id') or not view.get('selective'):
            return outcome(ctx, harness, None, 'error', 'config_error', 'none')
        if not isinstance(harness, str) or harness not in _IDENTITY_ENV or not isinstance(session, str):
            raise _Unverified
        if native_event is None:
            if _SHORT.fullmatch(session):
                raise _Unverified
            if _native_id(session) or _REFERENCE.fullmatch(session):
                fault_scope = _hash(session)
            record = _lookup(ctx, view, harness, session, closed=True, strict=True)
            if record is None:
                raise _Unverified
            identity = record['raw_digest']
            try:
                proof = record['current_roots']
                roots = _verified_roots(proof)
            except _ERRORS:
                raise _Unverified from None
        else:
            native, payload, known_root = native_event
            if native not in _OPT_OUT_EVENTS[harness] or _event_identity(harness, payload) != session:
                raise _Unverified
            identity = _hash(session)
            try:
                roots = _native_roots(harness, payload)
                proof = _root_proof(roots)
            except _ERRORS:
                raise _Unverified from None
        key = (view['vault_id'], harness, identity)
        with notes.vault_locked(ctx.vault, timeout=0.15):
            if inspect_state(ctx) != view:
                raise ValueError
            if _root_proof(roots) != proof:
                raise _Unverified
            with _store(ctx, view) as connection:
                row = _row(connection, key)
                if native_event is None:
                    if row is None or row['current_roots'] != proof or row['session'] != record['session']:
                        raise _Unverified
                else:
                    if known_root and (row is None or proof != row['current_roots']):
                        raise _Unverified
                    if row is not None:
                        current, prior = json.loads(proof), json.loads(row['current_roots'])
                        if any(path in prior and prior[path] != inode for path, inode in current.items()):
                            raise _Unverified
            changed = _write_block(ctx, view, key)
    except _Unverified:
        reason = 'session_unverified'
    except notes.NoteConflict:
        reason = 'lock_timeout'
    except _ERRORS:
        reason = 'storage_error'
    else:
        for reason in ('lock_timeout', 'storage_error', 'session_unverified'):
            recovered(ctx, harness, identity, reason)
            if fault_scope is not None and fault_scope != identity:
                recovered(ctx, harness, fault_scope, reason)
        return outcome(ctx, harness, identity, 'written' if changed else 'unchanged',
                       'written' if changed else 'unchanged', 'none')
    return outcome(ctx, harness, identity or fault_scope, 'error', reason, 'none')


def _genuine_start(harness, native, payload):
    if native != 'SessionStart':
        return False
    source = payload.get('source')
    if harness == 'antigravity':
        return source not in ('resume', 'compact', 'clear')
    return source == 'startup' or (harness == 'claude' and source == 'clear')


def _has_alias(connection, key, alias):
    return alias is None or connection.execute('''SELECT 1 FROM session_digests
        WHERE vault_id=? AND harness=? AND raw_digest=? AND digest=?''', (*key, alias)).fetchone() is not None


def _needs_update(connection, row, key, native, proof, alias, opening):
    if row is None:
        return opening
    if row['closed'] or (opening and row['current_roots'] != proof):
        return False
    if native == 'SessionEnd':
        return True
    return proof is not None and (row['current_roots'] != proof or not _has_alias(connection, key, alias))


def _record_event(ctx, view, key, native, roots, proof, alias, opening):
    with _store(ctx, view) as connection:
        existing = _row(connection, key)
        if not _needs_update(connection, existing, key, native, proof, alias, opening):
            return
    with notes.vault_locked(ctx.vault, timeout=0.15):
        if inspect_state(ctx) != view or (roots and _root_proof(roots) != proof):
            raise ValueError
        with _store(ctx, view) as connection:
            existing = _row(connection, key)
            if not _needs_update(connection, existing, key, native, proof, alias, opening):
                return
        create = existing is None
        target = resolve(ctx, roots, roots[0]) if create else None
        if roots and _root_proof(roots) != proof:
            raise ValueError
        with _store(ctx, view, write=True, create=create) as connection:
            if create:
                binding = target['binding'] if target else {}
                connection.execute('INSERT INTO sessions VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 1)',
                                   (*key, 's_' + secrets.token_hex(16), view['config_id'], proof, proof,
                                    target['project_id'] if target else None, binding.get('id'), binding.get('generation')))
                connection.execute('INSERT INTO session_digests VALUES (?, ?, ?, ?)', (*key, key[2]))
            elif native == 'SessionEnd':
                connection.execute('UPDATE sessions SET closed=1 WHERE vault_id=? AND harness=? AND raw_digest=?', key)
            elif existing['current_roots'] != proof:
                connection.execute('UPDATE sessions SET current_roots=? WHERE vault_id=? AND harness=? AND raw_digest=?',
                                   (proof, *key))
            if alias is not None and (proof is not None or native == 'SessionEnd'):
                inserted = connection.execute('INSERT INTO session_digests VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING',
                                              (*key, alias)).rowcount
                if inserted:
                    connection.execute('''UPDATE sessions SET digest_count=digest_count+1
                        WHERE vault_id=? AND harness=? AND raw_digest=?''', key)


def observe(ctx, harness: str, native: str, payload: dict, *, bridge_scope=None) -> dict | None:
    """Observe an installed adapter's original event before it normalizes the payload."""
    forwarded = bridge_scope is not None and native in ('PreInvocation', 'PostToolUse')
    if harness not in _IDENTITY_ENV or (native not in _LIFECYCLE and not forwarded):
        return None
    view = inspect_state(ctx)
    if view['mode'] == 'legacy' or not _human_event(harness, native, payload):
        return None
    raw = _event_identity(harness, payload)
    if raw is None:
        return _status(view) if native == 'SessionStart' else None
    if not view.get('vault_id') or (view['mode'] == 'config_error' and native != 'SessionEnd'):
        return _status(view) if native == 'SessionStart' else None
    try:
        roots = () if native == 'SessionEnd' else _native_roots(harness, payload)
        proof = _root_proof(roots) if roots else None
        alias = _hash(json.dumps([bridge_scope, raw])) if bridge_scope is not None else None
        key = (view['vault_id'], harness, _hash(raw))
        opening = _genuine_start(harness, native, payload)
        _record_event(ctx, view, key, native, roots, proof, alias, opening)
        if native == 'SessionStart':
            # An original native ID may itself be 24 hexadecimal characters. The event knows
            # its type, while lookup must interpret a value of that length as a receipt prefix.
            with _store(ctx, view) as connection:
                row = _row(connection, key)
            if (row is not None and not row['closed'] and row['config_id'] == view['config_id']
                    and row['current_roots'] == proof):
                return selection_status(ctx, harness, row['session'], roots[0])
    except _ERRORS:
        pass  # A damaged or unwritable ledger cannot stop context or grant a write.
    return _status(view) if native == 'SessionStart' else None
