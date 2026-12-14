"""Resolve one explicit project and maintain the local selective bindings."""
import os
from pathlib import Path
import secrets

import beyin_v3_kapi as kapi
import beyin_v3_notes as notes
from beyin_v3_projects import (
    PROJECT_SCOPES_FILE, _PROJECT_JSON_LIMIT, _file_stamp, _read_strict_json, canonical_directory,
    read_project_scopes,
)
from beyin_v3_selection_state import (
    Context, _digest, _directory, _encode, _hex, _publish, _root, inspect_state,
)

_BINDINGS = 'bindings.json'
_ROW_FIELDS = {'id', 'generation', 'root', 'root_id', 'folder', 'folder_id', 'project', 'kapi_id'}
_CONFLICT = {'code': 409, 'reason': 'conflict'}
_INVALID = {'code': 400, 'reason': 'invalid_request'}
_UNAVAILABLE = {'code': 503, 'reason': 'config_error'}


class _InvalidBindingTarget(ValueError):
    """The requested root or folder cannot be bound."""


def _within(path, parent):
    # Windows Path comparisons fold case even on case-sensitive NTFS directories.
    return path.parts[:len(parent.parts)] == parent.parts


def _positive(value):
    return type(value) is int and value > 0


def _relative_parts(folder):
    if not isinstance(folder, str) or any(char in folder for char in '\r\n\0'):
        raise ValueError
    parts = folder.split('/')
    if any(part in ('', '.', '..') or Path(part).parts != (part,) or Path(part).anchor
           for part in parts):
        raise ValueError
    return parts


def _absolute_root(value):
    if not isinstance(value, str) or any(char in value for char in '\r\n\0'):
        raise ValueError
    root = Path(value)
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError
    return root


def _binding(row):
    return {'id': row['id'], 'generation': row['generation']}


def _valid_row(row, generation):
    if not (isinstance(row, dict) and row.keys() == _ROW_FIELDS and _hex(row['id'], 32)
            and _positive(row['generation']) and row['generation'] <= generation
            and kapi._valid_fs_id(row['root_id']) and kapi._valid_fs_id(row['folder_id'])
            and isinstance(row['project'], str) and row['project']
            and (row['kapi_id'] is None or isinstance(row['kapi_id'], str)
                 and kapi._ID.fullmatch(row['kapi_id']))):
        return False
    return str(_absolute_root(row['root'])) == row['root'] and bool(_relative_parts(row['folder']))


def _table(ctx, view):
    directory = ctx.state / 'selective'
    if (_root(ctx.state) != view['roots']['state']
            or _directory(directory) != view['selective']):
        raise ValueError
    if os.name == 'posix':
        info = directory.lstat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError
    data, revision = _read_strict_json(directory / _BINDINGS, private=True)
    if revision is None:
        return [], 0, None
    if (not isinstance(data, dict) or data.keys() != {'schema', 'vault_id', 'generation', 'bindings'}
            or type(data['schema']) is not int or data['schema'] != 1
            or data['vault_id'] != view['vault_id'] or not _positive(data['generation'])
            or not isinstance(data['bindings'], list)):
        raise ValueError
    rows, generation = data['bindings'], data['generation']
    if not all(_valid_row(row, generation) for row in rows):
        raise ValueError
    if (any(len({row[key] for row in rows}) != len(rows) for key in ('root', 'id', 'generation'))
            or len({tuple(row['root_id']) for row in rows}) != len(rows)):
        raise ValueError
    return rows, generation, revision


def inspect_bindings(ctx: Context, *, verify_store=False) -> dict:
    """Read-only snapshot for local binding changes, including the table revision."""
    return _inspect_bindings(ctx, inspect_state(ctx, verify_store=verify_store))


