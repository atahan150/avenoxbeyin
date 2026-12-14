"""Publish prepared Markdown once, and recover from content-free local evidence."""
from contextlib import closing, contextmanager, ExitStack
from dataclasses import replace
from datetime import datetime
import hashlib
import hmac
import os
from pathlib import Path
import sqlite3
import stat
import sys
from uuid import UUID

import beyin_v3_note_metadata as metadata
import beyin_v3_notes as notes
import beyin_v3_selection as policy
import beyin_v3_selection_store as store
from beyin_v3 import sensitive_excluded, sensitive_source
from beyin_v3_compact import _compact_lock, _LockError
from beyin_v3_mutation import _queue_lock
from beyin_v3_selection_result import _fault_key, _fault_store, _PENDING, _record_fault, outcome, recovered
from beyin_v3_selection_state import _digest, _directory, _encode, _hex, _root
from beyin_v3_source_paths import scan_skips_dir, scan_skips_file, stamped_copy


_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error, _LockError)
_PUBLICATION_ERRORS = ('storage_error', 'lock_timeout', 'internal_error')
_MAX_TARGETS = 32


class _Conflict(ValueError):
    pass


class ApprovalRefused(store.StoreError):
    """A fixed reason from the live local review boundary."""


def publish_approval(ctx, row, change, authority, authorize):
    """Adapt the server's shown row to the shared single-source publication protocol."""
    first = datetime.fromisoformat(row['first_at'])
    issued = first.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    ticks = (first - store._EPOCH) // (1000 * store._MICROSECOND)
    # The shared protocol validates an envelope. Approval uses the row and revision
    # for admission and never reserves this synthetic request in the agent ledger.
    identity = str(UUID(int=ticks << 80 | 7 << 76 | 2 << 62))
    proof = row['provenance'][0]
    selection = {
        'v': 1, 'harness': proof['harness'], 'session': proof['session'],
        'request_id': identity, 'issued_at': issued, 'class': 'suggestion',
        'basis': 'inferred_lesson', 'save': 'allow', 'generation': authority['generation'],
        'scope': 'project' if authority['project_target'] else 'global',
    }
    if authority['project_target']:
        selection['binding'] = authority['project_target']['binding']
    request = {'op': 'suggest', 'selection': selection,
               'payload': {'text': row['text'], 'destination': row['destination']}}
    return publish(ctx, {'route': 'suggestion', 'request': request, 'approval': (row['id'], row['revision']),
                         'authorize': authorize, 'local_review': True}, (change,))


