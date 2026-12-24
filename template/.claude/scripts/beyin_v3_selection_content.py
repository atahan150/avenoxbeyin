"""Prepare selective rules and preferences and scope automatic readers."""
import hashlib
from pathlib import Path
import re
import unicodedata

from beyin_v3 import _untrusted, sensitive_excluded
import beyin_v3_companion as companion
from beyin_v3_index import dir_key, read as read_exclusions
import beyin_v3_notes as notes
from beyin_v3_projects import (PROJECT_SCOPES_FILE, _file_stamp, candidate_project_folders,
                               canonical_directory, read_project_scopes)
from beyin_v3_selection_scope import _BINDINGS, _table, resolve
from beyin_v3_selection_state import _root, inspect_state
from beyin_v3_timed import OVERRIDE_KEY, UNTIL_KEY, timed_state


def parse(document):
    """Front matter parser of the sync engine, loaded only when a source is read (#233)."""
    from beyin_v3_sync import parse as sync_parse

    return sync_parse(document)


_RULE_OPS = ('rule_add', 'rule_update')
_RULE_NAMES = ('Kurallar.md', '.rules.md', 'rules.md')
_LIST = re.compile(r'(?:[-*+]|\d+[.)])[ \t]+')
_DATE = re.compile(r'(?:\*\*\d{4}-\d{2}-\d{2}[ \t]+·\*\*|\d{4}-\d{2}-\d{2}[ \t]+·)[ \t]+')
_HORIZONTAL = re.compile(r'[^\S\r\n\v\f\x1c-\x1f\x85\u2028\u2029]+')
_GLOBAL = {'global', 'genel', 'all', 'herkes'}
_EMPTY_MARKUP = re.compile(r'(?:[-+*]|\d+[.)]|#{1,6}|(?:[ \t]*[-*_]){3,})$')
_MANAGED_PREFERENCE = re.compile(r'tercih-[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\.md')
_SCOPE_MARKER = re.compile(r'(?i)\b(?:scope|kapsam):')


def today_change(ctx, target, payload: dict, accepted_at) -> dict:
    """Build the exact document from the reserved acceptance time and expiry."""
    from beyin_v3 import preference_scope_value
    from beyin_v3_projections import render
    from beyin_v3_selection import _publication_target

    source = _publication_target(ctx, 'preference_create', payload, target, payload)
    metadata = {'kind': 'preference', UNTIL_KEY: payload['expires_at']}
    if target:
        metadata.update(project=target['project'], project_id=target['project_id'])
        if preference_scope_value(metadata, None) is None:
            return {'reason': 'ambiguous_scope'}
    if OVERRIDE_KEY in payload:
        metadata[OVERRIDE_KEY] = payload[OVERRIDE_KEY]
    if timed_state(metadata, accepted_at) != 'active':
        return {'reason': 'expired'}
    if _excluded(ctx, source):
        return {'reason': 'sensitive'}
    raw = render(metadata, payload['text'] + '\n')
    return {'target': source, 'previous': None, 'final': raw.encode('utf-8')}