def _inspect_bindings(ctx, state):
    view = dict(state, bindings=[], bindings_generation=None, bindings_revision=None)
    if state['vault_id'] and state['selective']:
        try:
            rows, generation, revision = _table(ctx, state)
            view.update(bindings=rows, bindings_generation=generation, bindings_revision=revision)
        except (OSError, ValueError, RecursionError):
            path = ctx.state / 'selective' / _BINDINGS
            try:
                if (_root(ctx.state) == state['roots']['state']
                        and _directory(path.parent) == state['selective']):
                    view['bindings_revision'] = _file_stamp(path.lstat())
            except (OSError, ValueError):
                pass
    return view


def _kapi_links(ctx, vault):
    data, revision = _read_strict_json(ctx.state / kapi.REGISTRY)
    if revision is None:
        return []
    if (not isinstance(data, dict) or type(data.get('schema')) is not int
            or data['schema'] != kapi.SCHEMA or not isinstance(data.get('links'), list)):
        raise ValueError
    record, version = _read_strict_json(ctx.state / kapi.RECORD)
    for source in (data, record if version is not None else {}):
        if not isinstance(source, dict):
            raise ValueError
        owner = source.get('vault')
        if owner is not None and canonical_directory(_absolute_root(owner)).parts != vault.parts:
            raise ValueError
    links = [kapi._clean_link(row) for row in data['links']]
    if any(not row for row in links):
        raise ValueError
    if (any(len({row[key] for row in links}) != len(links) for key in ('root', 'id'))
            or len({tuple(row['fs_id']) for row in links}) != len(links)):
        raise ValueError
    return links


def _permission(path, links):
    link, reason = kapi.match(path, links)
    if reason == 'stale':
        raise ValueError
    if link is None:
        return None
    if canonical_directory(_absolute_root(link['root'])).parts != Path(link['root']).parts:
        raise ValueError
    # Kapı's display name does not form part of the selective grant.
    return link['id']


def _target(vault_id, folder, identity, project, binding):
    return {'project_id': _digest(_encode([vault_id, folder, identity])), 'folder': folder,
            'project': project, 'binding': binding}


def _no_nested_checkout(folder, root):
    while folder.parts != root.parts:
        try:
            (folder / '.git').lstat()
        except FileNotFoundError:
            folder = folder.parent
        else:
            return False
    return True


def _internal(vault, view, paths):
    scopes = read_project_scopes(vault, strict=True)
    if scopes is None:
        return None
    blocked = scopes['blocked'] | scopes['missing_folders']
    candidates = scopes['folders'].keys() | blocked
    selected = None
    for path in paths:
        parts = path.parts[len(vault.parts):]
        matched = next((parts[:n] for n in range(len(parts), -1, -1)
                        if parts[:n] in candidates), None)
        if matched is None or matched in blocked or (selected is not None and selected != matched):
            return None
        selected = matched
        if not _no_nested_checkout(path, vault.joinpath(*matched)):
            return None
    folder = vault.joinpath(*selected)
    project, identity = scopes['folders'][selected]
    if (canonical_directory(folder).parts != folder.parts or kapi.fs_id(folder) != list(identity)
            or _file_stamp((vault / PROJECT_SCOPES_FILE).lstat()) != scopes['revision'][:-1]):
        return None
    relative = '/'.join(selected)
    # The source has no generation counter. Its snapshot and the target object
    # version the implicit grant, including after an edit that restores its text.
    version = _digest(_encode([view['vault_id'], relative, identity, project, scopes['revision']]))
    binding = {'id': version[:32], 'generation': int(version[32:45], 16) + 1}
    return _target(view['vault_id'], relative, identity, project, binding)


