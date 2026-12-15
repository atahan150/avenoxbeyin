"""Vault-local transition marker and machine-local selective recording settings."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
from typing import Callable

import beyin_v3_notes as notes


@dataclass(frozen=True)
class Context:
    vault: Path
    state: Path
    now: Callable[[], datetime]


_COMMON = {'schema', 'vault_id', 'config_id', 'generation'}
_CONFIG = _COMMON | {'mode'}
_MARKER = _COMMON | {'phase', 'state_root_digest', 'config_digest', 'store'}
_UNAVAILABLE = {'code': 503, 'reason': 'config_error'}
_CONFLICT = {'code': 409, 'reason': 'conflict'}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')


def _directory(path):
    """None only means absent. Never follow a link or Windows reparse point."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_reparse_tag', 0) or not info.st_ino:
        raise ValueError
    return [info.st_dev, info.st_ino]


def _root(path):
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError
    for parent in reversed(path.parents):
        _directory(parent)
    identity = _directory(path)
    if identity is None:
        return None
    return _digest(_encode([os.path.normcase(str(path)), identity]))


def _vault_id(roots, nonce):
    # Either half must prove the original root pair even when its peer is lost.
    # This fingerprint detects relocation, not tampering by the local account.
    return nonce + _digest(_encode([nonce, roots]))[:32]


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _snapshot(path):
    """Keep evidence even for malformed JSON. No unvalidated text enters the view."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {'exists': False, 'readable': False}, {}
    evidence = {'exists': True, 'readable': False, 'identity': [info.st_dev, info.st_ino],
                'size': info.st_size, 'mtime_ns': info.st_mtime_ns, 'ctime_ns': info.st_ctime_ns,
                'permissions': info.st_mode}
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or getattr(info, 'st_reparse_tag', 0)):
        evidence['unsafe'] = True
        return evidence, {}
    if os.name != 'nt' and not info.st_mode & 0o444:
        return evidence, {}
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
             | getattr(os, 'O_BINARY', 0))
    try:
        with os.fdopen(os.open(path, flags), 'rb') as handle:
            opened = os.fstat(handle.fileno())
            if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                raise ValueError
            raw = handle.read(4097)
            if len(raw) > 4096:
                # A legitimate pair is much smaller. Hash oversized damaged files
                # in chunks so a recovery confirmation still binds their bytes.
                digest = hashlib.sha256(raw)
                while block := handle.read(65536):
                    digest.update(block)
                evidence.update(readable=True, digest=digest.hexdigest())
                return evidence, {}
    except PermissionError:
        return evidence, {}
    evidence.update(readable=True, digest=_digest(raw))
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return evidence, {}
    return evidence, data if isinstance(data, dict) else {}


def _side(path):
    """A failed lookup on one side says nothing about the other side."""
    try:
        parent = _directory(path.parent)
        evidence, data = _snapshot(path)
        return parent, evidence, data
    except (OSError, ValueError):
        return None, {'exists': None, 'readable': False}, {}


def _hex(value, size):
    return isinstance(value, str) and len(value) == size and bool(re.fullmatch('[0-9a-f]+', value))


def _valid(data, fields):
    if not (data.keys() == fields and type(data['schema']) is int and data['schema'] == 1
            and type(data['generation']) is int and data['generation'] > 0
            and _hex(data['config_id'], 32) and _hex(data['vault_id'], 64)):
        return False
    if fields == _CONFIG:
        return data['mode'] in ('on', 'off')
    return (data['phase'] in ('transition', 'complete') and _hex(data['config_digest'], 64)
            and _hex(data['state_root_digest'], 64)
            and (_valid_store(data['store']) or data['phase'] == 'transition' and data['store'] is None))


def _valid_store(store):
    return (isinstance(store, dict) and store.keys() == {'id', 'proof'}
            and _hex(store['id'], 32) and _hex(store['proof'], 64))


def never_configured(vault, state) -> bool:
    """Prove an unused installation through any path spelling, without the root identity.

    Callers that refuse an aliased or unusable root may keep the old writer only
    when neither half exists. A file at the state path cannot hold settings, and a
    missing vault cannot hold the marker: the old writer reports it without writing.
    """
    def found(path, follow=False):
        # Only a missing entry is absence; an access error raises and proves nothing.
        try:
            return os.stat(path) if follow else os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None

    try:
        vault, state = Path(vault), Path(state)
        # A state root inside the vault can never hold selective settings either.
        if found(vault) is not None and not stat.S_ISDIR(os.stat(vault).st_mode):
            return False
        local = vault / notes.LOCAL_DIRECTORY
        entry = found(local)
        if entry is not None and stat.S_ISLNK(entry.st_mode) or found(local / 'selective.json') is not None:
            return False
        return _unused_state(state)
    except (OSError, ValueError):
        return False


def _unused_state(state):
    """The state half of never_configured. An access error raises and proves nothing."""
    def found(path, follow=False):
        try:
            return os.stat(path) if follow else os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None

    root = found(state, follow=True)
    return root is None or not stat.S_ISDIR(root.st_mode) or found(Path(state) / 'selective') is None


def unused_spelling(vault, state):
    """Prove an unused installation for an old writer whose root spelling failed the identity check.

    Return (True, vault) with the vault to lock (None for a state-only writer without an
    index), or (False, None). A state-only writer finds its vault through the existing
    index binding; both halves must then be absent, exactly as in never_configured.
    """
    from beyin_v3_receipt_preview import _database_signature

    try:
        state = Path(os.path.abspath(state))
        if vault is not None:
            vault = Path(os.path.abspath(vault))
            return (True, vault) if never_configured(vault, state) else (False, None)
        index = state / 'memory.sqlite3'
        signature = _database_signature(index)
        if signature is None:
            return (True, None) if _unused_state(state) else (False, None)
        with closing(sqlite3.Connection(index.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            row = db.execute("SELECT value FROM metadata WHERE key='vault_root'").fetchone()
        if not row or not isinstance(row[0], str) or _database_signature(index) != signature:
            return False, None
        vault = Path(row[0])
        return (True, vault) if vault.is_absolute() and never_configured(vault, state) else (False, None)
    except Exception:
        return False, None


def inspect_state(ctx: Context, *, verify_store=False) -> dict:
    """Read-only view for internal use, including both independent approval snapshots."""
    view = {'mode': 'config_error', 'vault_id': None, 'config_id': None, 'generation': None,
            'config': {'exists': None, 'readable': False}, 'marker': {'exists': None, 'readable': False}}
    try:
        vault, state = _root(ctx.vault), _root(ctx.state)
        if not vault or ctx.state.is_relative_to(ctx.vault):
            return view
        roots = {'vault': vault, 'state': state}
        view['roots'] = roots
        if not state:
            view['pending_state'] = _digest(os.fsencode(ctx.state))
    except (OSError, ValueError):
        return view

    view['selective'], view['config'], config = _side(ctx.state / 'selective/config.json')
    _, view['marker'], marker = _side(ctx.vault / notes.LOCAL_DIRECTORY / 'selective.json')
    if view['config']['exists'] is None or view['marker']['exists'] is None:
        return view
    if not view['selective'] and not view['config']['exists'] and not view['marker']['exists']:
        view['mode'] = 'legacy'
        return view
    if not state or view['config'].get('unsafe') or view['marker'].get('unsafe'):
        return view

    # A bad generation need not destroy evidence of the original vault. Never
    # select between conflicting vaults or recover into a different state root.
    ids = {part['vault_id'] for part in (marker, config) if _hex(part.get('vault_id'), 64)}
    if len(ids) != 1:
        return view
    vault_id = ids.pop()
    if vault_id != _vault_id(roots, vault_id[:32]):
        return view
    if 'state_root_digest' in marker and marker['state_root_digest'] != state:
        return view
    view['vault_id'] = vault_id
    from beyin_v3_selection_store import recovery_evidence, valid_binding
    store = marker.get('store')
    view['store'] = store if _valid_store(store) else None
    good_config, good_marker = _valid(config, _CONFIG), _valid(marker, _MARKER)
    generations = [part['generation'] for part, valid in ((config, good_config), (marker, good_marker)) if valid]
    view['generation'] = max(generations, default=None)
    if (good_config and good_marker and marker['phase'] == 'complete'
            and all(config[key] == marker[key] for key in _COMMON)
            and marker['config_digest'] == view['config']['digest']
            and valid_binding(ctx, vault_id, view['store'], deep=verify_store)):
        view.update(mode=config['mode'], config_id=config['config_id'])
    else:
        view['store_evidence'] = recovery_evidence(ctx)
        if verify_store:
            view['store_checked'] = True
    return view


def _legacy_mode(vault, state):
    """Resolve a state-only writer through its existing, read-only index binding."""
    root, mode = _bound_legacy_mode(vault, state)
    if mode == 'config_error':
        # A linked root prefix or `..` spelling of an unused installation keeps the old writer.
        unused, unused_root = unused_spelling(vault, state)
        if unused:
            return unused_root, 'legacy'
    return root, mode


def _bound_legacy_mode(vault, state):
    try:
        state = Path(os.path.abspath(state))
        if vault is None:
            from beyin_v3_receipt_preview import _database_signature

            _root(state)
            index = state / 'memory.sqlite3'
            signature = _database_signature(index)
            if signature is None:
                return (None, 'config_error' if os.path.lexists(state / 'selective') else 'legacy')
            with closing(sqlite3.Connection(index.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
                db.execute('PRAGMA trusted_schema=OFF')
                row = db.execute("SELECT value FROM metadata WHERE key='vault_root'").fetchone()
            if not row or _database_signature(index) != signature:
                return None, 'config_error'
            vault = Path(row[0])
        else:
            vault = Path(os.path.abspath(vault))
        return vault, inspect_state(Context(vault, state, lambda: datetime.now(timezone.utc)))['mode']
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
        return None, 'config_error'


def legacy_allowed(vault: Path | None, state: Path) -> bool:
    """Allow old recording only in an unused or verified disabled installation."""
    return _legacy_mode(vault, state)[1] in ('legacy', 'off')


@contextmanager
def legacy_write(vault, state, *, timeout=15):
    """Serialize legacy content writes with mode changes when a vault is known."""
    root, mode = _legacy_mode(vault, state)
    if mode not in ('legacy', 'off'):
        yield False
    elif root is None:
        # A standalone legacy state without an index has no vault writer lock.
        yield legacy_allowed(None, state)
    else:
        with notes.vault_locked(root, timeout=timeout):
            current_root, current_mode = _legacy_mode(vault, state)
            yield current_root == root and current_mode in ('legacy', 'off')


def legacy_refusal(vault, state):
    from beyin_v3_selection import cli_error

    reason = 'config_error' if _legacy_mode(vault, state)[1] == 'config_error' else 'invalid_request'
    return cli_error(reason)


def _publish(path, raw):
    parent = _root(path.parent)
    if not parent:
        raise ValueError
    handle = tempfile.NamedTemporaryFile(dir=path.parent, prefix='.selective-', delete=False)
    try:
        with handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if _root(path.parent) != parent:
            raise ValueError
        os.replace(handle.name, path)
    except BaseException:
        if _root(path.parent) == parent:
            Path(handle.name).unlink(missing_ok=True)
        raise
    notes._fsync_parent(path)


def _write(ctx, view, mode, local, *, recovery=None):
    from beyin_v3_selection_store import _prepare_store

    directory = ctx.state / 'selective'
    if not view['roots']['state']:
        ctx.state.mkdir(mode=0o700, parents=True)
        notes._fsync_parent(ctx.state)
    roots = {'vault': _root(ctx.vault), 'state': _root(ctx.state)}
    lock_directory = _directory(local)
    if (roots['vault'] != view['roots']['vault'] or not roots['state']
            or view['roots']['state'] not in (None, roots['state']) or not lock_directory):
        return dict(_UNAVAILABLE)
    notes._fsync_parent(local)
    common = {'schema': 1, 'vault_id': view['vault_id'] or _vault_id(roots, secrets.token_hex(16)),
              'config_id': view['config_id'] or secrets.token_hex(16),
              'generation': (view['generation'] or 0) + 1}
    raw = _encode(dict(common, mode=mode))
    marker = dict(common, state_root_digest=roots['state'], config_digest=_digest(raw), store=view.get('store'))
    transition = _encode(dict(marker, phase='transition'))
    if (_directory(directory) != view['selective']
            or _side(directory / 'config.json')[1] != view['config']
            or _side(local / 'selective.json')[1] != view['marker']):
        return dict(_CONFLICT)
    _publish(local / 'selective.json', transition)
    if _root(ctx.state) != roots['state']:
        return dict(_UNAVAILABLE)
    # Even an empty selective directory counts as a trace. Create it only
    # after there is a durable vault identity to recover from.
    if view['selective'] is None:
        directory.mkdir(mode=0o700)
    identity = _directory(directory)
    if not identity or view['selective'] not in (None, identity):
        return dict(_UNAVAILABLE)
    notes._fsync_parent(directory)
    if _snapshot(directory / 'config.json')[0] != view['config']:
        return dict(_CONFLICT)
    marker['store'] = _prepare_store(ctx, common['vault_id'], marker['store'],
                                     first=view['mode'] == 'legacy',
                                     recover=view['mode'] == 'config_error',
                                     new_directory=view['selective'] is None)
    if _root(ctx.state) != roots['state'] or _directory(directory) != identity:
        return dict(_UNAVAILABLE)
    if recovery is not None and view['selective'] is not None:
        from beyin_v3_selection_scope import restore_bindings

        if error := restore_bindings(ctx, view, *recovery):
            return error
    _publish(directory / 'config.json', raw)
    if _root(ctx.vault) != roots['vault'] or _directory(local) != lock_directory:
        return dict(_UNAVAILABLE)
    if _snapshot(local / 'selective.json')[0].get('digest') != _digest(transition):
        return dict(_CONFLICT)
    _publish(local / 'selective.json', _encode(dict(marker, phase='complete')))
    current = inspect_state(ctx)
    if current['mode'] != mode or any(current[key] != common[key] for key in _COMMON - {'schema'}):
        return dict(_UNAVAILABLE)
    return current


def set_mode(ctx: Context, view: dict, mode: str, *, recover=False, check=None) -> dict:
    """Return the new view, or a fixed code/reason without paths or exception text."""
    if mode not in ('on', 'off') or type(recover) is not bool:
        return {'code': 400, 'reason': 'invalid_request'}
    try:
        # vault_locked resolves its argument and may create its lock directory.
        if not _root(ctx.vault):
            return dict(_UNAVAILABLE)
        with notes.vault_locked(ctx.vault) as local:
            current = inspect_state(ctx, verify_store=check is not None or view.get('store_checked') is True)
            if current != view:
                return dict(_CONFLICT)
            if recover != (current['mode'] == 'config_error') or (current['mode'] == 'legacy' and mode != 'on'):
                return dict(_CONFLICT)
            if recover and not current['vault_id']:
                return dict(_UNAVAILABLE)
            recovery = None
            if recover or check is not None:
                from beyin_v3_selection_scope import _inspect_bindings, recovery_bindings

                bindings = _inspect_bindings(ctx, current)
                if recover:
                    recovery = bindings, recovery_bindings(ctx, bindings)
                if check is not None and (error := check(bindings, recovery[1] if recover else None)):
                    return error
            return _write(ctx, current, mode, local, recovery=recovery)
    except (OSError, ValueError, sqlite3.Error, notes.NoteConflict):
        return dict(_UNAVAILABLE)