class AutomaticScope:
    """One read's strictly verified target and the known project boundaries."""

    def __init__(self, ctx, view, target=None):
        self.ctx = ctx
        self._target = None
        self._stamps = {}
        self.folders = {}
        self.conventional = {'projects', 'projeler'}
        self.complete = False
        self.roots = []
        self.identity = None
        self.companion = companion.directory(ctx.vault)
        try:
            self.conventional.update(name.casefold() for name in candidate_project_folders(ctx.vault))
            scopes = read_project_scopes(ctx.vault, strict=True)
            if scopes:
                for parts in scopes['blocked'] | scopes['missing_folders']:
                    self.folders[parts] = None
                for parts, (name, _) in scopes['folders'].items():
                    names = self.folders.setdefault(parts, set())
                    if names is not None:
                        names.add(name)
                    path = ctx.vault.joinpath(*parts)
                    self.roots.append((parts, path))
            if view['mode'] == 'on':
                rows, _, revision = _table(ctx, view)
                for row in rows:
                    parts = Path(row['folder']).parts
                    names = self.folders.setdefault(parts, set())
                    if names is not None:
                        names.add(row['project'])
                    self.roots.append((parts, Path(row['root'])))
                self.complete = True
            if target:
                self._stamps = {
                    ctx.vault / PROJECT_SCOPES_FILE: scopes['revision'][:-1] if scopes else None,
                    ctx.state / 'selective' / _BINDINGS: revision[:-1] if revision else None,
                }
                for path in (ctx.state / 'selective/config.json',
                             ctx.vault / notes.LOCAL_DIRECTORY / 'selective.json'):
                    self._stamps[path] = _file_stamp(path.lstat())
                self.identity = _root(ctx.vault / target['folder'])
                if inspect_state(ctx) == view:
                    self._target = target
        except (OSError, ValueError, TypeError, RuntimeError):
            pass

    @property
    def target(self):
        if self._target is None:
            return None
        try:
            for path, expected in self._stamps.items():
                try:
                    actual = _file_stamp(path.lstat())
                except FileNotFoundError:
                    actual = None
                if actual != expected:
                    return None
        except OSError:
            return None
        return self._target

    def record_scope(self, record):
        """Resolve scope by physical source first. Metadata can only narrow it."""
        source = record.get('source')
        if not isinstance(source, str):
            return None
        path = Path(source)
        if not path.parts or path.is_absolute() or path.drive or '..' in path.parts:
            return None
        parts = path.parts[:-1]
        if parts and parts[0] in ('tasks', 'receipts') and 'work_scope' in record:
            from beyin_v3_selection_work import matches_scope, task_source_matches
            target = self.target
            if not matches_scope(record, target):
                return None
            if parts[0] == 'tasks' and not task_source_matches(self.ctx, record):
                return None
            return 'project:' + target['project'] if target else 'global'
        folder = next((parts[:n] for n in range(len(parts), -1, -1)
                       if parts[:n] in self.folders), None)
        if folder is None:
            if parts and parts[0] in ('tasks', 'receipts'):
                return None
            if ('project_id' in record or record.get('project') or record.get('workspace_readers')
                    or parts and parts[0].casefold() in self.conventional
                    or path.name in _RULE_NAMES and not self.shared_rules(record)):
                return None
            # With a damaged map, only independently global locations are safe.
            if not self.complete and parts:
                common = self.companion
                if parts[0] != 'notes' and (common is None or not (self.ctx.vault / path).is_relative_to(common)):
                    return None
            return 'global'
        target = self.target
        if (target is None or not self.folders[folder] or folder != Path(target['folder']).parts
                or (('project_id' in record or _MANAGED_PREFERENCE.fullmatch(path.name))
                    and record.get('project_id') != target['project_id'])):
            return None
        try:
            if not self.identity or _root(self.ctx.vault.joinpath(*folder)) != self.identity:
                return None
            from beyin_v3_selection_scope import _no_nested_checkout
            if not _no_nested_checkout(self.ctx.vault / path.parent, self.ctx.vault.joinpath(*folder)):
                return None
        except (OSError, ValueError):
            return None
        from beyin_v3 import preference_scope_value
        return preference_scope_value(target, None)

    def shared_rules(self, record):
        return (self.companion is not None
                and self.ctx.vault / record['source'] == self.companion / 'Kurallar.md')

    def rules(self, text):
        """Keep complete items only when every scope tag proves the same target."""
        aliases = {}
        for parts, names in self.folders.items():
            for alias in {'/'.join(parts), *(names or ())}:
                aliases.setdefault(companion.scope_key(alias), set()).add(parts)

        target = self.target

        def allowed(item):
            tags = list(companion.SCOPE_TAG.finditer(item))
            if (len(tags) != len(_SCOPE_MARKER.findall(item))
                    or any(not match[1] and match.start() and item[match.start() - 1] == '['
                           for match in tags)
                    or any(not part.strip() for match in tags for part in (match[1] or match[2]).split(','))):
                return False
            names = companion.rule_scopes(item)
            if not names:
                return True
            if target is None or not self.complete or any(
                    companion.scope_key(tag) in _GLOBAL
                    for match in tags
                    for tag in (match[1] or match[2]).split(',')):
                return False
            parts = Path(target['folder']).parts
            if any(aliases.get(name) != {parts} for name in names):
                return False
            return any(resolve(self.ctx, (root,), root) == target
                       for folder, root in self.roots if folder == parts)

        return companion.filter_scoped_rules(text, allow_item=allowed)


