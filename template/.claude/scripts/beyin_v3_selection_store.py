"""Private SQLite state for first acceptance across direct writes, queue and suggestions."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import errno
from functools import lru_cache
import hmac
import json
import os
import secrets
import sqlite3
import stat
import sys

import beyin_v3_notes as notes
from beyin_v3_selection_state import _directory, _encode, _hex, _root, inspect_state


_DATABASE = 'suggestions.sqlite3'
_KEY_FILE = 'store-key.bin'
_HEADER = b'SQLite format 3\0'
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)
_FRESHNESS = timedelta(minutes=5)
_RETENTION = 2_592_000 * 1_000_000
_ROUTES = {
    'direct': {'preference_create', 'rule_add', 'rule_update', 'note_create', 'note_update',
               'task_create', 'task_update', 'receipt'},
    'queue': {'preference_create', 'note_create', 'note_update', 'task_create', 'task_update', 'receipt'},
    'suggestion': {'suggest'},
}
_FINISHED = {'written', 'queued', 'suggested', 'unchanged', 'skipped', 'pending', 'partial'}
_ERRORS = (OSError, ValueError, sqlite3.Error)
_SUGGESTION_SOURCES = """CREATE TABLE IF NOT EXISTS suggestion_sources (
    suggestion_id TEXT NOT NULL REFERENCES suggestions(id) ON DELETE CASCADE,
    proof TEXT NOT NULL, PRIMARY KEY (suggestion_id, proof)
) WITHOUT ROWID"""
# Retain the unused cutoff column for compatibility with existing version 1 stores.
_SCHEMA = (
    """CREATE TABLE identity (
           slot INTEGER PRIMARY KEY CHECK (slot = 1), vault_id TEXT NOT NULL,
           store_id TEXT NOT NULL, reject_issued_through INTEGER
       )""",
    """CREATE TABLE suggestions (
           id TEXT PRIMARY KEY, revision INTEGER NOT NULL, text TEXT NOT NULL,
           normalized TEXT NOT NULL, scope_key TEXT NOT NULL, destination TEXT NOT NULL,
           count INTEGER NOT NULL, first_at INTEGER NOT NULL, last_at INTEGER NOT NULL,
           edited_at INTEGER, expires_at INTEGER NOT NULL, UNIQUE (scope_key, normalized)
       )""",
    _SUGGESTION_SOURCES,
    """CREATE TABLE requests (
           vault_id TEXT NOT NULL, harness TEXT NOT NULL, request_id TEXT NOT NULL,
           fingerprint TEXT, status TEXT NOT NULL, accepted_at INTEGER NOT NULL,
           accept_until INTEGER NOT NULL, expires_at INTEGER,
           suggestion_id TEXT REFERENCES suggestions(id) ON DELETE SET NULL,
           PRIMARY KEY (vault_id, harness, request_id)
       ) WITHOUT ROWID""",
    "CREATE INDEX requests_expiry ON requests(accept_until)",
)


class StoreError(ValueError):
    """The common acceptance state cannot be verified."""


class _Connection(sqlite3.Connection):
    pass


def _microseconds(value):
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise StoreError
    return (value - _EPOCH) // _MICROSECOND


def _mac(key, domain, value):
    return hmac.digest(key, _encode([domain, value]), 'sha256').hex()


@lru_cache(maxsize=1)
def _windows_sid():
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.DWORD)]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    token, size = wintypes.HANDLE(), wintypes.DWORD()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        user = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, user, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.cast(user, ctypes.POINTER(ctypes.c_void_p))[0]
        text = wintypes.LPWSTR()
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return text.value
        finally:
            kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        kernel.CloseHandle(token)


def _windows_private(path, directory, *, create=False):
    import ctypes
    from ctypes import wintypes
    from beyin_v3_bridge import _windows_security_descriptor

    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    flags = 'OICI' if directory else ''
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    describe = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
    describe.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                         ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]
    set_security = advapi.SetNamedSecurityInfoW
    set_security.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    get_owner = advapi.GetSecurityDescriptorOwner
    get_owner.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    get_dacl = advapi.GetSecurityDescriptorDacl
    get_dacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(ctypes.c_void_p),
                         ctypes.POINTER(wintypes.BOOL)]

    def sddl(descriptor):
        text = wintypes.LPWSTR()
        if not describe(descriptor, 1, 5, ctypes.byref(text), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            owner, _, dacl = text.value.partition('D:')
            acl_flags, _, ace = dacl.partition('(')
            return owner, acl_flags, ace
        finally:
            kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))

    sid = _windows_sid()
    wanted = ctypes.c_void_p()
    if not convert(f'O:{sid}D:P(A;{flags};FA;;;{sid})', 1, ctypes.byref(wanted), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if create:
            owner, dacl = ctypes.c_void_p(), ctypes.c_void_p()
            present, defaulted = wintypes.BOOL(), wintypes.BOOL()
            if (not get_owner(wanted, ctypes.byref(owner), ctypes.byref(defaulted))
                    or not get_dacl(wanted, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted))):
                raise ctypes.WinError(ctypes.get_last_error())
            error = set_security(str(path), 1, 0x80000005, owner, None, dacl, None)
            if error:
                raise ctypes.WinError(error)
        own, _, allowed = sddl(wanted)
        actual = ctypes.create_string_buffer(_windows_security_descriptor(path, 5))
        owner, acl_flags, ace = sddl(actual)
        # SQLite creates side files with the single inheritable directory ACE.
        if not directory and ace.startswith('A;ID;'):
            ace = 'A;;' + ace.removeprefix('A;ID;')
        if owner != own or ace != allowed or directory and 'P' not in acl_flags:
            raise StoreError
    finally:
        kernel.LocalFree(wanted)


def _private(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or not info.st_ino or not directory and info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise StoreError
    if os.name == 'nt':
        _windows_private(path, directory)
    elif (info.st_uid != os.geteuid()
          or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)):
        raise StoreError
    else:
        _check_posix_acl(path)
    return info.st_dev, info.st_ino


def _check_posix_acl(path):
    if sys.platform == 'darwin':
        from beyin_v3_note_metadata import _DarwinAttributes
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            _DarwinAttributes().check_acl(fd)
        finally:
            os.close(fd)
        return
    if not hasattr(os, 'listxattr'):
        raise StoreError
    try:
        names = os.listxattr(path, follow_symlinks=False)
    except OSError as error:
        if error.errno not in (errno.EOPNOTSUPP, errno.ENOTSUP):
            raise
        return
    if {'system.posix_acl_access', 'system.posix_acl_default', 'system.nfs4_acl', 'system.richacl'} & set(names):
        raise StoreError


def _read_private(path, identity, limit):
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
             | getattr(os, 'O_BINARY', 0))
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != identity or info.st_nlink != 1:
            raise StoreError
        return stream.read(limit)


def _directory_for(ctx):
    directory = ctx.state / 'selective'
    if not _root(ctx.state) or not _root(ctx.vault) or ctx.state.is_relative_to(ctx.vault):
        raise StoreError
    if _private(directory, directory=True) is None:
        raise StoreError
    return directory


def _paths(directory):
    path = directory / _DATABASE
    return (directory / _KEY_FILE, path, *(path.with_name(path.name + suffix)
                                          for suffix in ('-journal', '-wal', '-shm')))


def _binding(ctx, vault_id, store):
    directory = _directory_for(ctx)
    key_path, path, journal, wal, shm = _paths(directory)
    identity, key_id = _private(path), _private(key_path)
    _private(journal)
    if _private(wal) or _private(shm) or identity is None or key_id is None or store is None:
        raise StoreError
    key = _read_private(key_path, key_id, 33)
    if (len(key) != 32 or _read_private(path, identity, len(_HEADER)) != _HEADER
            or not hmac.compare_digest(_mac(key, 'store', [vault_id, store['id'], identity]), store['proof'])):
        raise StoreError
    return path, identity, key


def valid_binding(ctx, vault_id, store, *, deep=False):
    """Command preflight uses the filesystem proof. Owner recovery can check SQLite too."""
    try:
        if deep:
            with closing(_connect(ctx, vault_id, store, readonly=True)):
                pass
        else:
            _binding(ctx, vault_id, store)
        return True
    except _ERRORS:
        return False


def recovery_evidence(ctx):
    directory = ctx.state / 'selective'
    evidence = []
    try:
        if not _root(ctx.state) or not _directory(directory):
            return None
        for path in _paths(directory):
            try:
                info = path.lstat()
            except FileNotFoundError:
                evidence.append(None)
            else:
                evidence.append((info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                 info.st_mtime_ns, info.st_ctime_ns))
    except (OSError, ValueError):
        return None
    return evidence


def _configure(db, *, readonly=False):
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA trusted_schema=OFF')
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA temp_store=MEMORY')
    db.execute('PRAGMA secure_delete=ON')
    db.execute('PRAGMA synchronous=FULL')
    if db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
        raise StoreError
    if readonly:
        db.execute('PRAGMA query_only=ON')


def _connect(ctx, vault_id, store, *, readonly=False):
    path, identity, _ = _binding(ctx, vault_id, store)
    access = 'ro' if readonly else 'rw'
    db = sqlite3.connect(f'{path.as_uri()}?mode={access}', uri=True, timeout=0.15, factory=_Connection)
    try:
        _configure(db, readonly=readonly)
        row = db.execute('SELECT vault_id, store_id, reject_issued_through FROM identity WHERE slot=1').fetchone()
        db.execute('SELECT vault_id, harness, request_id, fingerprint, status, accepted_at, accept_until, '
                   'expires_at, suggestion_id FROM requests LIMIT 0')
        db.execute('SELECT id, revision, text, normalized, scope_key, destination, count, first_at, last_at, '
                   'edited_at, expires_at FROM suggestions LIMIT 0')
        if (row is None or tuple(row)[:2] != (vault_id, store['id'])
                or row[2] is not None and type(row[2]) is not int
                or db.execute('PRAGMA user_version').fetchone()[0] != 1
                or [item[0] for item in db.execute('PRAGMA quick_check(1)')] != ['ok']
                or _binding(ctx, vault_id, store)[:2] != (path, identity)):
            raise StoreError
        db._store_binding = (vault_id, store, identity)
        return db
    except BaseException:
        db.close()
        raise


def open_store(ctx, *, readonly=False) -> sqlite3.Connection:
    """Open verified state only. Transactions and connection lifetime belong to the caller."""
    try:
        view = inspect_state(ctx)
        if view['mode'] not in ('on', 'off'):
            raise StoreError
        return _connect(ctx, view['vault_id'], view['store'], readonly=readonly)
    except _ERRORS:
        raise StoreError('config_error') from None


def _create_file(path, data):
    if os.name == 'nt':
        from beyin_v3_observations import open_private_new
        fd = open_private_new(path)
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if not _private(path):
        raise StoreError


def _prepare_store(ctx, vault_id, previous, *, first, recover, new_directory):
    """Only mode transitions can bootstrap or replace unverifiable acceptance state."""
    directory = ctx.state / 'selective'
    if os.name == 'nt' and (new_directory or recover and _directory(directory) and not any(directory.iterdir())):
        _windows_private(directory, True, create=True)
    directory = _directory_for(ctx)
    if previous is not None:
        try:
            with closing(_connect(ctx, vault_id, previous)):
                return previous
        except (StoreError, sqlite3.DatabaseError) as error:
            if not recover or (isinstance(error, sqlite3.Error)
                               and (getattr(error, 'sqlite_errorcode', 0) & 255) not in
                               (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR)):
                raise
    if not (first or recover):
        raise StoreError
    paths = _paths(directory)
    existing = tuple(path for path in paths if _private(path))
    if first and existing:
        raise StoreError
    for path in existing:
        path.unlink()
    key_path, path, *_ = paths
    key, store_id = secrets.token_bytes(32), secrets.token_hex(16)
    _create_file(key_path, key)
    _create_file(path, b'')
    with closing(sqlite3.connect(f'{path.as_uri()}?mode=rw', uri=True)) as db, db:
        db.execute('PRAGMA journal_mode=DELETE')
        _configure(db)
        db.execute('BEGIN IMMEDIATE')
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute('INSERT INTO identity (slot, vault_id, store_id) VALUES (1, ?, ?)', (vault_id, store_id))
        db.execute('PRAGMA user_version=1')
    notes._fsync_parent(path)
    identity = _private(path)
    return {'id': store_id, 'proof': _mac(key, 'store', [vault_id, store_id, identity])}


def _skip(reason):
    return {'accepted': False, 'status': 'skipped', 'reason': reason}


def reserve(db, ctx, request: dict, route: str, target: dict, *, resume=False) -> dict:
    """Recheck permission under the vault lock before inspecting or reserving a request key."""
    try:
        return _reserve(db, ctx, request, route, target, resume=resume)
    except _ERRORS:
        raise StoreError('config_error') from None


def _reserve(db, ctx, request, route, target, *, resume):
    from beyin_v3_selection import _issued_at, _lock_owner, _publication_target, _today_deadline, cli_error, evaluate

    if _lock_owner(ctx) is None or not isinstance(db, _Connection) or not db.in_transaction:
        raise StoreError
    if not isinstance(request, dict) or request.keys() != {'op', 'selection', 'payload'} or not isinstance(route, str):
        return cli_error()
    op, selection, payload = request['op'], request['selection'], request['payload']
    decision = evaluate(ctx, selection, op, payload, check_freshness=False, check_source=not resume)
    if not decision.get('accepted'):
        return decision
    if (decision['target'] or {}) != target or op not in _ROUTES.get(route, ()):
        return _skip('conflict')
    view = inspect_state(ctx)
    if view['mode'] != 'on' or selection['generation'] != {name: view[name] for name in ('config_id', 'generation')}:
        return _skip('conflict')
    vault_id, store = view['vault_id'], view['store']
    _, identity, key = _binding(ctx, vault_id, store)
    if getattr(db, '_store_binding', None) != (vault_id, store, identity):
        raise StoreError('config_error')
    clock = decision['accepted_at']
    now = _microseconds(clock)
    if route == 'suggestion':
        purge_suggestions(db, now)
    request_key = (vault_id, selection['harness'], selection['request_id'])
    previous = db.execute(
        'SELECT * FROM requests WHERE vault_id=? AND harness=? AND request_id=?', request_key).fetchone()
    issued = _issued_at(selection) if previous is None else None
    fresh = issued is not None and abs(clock - issued) <= _FRESHNESS
    expiry_us = None
    if fresh and selection['class'] == 'today' and not (resume and route == 'queue'):
        deadline = _today_deadline(issued, clock)
        if deadline is None:
            return _skip('expired')
        expiry_us = _microseconds(deadline[1])
    db.execute("DELETE FROM requests WHERE accept_until<=? AND status NOT IN ('pending', 'partial')", (now,))
    db.execute(
        """UPDATE requests SET fingerprint=NULL, expires_at=NULL, suggestion_id=NULL
           WHERE accept_until<=? AND fingerprint IS NOT NULL""", (now,))
    if previous is not None:
        expiry_us = previous['expires_at']
        if now >= previous['accept_until'] or expiry_us is not None and now >= expiry_us:
            return _skip('expired')
        if (not resume and previous['status'] in ('pending', 'partial')) or previous['fingerprint'] is None:
            return _skip('conflict')
    else:
        if resume and route == 'queue':
            return _skip('conflict')
        if not fresh:
            return _skip('expired')

    # Bind canonical policy and payload without retaining any user text or path.
    policy = {name: value for name, value in selection.items() if name != 'session'}
    source = _publication_target(ctx, op, payload, target or None, selection)
    fingerprint = _mac(key, 'request', [route, op, decision['session'], target, source, policy, payload, expiry_us])
    expires = ((_EPOCH + expiry_us * _MICROSECOND).isoformat(timespec='seconds').replace('+00:00', 'Z')
               if expiry_us is not None else None)
    if previous is not None:
        if not hmac.compare_digest(previous['fingerprint'], fingerprint):
            return _skip('conflict')
        result = {'accepted': False, 'status': 'unchanged', 'key': request_key,
                  'state': previous['status'], 'accepted_at': _EPOCH + previous['accepted_at'] * _MICROSECOND,
                  'expires_at': expires}
        if resume:
            result['accepted'] = previous['status'] in (
                {'reserved', 'pending', 'partial'} if route == 'direct' else {'queued', 'pending', 'partial'})
            result['publish_until'] = min(previous['accept_until'], expiry_us or previous['accept_until'])
        return result

    db.execute(
        """INSERT INTO requests (vault_id, harness, request_id, fingerprint, status,
                                 accepted_at, accept_until, expires_at)
           VALUES (?, ?, ?, ?, 'reserved', ?, ?, ?)""",
        (*request_key, fingerprint, now, now + _RETENTION, expiry_us))
    result = {'accepted': True, 'key': request_key, 'accepted_at': clock, 'expires_at': expires}
    if resume:
        result.update(state='reserved', publish_until=min(now + _RETENTION, expiry_us or now + _RETENTION))
    return result


def finish(db, key: tuple, status: str) -> None:
    """Record a writer's progress inside its transaction without recreating an acceptance."""
    if status not in _FINISHED or not isinstance(db, _Connection) or not db.in_transaction:
        raise StoreError('config_error')
    row = db.execute(
        """UPDATE requests SET status=? WHERE vault_id=? AND harness=? AND request_id=?
           AND (status IN ('reserved', 'queued', 'pending', 'partial') OR status=?)""",
        (status, *key, status))
    if row.rowcount != 1:
        raise StoreError('conflict')