def _external(ctx, vault, view, paths):
    rows, _, revision = _table(ctx, view)
    registry = [dict(row, fs_id=row['root_id']) for row in rows]
    linked = kapi.linked_root(paths, vault, registry)
    if linked is None:
        return None
    root = Path(linked['root'])
    if (canonical_directory(root).parts != root.parts or kapi.fs_id(root) != linked['root_id']
            or any(not _within(path, root) or not _no_nested_checkout(path, root) for path in paths)):
        return None
    permissions = _kapi_links(ctx, vault)
    if any(_permission(path, permissions) != linked['kapi_id'] for path in (root, *paths)):
        return None
    folder = vault.joinpath(*_relative_parts(linked['folder']))
    if (canonical_directory(folder).parts != folder.parts or kapi.fs_id(folder) != linked['folder_id']
            or _directory(ctx.state / 'selective') != view['selective']
            or _file_stamp((ctx.state / 'selective' / _BINDINGS).lstat()) != revision[:-1]):
        return None
    return _target(view['vault_id'], linked['folder'], linked['folder_id'], linked['project'],
                   _binding(linked))


def resolve(ctx: Context, roots: tuple[Path, ...], cwd: Path) -> dict | None:
    """Return one current explicit project, or None for a silent ambiguous_scope skip."""
    if not isinstance(roots, tuple) or not roots:
        return None
    try:
        view = inspect_state(ctx)
        if view['mode'] not in ('on', 'off'):
            return None
        vault = canonical_directory(ctx.vault)
        if _root(vault) != view['roots']['vault']:
            return None
        session = tuple(canonical_directory(root) for root in roots)
        directory = canonical_directory(cwd)
        if not any(_within(directory, root) for root in session):
            return None
        paths = (*session, directory)
        identities = tuple(kapi.fs_id(path) for path in paths)
        internal = tuple(_within(path, vault) for path in paths)
        if not all(identities) or (any(internal) and not all(internal)):
            return None
        target = _internal(vault, view, paths) if all(internal) else _external(ctx, vault, view, paths)
        if (target is not None and inspect_state(ctx) == view
                and all(canonical_directory(path).parts == path.parts and kapi.fs_id(path) == identity
                        for path, identity in zip(paths, identities))):
            return target
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return None


def _binding_candidate(ctx, fields):
    vault = canonical_directory(ctx.vault)
    try:
        root = canonical_directory(_absolute_root(fields['root']))
        folder = canonical_directory(vault.joinpath(*_relative_parts(fields['folder'])))
    except (FileNotFoundError, NotADirectoryError, ValueError):
        raise _InvalidBindingTarget from None
    if not _within(folder, vault):
        raise _InvalidBindingTarget
    root_id, folder_id = kapi.fs_id(root), kapi.fs_id(folder)
    if not root_id or not folder_id:
        raise ValueError
    if kapi.linked_root((root,), vault, [{'root': str(root), 'fs_id': root_id}]) is None:
        from beyin_v3_bridge import refused_root
        # A missing Kapı match can also mean that identity verification failed.
        if kapi._vault_owned(root, vault) or refused_root(root, vault):
            raise _InvalidBindingTarget
        raise ValueError
    return {'root': str(root), 'root_id': root_id, 'folder': '/'.join(folder.parts[len(vault.parts):]),
            'folder_id': folder_id, 'project': folder.name,
            'kapi_id': _permission(root, _kapi_links(ctx, vault))}


def _binding_view_error(current, expected, *, confirmed):
    if confirmed and current != expected:
        return dict(_CONFLICT)
    if current['mode'] not in ('on', 'off') or current['bindings_generation'] is None:
        return dict(_UNAVAILABLE)
    if current != expected:
        return dict(_CONFLICT)
    return None


def _valid_binding_fields(action, fields):
    if not isinstance(fields, dict):
        return False
    if action == 'unbind':
        return (fields.keys() == {'id', 'generation'} and _hex(fields['id'], 32)
                and _positive(fields['generation']))
    if action != 'bind' or fields.keys() != {'root', 'folder'}:
        return False
    try:
        _absolute_root(fields['root'])
        _relative_parts(fields['folder'])
    except ValueError:
        return False
    return True


