"""Content-free selective write results and their independent fault markers."""
from contextlib import closing, contextmanager
import os
import sqlite3
import stat

from beyin_v3_selection_state import Context, _digest, _directory, _hex, _root, inspect_state


_SUCCESS = ('written', 'queued', 'suggested', 'unchanged')
_ERRORS = frozenset({
    'config_error', 'session_unverified', 'invalid_request', 'storage_error',
    'lock_timeout', 'internal_error',
})
_PENDING = 'source_written_pending_index'
_REASONS = {status: {status} for status in _SUCCESS} | {
    'skipped': {'no_save', 'transient', 'ambiguous_scope', 'conflict', 'expired',
                'sensitive', 'session_closed'},
    'error': _ERRORS,
    'partial': {_PENDING},
}
_TARGETS = frozenset({
    'none', 'global_rule', 'project_rule', 'preference', 'note', 'task', 'receipt', 'suggestion',
})


def _safe_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_reparse_tag', 0)):
        raise ValueError
    if os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ValueError
    return True


@contextmanager
def _fault_store(ctx, *, create):
    # A surviving configuration or marker must prove the vault/state pair.
    # No directory is created and no vault lock is requested here.
    view = inspect_state(ctx)
    if not (view['vault_id'] and view['selective']):
        raise ValueError
    directory = ctx.state / 'selective'
    if os.name == 'posix':
        info = directory.lstat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError
    if _root(ctx.state) != view['roots']['state'] or _directory(directory) != view['selective']:
        raise ValueError
    path = directory / 'faults.sqlite3'
    if create and not _safe_file(path):
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
    if not _safe_file(path):
        raise ValueError
    for suffix in ('-journal', '-wal', '-shm'):
        _safe_file(path.with_name(path.name + suffix))
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0.25)) as db, db:
        yield db, view['vault_id']


def _fault_key(vault_id, harness, session, reason):
    """Hash the original session identity. An absent session uses the client scope."""
    if not isinstance(harness, str) or (session is not None and not isinstance(session, str)):
        raise ValueError
    return (vault_id, _digest(harness.encode('utf-8')),
            _digest(session.encode('utf-8')) if session else '', reason)


def _record_fault(ctx, harness, session, reason, ref):
    try:
        with _fault_store(ctx, create=True) as (db, vault_id):
            key = _fault_key(vault_id, harness, session, reason)
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS faults (
                vault_id TEXT NOT NULL, harness TEXT NOT NULL, session TEXT NOT NULL,
                reason TEXT NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY (vault_id, harness, session, reason, source)
            ) WITHOUT ROWID''')
            active = db.execute(
                'SELECT 1 FROM faults WHERE vault_id=? AND harness=? AND session=? AND reason=? LIMIT 1',
                key,
            ).fetchone()
            db.execute(
                'INSERT INTO faults VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING',
                (*key, _digest(ref.encode('ascii')) if ref else ''),
            )
        return active is None
    except (OSError, ValueError, sqlite3.Error):
        # The caller can still show a warning when this store cannot commit.
        return True


def outcome(ctx: Context, harness: str, session: str | None, status: str, reason: str,
            target_kind: str, *, ref=None) -> dict:
    """Build the public result. A reference is a server-issued 128-bit hex token."""
    if not isinstance(status, str) or not isinstance(reason, str) or reason not in _REASONS.get(status, ()):
        status, reason = 'error', 'internal_error'
    if not isinstance(target_kind, str) or target_kind not in _TARGETS:
        target_kind = 'none'
    ref = ref if status in ('written', 'partial') and _hex(ref, 32) else None
    result = {'status': status, 'reason': reason, 'notify': False, 'target_kind': target_kind}
    if ref is not None:
        result['ref'] = ref
    if status in ('error', 'partial'):
        result['notify'] = _record_fault(ctx, harness, session, reason, ref)
    return result


def recovered(ctx: Context, harness: str, session: str | None, reason: str, *, ref=None) -> None:
    """Call after recovery is verified. Supply a distinct ref for each pending source."""
    if not isinstance(reason, str):
        return
    if reason == _PENDING:
        if ref is not None and not _hex(ref, 32):
            return
        # An unreferenced partial marker and named sources recover independently.
        source = _digest(ref.encode('ascii')) if ref is not None else ''
    elif reason in _ERRORS:
        source = ''
    else:
        return
    try:
        with _fault_store(ctx, create=False) as (db, vault_id):
            key = _fault_key(vault_id, harness, session, reason)
            db.execute(
                'DELETE FROM faults WHERE vault_id=? AND harness=? AND session=? AND reason=? AND source=?',
                (*key, source),
            )
    except (OSError, ValueError, sqlite3.Error):
        pass