def consume_suggestion_requests(db, item_id):
    """Remove acceptance details before the suggestion foreign key is detached."""
    db.execute(
        """UPDATE requests SET fingerprint=NULL, suggestion_id=NULL, expires_at=NULL,
                               status='consumed', accepted_at=0 WHERE suggestion_id=?""", (item_id,))


def purge_suggestions(db, now) -> int:
    """Remove expired lessons and their proofs, retaining only live used-key markers."""
    db.execute("DELETE FROM requests WHERE status IN ('suggested', 'consumed') AND accept_until<=?", (now,))
    # Earlier approved rows already lost their fingerprint, but retained the admission timestamp.
    db.execute("""UPDATE requests SET status='consumed', accepted_at=0, expires_at=NULL
                  WHERE status='suggested' AND suggestion_id IS NULL AND fingerprint IS NULL""")
    db.execute(
        """UPDATE requests SET fingerprint=NULL, suggestion_id=NULL, expires_at=NULL,
                               status='consumed', accepted_at=0
           WHERE suggestion_id IN (SELECT id FROM suggestions WHERE expires_at<=?)""", (now,))
    return db.execute('DELETE FROM suggestions WHERE expires_at<=?', (now,)).rowcount


def publication_key(db, ctx):
    vault_id, store, identity = db._store_binding
    _, current, key = _binding(ctx, vault_id, store)
    if current != identity:
        raise StoreError('config_error')
    return key


