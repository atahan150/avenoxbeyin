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

_RECORD_TARGETS = {
    'global_rule': 'genel kuralı',
    'project_rule': 'proje kararını',
    'preference': 'günlük tercihi',
    'note': 'bilgi notunu',
    'task': 'iş kaydını',
    'receipt': 'iş sonucunu',
    'suggestion': 'hafıza önerisini',
}
_FAULT_TEXT = {
    'config_error': 'Hafıza ayarlarında sorun olduğu için',
    'session_unverified': 'Oturum doğrulanamadığı için',
    'invalid_request': 'Kayıt isteği geçersiz olduğu için',
    'storage_error': 'Yerel hafıza deposuna yazılamadığı için',
    'lock_timeout': 'Hafıza kilidi zamanında açılamadığı için',
    'internal_error': 'Hafıza işlemi beklenmedik bir hatayla karşılaştığı için',
}


def notice(result: dict) -> str:
    """Render a public result using only fixed text, never values from the request."""
    status = result.get('status')
    if status in ('error', 'partial') and result.get('notify') is not True:
        return ''
    if status == 'partial':
        return 'Kaynak yazıldı. Hafıza doğrulaması henüz tamamlanmadı.'
    if status == 'error':
        reason = result.get('reason')
        target = result.get('target_kind')
        why = _FAULT_TEXT.get(reason) if isinstance(reason, str) else None
        why = why or _FAULT_TEXT['internal_error']
        what = _RECORD_TARGETS.get(target) if isinstance(target, str) else None
        if reason == 'config_error' and target == 'project_rule':
            return f'Çalışma tamamlandı. {why} {what} kaydedemedim.'
        return f'{why} {what} kaydedemedim.' if what else f'{why} hafızaya yazamadım.'
    if status == 'queued':
        return 'Hafıza kaydı kuyrukta bekliyor.'
    if status == 'suggested':
        return 'Hafıza önerisi henüz onaylanmadı.'
    if result.get('target_kind') == 'none':
        return ''
    if status == 'written':
        return 'Hafıza kaydı yazıldı.'
    if status == 'unchanged':
        return 'Hafıza kaydı zaten güncel.'
    return ''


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
            target_kind: str, *, ref=None, fault_scope=None) -> dict:
    """Build the public result. A fault scope limits recovery without changing deduplication."""
    if not isinstance(status, str) or not isinstance(reason, str) or reason not in _REASONS.get(status, ()):
        status, reason = 'error', 'internal_error'
    if not isinstance(target_kind, str) or target_kind not in _TARGETS:
        target_kind = 'none'
    ref = ref if status in ('written', 'partial') and _hex(ref, 32) else None
    result = {'status': status, 'reason': reason, 'notify': False, 'target_kind': target_kind}
    if ref is not None:
        result['ref'] = ref
    if status in ('error', 'partial'):
        result['notify'] = _record_fault(ctx, harness, session, reason,
                                         fault_scope if status == 'error' else ref)
    return result


def recovered(ctx: Context, harness: str, session: str | None, reason: str, *, ref=None, fault_scope=None) -> None:
    """Clear one verified operation fault or the distinct pending source identified by ref."""
    if not isinstance(reason, str):
        return
    if reason == _PENDING:
        if ref is not None and not _hex(ref, 32):
            return
        # An unreferenced partial marker and named sources recover independently.
        source = _digest(ref.encode('ascii')) if ref is not None else ''
    elif reason in _ERRORS:
        source = _digest(fault_scope.encode('ascii')) if fault_scope else ''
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