@contextmanager
def _transaction(ctx):
    with closing(store.open_store(ctx)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        yield db, store.publication_key(db, ctx)


def _key_and_marker(ctx, ref=None):
    with closing(store.open_store(ctx, readonly=True)) as db, db:
        db.execute('BEGIN')
        key = store.publication_key(db, ctx)
        return key, store.read_publication(db, key, ref) if ref else None


def _save_marker(ctx, ref, marker):
    with _transaction(ctx) as (db, key):
        old = store.read_publication(db, key, ref)
        if old is None and marker['request_key'] is not None:
            store.finish(db, tuple(marker['request_key']), 'pending')
        store.write_publication(db, key, ref, marker)


@contextmanager
def _locks(ctx, route, *, timeout=None):
    if not _root(ctx.vault) or not _root(ctx.state):
        raise _Conflict
    if route == 'queue' and policy._lock_owner(ctx) is not None:
        if policy._lock_owner(replace(ctx, vault=ctx.state)) is None:
            raise TimeoutError
    with ExitStack() as locks:
        try:
            if route == 'queue':
                # The queue and vault share the same writer protocol. The bounded
                # recovery path already proved the state directory exists.
                if timeout is None:
                    locks.enter_context(_queue_lock(ctx.state))
                else:
                    locks.enter_context(notes.vault_locked(ctx.state, timeout=timeout))
            locks.enter_context(notes.vault_locked(ctx.vault, timeout=15 if timeout is None else timeout))
        except notes.NoteConflict:
            raise TimeoutError from None
        yield locks


def _target(source, *, rule=False):
    # Project rules may use this one historical hidden filename.
    name = Path(source).name
    notes.validate_source_name(source[:-len(name)] + 'rules.md' if rule and name == '.rules.md' else source)
    if (Path(source).suffix.casefold() != '.md' or sensitive_source(source) or stamped_copy(name)
            or scan_skips_file(name) and (not rule or name != '.rules.md')):
        raise _Conflict
    parts = Path(source).parts
    if any(scan_skips_dir(part, sensitive_excluded)
           for index, part in enumerate(parts[:-1]) if not (index == 0 and part == 'receipts')):
        raise _Conflict
    return source


def _file_id(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or getattr(info, 'st_reparse_tag', 0)):
        raise _Conflict
    return [info.st_dev, info.st_ino]


def _file_state(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return _file_id(info)


def _snapshot(ctx, source, identity):
    if identity is None:
        if _file_state(ctx.vault / source) is not None:
            raise _Conflict
        return None
    raw = policy._read_source(ctx, source)
    if raw is None or _file_state(ctx.vault / source) != identity:
        raise _Conflict
    return {'identity': identity, 'digest': hashlib.sha256(raw).hexdigest()}


def snapshot(ctx, source):
    """Capture the exact prior file for a trusted in-memory change builder."""
    _target(source, rule=Path(source).name == '.rules.md')
    if not _root((ctx.vault / source).parent):
        raise _Conflict
    return _snapshot(ctx, source, _file_state(ctx.vault / source))


def _temporary(parent, ref, slot):
    return parent / f'.beyin-publish-{ref}-{slot}' / 'document.tmp'


def _prepare_file(ctx, key, ref, marker, slot, destination, final):
    target = marker['targets'][slot]
    if _parent_proof(key, destination.parent) != target['parent']:
        raise _Conflict
    path = _temporary(destination.parent, ref, slot)
    path.parent.mkdir(mode=0o700)
    if os.name == 'nt':
        store._windows_private(path.parent, True, create=True)
    stage = store._private(path.parent, directory=True)
    if stage is None:
        raise _Conflict
    target['stage'] = store._mac(key, 'stage', stage)
    _save_marker(ctx, ref, marker)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    with os.fdopen(fd, 'wb') as stream:
        identity = _file_id(os.fstat(stream.fileno()))
        target['temp'] = store._mac(key, 'file', identity)
        # A crash before recording the identity can only leave an empty file.
        _save_marker(ctx, ref, marker)
        _copy_access_metadata(key, destination, path, fd, target['old_stat'])
        stream.write(final)
        stream.flush()
        os.fsync(stream.fileno())
    notes._fsync_parent(path)
    notes._fsync_parent(path.parent)


def _copy_access_metadata(key, destination, temp, staged_fd, expected):
    info = metadata._snapshot(destination)
    if store._mac(key, 'old-stat', metadata._stamp(info)) != expected:
        raise _Conflict
    if info is None:
        return
    if os.name == 'nt':
        from beyin_v3_bridge import _check_windows_replacement_metadata
        _check_windows_replacement_metadata(destination, temp)
        ignored = stat.FILE_ATTRIBUTE_ARCHIVE | stat.FILE_ATTRIBUTE_NORMAL
        if (info.st_file_attributes ^ temp.stat().st_file_attributes) & ~ignored:
            raise _Conflict
        return
    if sys.platform == 'darwin':
        api = metadata._DarwinAttributes()
    elif sys.platform.startswith('linux') and hasattr(os, 'listxattr'):
        api = metadata._LinuxAttributes()
    else:
        raise OSError
    source = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if metadata._stamp(os.fstat(source)) != metadata._stamp(info):
            raise _Conflict
        if sys.platform == 'darwin':
            api.check_acl(source)
            api.check_acl(staged_fd)
        metadata._prepare_posix(source, staged_fd, info, api)
    finally:
        os.close(source)


def _replace(temp, path, key, target):
    if os.name == 'nt' or os.rename not in os.supports_dir_fd:
        if (_parent_proof(key, path.parent) != target['parent']
                or _temporary_identity(key, temp, target) is None
                or store._mac(key, 'old-stat', metadata._stamp(metadata._snapshot(path))) != target['old_stat']):
            raise _Conflict
        os.replace(temp, path)
        return

    # Pin both directories on POSIX, so the final rename cannot follow a link
    # introduced after the path checks above.
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        destination_fd = os.open(path.parent, flags)
        stack.callback(os.close, destination_fd)
        staged_fd = os.open(temp.parent, flags)
        stack.callback(os.close, staged_fd)
        destination = os.fstat(destination_fd)
        staged = os.fstat(staged_fd)
        root = _digest(_encode([os.path.normcase(str(path.parent)), [destination.st_dev, destination.st_ino]]))
        try:
            previous = os.stat(path.name, dir_fd=destination_fd, follow_symlinks=False)
        except FileNotFoundError:
            previous = None
        identity = _file_id(os.stat(temp.name, dir_fd=staged_fd, follow_symlinks=False))
        if (store._mac(key, 'parent', root) != target['parent']
                or _parent_proof(key, path.parent) != target['parent']
                or _temporary_identity(key, temp, target) != identity
                or store._mac(key, 'stage', [staged.st_dev, staged.st_ino]) != target['stage']
                or store._mac(key, 'old-stat', metadata._stamp(previous)) != target['old_stat']):
            raise _Conflict
        os.replace(temp.name, path.name, src_dir_fd=staged_fd, dst_dir_fd=destination_fd)


def _parent_proof(key, path):
    identity = _root(path)
    if identity is None:
        raise _Conflict
    return store._mac(key, 'parent', identity)


def _temporary_identity(key, path, target):
    stage = store._private(path.parent, directory=True)
    if stage is None:
        return None
    if target['stage'] is not None and store._mac(key, 'stage', stage) != target['stage']:
        raise _Conflict
    identity = _file_state(path)
    if identity is None:
        return None
    if target['temp'] is None:
        if path.stat(follow_symlinks=False).st_size != 0:
            raise _Conflict
    elif store._mac(key, 'file', identity) != target['temp']:
        raise _Conflict
    return list(identity)


def _discard_temp(key, path, target):
    if _temporary_identity(key, path, target) is not None:
        path.unlink()
    try:
        path.parent.rmdir()
    except FileNotFoundError:
        return
    notes._fsync_parent(path.parent)


def _discover_parents(ctx, key, targets):
    from beyin_v3_index import dir_key, read
    excluded, error, _ = read(ctx.state, ctx.vault)
    if error:
        raise _Conflict
    excluded = {dir_key(name) for name in excluded}
    needed = {target['parent_path'] for target in targets}
    parents = {}
    for directory, subdirs, files in os.walk(ctx.vault, followlinks=False):
        parent = Path(directory)
        if parent != ctx.vault and ('.git' in subdirs or '.git' in files):
            subdirs.clear()
            continue
        safe_dirs = []
        for name in sorted(subdirs):
            if dir_key(name) in excluded or (scan_skips_dir(name, sensitive_excluded)
                    and not (name == 'receipts' and parent == ctx.vault)):
                continue
            try:
                if _directory(parent / name):
                    safe_dirs.append(name)
            except (OSError, ValueError):
                continue
        subdirs[:] = safe_dirs
        relative = parent.relative_to(ctx.vault).as_posix()
        try:
            proof = store._mac(key, 'parent-path', relative)
            if proof in needed and _root(parent):
                parents[proof] = parent
        except (OSError, ValueError):
            subdirs.clear()
        if len(parents) == len(needed):
            break
    return parents


def _classify(ctx, key, ref, slot, marker, parent):
    target = marker['targets'][slot]
    if parent is None or _parent_proof(key, parent) != target['parent']:
        raise _Conflict
    paths = []
    for entry in parent.iterdir():
        relative = entry.relative_to(ctx.vault).as_posix()
        try:
            if store._mac(key, 'target', relative) == target['source']:
                paths.append(_target(relative, rule=target['rule']))
        except UnicodeError:
            continue
    if len(paths) > 1:
        raise _Conflict
    source = paths[0] if paths else None
    identity = _file_state(ctx.vault / source) if source else None
    file_proof = store._mac(key, 'file', identity) if identity else None
    if (file_proof is not None and file_proof == target['temp']
            and (target['published'] or marker['phase'] == 'ready' and not target['withdrawn'])):
        after = _snapshot(ctx, source, identity)
        if store._mac(key, 'digest', after['digest']) == target['final']:
            return 'after', source, after
        raise _Conflict
    if target['published']:
        raise _Conflict
    if target['before'] is None:
        if source is not None:
            raise _Conflict
    else:
        if file_proof != target['prior_file']:
            raise _Conflict
        before = _snapshot(ctx, source, identity)
        if store._mac(key, 'before', before) != target['before']:
            raise _Conflict
    if marker['phase'] == 'ready' and not target['withdrawn']:
        if not _temporary_identity(key, _temporary(parent, ref, slot), target):
            # A consumed temporary may have been published and then moved away.
            raise _Conflict
    return 'before', source, None


def _result(ctx, marker, status, reason, ref=None, *, report=True):
    if not report:
        return {'status': status, 'reason': reason, 'notify': False, 'target_kind': marker['kind']}
    if status == 'error' and reason in _PUBLICATION_ERRORS:
        result = policy.cli_error(reason)
        result['target_kind'] = marker['kind']
        result['notify'] = _record_fault(ctx, marker['harness'], marker['session'], reason, marker.get('fault_ref'))
        return result
    session = marker.get('partial_session', marker['session']) if status == 'partial' else marker['session']
    return outcome(ctx, marker['harness'], session, status, reason, marker['kind'], ref=ref)


def _fault_scope(request, route, approval, decision):
    selection = request['selection']
    harness = selection['harness']
    identity = approval if route == 'suggestion' else selection['request_id']
    return {'harness': harness, 'session': decision['session'], 'kind': decision['kind'],
            'fault_ref': _digest(_encode(['publication-fault', route, harness, identity]))[:32]}


def _clear_publication_errors(ctx, marker):
    ref = marker.get('fault_ref')
    if ref is None:
        return
    try:
        with _fault_store(ctx, create=False) as (db, vault_id):
            scope = _fault_key(vault_id, marker['harness'], marker['session'], '')[:3]
            db.executemany('DELETE FROM faults WHERE vault_id=? AND harness=? AND session=? AND reason=? AND source=?',
                           ((*scope, reason, _digest(ref.encode('ascii'))) for reason in _PUBLICATION_ERRORS))
    except (OSError, ValueError, sqlite3.Error):
        # The warning store may still be unavailable even though the source and index agree.
        pass


def _remove_suggestion(db, approval):
    if db.execute('SELECT 1 FROM suggestions WHERE id=? AND revision=?', approval).fetchone():
        store.consume_suggestion_requests(db, approval[0])
        db.execute('DELETE FROM suggestions WHERE id=? AND revision=?', approval)


def _finish_marker(ctx, ref, marker, status, *, clear_fault=False):
    if clear_fault:
        session = marker.get('partial_session', marker['session'])
        recovered(ctx, marker['harness'], session, _PENDING, ref=ref)
        try:
            (ctx.state / 'selective/faults.sqlite3').lstat()
        except FileNotFoundError:
            pass
        else:
            with _fault_store(ctx, create=False) as (db, vault_id):
                key = _fault_key(vault_id, marker['harness'], session, _PENDING)
                exists = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='faults'").fetchone()
                if exists and db.execute('SELECT 1 FROM faults WHERE vault_id=? AND harness=? AND session=? '
                                         'AND reason=? AND source=?',
                                         (*key, _digest(ref.encode('ascii')))).fetchone():
                    raise store.StoreError('storage_error')
        _clear_publication_errors(ctx, marker)
    with _transaction(ctx) as (db, key):
        if store.read_publication(db, key, ref) != marker:
            raise _Conflict
        request_key = marker['request_key']
        if request_key is not None:
            if status == 'retry' and marker['route'] == 'direct':
                db.execute("UPDATE requests SET status='reserved' WHERE vault_id=? AND harness=? "
                           "AND request_id=? AND status IN ('pending','partial')", request_key)
            else:
                store.finish(db, tuple(request_key), 'queued' if status == 'retry' else status)
        db.execute('DELETE FROM publications WHERE ref=?', (ref,))


def _index(ctx, key, proven, *, work_request=None):
    from beyin_v3_sync import SyncEngine
    engine = SyncEngine(ctx.vault, ctx.state)
    engine.index_existing(full=True)
    local_rules = {name: (store._mac(key, 'rule-source', name), store._mac(key, 'rule-index', state))
                   for name, state in proven.items() if Path(name).name == '.rules.md'}
    return set(engine.verify_publications(proven, local_rules=local_rules, work_request=work_request, ctx=ctx))


def _settle(ctx, key, ref, marker, parents, *, report=True, unpublished_only=False, work_request=None):
    """Observe each target independently and never apply a change."""
    proven, before, conflicts = {}, [], False
    dirty = False
    expired_suggestion = (marker['route'] == 'suggestion'
                          and store._microseconds(ctx.now()) >= marker['until'])
    for slot, target in enumerate(marker['targets']):
        parent = parents.get(target['parent_path'])
        try:
            phase, source, state = _classify(ctx, key, ref, slot, marker, parent)
        except _ERRORS:
            conflicts = True
            # The source can conflict independently of a still-verifiable staging copy.
            if expired_suggestion and not unpublished_only and parent is not None:
                if _parent_proof(key, parent) == target['parent']:
                    temp = _temporary(parent, ref, slot)
                    if _temporary_identity(key, temp, target) is not None and not target['published']:
                        target['withdrawn'] = True
                        _save_marker(ctx, ref, marker)
                    _discard_temp(key, temp, target)
            continue
        if phase == 'before':
            before.append((parent, slot, target))
        else:
            dirty |= not target['published']
            target['published'] = True
            proven[source] = state
    if unpublished_only and (conflicts or proven):
        return
    for _, _, target in before:
        dirty |= not target['withdrawn']
        target['withdrawn'] = True
    if dirty:
        _save_marker(ctx, ref, marker)
    for parent, slot, target in before:
        _discard_temp(key, _temporary(parent, ref, slot), target)
    approval = marker['approval']
    if approval is not None and any(target['published'] for target in marker['targets']):
        with _transaction(ctx) as (db, _):
            _remove_suggestion(db, approval)
    if proven:
        try:
            for name in proven:
                notes._fsync_parent(ctx.vault / name)
            indexed = _index(ctx, key, proven, work_request=work_request)
            if indexed != proven.keys() or any(snapshot(ctx, name) != state for name, state in proven.items()):
                return _result(ctx, marker, 'partial', _PENDING, ref, report=report)
        except _ERRORS:
            return _result(ctx, marker, 'partial', _PENDING, ref, report=report)
    for slot, target in enumerate(marker['targets']):
        if target['published'] and target['parent_path'] in parents:
            parent = parents[target['parent_path']]
            if _parent_proof(key, parent) == target['parent']:
                _discard_temp(key, _temporary(parent, ref, slot), target)
    if conflicts:
        return _result(ctx, marker, 'skipped', 'conflict', report=report)
    if proven and marker['operation'] == 'receipt' and work_request is None:
        # Index-only recovery leaves the work view and checkpoint for an authorized replay.
        return _result(ctx, marker, 'partial', _PENDING, ref, report=report)
    if (before and proven and marker['route'] != 'suggestion'
            and store._microseconds(ctx.now()) < marker['until']):
        return _result(ctx, marker, 'partial', _PENDING, ref, report=report)
    _finish_marker(ctx, ref, marker, 'written' if proven else 'retry', clear_fault=bool(proven))
    status = 'written' if proven else 'unchanged'
    return _result(ctx, marker, status, status, ref, report=report)


def reconcile(ctx, ref: str) -> dict:
    """Reconcile one validated marker, without authorizing any new source write."""
    return _reconcile(ctx, ref, report=True)


def _reconcile(ctx, ref, *, report, work_request=None, timeout=None):
    if not _hex(ref, 32):
        return policy.cli_error()
    marker = None
    try:
        _, marker = _key_and_marker(ctx, ref)
        if marker is None:
            return policy.cli_error('invalid_request')
        if not isinstance(marker.get('targets'), list) or not {'kind', 'harness', 'session'} <= marker.keys():
            return policy.cli_error('config_error')
        with _locks(ctx, marker['route'], timeout=timeout) as locks:
            key, current = _key_and_marker(ctx, ref)
            if current is None:
                return _result(ctx, marker, 'unchanged', 'unchanged', report=report)
            if current['route'] != marker['route'] or current['vault'] != store._mac(key, 'vault', _root(ctx.vault)):
                raise _Conflict
            marker = current
            parents = _discover_parents(ctx, key, marker['targets'])
            compact = parents.get(marker['compact'])
            if compact is not None:
                target = next(target for target in marker['targets'] if target['parent_path'] == marker['compact'])
                if _parent_proof(key, compact) != target['parent']:
                    raise _Conflict
                locks.enter_context(_compact_lock(compact, timeout=10 if timeout is None else timeout))
                _, current = _key_and_marker(ctx, ref)
                if current != marker:
                    raise _Conflict
            return _settle(ctx, key, ref, marker, parents, report=report, work_request=work_request)
    except _Conflict:
        return _result(ctx, marker, 'skipped', 'conflict', report=report) if marker else policy.cli_error('config_error')
    except TimeoutError:
        return _result(ctx, marker, 'error', 'lock_timeout', report=report) if marker else policy.cli_error('lock_timeout')
    except Exception:
        if marker is not None:
            if any(target['published'] for target in marker['targets']):
                return _result(ctx, marker, 'partial', _PENDING, ref, report=report)
            return _result(ctx, marker, 'error', 'storage_error', report=report)
        return policy.cli_error('config_error')


def reconcile_pending(ctx, *, timeout=None, raise_on_timeout=False) -> None:
    """Discover only references. Close the read transaction before requesting locks."""
    if policy._lock_owner(ctx) is not None:
        return
    try:
        refs = store.pending_refs(ctx)
    except _ERRORS:
        return
    for ref in refs:
        result = _reconcile(ctx, ref, report=False, timeout=timeout)
        if raise_on_timeout and result['reason'] == 'lock_timeout':
            raise TimeoutError('lock_timeout')


def _manifest(ctx, key, changes, decision):
    targets = []
    for change in changes:
        source, before, final = change['target'], change['previous'], change['final']
        rule = decision['kind'] in ('global_rule', 'project_rule')
        _target(source, rule=rule)
        path = ctx.vault / source
        if snapshot(ctx, source) != before:
            raise _Conflict
        targets.append({
            'source': store._mac(key, 'target', source),
            'parent_path': store._mac(key, 'parent-path', path.parent.relative_to(ctx.vault).as_posix()),
            'parent': _parent_proof(key, path.parent),
            'prior_file': store._mac(key, 'file', before['identity']) if before else None,
            'before': store._mac(key, 'before', before) if before else None,
            'old_stat': store._mac(key, 'old-stat', metadata._stamp(metadata._snapshot(path))),
            'final': store._mac(key, 'digest', hashlib.sha256(final).hexdigest()),
            'temp': None, 'stage': None, 'published': False, 'withdrawn': False, 'rule': rule,
        })
    return targets


def _missing_parents(parent):
    """Plan creation against the nearest existing ancestor without changing it."""
    missing = []
    while (identity := _root(parent)) is None:
        missing.append(parent)
        parent = parent.parent
    return parent, identity, tuple(reversed(missing))


def _create_parents(plan):
    parent, identity, missing = plan
    for child in missing:
        if _root(parent) != identity:
            raise _Conflict
        try:
            child.mkdir(mode=0o700)
        except FileExistsError:
            raise _Conflict from None
        child_identity = _root(child)
        if child_identity is None or _root(parent) != identity:
            raise _Conflict
        parent, identity = child, child_identity
    return identity


def _publication_targets(ctx, key, changes, decision):
    targets = _manifest(ctx, key, changes, decision)
    parents = _discover_parents(ctx, key, targets)
    if any(proof not in parents for proof in (target['parent_path'] for target in targets)):
        raise _Conflict
    return targets, parents


def _publication_ref(key, route, identifier):
    return store._mac(key, 'publication-ref', [route, identifier])[:32]


def _admission(ctx, accepted):
    request, route = accepted['request'], accepted['route']
    with closing(store.open_store(ctx, readonly=True)) as db, db:
        db.execute('BEGIN')
        key = store.publication_key(db, ctx)
        if route == 'suggestion':
            identifier = list(accepted['approval'])
            state = None
        else:
            selection = request['selection']
            identifier = [db._store_binding[0], selection['harness'], selection['request_id']]
            row = db.execute('SELECT status FROM requests WHERE vault_id=? AND harness=? AND request_id=?',
                             identifier).fetchone()
            state = row['status'] if row else None
        ref = _publication_ref(key, route, identifier)
        return key, ref, store.read_publication(db, key, ref), state


def _accept(ctx, accepted, decision):
    request, route = accepted['request'], accepted['route']
    with _transaction(ctx) as (db, key):
        approval, request_key = accepted.get('approval'), None
        if route == 'suggestion':
            now = store._microseconds(ctx.now())
            row = db.execute('SELECT expires_at FROM suggestions WHERE id=? AND revision=? AND expires_at>?',
                             (*approval, now)).fetchone()
            if row is None:
                return {'status': 'skipped', 'reason': 'conflict'}, key
            reservation = {'accepted': True, 'publish_until': row[0]}
        else:
            reservation = store.reserve(db, ctx, request, route, decision['target'] or {}, resume=True)
            if reservation.get('accepted'):
                request_key = list(reservation['key'])
        if reservation.get('accepted'):
            reservation['request_key'] = request_key
        return reservation, key


def _verify_replace(ctx, key, ref, marker, slot, change):
    target = marker['targets'][slot]
    path = ctx.vault / change['target']
    if (_parent_proof(key, path.parent) != target['parent']
            or store._mac(key, 'target', change['target']) != target['source']):
        raise _Conflict
    before = snapshot(ctx, change['target'])
    if (before != change['previous'] or (store._mac(key, 'before', before) if before else None) != target['before']):
        raise _Conflict
    if store._mac(key, 'old-stat', metadata._stamp(metadata._snapshot(path))) != target['old_stat']:
        raise _Conflict
    current = path.parent if change['previous'] is None else path
    if (not os.access(path.parent, os.W_OK | os.X_OK) or not os.access(current, os.W_OK)
            or not current.stat(follow_symlinks=False).st_mode & 0o222):
        raise PermissionError
    temp = _temporary(path.parent, ref, slot)
    identity = _temporary_identity(key, temp, target)
    if identity is None:
        raise _Conflict
    if os.name == 'nt' and before is not None:
        from beyin_v3_bridge import _check_windows_replacement_metadata
        _check_windows_replacement_metadata(path, temp)
    raw = store._read_private(temp, tuple(identity), policy.MAX_REQUEST_BYTES + 1)
    if (not hmac.compare_digest(raw, change['final'])
            or store._mac(key, 'digest', hashlib.sha256(raw).hexdigest()) != target['final']):
        raise _Conflict
    return temp, path


def _stage_changes(ctx, key, ref, marker, parents, changes, slots):
    for slot in slots:
        target, change = marker['targets'][slot], changes[slot]
        if target['withdrawn']:
            parent = parents[target['parent_path']]
            if _parent_proof(key, parent) != target['parent']:
                raise _Conflict
            _discard_temp(key, _temporary(parent, ref, slot), target)
            target['stage'] = target['temp'] = None
            _save_marker(ctx, ref, marker)
        _prepare_file(ctx, key, ref, marker, slot, ctx.vault / change['target'], change['final'])
        target['withdrawn'] = False
    marker['phase'] = 'ready'
    _save_marker(ctx, ref, marker)


def publish(ctx, accepted: dict, changes: tuple[dict, ...]) -> dict:
    """Commit a batch from a trusted builder using the current request and route.

    Each change carries the vault-relative target, snapshot() of the previous
    source (or None) and final bytes. Additional targets require the writer's
    authorize_extra callback. Suggestion approval also needs the exact row and
    a live authorize callback supplied by the local approval entry point.
    """
    marker = decision = fault = None
    ref = None
    replaced = False

    def cleanup_unpublished():
        # ExitStack runs this before releasing the Companion and vault locks.
        if replaced or any(target['published'] for target in marker['targets']):
            return
        try:
            cleanup_key, durable = _key_and_marker(ctx, ref)
            if durable is not None:
                _settle(ctx, cleanup_key, ref, durable, parents, report=False, unpublished_only=True)
        except Exception:
            # Retain the durable evidence if identity or storage no longer permits cleanup.
            # A cleanup error must not replace the publication result.
            pass

    try:
        route = accepted['route']
        request = accepted['request']
        if route not in ('direct', 'queue', 'suggestion') or not isinstance(changes, tuple):
            return policy.cli_error()
        if not 0 < len(changes) <= _MAX_TARGETS or len({change['target'] for change in changes}) != len(changes):
            return policy.cli_error()
        preflight = policy._publication_check(ctx, accepted, changes, remaining=())
        if not preflight.get('accepted'):
            return preflight
        fault = _fault_scope(request, route, accepted.get('approval'), preflight)
        # An approval cannot resume a marker for the shown revision. The review
        # list or maintenance reconciles it before a new explicit approval.
        if route != 'suggestion':
            reconcile_pending(ctx)
        with _locks(ctx, route) as locks:
            decision = policy._publication_check(ctx, accepted, changes, remaining=())
            if not decision.get('accepted'):
                return decision
            fault = _fault_scope(request, route, accepted.get('approval'), decision)
            compact = decision['compact']
            if compact is not None:
                locks.enter_context(_compact_lock(compact))
                decision = policy._publication_check(ctx, accepted, changes, remaining=())
                if not decision.get('accepted'):
                    return decision
                if decision['compact'] != compact:
                    raise _Conflict
            key, ref, marker, state = _admission(ctx, accepted)
            targets = parent_plan = None
            if marker is None and state in (None, 'reserved', 'queued'):
                verified = policy._publication_check(ctx, accepted, changes)
                if not verified.get('accepted'):
                    return verified
                if verified['binding'] != decision['binding'] or verified['compact'] != compact:
                    raise _Conflict
                creates_source = (route == 'direct' and request['op'] in ('note_create', 'task_create', 'receipt')
                                  or route == 'suggestion' and accepted.get('local_review')
                                  and decision['kind'] == 'note')
                if creates_source and len(changes) == 1 and changes[0]['previous'] is None:
                    source = _target(changes[0]['target'])
                    plan = _missing_parents((ctx.vault / source).parent)
                    if plan[2]:
                        parent_plan = plan
                if parent_plan is None:
                    targets, parents = _publication_targets(ctx, key, changes, decision)
            reservation, current_key = _accept(ctx, accepted, decision)
            if not hmac.compare_digest(key, current_key):
                raise _Conflict
            if not reservation.get('accepted'):
                status = reservation['status']
                return {'status': status, 'reason': reservation.get('reason', status),
                        'notify': reservation.get('notify', False), 'target_kind': decision['kind']}
            if parent_plan is not None:
                verified = policy._publication_check(ctx, accepted, changes)
                if not verified.get('accepted'):
                    return verified
                if verified['binding'] != decision['binding'] or verified['compact'] != compact:
                    raise _Conflict
                if store._microseconds(ctx.now()) >= reservation['publish_until']:
                    return _result(ctx, fault, 'skipped', 'expired')
                parent_identity = _create_parents(parent_plan)
                targets, parents = _publication_targets(ctx, key, changes, decision)
                if targets[0]['parent'] != store._mac(key, 'parent', parent_identity):
                    raise _Conflict
            authority = store._mac(key, 'authority', decision['binding'])
            if marker is not None:
                if (route == 'suggestion' or marker['authority'] != authority or marker['phase'] != 'ready'
                        or marker['vault'] != store._mac(key, 'vault', _root(ctx.vault))
                        or len(changes) != len(marker['targets'])):
                    raise _Conflict
                parents = _discover_parents(ctx, key, marker['targets'])
                remaining = []
                for slot, (change, target) in enumerate(zip(changes, marker['targets'])):
                    if (store._mac(key, 'target', change['target']) != target['source']
                            or store._mac(key, 'before', change['previous']) !=
                            (target['before'] or store._mac(key, 'before', None))
                            or store._mac(key, 'digest', hashlib.sha256(change['final']).hexdigest()) != target['final']):
                        raise _Conflict
                    phase, _, _ = _classify(ctx, key, ref, slot, marker, parents.get(target['parent_path']))
                    if phase == 'before':
                        remaining.append(slot)
                restage = [slot for slot in remaining if marker['targets'][slot]['withdrawn']]
                locks.callback(cleanup_unpublished)
                if restage:
                    ready = policy._publication_check(ctx, accepted, changes, remaining=tuple(remaining))
                    if not ready.get('accepted'):
                        return ready
                    if store._mac(key, 'authority', ready['binding']) != authority or ready['compact'] != compact:
                        raise _Conflict
                    _stage_changes(ctx, key, ref, marker, parents, changes, restage)
            else:
                if targets is None:
                    raise _Conflict
                marker = {'route': route, 'phase': 'preparing', 'request_key': reservation['request_key'],
                          'approval': list(accepted['approval']) if route == 'suggestion' else None,
                          'authority': authority, 'operation': request['op'], 'until': reservation['publish_until'],
                          **fault,
                          'partial_session': store._mac(key, 'session', fault['session']) if fault['session'] else None,
                          'vault': store._mac(key, 'vault', _root(ctx.vault)),
                          'compact': store._mac(key, 'parent-path', compact.relative_to(ctx.vault).as_posix())
                          if compact is not None else None, 'targets': targets}
                locks.callback(cleanup_unpublished)
                _save_marker(ctx, ref, marker)
                remaining = list(range(len(targets)))
                _stage_changes(ctx, key, ref, marker, parents, changes, remaining)
            for slot in remaining:
                if store._microseconds(ctx.now()) >= marker['until']:
                    result = _result(ctx, marker, 'skipped', 'expired')
                else:
                    result = policy._publication_check(ctx, accepted, changes, remaining=(slot,))
                if not result.get('accepted'):
                    if replaced or any(target['published'] for target in marker['targets']):
                        return _result(ctx, marker, 'partial', _PENDING, ref)
                    return result
                if store._mac(key, 'authority', result['binding']) != authority or result['compact'] != compact:
                    raise _Conflict
                temp, path = _verify_replace(ctx, key, ref, marker, slot, changes[slot])
                _replace(temp, path, key, marker['targets'][slot])
                replaced = True
                notes._fsync_parent(path)
                marker['targets'][slot]['published'] = True
                _save_marker(ctx, ref, marker)
            result = _settle(ctx, key, ref, marker, parents,
                             work_request=request if request['op'] == 'receipt' else None)
            if replaced and result['reason'] == 'conflict':
                return _result(ctx, marker, 'partial', _PENDING, ref)
            return result
    except ApprovalRefused:
        raise
    except TimeoutError:
        reason = 'lock_timeout'
    except _Conflict:
        if marker is None or not replaced:
            return outcome(ctx, 'publication', None, 'skipped', 'conflict', decision['kind'] if decision else 'none')
        reason = 'storage_error'
    except (KeyError, TypeError):
        reason = 'invalid_request'
    except _ERRORS:
        reason = 'storage_error'
    except Exception:
        reason = 'internal_error'
    if marker is not None:
        if replaced or any(target['published'] for target in marker['targets']):
            return _result(ctx, marker, 'partial', _PENDING, ref)
    if reason == 'invalid_request':
        return policy.cli_error(reason)
    if fault is None:
        selection = accepted.get('request', {}).get('selection', {})
        return outcome(ctx, selection.get('harness', 'publication'), None, 'error', reason, 'none')
    return _result(ctx, fault, 'error', reason)