def automatic_scope(ctx, harness=None, payload=None):
    """Derive the automatic read scope from an original client event or no session."""
    from beyin_v3_selection_session import (
        _ERRORS, _IDENTITY_ENV, _event_identity, _hash, _native_roots, _record, _row, _store,
        _verified_roots, blocked,
    )

    view = inspect_state(ctx)
    if view['mode'] in ('legacy', 'off'):
        return None
    target = None
    if view['mode'] == 'on' and isinstance(harness, str) and harness in _IDENTITY_ENV and payload:
        try:
            identity = _event_identity(harness, payload)
            key = (view['vault_id'], harness, _hash(identity)) if identity else None

            def original_record():
                if key is not None:
                    with _store(ctx, view) as db:
                        row = _row(db, key)
                        if row and not row['closed'] and row['config_id'] == view['config_id']:
                            return _record(db, key, row)
                return None

            record = original_record()
            if record and record['binding'] and not blocked(ctx, record):
                current = _verified_roots(record['current_roots'])
                opened = _verified_roots(record['opening_roots'])
                actual = tuple(canonical_directory(root) for root in _native_roots(harness, payload))
                within = all(any(root.is_relative_to(parent) for parent in current) for root in actual)
                roots = tuple(dict.fromkeys((*current, *actual)))
                resolved = resolve(ctx, roots, actual[0]) if within else None
                if (resolved
                        and resolved['project_id'] == record['project_id']
                        and resolved['binding'] == record['binding']
                        and (current == opened or resolve(ctx, opened, opened[0]) == resolved)
                        and original_record() == record and inspect_state(ctx) == view):
                    target = resolved
        except _ERRORS:
            pass
    scope = AutomaticScope(ctx, view, target)
    if target and resolve(ctx, roots, actual[0]) != target:
        scope._target = None
    return scope


def visible_for_session(ctx, record: dict, session: dict) -> bool:
    scope = automatic_scope(ctx, session.get('harness'), session)
    return scope is None or scope.record_scope(record) is not None


def normalize(text: str) -> str:
    """Compare rule text without its list marker and generated date."""
    text = unicodedata.normalize('NFC', text).strip()
    if marker := _LIST.match(text):
        text = text[marker.end():]
    if date := _DATE.match(text):
        text = text[date.end():]
    return _HORIZONTAL.sub(' ', text).strip()


def _scope_reason(ctx, target, text):
    text = unicodedata.normalize('NFC', text)
    project_tags = companion.rule_scopes(text)
    global_tag = any(
        companion.scope_key(item) in _GLOBAL
        for match in companion.SCOPE_TAG.finditer(text)
        for item in (match[1] or match[2]).split(',')
    )
    if target is None:
        return 'ambiguous_scope' if project_tags else None
    if global_tag:
        return 'ambiguous_scope'
    if not project_tags:
        return None
    if project_tags != {companion.scope_key(target['project'])}:
        return 'ambiguous_scope'

    scopes = read_project_scopes(ctx.vault, strict=True)
    rows, _, _ = _table(ctx, inspect_state(ctx))
    matches = {Path(row['folder']).parts for row in rows
               if companion.scope_key(row['project']) in project_tags}
    if scopes:
        matches.update(folder for folder, (project, _) in scopes['folders'].items()
                       if companion.scope_key(project) in project_tags)
    return None if matches == {Path(target['folder']).parts} else 'ambiguous_scope'


def _rule_source(ctx, target):
    if target is None:
        folder = companion.directory(ctx.vault, strict=True)
        if folder is None:
            return None
        identity = _root(folder)
        if identity is None and folder != ctx.vault / companion.DEFAULT_DIRECTORY:
            return None
        return (folder / _RULE_NAMES[0]).relative_to(ctx.vault).as_posix()

    folder = ctx.vault / target['folder']
    if _root(folder) is None:
        return None
    candidates = []
    for name in _RULE_NAMES:
        try:
            (folder / name).lstat()
        except FileNotFoundError:
            continue
        candidates.append(name)
    if len(candidates) > 1:
        return None
    return (folder / (candidates[0] if candidates else _RULE_NAMES[0])).relative_to(ctx.vault).as_posix()


def _excluded(ctx, source, *, work_receipt=False):
    from beyin_v3_source_paths import scan_skips_dir

    excluded, error, _ = read_exclusions(ctx.state, ctx.vault)
    if error:
        raise ValueError
    excluded = {dir_key(name) for name in excluded}
    return any(dir_key(part) in excluded or (
        not (work_receipt and index == 0 and part == 'receipts') and scan_skips_dir(part, sensitive_excluded))
        for index, part in enumerate(Path(source).parts[:-1]))


def _item_spans(document):
    """Find the exact text spans of the items accepted by the shared rule parser."""
    _, body = parse(document)
    offset = len(document) - len(body)
    fence = None
    spans = []
    for line in body.splitlines(keepends=True):
        prefix = int(offset == 0 and line.startswith('\ufeff'))
        content = line[prefix:].rstrip()
        marker = companion.FENCE.match(content)
        if marker:
            delimiter = marker[1]
            if fence is None:
                fence = delimiter
            elif delimiter.startswith(fence):
                fence = None
        elif fence is None and next(notes._rule_lines(line[prefix:], body_only=True), None) is not None:
            start = _LIST.match(line[prefix:]).end()
            date = _DATE.match(content, start)
            end = max(start, len(content))
            spans.append((offset + prefix + (date.end() if date else start), offset + prefix + end))
        offset += len(line)
    return spans