def _has_publications(db):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='publications'").fetchone()


def pending_refs(ctx) -> tuple[str, ...]:
    """List only opaque references from the existing verified store, without a writer lock."""
    view = inspect_state(ctx)
    if view['mode'] not in ('on', 'off') or view['store'] is None:
        return ()
    with closing(open_store(ctx, readonly=True)) as db, db:
        db.execute('BEGIN')
        if not _has_publications(db):
            return ()
        refs = tuple(ref for ref, in db.execute('SELECT ref FROM publications ORDER BY ref'))
        if not all(_hex(ref, 32) for ref in refs):
            raise StoreError('config_error')
        return refs


def read_publication(db, key, ref):
    if not _has_publications(db):
        return None
    row = db.execute('SELECT route, marker, proof FROM publications WHERE ref=?', (ref,)).fetchone()
    if row is None:
        return None
    route, raw, proof = row
    if (route not in ('direct', 'queue', 'suggestion') or not _hex(proof, 64)
            or not hmac.compare_digest(proof, _mac(key, 'publication', [ref, route, raw]))):
        raise StoreError('config_error')
    marker = json.loads(raw)
    if marker['route'] != route:
        raise StoreError('config_error')
    return marker


def write_publication(db, key, ref, marker):
    db.execute('CREATE TABLE IF NOT EXISTS publications ('
               'ref TEXT PRIMARY KEY, route TEXT NOT NULL, marker TEXT NOT NULL, proof TEXT NOT NULL) WITHOUT ROWID')
    route, raw = marker['route'], _encode(marker).decode('utf-8')
    db.execute('INSERT INTO publications VALUES (?, ?, ?, ?) ON CONFLICT(ref) DO UPDATE '
               'SET marker=excluded.marker, proof=excluded.proof WHERE route=excluded.route',
               (ref, route, raw, _mac(key, 'publication', [ref, route, raw])))