def preview_binding(ctx, view, action, fields):
    """Resolve the exact row or filesystem objects affected by a binding change."""
    if not _valid_binding_fields(action, fields):
        return dict(_INVALID)
    if action == 'unbind':
        return next((row for row in view['bindings'] if _binding(row) == fields), dict(_CONFLICT))
    try:
        candidate = _binding_candidate(ctx, fields)
    except _InvalidBindingTarget:
        return dict(_INVALID)
    except (OSError, ValueError, RecursionError):
        return dict(_UNAVAILABLE)
    if any(row['root'] == candidate['root'] or row['root_id'] == candidate['root_id']
           for row in view['bindings']):
        return dict(_CONFLICT)
    return candidate


def recovery_bindings(ctx, view):
    """Keep only rows whose stored root, target and Kapı identities still match."""
    kept = []
    for row in view['bindings']:
        fields = {name: row[name] for name in ('root', 'folder')}
        try:
            candidate = _binding_candidate(ctx, fields)
        except (OSError, ValueError, RecursionError):
            continue
        if all(row[key] == value for key, value in candidate.items()):
            kept.append(row)
    return kept


def restore_bindings(ctx, state, shown, kept):
    """Repair bindings while the transition marker still prevents managed writes."""
    current = _inspect_bindings(ctx, state)
    if current != shown or recovery_bindings(ctx, current) != kept:
        return dict(_CONFLICT)
    if kept == current['bindings'] and current['bindings_generation'] is not None:
        return None
    if current['bindings_revision'] is None:
        # No table to repair, or its object cannot be safely inspected.
        path = ctx.state / 'selective' / _BINDINGS
        if (_root(ctx.state) != state['roots']['state']
                or _directory(path.parent) != state['selective']):
            return dict(_UNAVAILABLE)
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        return dict(_UNAVAILABLE)
    generation = (current['bindings_generation'] or 0) + 1
    return _write_bindings(ctx, state, kept, generation)


def _write_bindings(ctx, view, rows, generation):
    if (_root(ctx.state) != view['roots']['state']
            or _directory(ctx.state / 'selective') != view['selective']):
        return dict(_UNAVAILABLE)
    raw = _encode({'schema': 1, 'vault_id': view['vault_id'], 'bindings': rows,
                   'generation': generation})
    if len(raw) > _PROJECT_JSON_LIMIT:
        return dict(_UNAVAILABLE)
    _publish(ctx.state / 'selective' / _BINDINGS, raw)
    return None


def change_binding(ctx: Context, view: dict, action: str, fields: dict, *, shown=None, authorize=None) -> dict:
    """Apply a local owner operation against an unchanged inspect_bindings snapshot."""
    if not _valid_binding_fields(action, fields):
        return dict(_INVALID)
    confirmed = shown is not None
    try:
        current = inspect_bindings(ctx, verify_store=confirmed)
        if error := _binding_view_error(current, view, confirmed=confirmed):
            return error
        if shown is None:
            shown = preview_binding(ctx, current, action, fields)
            if 'code' in shown:
                return shown
        with notes.vault_locked(ctx.vault):
            latest = inspect_bindings(ctx, verify_store=confirmed)
            if error := _binding_view_error(latest, current, confirmed=confirmed):
                return error
            if preview_binding(ctx, current, action, fields) != shown:
                return dict(_CONFLICT)
            rows = current['bindings']
            generation = current['bindings_generation'] + 1
            if action == 'bind':
                rows = [*rows, dict(shown, id=secrets.token_hex(16), generation=generation)]
            else:
                rows = [row for row in rows if _binding(row) != fields]
            latest = inspect_bindings(ctx, verify_store=confirmed)
            if error := _binding_view_error(latest, current, confirmed=confirmed):
                return error
            if preview_binding(ctx, current, action, fields) != shown:
                return dict(_CONFLICT)
            if authorize is not None:
                authorize()
            if error := _write_bindings(ctx, current, rows, generation):
                return error
            updated = inspect_bindings(ctx)
            if (updated['mode'] in ('on', 'off') and updated['bindings'] == rows
                    and updated['bindings_generation'] == generation):
                return updated
            return dict(_UNAVAILABLE)
    except (OSError, ValueError, RecursionError, notes.NoteConflict):
        return dict(_UNAVAILABLE)