def _items(document):
    return list(notes._rule_lines(document.removeprefix('\ufeff')))


def _new_item(text):
    from beyin_v3_selection import _Invalid, _text

    _text(text, line=True)
    item = unicodedata.normalize('NFC', text).strip()
    if not item or _EMPTY_MARKUP.fullmatch(item) or _DATE.match(item):
        raise _Invalid
    if _items('- ' + item) != ['- ' + item]:
        raise _Invalid
    return item


def _raw_change(ctx, target, op, payload, before):
    from beyin_v3_selection import MAX_REQUEST_BYTES, _Invalid

    current = notes.decode_utf8(before) if before is not None else ''
    prior = _items(current)
    item = _new_item(payload['text' if op == 'rule_add' else 'new_item'])
    if reason := _scope_reason(ctx, target, item):
        return {'reason': reason}
    comparable = list(map(normalize, prior))
    key = normalize(item)
    if op == 'rule_add':
        if key in comparable:
            return {'reason': 'unchanged'}
        eol = '\r\n' if '\r\n' in current else '\n'
        separator = '' if not current or current.endswith(('\n', '\r')) else eol
        date = ctx.now().date().isoformat()
        line = f'- **{date} ·** {item}'
        final = current + separator + line + eol
        expected = prior + [line]
    else:
        digest = hashlib.sha256(before).hexdigest() if before is not None else None
        if payload['expected_source_digest'] != digest:
            return {'reason': 'conflict'}
        old = normalize(payload['current_item'])
        if comparable.count(old) != 1:
            return {'reason': 'conflict'}
        if key == old:
            return {'reason': 'unchanged'}
        if key in comparable:
            return {'reason': 'conflict'}
        index = comparable.index(old)
        spans = _item_spans(current)
        if len(spans) != len(prior):
            return {'reason': 'conflict'}
        start, end = spans[index]
        final = current[:start] + item + current[end:]
        expected = prior[:]
        expected[index] = prior[index][:-len(current[start:end])] + item

    if _items(final) != expected:
        raise _Invalid
    if reason := _scope_reason(ctx, target, expected[-1 if op == 'rule_add' else index]):
        return {'reason': reason}
    encoded = final.encode('utf-8')
    if len(encoded) > MAX_REQUEST_BYTES:
        raise _Invalid
    return {'final': encoded}


def rule_change(ctx, target: dict | None, op: str, payload: dict) -> dict:
    """Build a publication change or return a fixed reason under the writer's locks."""
    from beyin_v3_selection import _Invalid, _lock_owner, _payload_schema, _read_source, _scan
    from beyin_v3_selection_publish import _Conflict, snapshot

    if _lock_owner(ctx) is None or op not in _RULE_OPS:
        return {'reason': 'invalid_request'}
    try:
        _payload_schema(op, payload, 'global' if target is None else 'project')
        source = _rule_source(ctx, target)
        if source is None:
            return {'reason': 'ambiguous_scope'}
        if _excluded(ctx, source):
            return {'reason': 'sensitive'}
        previous = snapshot(ctx, source)
        raw = _read_source(ctx, source)
        if (hashlib.sha256(raw).hexdigest() if raw is not None else None) != (
                previous['digest'] if previous else None):
            return {'reason': 'conflict'}
        result = _raw_change(ctx, target, op, payload, raw)
        document = notes.decode_utf8(result['final'] if 'final' in result else raw or b'')
        if _untrusted(parse(document)[0]):
            return {'reason': 'sensitive'}
        if reason := _scan(ctx, {'target': source, 'document': document}):
            return {'reason': reason}
        return ({'target': source, 'previous': previous, 'final': result['final']}
                if 'final' in result else result)
    except _Invalid:
        return {'reason': 'invalid_request'}
    except (_Conflict, ValueError):
        return {'reason': 'conflict'}


def _final_rule_reason(ctx, target, source, before, document, *, text=None):
    """Validate an appended item's final Markdown on direct and approved routes."""
    if _excluded(ctx, source) or _untrusted(parse(document)[0]):
        return 'sensitive'
    prior = notes.decode_utf8(before) if before is not None else ''
    old, new = _items(prior), _items(document)
    if len(new) != len(old) + 1 or new[:-1] != old:
        return 'invalid_request'
    added = new[-1]
    if reason := _scope_reason(ctx, target, added):
        return reason
    item = normalize(added)
    if not item or _EMPTY_MARKUP.fullmatch(item):
        return 'invalid_request'
    if item in map(normalize, old) or text is not None and normalize(text) != item:
        return 'conflict'
    if before is not None:
        if not document.startswith(prior) or document[len(prior):].strip() != added:
            return 'conflict'
    else:
        prefix, _, suffix = document.rpartition(added)
        if suffix.strip() or prefix.strip() and not re.fullmatch(r'#[ \t]+[^\r\n]+', prefix.strip()):
            return 'invalid_request'
    return None


def approved_note_source(item_id, target):
    from beyin_v3_selection_state import _hex

    if not _hex(item_id, 32):
        raise ValueError
    folder = target['folder'] if target else 'notes'
    return f'{folder}/oneriden-{item_id}.md'


def knowledge_change(ctx, target, op, payload, *, approval_id=None) -> dict:
    """Prepare a standalone note or one body replacement without a write."""
    from beyin_v3_projections import render
    from beyin_v3_selection import _Invalid, _lock_owner, _payload_schema, _read_source, _scan
    from beyin_v3_selection_publish import _Conflict, snapshot
    from beyin_v3_sync import SyncEngine, _check_source_size
    from beyin_v3_timed import is_timed

    if _lock_owner(ctx) is None or op not in ('note_create', 'note_update'):
        return {'reason': 'invalid_request'}
    try:
        if approval_id is not None:
            if op != 'note_create' or not isinstance(payload, dict) or payload.keys() != {'text'}:
                return {'reason': 'invalid_request'}
            try:
                payload = dict(payload, source=approved_note_source(approval_id, target))
            except ValueError:
                return {'reason': 'invalid_request'}
        _payload_schema(op, payload, 'project' if target else 'global')
        source = payload['source']
        engine = SyncEngine.source_reader(ctx)
        if notes.source_path(engine, source) != ctx.vault / source:
            return {'reason': 'conflict'}
        notes.refuse_unicode_alias(ctx.vault, source)
        if engine.store is not None:
            notes._refuse_tracked_view(engine, source)
        raw = _read_source(ctx, source)
        previous = snapshot(ctx, source) if _root((ctx.vault / source).parent) else None
        if (hashlib.sha256(raw).hexdigest() if raw is not None else None) != (
                previous['digest'] if previous else None):
            return {'reason': 'conflict'}
        if op == 'note_create':
            if raw is not None or payload['text'].lstrip().startswith('---'):
                return {'reason': 'conflict'}
            if target is None:
                engine._check_note_create_source(source)
            metadata = {'kind': 'note', 'visibility': 'internal'}
            if approval_id is not None:
                if reason := _scope_reason(ctx, target, payload['text']):
                    return {'reason': reason}
                metadata['remote_allowed'] = False
            if target:
                metadata.update(project_id=target['project_id'], project=target['project'])
            document = render(metadata, payload['text'] + '\n')
        else:
            if previous is None or previous['digest'] != payload['expected_source_digest']:
                return {'reason': 'conflict'}
            original = notes.decode_utf8(raw)
            metadata, body = parse(original)
            if metadata.get('kind') != 'note' or metadata.get('generated') or is_timed(metadata):
                return {'reason': 'conflict'}
            crlf = '\r\n' in original
            matches = notes._anchor_matches(body, payload['old'], crlf)
            if len(matches) != 1 or matches[0] == (0, len(body)):
                return {'reason': 'conflict'}
            first, last = matches[0]
            offset = len(original) - len(body)
            document = notes._replace_anchor(original, offset + first, offset + last, payload['new'], crlf)
            final_metadata, final_body = parse(document)
            if final_metadata != metadata or len(document) - len(final_body) != offset:
                return {'reason': 'conflict'}
            refs = notes.evidence_refs(engine, metadata.get('evidence_refs'), source)
            if refs:
                from beyin_v3_selection import _source_policy
                if reason := _source_policy(ctx, inspect_state(ctx), {'refs': refs}, target):
                    return {'reason': reason}
            if document == original:
                return {'reason': 'unchanged'}
        notes._human(document)
        if reason := _scan(ctx, {'target': source, 'document': document}):
            return {'reason': reason}
        final = document.encode('utf-8')
        _check_source_size(len(final))
        return {'target': source, 'previous': previous, 'final': final}
    except _Invalid:
        return {'reason': 'invalid_request'}
    except (ValueError, _Conflict):
        return {'reason': 'conflict'}
