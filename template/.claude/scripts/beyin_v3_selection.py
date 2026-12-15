"""Validate managed writes before any content reaches a writer."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import RFC_4122, UUID

import beyin_v3_notes as notes
import beyin_v3_selection_session as sessions
from beyin_v3_projects import canonical_directory, read_project_scopes
from beyin_v3_selection_result import outcome
from beyin_v3_selection_scope import _table as binding_table, resolve
from beyin_v3_selection_state import Context, _hex, _root, _unique, inspect_state, never_configured


MAX_REQUEST_BYTES = 1024 * 1024
COMMAND = 'selective-write'
_CONTROLS = {'selection_status': None, 'block_session': 'deny_session', 'deny_content': 'deny_content'}
_CLASSES = {
    'today': ('explicit_day', ('preference_create',)),
    'project_decision': ('explicit_project', ('rule_add', 'rule_update')),
    'global_rule': ('explicit_cross_session', ('rule_add', 'rule_update')),
    'knowledge': ('explicit_save', ('note_create', 'note_update')),
    'work': ('work_result', ('task_create', 'task_update', 'receipt')),
    'suggestion': ('inferred_lesson', ('suggest',)),
}
_PAYLOAD_FIELDS = {
    'preference_create': ('text', 'preference_override'),
    'rule_add': ('text', ''),
    'rule_update': ('current_item new_item expected_source_digest', ''),
    'note_create': ('source text', ''),
    'note_update': ('source expected_source_digest old new', ''),
    'task_create': ('id result', 'next_step refs'),
    'task_update': ('id result expected_revision', 'next_step refs'),
    'receipt': ('event_id result refs', 'next_step'),
    'suggest': ('text destination', ''),
}
_KINDS = {
    'today': 'preference', 'project_decision': 'project_rule', 'global_rule': 'global_rule',
    'knowledge': 'note', 'work': 'task', 'suggestion': 'suggestion',
}
_DESTINATIONS = {'global': ('global_rule', 'knowledge'), 'project': ('project_decision', 'knowledge')}
_SESSION_FIELDS = {'v', 'harness', 'session'}
_WRITE_FIELDS = _SESSION_FIELDS | {'request_id', 'issued_at', 'generation', 'save', 'class', 'basis', 'scope'}
_TIMESTAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z')
_UUID_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ITEM_START = re.compile(r'(?:[-+*]\s|[0-9]+[.)]\s|#{1,6}\s|>|\x60{3}|~{3}|---+$)')
_WORK_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
_READ_COMMANDS = frozenset({
    'doctor', 'parts', 'context', 'note-read', 'recap', 'journey', 'history', 'triage',
    'session-writes', 'observation', 'learn', 'lint',
})


class _Invalid(ValueError):
    pass


def cli_error(reason='invalid_request'):
    return {'status': 'error', 'reason': reason, 'notify': False, 'target_kind': 'none'}


_ERROR_REASONS = frozenset({'config_error', 'session_unverified', 'invalid_request', 'storage_error',
                            'lock_timeout', 'internal_error'})


def _denied(reason):
    """§10: a refused batch keeps errors as errors; a policy reason is a plain skip.

    A skip never notifies and leaves the active fault marker alone.
    """
    if reason in _ERROR_REASONS:
        return cli_error(reason)
    return {'status': 'skipped', 'reason': reason, 'notify': False, 'target_kind': 'none'}


def _expect(condition):
    if not condition:
        raise _Invalid


def _text(value, *, line=False):
    _expect(isinstance(value, str) and bool(value.strip()))
    _expect(not any(ord(c) < 32 and c not in '\r\n\t' or 127 <= ord(c) <= 159 for c in value))
    _expect(len(value.encode('utf-8')) <= MAX_REQUEST_BYTES)
    if line:
        _expect(not any(c in value for c in '\r\n\u2028\u2029')
                and not _ITEM_START.match(value.strip()))


def _version(value, key):
    _expect(isinstance(value, dict) and value.keys() == {key, 'generation'}
            and _hex(value[key], 32) and type(value['generation']) is int and value['generation'] > 0)


def _issued_at(selection):
    raw, stamp = selection['request_id'], selection['issued_at']
    _expect(isinstance(raw, str) and len(raw) == 36 and isinstance(stamp, str) and _TIMESTAMP.fullmatch(stamp))
    identifier = UUID(raw)
    instant = datetime.fromisoformat(stamp)
    _expect(str(identifier) == raw and identifier.variant == RFC_4122 and identifier.version == 7
            and identifier.int >> 80 == (instant - _UUID_EPOCH) // timedelta(milliseconds=1))
    return instant


def _today_deadline(issued, accepted_at):
    """Return the exact deadline and its UTC instant for a first same-day acceptance."""
    import time
    from beyin_v3_timed import next_local_day_start, parse_instant

    try:
        if time.localtime(issued.timestamp())[:3] != time.localtime(accepted_at.timestamp())[:3]:
            return None
        stamp = next_local_day_start(accepted_at)
        deadline = parse_instant(stamp)
    except (OSError, ValueError, OverflowError, TypeError):
        return None
    return (stamp, deadline) if deadline is not None and deadline > accepted_at else None


def _session_schema(selection, *, full=False):
    _expect(isinstance(selection, dict) and _SESSION_FIELDS <= selection.keys()
            and type(selection['v']) is int and selection['v'] == 1
            and isinstance(selection['harness'], str) and selection['harness'] in sessions._IDENTITY_ENV)
    session = selection['session']
    _expect(sessions._native_id(session) or isinstance(session, str) and sessions._REFERENCE.fullmatch(session))
    if not full:
        _expect(not sessions._SHORT.fullmatch(session))


def _source(value):
    _text(value, line=True)
    notes.validate_source_name(value)
    _expect(Path(value).suffix.casefold() == '.md')


def _payload_schema(op, payload, scope):
    required, optional = (set(fields.split()) for fields in _PAYLOAD_FIELDS[op])
    _expect(isinstance(payload, dict) and required <= payload.keys() <= required | optional)
    for name, value in payload.items():
        if name == 'expected_revision':
            _expect(type(value) is int and value > 0)
        elif name == 'expected_source_digest':
            _expect(_hex(value, 64))
        elif name in ('id', 'event_id'):
            _expect(isinstance(value, str) and _WORK_ID.fullmatch(value))
        elif name in ('source', 'preference_override'):
            _source(value)
        elif name == 'refs':
            _expect(isinstance(value, list) and 0 < len(value) <= 20)
            for reference in value:
                _source(reference)
        elif name == 'destination':
            _expect(value in _DESTINATIONS[scope])
        else:
            _text(value, line=name == 'next_step' or op in ('preference_create', 'rule_add', 'rule_update', 'suggest'))
    if op == 'suggest':
        text = payload['text']
        _expect(len(text) <= 500 and not text.lstrip().startswith(('"', "'", '“', '‘', '«', '‹'))
                and '`' not in text)
    if op == 'note_create' or 'result' in payload:
        text = payload['text'] if op == 'note_create' else payload['result']
        _expect(not text.lstrip('\ufeff \r\n\t').startswith('---'))


def _write_schema(selection, op, payload):
    _session_schema(selection, full=True)
    _expect(_WRITE_FIELDS <= selection.keys())
    kind, scope = selection['class'], selection['scope']
    _expect(isinstance(kind, str) and kind in _CLASSES and scope in ('global', 'project'))
    basis, operations = _CLASSES[kind]
    _expect(op in operations and selection['basis'] == basis and selection['save'] == 'allow')
    _expect(kind != 'project_decision' or scope == 'project')
    _expect(kind != 'global_rule' or scope == 'global')
    fields = _WRITE_FIELDS
    if scope == 'project':
        fields = fields | {'binding'}
    if kind == 'today':
        fields = fields | {'until'}
    _expect(selection.keys() == fields)
    if scope == 'project':
        _version(selection['binding'], 'id')
    if kind == 'today':
        _expect(selection['until'] == 'local_day_end')
    _version(selection['generation'], 'config_id')
    _issued_at(selection)
    _payload_schema(op, payload, scope)


def _validate(request):
    _expect(isinstance(request, dict) and {'op', 'selection'} <= request.keys()
            and isinstance(request['op'], str))
    op, selection = request['op'], request['selection']
    if op not in _CONTROLS:
        _expect(request.keys() == {'op', 'selection', 'payload'})
        _write_schema(selection, op, request['payload'])
        return
    _session_schema(selection)
    save = _CONTROLS[op]
    _expect(request.keys() == {'op', 'selection'})
    _expect(selection.keys() == _SESSION_FIELDS | ({'save'} if save else set()))
    _expect(selection.get('save') == save)


def decode(raw: bytes) -> dict:
    """Decode exactly one bounded UTF-8 envelope. Invalid input has a fixed result."""
    try:
        _expect(isinstance(raw, bytes) and len(raw) <= MAX_REQUEST_BYTES)
        request = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        _validate(request)
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return cli_error()
    return request


def _scope(ctx, record, cwd):
    roots = sessions._verified_roots(record['current_roots'])
    if not any(cwd.is_relative_to(root) for root in roots):
        return None, None
    return roots, resolve(ctx, roots, cwd)


def _scan(ctx, data):
    from beyin_v3_hook import has_opt_out
    from beyin_v3_secrets import secret_field

    def marked(value):
        if isinstance(value, str):
            return has_opt_out(value)
        if isinstance(value, dict):
            return any(marked(key) or marked(item) for key, item in value.items())
        if isinstance(value, (tuple, list)):
            return any(map(marked, value))
        return False

    if marked(data):
        return 'no_save'
    if secret_field(data, ctx.state, ''):
        return 'sensitive'
    return None


def _read_source(ctx, source):
    path = ctx.vault / source
    _root(path.parent)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _expect(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, 'st_reparse_tag', 0) and info.st_size <= MAX_REQUEST_BYTES)
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
             | getattr(os, 'O_BINARY', 0))
    with os.fdopen(os.open(path, flags), 'rb') as handle:
        opened = os.fstat(handle.fileno())
        _expect(os.path.samestat(info, opened) and opened.st_nlink == 1)
        raw = handle.read(MAX_REQUEST_BYTES + 1)
    _expect(len(raw) <= MAX_REQUEST_BYTES)
    return raw


def _source_policy(ctx, view, payload, target, *, replay=False):
    from beyin_v3 import (MemoryStore, RETIRED_STATUSES, _rejected_inference, _status_word, _untrusted,
                          effective_visibility, sensitive_excluded)
    from beyin_v3_companion import directory
    from beyin_v3_index import dir_key, read as read_exclusions
    from beyin_v3_source_paths import scan_skips_dir, scan_skips_file, stamped_copy
    from beyin_v3_sync import NOTE_CREATE_RESERVED_ROOTS, parse
    from beyin_v3_timed import is_timed

    source = payload.get('source')
    if source:
        parts = Path(source).parts
        companion = directory(ctx.vault, strict=True)
        if (scan_skips_file(parts[-1]) or stamped_copy(parts[-1])
                or any(scan_skips_dir(part, sensitive_excluded) for part in parts[:-1])
                or parts[-1].casefold() in ('kurallar.md', 'rules.md')
                or parts[0].casefold() in NOTE_CREATE_RESERVED_ROOTS
                or tuple(part.casefold() for part in parts[:2]) == ('knowledge', 'v3')
                or companion is not None and (ctx.vault / source).is_relative_to(companion)):
            return 'sensitive'
        if target and not Path(source).parent.is_relative_to(Path(target['folder'])):
            return 'ambiguous_scope'

    scopes = read_project_scopes(ctx.vault, strict=True)
    blocked = (scopes['blocked'] | scopes['missing_folders']) if scopes else set()
    rows, _, _ = binding_table(ctx, view)
    folders = {Path(row['folder']).parts for row in rows} | blocked
    if scopes:
        folders.update(scopes['folders'])
    excluded, error, _ = read_exclusions(ctx.state, ctx.vault)
    if error:
        raise ValueError
    excluded = {dir_key(name) for name in excluded}
    references = list(payload.get('refs', ()))
    work_scope = None
    if references:
        from beyin_v3_selection_content import AutomaticScope
        work_scope = AutomaticScope(ctx, view, target)
    if 'preference_override' in payload:
        references.append(payload['preference_override'])
    for name in dict.fromkeys([*references, *([source] if source else [])]):
        parts = Path(name).parts
        if (scan_skips_file(parts[-1]) or stamped_copy(parts[-1])
                or any(dir_key(part) in excluded or scan_skips_dir(part, sensitive_excluded)
                       for part in parts[:-1])):
            return 'sensitive'
        matched = max((folder for folder in folders if parts[:len(folder)] == folder),
                      key=len, default=None)
        if (matched is not None and (target is None or matched != Path(target['folder']).parts
                                     or matched in blocked)
                or matched is None and parts[0].casefold() in ('projects', 'projeler')):
            return 'ambiguous_scope'
        try:
            raw = _read_source(ctx, name)
        except _Invalid:
            return 'sensitive'
        if raw is None:
            if name in references or 'expected_source_digest' in payload:
                return 'conflict'
            continue
        document = notes.decode_utf8(raw)
        metadata, body = parse(document)
        if _untrusted(metadata):
            return 'sensitive'
        project = target['project_id'] if target else None
        managed_ref = name != source and work_scope is not None and 'work_scope' in metadata
        if (metadata.get('project_id') not in (None, project)
                or not managed_ref and metadata.get('project') and (
                    target is None or matched != Path(target['folder']).parts
                    or metadata['project'] != target['project'])):
            return 'ambiguous_scope'
        if name in references and work_scope is not None:
            if is_timed(metadata):
                return 'sensitive'
            if work_scope.record_scope(dict(metadata, source=name)) is None:
                return 'ambiguous_scope'
        if name == source:
            if metadata.get('kind') != 'note' or metadata.get('generated') or is_timed(metadata):
                return 'conflict'
            if not replay and (
                    hashlib.sha256(raw).hexdigest() != payload.get('expected_source_digest')
                    or len(notes._anchor_matches(body, payload['old'], '\r\n' in document)) != 1):
                return 'conflict'
            reason = _scan(ctx, document)
        else:
            if effective_visibility(metadata) == 'private':
                return 'sensitive'
            if name == payload.get('preference_override'):
                from beyin_v3_selection_content import AutomaticScope
                scope = AutomaticScope(ctx, view, target).record_scope(dict(metadata, source=name))
                wanted = 'project:' + target['project'] if target else 'global'
                if scope != wanted:
                    return 'ambiguous_scope'
                if (metadata.get('kind') != 'preference' or is_timed(metadata)
                        or _rejected_inference(metadata) or _status_word(metadata) in RETIRED_STATUSES):
                    return 'conflict'
                database = ctx.state / 'memory.sqlite3'
                if database.is_file() and not database.is_symlink():
                    store = MemoryStore(ctx.state, ctx.vault, read_only=True)
                    records = store._records()
                    retired = store._superseded_ids(records)
                    if any(r.get('source') == name and r['id'] in retired for r in records):
                        return 'conflict'
            reason = _scan(ctx, document)
        if reason:
            return reason
    return None


def _lock_owner(ctx):
    held = getattr(notes._HELD_LOCKS, 'held', {})
    return held.get((os.getpid(), os.path.normcase(str(ctx.vault))))


@dataclass(frozen=True)
class _Permit:
    context: Context
    owner: Path
    operation: str
    target: str
    final_digest: str
    expected: str | int | None

    def allows(self, ctx, operation, target, final, expected):
        return (ctx is self.context and _lock_owner(ctx) is self.owner and operation == self.operation
                and target == self.target and type(expected) is type(self.expected)
                and expected == self.expected and isinstance(final, bytes)
                and hashlib.sha256(final).hexdigest() == self.final_digest)


def _publication_target(ctx, op, payload, target, selection):
    if op in ('note_create', 'note_update'):
        return payload['source']
    if op in ('task_create', 'task_update'):
        return f"tasks/{payload['id']}.md"
    if op == 'receipt':
        return 'receipts/' + hashlib.sha256(payload['event_id'].encode()).hexdigest() + '.md'
    if op == 'preference_create':
        folder = target['folder'] if target else 'notes'
        return f"{folder}/tercih-{selection['request_id']}.md"
    if op in ('rule_add', 'rule_update'):
        from beyin_v3_selection_content import _rule_source
        return _rule_source(ctx, target)
    return None


def _prepared_permit(ctx, selection, op, payload, target, prepared, *,
                     bind_rule_text=True, preference_reservation=None, check_knowledge=False):
    """Check the writer's final document while it owns the vault lock."""
    from beyin_v3 import _untrusted, effective_visibility, sensitive_source
    from beyin_v3_sync import parse

    owner = _lock_owner(ctx)
    _expect(owner is not None and isinstance(prepared, dict)
            and prepared.keys() == {'target', 'final', 'expected'})
    source, raw, expected = prepared['target'], prepared['final'], prepared['expected']
    allowed_target = _publication_target(ctx, op, payload, target, selection)
    if allowed_target is None or source != allowed_target:
        return None, 'ambiguous_scope'
    _expect(isinstance(raw, bytes) and 0 < len(raw) <= MAX_REQUEST_BYTES)
    current = _read_source(ctx, source)
    if op == 'task_update':
        version = payload['expected_revision']
        if type(expected) is not int or expected != version or current is None:
            return None, 'conflict'
    else:
        before = hashlib.sha256(current).hexdigest() if current is not None else None
        version = payload.get('expected_source_digest', before if op == 'rule_add' else None)
        if expected != version or expected != before:
            return None, 'conflict'
    document = notes.decode_utf8(raw)
    metadata, _ = parse(document)
    reason = _scan(ctx, {'target': source, 'document': document})
    if reason:
        return None, reason
    if sensitive_source(source) or _untrusted(metadata):
        return None, 'sensitive'
    kind = _KINDS[selection['class']]
    required = {'note': 'note', 'preference': 'preference', 'task': 'task', 'receipt': 'receipt'}.get(
        'receipt' if op == 'receipt' else kind)
    if required and metadata.get('kind') != required:
        return None, 'conflict'
    if metadata.get('project_id') not in (None, target['project_id'] if target else None):
        return None, 'ambiguous_scope'
    if op == 'preference_create':
        from beyin_v3_selection_content import today_change
        if preference_reservation is None:
            return None, 'conflict'
        accepted_at, expiry = preference_reservation
        change = today_change(ctx, target, dict(payload, request_id=selection['request_id'],
                                                expires_at=expiry), accepted_at)
        if (target and metadata.get('project_id') != target['project_id']
                or target is None and 'project_id' in metadata):
            return None, 'ambiguous_scope'
        if 'reason' in change or change['final'] != raw:
            return None, change.get('reason', 'conflict')
    if current is not None:
        prior = parse(notes.decode_utf8(current))[0]
        visibility = ('private', 'internal', 'public')
        if (visibility.index(effective_visibility(metadata)) > visibility.index(effective_visibility(prior))
                or prior.get('remote_allowed') is False and metadata.get('remote_allowed') is not False):
            return None, 'conflict'
    if op == 'rule_add':
        from beyin_v3_selection_content import _final_rule_reason
        reason = _final_rule_reason(ctx, target, source, current, document,
                                    text=payload['text'] if bind_rule_text else None)
    elif op == 'rule_update':
        from beyin_v3_selection_content import _excluded, _raw_change
        if _excluded(ctx, source):
            return None, 'sensitive'
        result = _raw_change(ctx, target, op, payload, current)
        reason = result.get('reason')
        if reason == 'unchanged' or reason is None and result.get('final') != raw:
            reason = 'conflict'
    elif op in ('note_create', 'note_update') and check_knowledge:
        from beyin_v3_selection_content import knowledge_change
        change = knowledge_change(ctx, target, op, payload)
        if op == 'note_create' and change.get('final') != raw:
            # The common writer also accepts existing trusted builders' Markdown
            # spelling. Its semantic document still has to equal the admitted note.
            if 'final' in change:
                intended, wanted_body = parse(notes.decode_utf8(change['final']))
                actual, actual_body = parse(document)
                if target is None and actual == {'kind': 'note'} and actual_body == wanted_body:
                    change = {'final': raw}
        if change.get('final') != raw:
            reason = change.get('reason', 'conflict')
    elif op in ('task_create', 'task_update', 'receipt'):
        change, = _build_source(ctx, selection, op, payload, target, None)
        if change.get('final') != raw:
            reason = change.get('reason', 'conflict')
    if reason:
        return None, reason
    return _Permit(ctx, owner, op, source, hashlib.sha256(raw).hexdigest(), expected), None


def evaluate(context, selection: dict, operation: str, proposed_change: dict, *,
             check_freshness=True, check_source=True, report=True) -> dict:
    """Check current permission. The reservation ledger can defer the first-acceptance window."""
    ctx = context
    prepared = None
    if isinstance(proposed_change, dict) and proposed_change.keys() == {'payload', 'prepared'}:
        proposed_change, prepared = proposed_change['payload'], proposed_change['prepared']
    check_freshness = check_freshness or prepared is not None
    check_source = check_source or prepared is not None
    try:
        _write_schema(selection, operation, proposed_change)
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return cli_error()

    kind, harness, reference = selection['class'], selection['harness'], selection['session']
    target_kind = 'receipt' if operation == 'receipt' else _KINDS[kind]
    view = inspect_state(ctx)
    record = None

    def result(status, reason):
        if not report:
            return dict(cli_error(reason), status=status, target_kind=target_kind)
        return outcome(ctx, harness, record['raw_digest'] if record else None, status, reason, target_kind)

    if view['mode'] == 'config_error':
        return result('error', 'config_error')
    if view['mode'] != 'on':
        return result('skipped', 'no_save')
    record = sessions.lookup(ctx, harness, reference)
    if record is None:
        return result('error', 'session_unverified')
    if sessions.blocked(ctx, record):
        # The public boolean also closes on uncertainty. Only a proved block is a policy skip.
        try:
            key = (record['vault_id'], harness, record['raw_digest'])
            denied = sessions._blocked(ctx, view, key, missing=None)
        except sessions._ERRORS:
            denied = None
        return result('skipped', 'no_save') if denied else result('error', 'session_unverified')
    if selection['generation'] != {key: view[key] for key in ('config_id', 'generation')}:
        return result('skipped', 'conflict')
    try:
        cwd = canonical_directory(Path.cwd())
        roots, target = _scope(ctx, record, cwd)
        if roots is None:
            return result('skipped', 'ambiguous_scope')
        if selection['scope'] == 'project':
            opening_roots = sessions._verified_roots(record['opening_roots'])
            original = resolve(ctx, opening_roots, opening_roots[0]) if opening_roots != roots else target
            if not all(proof and proof['project_id'] == record['project_id']
                       and proof['binding'] == record['binding'] == selection['binding']
                       for proof in (target, original)):
                return result('skipped', 'ambiguous_scope')
        else:
            target = None
        try:
            now = ctx.now()
        except (OSError, ValueError, OverflowError, TypeError):
            return result('skipped', 'expired') if kind == 'today' else result('error', 'config_error')
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() != timedelta(0):
            return result('skipped', 'expired') if kind == 'today' else result('error', 'config_error')
        issued = _issued_at(selection)
        if check_freshness and abs(now - issued) > timedelta(minutes=5):
            return result('skipped', 'expired')
        expires = None
        if kind == 'today' and check_freshness:
            deadline = _today_deadline(issued, now)
            if deadline is None:
                return result('skipped', 'expired')
            expires, _ = deadline
        reason = _scan(ctx, proposed_change)
        if reason is None and check_source and any(
                key in proposed_change for key in ('source', 'refs', 'preference_override')):
            reason = _source_policy(ctx, view, proposed_change, target)
        if reason is None and operation == 'suggest':
            from beyin_v3_selection_content import _scope_reason, normalize
            item = normalize(proposed_change['text'])
            _expect(bool(item))
            reason = _scope_reason(ctx, target, item)
        if reason is None and operation in ('rule_add', 'rule_update'):
            from beyin_v3_selection_content import _new_item, _scope_reason
            item = _new_item(proposed_change['text' if operation == 'rule_add' else 'new_item'])
            reason = _scope_reason(ctx, target, item)
        if reason:
            return result('skipped', reason)
        permit = None
        if prepared is not None:
            permit, reason = _prepared_permit(ctx, selection, operation, proposed_change, target, prepared,
                                              preference_reservation=(now, expires) if expires else None)
            if reason:
                return result('skipped', reason)
        if (inspect_state(ctx) != view or sessions.lookup(ctx, harness, reference) != record
                or prepared is not None and sessions.blocked(ctx, record)):
            return result('skipped', 'conflict')
    except _Invalid:
        return cli_error()
    except (OSError, ValueError, TypeError, RuntimeError, OverflowError, sqlite3.Error):
        return result('error', 'config_error')
    decision = {'accepted': True, 'target': target, 'target_kind': target_kind,
                'session': record['raw_digest'], 'accepted_at': now, 'expires_at': expires}
    if permit is not None:
        decision['permit'] = permit
    return decision


def _publication_check(ctx, accepted, changes, *, remaining=None):
    """Recheck builder authority. An empty subset checks a replay before reading its old bytes."""
    request = accepted['request']
    _validate(request)
    selection, op, payload = request['selection'], request['op'], request['payload']
    slots = range(len(changes)) if remaining is None else remaining
    for change in changes:
        _expect(isinstance(change, dict) and change.keys() == {'target', 'previous', 'final'})
        _expect(isinstance(change['target'], str) and isinstance(change['final'], bytes)
                and 0 < len(change['final']) <= MAX_REQUEST_BYTES)
        previous = change['previous']
        if previous is not None:
            _expect(isinstance(previous, dict) and previous.keys() == {'identity', 'digest'}
                    and len(previous['identity']) == 2 and all(type(n) is int for n in previous['identity'])
                    and _hex(previous['digest'], 64))
    view = inspect_state(ctx)
    if view['mode'] == 'config_error':
        return cli_error('config_error')
    if view['mode'] != 'on':
        return outcome(ctx, selection['harness'], None, 'skipped', 'no_save', 'none')
    if accepted['route'] == 'suggestion':
        return _approval_check(ctx, accepted, changes, slots, view)
    if op in _CONTROLS or op == 'suggest':
        return cli_error()
    decision = evaluate(ctx, selection, op, payload, check_freshness=False,
                        check_source=0 in slots or 'refs' in payload or 'preference_override' in payload)
    if not decision.get('accepted'):
        return decision
    target, session, kind = (decision[name] for name in ('target', 'session', 'target_kind'))
    source = _publication_target(ctx, op, payload, target, selection)
    if (source is None or changes[0]['target'] != source
            or len(changes) > 1 and (kind in ('task', 'receipt') or not callable(accepted.get('authorize_extra')))):
        return outcome(ctx, selection['harness'], session, 'skipped', 'ambiguous_scope', kind)
    if op in ('rule_add', 'rule_update') and (
            len(changes) != 1 or 'rule_parent' in accepted
            and _root((ctx.vault / source).parent) != accepted['rule_parent']):
        return outcome(ctx, selection['harness'], session, 'skipped', 'conflict', kind)
    preference_reservation = None
    if op == 'preference_create':
        if len(changes) != 1 or changes[0]['previous'] is not None:
            return outcome(ctx, selection['harness'], session, 'skipped', 'conflict', kind)
        from contextlib import closing
        from beyin_v3_selection_store import _EPOCH, _MICROSECOND, open_store
        with closing(open_store(ctx, readonly=True)) as db:
            row = db.execute('SELECT accepted_at, expires_at FROM requests '
                             'WHERE vault_id=? AND harness=? AND request_id=?',
                             (view['vault_id'], selection['harness'], selection['request_id'])).fetchone()
        if row is None or row['expires_at'] is None:
            return outcome(ctx, selection['harness'], session, 'skipped', 'conflict', kind)
        start = _EPOCH + row['accepted_at'] * _MICROSECOND
        end = _EPOCH + row['expires_at'] * _MICROSECOND
        if decision['accepted_at'] >= end:
            return outcome(ctx, selection['harness'], session, 'skipped', 'expired', kind)
        preference_reservation = start, end.isoformat(timespec='seconds').replace('+00:00', 'Z')
    compact = (ctx.vault / source).parent if kind == 'global_rule' else None
    for index in slots:
        change = changes[index]
        if index:
            # Further targets must have their own server-side domain validation.
            final = notes.decode_utf8(change['final'])
            reason = _scan(ctx, {'target': change['target'], 'document': final})
            if not reason and not accepted['authorize_extra'](ctx, decision, change):
                reason = 'conflict'
            if reason:
                return outcome(ctx, selection['harness'], session, 'skipped', reason, kind)
            continue
        previous = change['previous']
        expected = payload['expected_revision'] if op == 'task_update' else previous['digest'] if previous else None
        prepared = {'target': source, 'expected': expected, 'final': change['final']}
        _, reason = _prepared_permit(ctx, selection, op, payload, target, prepared,
                                     bind_rule_text='rule_parent' in accepted,
                                     preference_reservation=preference_reservation, check_knowledge=True)
        if reason:
            if reason == 'invalid_request':
                return cli_error()
            return outcome(ctx, selection['harness'], session, 'skipped', reason, kind)
    if inspect_state(ctx) != view:
        return outcome(ctx, selection['harness'], session, 'skipped', 'conflict', kind)
    return {'accepted': True, 'kind': kind, 'target': target, 'compact': compact, 'session': session,
            'binding': [selection['generation'], target, session, op, [change['target'] for change in changes]]}


def _approval_check(ctx, accepted, changes, slots, view):
    """Use the local approval caller's live authorization and the shown row revision."""
    from contextlib import closing
    from beyin_v3_selection_store import _microseconds, open_store
    from beyin_v3_sync import parse

    item, revision = accepted['approval']
    request = accepted['request']
    _expect(request['op'] == 'suggest' and _hex(item, 32) and type(revision) is int and revision > 0)
    destination = request['payload']['destination']
    kind = _KINDS[destination]
    harness = request['selection']['harness']

    def skipped(reason):
        if reason == 'invalid_request':
            return cli_error()
        return outcome(ctx, harness, None, 'skipped', reason, kind)

    authority = accepted['authorize']()
    if not authority or authority['generation'] != {name: view[name] for name in ('config_id', 'generation')}:
        return skipped('conflict')
    sources = tuple(authority.get('targets', (authority.get('target'),)))
    if authority['target_kind'] != kind or tuple(change['target'] for change in changes) != sources:
        return skipped('conflict')
    if destination == 'knowledge':
        name = f'oneriden-{item}.md'
        if (len(sources) != 1 or Path(sources[0]).name != name or request['selection']['scope'] == 'global'
                and sources[0] != f'notes/{name}'):
            return skipped('conflict')
    else:
        from beyin_v3_selection_content import _rule_source
        # The live approval caller supplies the project proof after rechecking its sources.
        target = authority.get('project_target')
        if (kind == 'project_rule') != (target is not None):
            return skipped('ambiguous_scope')
        source = _rule_source(ctx, target)
        if source is None or sources != (source,):
            return skipped('conflict')
    with closing(open_store(ctx, readonly=True)) as db:
        row = db.execute('SELECT destination,text FROM suggestions WHERE id=? AND revision=? AND expires_at>?',
                         (item, revision, _microseconds(ctx.now()))).fetchone()
    if row is None or row['destination'] != destination or inspect_state(ctx) != view:
        return skipped('conflict')
    for index in slots:
        change = changes[index]
        final = notes.decode_utf8(change['final'])
        reason = _scan(ctx, {'target': change['target'], 'document': final})
        if reason:
            return skipped(reason)
        if destination == 'knowledge':
            metadata, _ = parse(final)
            if (change['previous'] is not None or metadata.get('kind') != 'note'
                    or metadata.get('visibility') != 'internal' or metadata.get('remote_allowed') is not False):
                return skipped('conflict')
        else:
            from beyin_v3_selection_content import _final_rule_reason
            current = _read_source(ctx, source)
            reason = _final_rule_reason(ctx, target, source, current, final, text=row['text'])
            if reason:
                return skipped(reason)
    compact = (ctx.vault / sources[0]).parent if kind == 'global_rule' else None
    return {'accepted': True, 'kind': kind, 'target': None, 'compact': compact, 'session': None,
            'binding': [authority['generation'], authority['binding'], list(sources), item, revision]}


def _replay_status(reason):
    return ('unchanged' if reason == 'unchanged' else 'error' if reason in (
        'config_error', 'invalid_request', 'storage_error', 'lock_timeout', 'session_unverified') else 'skipped')


def _published_replay(ctx, request, accepted, target, result):
    """A replay whose source is already published only settles its marker, like _dispatch_source.

    Returns None when nothing was published for this request. The caller holds the vault lock.
    """
    from beyin_v3_selection_publish import _admission, _reconcile, _transaction
    from beyin_v3_selection_store import reserve

    _, ref, marker, _ = _admission(ctx, accepted)
    if marker is None or not any(item['published'] for item in marker['targets']):
        return None
    with _transaction(ctx) as (db, _):
        reserved = reserve(db, ctx, request, 'direct', target or {}, resume=True)
    if not reserved.get('accepted'):
        return result(reserved.get('reason', reserved.get('status', 'conflict')))
    return _reconcile(ctx, ref, report=True)


def _dispatch_rule(ctx, request):
    from contextlib import nullcontext
    from beyin_v3_compact import _compact_lock, _LockError
    from beyin_v3_selection_content import _excluded, _rule_source, rule_change
    from beyin_v3_selection_publish import _admission, _transaction, publish, reconcile_pending
    from beyin_v3_selection_store import finish, reserve

    op, selection, payload = request['op'], request['selection'], request['payload']
    decision = evaluate(ctx, selection, op, payload, check_freshness=False)
    if not decision.get('accepted'):
        return decision
    kind, session = decision['target_kind'], decision['session']

    def result(reason):
        status = ('unchanged' if reason == 'unchanged' else 'error'
                  if reason in ('config_error', 'invalid_request', 'storage_error', 'lock_timeout')
                  else 'skipped')
        return outcome(ctx, selection['harness'], session, status, reason, kind)

    reconcile_pending(ctx)
    accepted = {'route': 'direct', 'request': request}
    try:
        with notes.vault_locked(ctx.vault):
            checked = evaluate(ctx, selection, op, payload, check_freshness=False)
            if not checked.get('accepted'):
                return checked
            if checked['target'] != decision['target'] or checked['session'] != session:
                return result('conflict')
            target = checked['target']
            source = _rule_source(ctx, target)
            if source is None:
                return result('ambiguous_scope')
            if _excluded(ctx, source):
                return result('sensitive')
            directory = (ctx.vault / source).parent
            settled = _published_replay(ctx, request, accepted, target, result)
            if settled is not None:
                return settled
            _, _, marker, state = _admission(ctx, accepted)
            if state is None and abs(ctx.now() - _issued_at(selection)) > timedelta(minutes=5):
                return result('expired')
            parent = _root(directory)
            if target is None and parent is None:
                if op != 'rule_add' or state is not None:
                    return result('conflict')
                directory.mkdir(mode=0o700)
                parent = _root(directory)
            compact_lock = _compact_lock(directory) if target is None else nullcontext()
            with compact_lock:
                if _rule_source(ctx, target) != source or not parent or _root(directory) != parent:
                    return result('conflict')
                replay = state in ('written', 'unchanged')
                change = {'reason': 'unchanged'} if replay else rule_change(ctx, target, op, payload)
                if 'reason' in change:
                    reason = change['reason']
                    if reason != 'unchanged':
                        return result(reason)
                    if marker is not None:
                        return result('conflict')
                    with _transaction(ctx) as (db, _):
                        reserved = reserve(db, ctx, request, 'direct', target or {}, resume=True)
                        if reserved.get('accepted'):
                            finish(db, reserved['key'], 'unchanged')
                    return result(reserved.get('reason', reserved.get('status', 'unchanged')))
            accepted['rule_parent'] = parent
            return publish(ctx, accepted, (change,))
    except (notes.NoteConflict, TimeoutError):
        return result('lock_timeout')
    except (OSError, ValueError, RuntimeError, sqlite3.Error, _LockError):
        return result('storage_error')


def _dispatch_today(ctx, request):
    from beyin_v3_selection_content import _excluded, today_change
    from beyin_v3_selection_publish import _transaction, publish, reconcile_pending
    from beyin_v3_selection_store import reserve

    op, selection, payload = request['op'], request['selection'], request['payload']
    decision = evaluate(ctx, selection, op, payload, check_freshness=False)
    if not decision.get('accepted'):
        return decision

    def result(status, reason):
        return outcome(ctx, selection['harness'], decision['session'], status, reason, 'preference')

    reconcile_pending(ctx)
    try:
        with notes.vault_locked(ctx.vault):
            checked = evaluate(ctx, selection, op, payload, check_freshness=False)
            if not checked.get('accepted'):
                return checked
            if checked['target'] != decision['target'] or checked['session'] != decision['session']:
                return result('skipped', 'conflict')
            target = checked['target']
            source = _publication_target(ctx, op, payload, target, selection)
            if _excluded(ctx, source):
                return result('skipped', 'sensitive')
            settled = _published_replay(ctx, request, {'route': 'direct', 'request': request}, target,
                                        lambda reason: result(_replay_status(reason), reason))
            if settled is not None:
                return settled
            with _transaction(ctx) as (db, _):
                reservation = reserve(db, ctx, request, 'direct', target or {}, resume=True)
                if reservation.get('accepted'):
                    accepted_at, expiry = reservation['accepted_at'], reservation['expires_at']
                    change = today_change(ctx, target, dict(payload, request_id=selection['request_id'],
                                                            expires_at=expiry), accepted_at)
                    reason = change.get('reason')
                    if reason is None:
                        _, reason = _prepared_permit(
                            ctx, selection, op, payload, target,
                            {'target': source, 'expected': None, 'final': change['final']},
                            preference_reservation=(accepted_at, expiry))
                    if reason:
                        db.rollback()
                        return result('skipped', reason)
            if not reservation.get('accepted'):
                return result(reservation['status'], reservation.get('reason', reservation['status']))
            parent = (ctx.vault / source).parent
            if target is None and _root(parent) is None:
                parent.mkdir(mode=0o700)
            return publish(ctx, {'route': 'direct', 'request': request}, (change,))
    except (notes.NoteConflict, TimeoutError):
        return result('error', 'lock_timeout')
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return result('error', 'storage_error')


def _build_source(ctx, selection, op, payload, target, session):
    if op in ('note_create', 'note_update'):
        from beyin_v3_selection_content import knowledge_change
        return (knowledge_change(ctx, target, op, payload),)
    from beyin_v3_selection_work import work_changes
    if op == 'receipt':
        reference = selection['session']
        record = sessions.lookup(ctx, selection['harness'], reference)
        if record is None or session is not None and session != record['raw_digest']:
            return ({'reason': 'session_unverified'},)
        aliases = [digest for digest in record['digests'] if digest != record['raw_digest']]
        if sessions._SHORT.fullmatch(reference):
            session = reference.lower()
        else:
            session = aliases[0] if len(aliases) == 1 else record['raw_digest']
    return work_changes(ctx, target, op, payload, harness=selection['harness'],
                        session=session, created_at=_issued_at(selection).isoformat())


def _dispatch_source(ctx, request):
    from beyin_v3_selection_publish import _admission, _reconcile, _transaction, publish, reconcile_pending
    from beyin_v3_selection_store import finish, reserve

    op, selection, payload = request['op'], request['selection'], request['payload']
    decision = evaluate(ctx, selection, op, payload, check_freshness=False, check_source=False)
    if not decision.get('accepted'):
        return decision
    session, target, kind = (decision[key] for key in ('session', 'target', 'target_kind'))

    def result(reason):
        status = ('unchanged' if reason == 'unchanged' else 'error'
                  if reason in ('config_error', 'invalid_request', 'storage_error', 'lock_timeout',
                                'session_unverified') else 'skipped')
        return outcome(ctx, selection['harness'], session, status, reason, kind)

    accepted = {'route': 'direct', 'request': request}
    if op != 'receipt':
        reconcile_pending(ctx)
    try:
        with notes.vault_locked(ctx.vault):
            checked = evaluate(ctx, selection, op, payload, check_freshness=False, check_source=False)
            if not checked.get('accepted'):
                return checked
            if checked['target'] != target or checked['session'] != session:
                return result('conflict')
            _, ref, marker, state = _admission(ctx, accepted)
            if marker is not None and any(item['published'] for item in marker['targets']):
                if reason := _source_policy(ctx, inspect_state(ctx), payload, target, replay=True):
                    return result(reason)
                with _transaction(ctx) as (db, _):
                    reserved = reserve(db, ctx, request, 'direct', target or {}, resume=True)
                if not reserved.get('accepted'):
                    return result(reserved.get('reason', reserved.get('status', 'conflict')))
                settled = _reconcile(ctx, ref, report=True, work_request=request if op == 'receipt' else None)
                return result('unchanged') if op == 'receipt' and settled['status'] == 'written' else settled
            # Repeated updates keep their original fingerprint even though their
            # source digest or revision changed as a result of the first write.
            if state in ('written', 'unchanged') and marker is None:
                if reason := _source_policy(ctx, inspect_state(ctx), payload, target, replay=True):
                    return result(reason)
                with _transaction(ctx) as (db, _):
                    reserved = reserve(db, ctx, request, 'direct', target or {}, resume=True)
                return result(reserved.get('reason', reserved.get('status', 'conflict')))
            if state is None and abs(ctx.now() - _issued_at(selection)) > timedelta(minutes=5):
                return result('expired')
            if op in ('note_create', 'note_update') and (
                    reason := _source_policy(ctx, inspect_state(ctx), payload, target)):
                return result(reason)
            changes = _build_source(ctx, selection, op, payload, target, session)
            reason = changes[0].get('reason')
            if reason is not None:
                if reason != 'unchanged' or marker is not None:
                    return result(reason if reason != 'unchanged' else 'conflict')
                with _transaction(ctx) as (db, _):
                    reserved = reserve(db, ctx, request, 'direct', target or {}, resume=True)
                    if reserved.get('accepted'):
                        finish(db, reserved['key'], 'unchanged')
                return result(reserved.get('reason', reserved.get('status', 'unchanged')))
            return publish(ctx, accepted, changes)
    except (notes.NoteConflict, TimeoutError):
        return result('lock_timeout')
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return result('storage_error')


def dispatch(ctx, request: dict, *, route='direct') -> dict:
    """Route bodyless controls and admitted selective writes."""
    try:
        _validate(request)
        if route != 'direct':
            return cli_error()
        op, selection = request['op'], request['selection']
        harness, session = selection['harness'], selection['session']
        if op == 'selection_status':
            try:
                cwd = Path.cwd()
            except OSError:
                cwd = None
            return sessions.selection_status(ctx, harness, session, cwd)
        if op == 'block_session':
            return sessions.block_session(ctx, harness, session)
        if op == 'deny_content':
            return outcome(ctx, harness, None, 'skipped', 'no_save', 'none')
        if op in ('rule_add', 'rule_update'):
            return _dispatch_rule(ctx, request)
        if op == 'preference_create':
            return _dispatch_today(ctx, request)
        if op in ('note_create', 'note_update', 'task_create', 'task_update', 'receipt'):
            return _dispatch_source(ctx, request)
        from beyin_v3_suggestions import suggest
        return suggest(ctx, request)
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return cli_error()
    except Exception:
        return cli_error('internal_error')


_SOURCE_OPERATIONS = frozenset({'note_create', 'note_update', 'task_create', 'task_update', 'receipt'})


def _checked_batch_item(ctx, request, decision):
    """Verify the existing request key and final bytes without reserving or indexing."""
    from beyin_v3_selection_publish import _admission, snapshot
    from beyin_v3_selection_store import _mac, _microseconds, open_store, publication_key

    op, selection, payload = (request[name] for name in ('op', 'selection', 'payload'))
    target, session = decision['target'], decision['session']
    source = _publication_target(ctx, op, payload, target, selection)
    if source is None:
        raise LegacyWriteDenied('conflict')
    with closing(open_store(ctx, readonly=True)) as db:
        key = publication_key(db, ctx)
        row = db.execute('SELECT status, fingerprint, accept_until FROM requests '
                         'WHERE vault_id=? AND harness=? AND request_id=?',
                         (db._store_binding[0], selection['harness'], selection['request_id'])).fetchone()
    view = inspect_state(ctx)
    if row is not None:
        policy = {name: value for name, value in selection.items() if name != 'session'}
        fingerprint = _mac(key, 'request', ['direct', op, session, target or {}, source, policy, payload, None])
        if (row['status'] not in ('reserved', 'pending', 'partial', 'written', 'unchanged')
                or row['fingerprint'] is None
                or not hmac.compare_digest(fingerprint, row['fingerprint'])):
            raise LegacyWriteDenied('conflict')
        if _microseconds(decision['accepted_at']) >= row['accept_until']:
            raise LegacyWriteDenied('expired')
        if row['status'] in ('written', 'unchanged'):
            if reason := _source_policy(ctx, view, payload, target, replay=True):
                raise LegacyWriteDenied(reason)
            return source
        if row['status'] in ('pending', 'partial'):
            _, _, marker, state = _admission(ctx, {'request': request, 'route': 'direct'})
            actual = snapshot(ctx, source)
            if (state != row['status'] or marker is None or marker['phase'] != 'ready' or actual is None
                    or len(marker['targets']) != 1 or not marker['targets'][0]['published']
                    or marker['targets'][0]['source'] != _mac(key, 'target', source)
                    or marker['targets'][0]['final'] != _mac(key, 'digest', actual['digest'])):
                raise LegacyWriteDenied('conflict')
            if reason := _source_policy(ctx, view, payload, target, replay=True):
                raise LegacyWriteDenied(reason)
            return source
    elif abs(decision['accepted_at'] - _issued_at(selection)) > timedelta(minutes=5):
        raise LegacyWriteDenied('expired')
    if reason := _source_policy(ctx, view, payload, target):
        raise LegacyWriteDenied(reason)
    change, = _build_source(ctx, selection, op, payload, target, session)
    reason = change.get('reason')
    if reason == 'unchanged':
        return source
    if reason:
        raise LegacyWriteDenied(reason)
    previous = change['previous']
    expected = payload['expected_revision'] if op == 'task_update' else previous['digest'] if previous else None
    _, reason = _prepared_permit(ctx, selection, op, payload, target,
                                 {'target': source, 'final': change['final'], 'expected': expected},
                                 check_knowledge=True)
    if reason:
        raise LegacyWriteDenied(reason)
    return source


def _batch_decisions(ctx, requests):
    identities = set()
    for request in requests:
        _validate(request)
        op, selection, payload = (request[name] for name in ('op', 'selection', 'payload'))
        _expect(op in _SOURCE_OPERATIONS)
        key = selection['harness'], selection['request_id']
        if key in identities:
            raise LegacyWriteDenied('conflict')
        identities.add(key)
        decision = evaluate(ctx, selection, op, payload, check_freshness=False, check_source=False, report=False)
        if not decision.get('accepted'):
            raise LegacyWriteDenied(decision['reason'])
        yield decision


def _preflight_locked(ctx, requests, checked):
    from beyin_v3_index import dir_key

    current = tuple(_batch_decisions(ctx, requests))
    fields = ('target', 'session', 'target_kind')
    if any(any(a[field] != b[field] for field in fields) for a, b in zip(checked, current)):
        raise LegacyWriteDenied('conflict')

    def path_key(source):
        return tuple(dir_key(part) for part in Path(source).parts)

    paths = set()
    for request, decision in zip(requests, current):
        parts = path_key(_checked_batch_item(ctx, request, decision))
        if any(parts[:len(prior)] == prior or prior[:len(parts)] == parts for prior in paths):
            raise LegacyWriteDenied('conflict')
        paths.add(parts)
    if any(path_key(ref) in paths for request in requests for ref in request['payload'].get('refs', ())):
        raise LegacyWriteDenied('conflict')
    return tuple(requests)


def preflight_batch(ctx, requests: list[dict]) -> tuple[dict, ...]:
    """Admit the entire source batch and reject overlapping publication targets."""
    try:
        _expect(isinstance(requests, list) and 0 < len(requests) <= 100)
        checked = tuple(_batch_decisions(ctx, requests))
        with notes.vault_locked(ctx.vault):
            return _preflight_locked(ctx, requests, checked)
    except LegacyWriteDenied:
        raise
    except (_Invalid, TypeError, KeyError, AttributeError, RecursionError):
        raise LegacyWriteDenied('invalid_request') from None
    except (notes.NoteConflict, TimeoutError):
        raise LegacyWriteDenied('lock_timeout') from None
    except (ValueError, OSError, RuntimeError, sqlite3.Error):
        raise LegacyWriteDenied('config_error') from None


def _adapt_request(op, value):
    """Accept only fields that have an exact representation in the managed operation."""
    _expect(isinstance(value, dict) and 'selection' in value)
    if 'op' in value:
        _expect(value.keys() == {'op', 'selection', 'payload'} and value['op'] == op)
        return value
    payload = {key: item for key, item in value.items() if key != 'selection'}
    if op == 'receipt' and 'summary' in payload:
        _expect('result' not in payload)
        payload['result'] = payload.pop('summary')
    if op == 'note_update' and 'edits' in payload:
        _expect(payload.keys() == {'source', 'expected_sha256', 'edits'})
        edits = payload.pop('edits')
        _expect(isinstance(edits, list) and len(edits) == 1 and isinstance(edits[0], dict)
                and edits[0].keys() == {'old', 'new'})
        payload.update(edits[0], expected_source_digest=payload.pop('expected_sha256'))
    if op == 'task_update' and 'changes' in payload:
        _expect(payload.keys() == {'id', 'expected_revision', 'changes'})
        changes = payload.pop('changes')
        _expect(isinstance(changes, dict) and changes.keys() <= {'result', 'next_step', 'refs'})
        payload.update(changes)
    return {'op': op, 'selection': value['selection'], 'payload': payload}


def managed_ingress(ctx, op, value):
    try:
        return dispatch(ctx, _adapt_request(op, value))
    except (_Invalid, TypeError, KeyError):
        return cli_error()


def _dispatch_checked_batch(ctx, requests, *, dry_run=False):
    decisions = tuple(_batch_decisions(ctx, requests))
    with notes.vault_locked(ctx.vault):
        checked = _preflight_locked(ctx, requests, decisions)
        if dry_run:
            return {'status': 'ready', 'steps': len(checked)}
        written = None
        for item in checked:
            result = dispatch(ctx, item)
            if result['status'] == 'written':
                written = result
            elif result['status'] != 'unchanged':
                return result
    return written or result


def run_selected_checkpoint(ctx, value, *, dry_run=False):
    try:
        _expect(isinstance(value, dict))
        shared = value.get('selection')
        keys = value.keys() - {'selection'}
        _expect(bool(keys) and keys <= {'task', 'receipt'})
        requests = []
        for key in ('task', 'receipt'):
            if key not in value:
                continue
            item = value[key]
            _expect(isinstance(item, dict))
            op = 'receipt' if key == 'receipt' else (
                'task_update' if item.get('op') == 'task_update' or 'expected_revision' in item else 'task_create')
            if 'selection' in value:
                _expect('selection' not in item and len(keys) == 1)
                item = dict(item, selection=shared)
            requests.append(_adapt_request(op, item))
        selections = [item['selection'] for item in requests]
        if any(not isinstance(item, dict) for item in selections):
            return cli_error()
        fields = ('harness', 'session', 'generation', 'scope', 'binding')
        if any(any(item.get(key) != selections[0].get(key) for key in fields) for item in selections):
            return _denied('conflict')
        return _dispatch_checked_batch(ctx, requests, dry_run=dry_run)
    except LegacyWriteDenied as exc:
        return _denied(str(exc))
    except (_Invalid, TypeError, KeyError):
        return cli_error()
    except (notes.NoteConflict, TimeoutError):
        return cli_error('lock_timeout')
    except (ValueError, OSError, RuntimeError, sqlite3.Error):
        return cli_error('config_error')


_JSON_COMMANDS = {'note-create': 'note_create', 'note-edit': 'note_update', 'task-create': 'task_create',
                  'task-update': 'task_update', 'receipt': 'receipt', 'ingest': 'ingest', 'checkpoint': 'checkpoint'}


def managed_json_command(args):
    if not args:
        return None
    name, *flags = args
    if name == 'checkpoint' and flags.count('--dry-run') == 1:
        flags.remove('--dry-run')
    return _JSON_COMMANDS.get(name) if flags in ([], ['--file', '-'], ['--file=-']) else None


def managed_cli_stdin(ctx, op, stream, *, dry_run=False):
    try:
        if stream.isatty():
            return cli_error()
        raw = stream.buffer.read(MAX_REQUEST_BYTES + 1)
        _expect(len(raw) <= MAX_REQUEST_BYTES)
        value = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique)
        if op == 'checkpoint':
            return run_selected_checkpoint(ctx, value, dry_run=dry_run)
        if op == 'ingest':
            return managed_import(ctx, value)
        return managed_ingress(ctx, op, value)
    except LegacyWriteDenied as exc:
        return _denied(str(exc))
    except (AttributeError, ValueError, TypeError, RecursionError):
        return cli_error()
    except (OSError, sqlite3.Error):
        return cli_error('storage_error')


def managed_import(ctx, value):
    from beyin_v3_sync import SyncEngine

    items = value if isinstance(value, list) else [value]
    if any(isinstance(item, dict) and 'selection' in item for item in items):
        try:
            _expect(len(items) <= 100 and all(isinstance(item, dict) and 'op' in item for item in items))
            requests = [_adapt_request(item['op'], item) for item in items]
            return _dispatch_checked_batch(ctx, requests)
        except LegacyWriteDenied as exc:
            return _denied(str(exc))
        except (ValueError, TypeError, KeyError, RecursionError):
            return cli_error()
        except (notes.NoteConflict, TimeoutError):
            return cli_error('lock_timeout')
    return SyncEngine.import_existing(ctx, value)


def cli_context(vault, state):
    return Context(vault, state, lambda: datetime.now(timezone.utc))


class LegacyWriteDenied(ValueError):
    """Fixed rejection for legacy writers with an existing exception contract."""


def legacy_write_reason(vault, state=None):
    """Resolve the installed state for direct writers that only receive a vault."""
    try:
        vault = Path(vault).expanduser().resolve()
        if state is None:
            from beyin_v3 import default_state, resolve_state

            state = default_state(vault)
            pin = vault / '.beyin-runtime.json'
            try:
                info = pin.lstat()
            except FileNotFoundError:
                pass
            else:
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or getattr(info, 'st_reparse_tag', 0)):
                    return 'config_error'
                config = runtime_pin(pin, info, 65536)
                raw = config.get('state') if isinstance(config, dict) else None
                if not isinstance(raw, str) or not raw.strip() or '\0' in raw:
                    return 'config_error'
                state = resolve_state(vault, Path(raw))
        mode = inspect_state(cli_context(vault, safe_root(str(state))))['mode']
    except (OSError, ValueError, RuntimeError, TypeError):
        mode = 'config_error'
    if mode == 'config_error' and isinstance(state, (str, Path)) and isinstance(vault, Path) \
            and never_configured(vault, state):
        # A linked root prefix or a missing vault: no selective half exists, so the old writer decides.
        return None
    return 'config_error' if mode == 'config_error' else 'invalid_request' if mode == 'on' else None


def require_legacy(vault, state=None):
    if reason := legacy_write_reason(vault, state):
        raise LegacyWriteDenied(reason)


def source_roots(argv):
    """Collect only the leading root options. Never parse or open command inputs here."""
    roots, index, json_count, invalid = {}, 0, 0, False
    while index < len(argv):
        name, sep, value = argv[index].partition('=')
        root_flag = next((flag for flag in ('--vault', '--state')
                          if name.startswith('--') and len(name) > 2 and flag.startswith(name)), None)
        if root_flag:
            invalid |= name != root_flag
            if not sep:
                index += 1
                if index == len(argv) or argv[index].startswith('-'):
                    return roots, argv[index:], json_count, True
                value = argv[index]
            if root_flag in roots:
                invalid = True
            roots[root_flag] = value
        elif name == '--json' and not sep:
            json_count += 1
        elif not name.startswith('-'):
            break
        else:
            invalid = True
        index += 1
    return roots, argv[index:], json_count, invalid


def safe_root(raw):
    if not isinstance(raw, str) or not raw.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError
    raw.encode('utf-8')
    supplied = Path(raw).expanduser()
    if '..' in supplied.parts:
        raise ValueError
    path = supplied.absolute()
    _root(path)
    return path


def runtime_pin(path, info, maximum):
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
             | getattr(os, 'O_BINARY', 0))
    with os.fdopen(os.open(path, flags), 'rb') as handle:
        opened = os.fstat(handle.fileno())
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise ValueError
        raw = handle.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError
    return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique)


def _learning_history(flags):
    if flags == ['--review']:
        return True
    if '--list' not in flags:
        return False
    options = iter(flags)
    for option in options:
        name, separator, _ = option.partition('=')
        if option in ('--list', '--all'):
            continue
        if name not in ('--session', '--scope'):
            return False
        if not separator and next(options, '--').startswith('-'):
            return False
    return True


# §1/§12: the owner's reading frequency, context budget, check interval and automatic sync
# stay independent of selection. Other preference options keep their selective refusal.
_INDEPENDENT_PREFERENCES = frozenset({
    '--context-mode', '--context-chars', '--companion-context-chars', '--interval-minutes', '--auto-sync',
})


def _independent_preferences(flags):
    seen = set()
    options = iter(flags)
    for option in options:
        name, separator, _ = option.partition('=')
        if name not in _INDEPENDENT_PREFERENCES or name in seen:
            return False
        seen.add(name)
        if not separator and next(options, '-').startswith('-'):
            return False
    return True


def cli_gate(mode, command_args, *, invalid=False, view=None):
    """Return a fixed rejection or admit a known read or source-indexing path."""
    if invalid or not command_args:
        return cli_error()
    command, *flags = command_args
    if command == COMMAND:
        return cli_error() if flags else None
    if command == 'workspace' and (not flags or flags[0] in ('list', 'inspect')):
        return None
    if (command == 'goal' and len(flags) == 4 and set(flags[::2]) == {'--harness', '--session'}
            and all(not value.startswith('-') for value in flags[1::2])):
        return None
    if command == 'sync' and flags in ([], ['--full']):
        return None
    if command == 'preferences':
        if mode == 'on' and _independent_preferences(flags):
            return None
        # Even a damaged pair can prove the original vault and state roots.
        if mode == 'config_error' and not flags and view and view['vault_id']:
            return None
    if command not in _READ_COMMANDS:
        return cli_error('config_error' if mode == 'config_error' and command in _KNOWN_WRITES
                         else 'invalid_request')
    if (command == 'context' and any(flag.partition('=')[0] in ('--file', '--jev') for flag in flags)
            or command == 'journey' and '--write' in flags
            or command == 'observation' and flags not in (['list'], ['list', '--all'])
            or command == 'learn' and not _learning_history(flags)):
        return cli_error('config_error' if mode == 'config_error' and command == 'journey' else 'invalid_request')
    return None


_KNOWN_WRITES = frozenset({
    'note-create', 'note-edit', 'task-create', 'task-update', 'homepage-create', 'receipt',
    'ingest', 'ingest-server', 'checkpoint', 'mutation-queue', 'recover-views', 'sync', 'moc',
    'chat-trace', 'goal', 'journey', 'workspace', 'session-undo', 'receipt-forget', 'yakala',
})


def cli_stdin(ctx, stream):
    try:
        if stream.isatty():
            return cli_error()
        buffer = stream.buffer
        request = decode(buffer.read(MAX_REQUEST_BYTES + 1))
        return request if 'op' not in request else dispatch(ctx, request)
    except (AttributeError, OSError, ValueError):
        return cli_error()
    except Exception:
        return cli_error('internal_error')


def cli_response(result, *, embedded=False):
    code = 0
    if isinstance(result, dict):
        code = 2 if result.get('reason') == 'invalid_request' else int(result.get('status') == 'error')
    if embedded:
        return result, code
    print(json.dumps(result, ensure_ascii=True))
    return code


_QUEUE_ACTIONS = {
    'note_create': ('note_create', 'preference_create'), 'note_update': ('note_update',),
    'task_create': ('task_create',), 'task_update': ('task_update',), 'receipt': ('receipt',),
}
_QUEUE_LIMIT = 8 * MAX_REQUEST_BYTES
_QUEUE_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error, TimeoutError)
_QUEUE_TERMINAL = frozenset({'session_closed', 'expired', 'no_save', 'dismissed'})


def _queue_request(action, request):
    _validate(request)
    _expect(isinstance(action, str) and request['op'] in _QUEUE_ACTIONS.get(action, ()))


def _queue_result(reason, *, status=None):
    if status is None:
        status = ('error' if reason in ('config_error', 'invalid_request', 'storage_error', 'lock_timeout',
                                         'session_unverified', 'queue_disabled') else 'skipped')
    return {'status': status, 'reason': reason}


def _queue_reply(result):
    # In particular, never forward a publication reference or any builder diagnostics.
    return {name: result[name] for name in ('status', 'reason')}


def _queue_dir(ctx):
    from beyin_v3_selection_store import _directory_for
    return _directory_for(ctx) / 'queue'


def _queue_path(ctx, signing_key, key):
    from beyin_v3_selection_store import _mac
    return _queue_dir(ctx) / (_mac(signing_key, 'queue-id', key)[:32] + '.json')


def _read_queue_envelope(path, signing_key):
    from beyin_v3_selection_store import _mac, _private, _read_private

    if not _private(path.parent, directory=True):
        return None
    identity = _private(path)
    if identity is None:
        return None
    raw = _read_private(path, identity, _QUEUE_LIMIT + 1)
    _expect(len(raw) <= _QUEUE_LIMIT)
    value = json.loads(raw, object_pairs_hook=_unique)
    _expect(isinstance(value, dict) and value.keys() == {'envelope', 'proof'})
    envelope, proof = value['envelope'], value['proof']
    _expect(_hex(proof, 64) and hmac.compare_digest(proof, _mac(signing_key, 'queue', [path.stem, envelope])))
    _expect(isinstance(envelope, dict))
    return envelope


def _write_queue_envelope(path, signing_key, envelope):
    from beyin_v3_selection_state import _encode
    from beyin_v3_selection_store import _mac, _private, _windows_private
    from beyin_v3_sync import atomic

    if _private(path.parent, directory=True) is None:
        path.parent.mkdir(mode=0o700)
        if os.name == 'nt':
            _windows_private(path.parent, True, create=True)
    prior = _private(path)
    parent = _private(path.parent, directory=True)

    def verify():
        _expect(_private(path.parent, directory=True) == parent and _private(path) == prior)

    value = {'envelope': envelope, 'proof': _mac(signing_key, 'queue', [path.stem, envelope])}
    raw = _encode(value)
    _expect(len(raw) <= _QUEUE_LIMIT)
    def private_temp(temp):
        if os.name == 'nt':
            _windows_private(temp, False, create=True)
        _expect(_private(temp) is not None)

    atomic(path, raw.decode('ascii'), prepare_replace=private_temp, before_replace=verify)


def _queue_row(db, key):
    return db.execute('SELECT * FROM requests WHERE vault_id=? AND harness=? AND request_id=?', key).fetchone()


def _queue_authority(ctx, request, decision, signing_key):
    from beyin_v3_selection_store import _mac

    selection = request['selection']
    record = sessions.lookup(ctx, selection['harness'], selection['session'])
    _expect(record is not None and record['raw_digest'] == decision['session'])
    return _mac(signing_key, 'queue-authority', [
        decision['session'], record['session'], record['current_roots'], record['opening_roots'],
        record['binding'], decision['target'], selection['generation'],
    ])


def _queue_change(ctx, request, target, session, reservation):
    op, selection, payload = (request[name] for name in ('op', 'selection', 'payload'))
    if op == 'preference_create':
        from beyin_v3_selection_content import today_change
        return today_change(ctx, target, dict(payload, request_id=selection['request_id'],
                                             expires_at=reservation['expires_at']), reservation['accepted_at'])
    change, = _build_source(ctx, selection, op, payload, target, session)
    return change


def _queue_target_proof(ctx, request, target, change):
    from beyin_v3_selection_publish import _missing_parents, snapshot

    op, selection, payload = (request[name] for name in ('op', 'selection', 'payload'))
    source = _publication_target(ctx, op, payload, target, selection)
    parent, identity, missing = _missing_parents((ctx.vault / source).parent)
    return {'source': source, 'parent': parent.relative_to(ctx.vault).as_posix(), 'identity': identity,
            'previous': None if missing else snapshot(ctx, source), 'final': hashlib.sha256(change['final']).hexdigest()
            if 'final' in change else None}


def _queue_switch(ctx):
    from beyin_v3_mutation import read_settings
    settings, valid = read_settings(ctx.state)
    mode = inspect_state(ctx)['mode']
    if not valid or mode == 'config_error':
        return 'config_error'
    if mode != 'on':
        return 'no_save'
    return None if settings['enabled'] else 'queue_disabled'


def enqueue_selected(ctx, action: str, request: dict) -> dict:
    """Commit acceptance before publishing one authenticated, private envelope."""
    from beyin_v3_selection_publish import _locks, _transaction
    from beyin_v3_selection_store import _mac, finish, reserve

    try:
        _queue_request(action, request)
        if reason := _queue_switch(ctx):
            return _queue_result(reason)
        op, selection, payload = (request[name] for name in ('op', 'selection', 'payload'))
        with _locks(ctx, 'queue'):
            if reason := _queue_switch(ctx):
                return _queue_result(reason)
            decision = evaluate(ctx, selection, op, payload, check_freshness=False, report=False)
            if not decision.get('accepted'):
                return _queue_reply(decision)
            target, session = decision['target'], decision['session']
            with _transaction(ctx) as (db, signing_key):
                reservation = reserve(db, ctx, request, 'queue', target or {})
                if 'key' not in reservation:
                    return _queue_reply(reservation)
                key = reservation['key']
                path = _queue_path(ctx, signing_key, key)
                db.execute('CREATE TABLE IF NOT EXISTS queue_admissions ('
                           'id TEXT PRIMARY KEY, proof TEXT NOT NULL, accept_until INTEGER NOT NULL) WITHOUT ROWID')
                row = _queue_row(db, key)
                db.execute('DELETE FROM queue_admissions WHERE accept_until<=?', (row['accepted_at'],))
                seal = db.execute('SELECT proof FROM queue_admissions WHERE id=?', (path.stem,)).fetchone()
                existing = _read_queue_envelope(path, signing_key)
                if existing is not None:
                    if existing.get('status') == 'skipped':
                        return _queue_result(existing['reason'])
                    if (seal is None or not hmac.compare_digest(seal[0], _mac(signing_key, 'queue-acceptance', existing))
                            or existing['authority'] != _queue_authority(ctx, request, decision, signing_key)):
                        return _queue_result('conflict')
                    if reservation.get('state') == 'reserved':
                        finish(db, key, 'queued')
                    if reservation.get('state') in ('written', 'unchanged'):
                        return _queue_result('unchanged', status='unchanged')
                    return dict(_queue_result('queued', status='queued'), mutation_id=path.stem)
                if not reservation['accepted'] and reservation['state'] != 'reserved':
                    return _queue_result('conflict')
                change = _queue_change(ctx, request, target, session, reservation)
                if 'reason' in change and change['reason'] != 'unchanged':
                    db.rollback()
                    return _queue_result(change['reason'])
                proof = _queue_target_proof(ctx, request, target, change)
                if 'final' in change:
                    expected = payload['expected_revision'] if op == 'task_update' else (
                        proof['previous']['digest'] if proof['previous'] else None)
                    _, reason = _prepared_permit(
                        ctx, selection, op, payload, target,
                        {'target': proof['source'], 'final': change['final'], 'expected': expected},
                        preference_reservation=(reservation['accepted_at'], reservation['expires_at'])
                        if op == 'preference_create' else None, check_knowledge=True)
                    if reason:
                        db.rollback()
                        return _queue_result(reason)
                # The caller's raw conversation id is unnecessary after admission. A short
                # receipt id is kept because its spelling also selects the receipt alias.
                record = sessions.lookup(ctx, selection['harness'], selection['session'])
                reference = selection['session']
                stored = dict(request, selection=dict(selection, session=(
                    reference if op == 'receipt' and sessions._SHORT.fullmatch(reference) else record['session'])))
                envelope = {'schema': 1, 'status': 'queued', 'key': key, 'action': action, 'request': stored,
                            'accepted_at': row['accepted_at'], 'accept_until': row['accept_until'],
                            'authority': _queue_authority(ctx, request, decision, signing_key), 'target': proof}
                if reservation['expires_at'] is not None:
                    envelope['expires_at'] = reservation['expires_at']
                proof = _mac(signing_key, 'queue-acceptance', envelope)
                if seal is None and reservation['accepted']:
                    db.execute('INSERT INTO queue_admissions VALUES (?, ?, ?)', (path.stem, proof, row['accept_until']))
                elif seal is None or not hmac.compare_digest(seal[0], proof):
                    return _queue_result('conflict')
            _write_queue_envelope(path, signing_key, envelope)
            with _transaction(ctx) as (db, _):
                finish(db, key, 'queued')
            return dict(_queue_result('queued', status='queued'), mutation_id=path.stem)
    except (notes.NoteConflict, TimeoutError):
        return _queue_result('lock_timeout')
    except (_Invalid, TypeError, KeyError, RecursionError, OverflowError):
        return _queue_result('invalid_request')
    except _QUEUE_ERRORS:
        return _queue_result('storage_error')


def prepare_selected_queue(ctx):
    """On an eligible read or replay, only reconcile already-published sources."""
    from beyin_v3_selection_publish import reconcile_pending

    try:
        if (inspect_state(ctx, verify_store=True)['mode'] == 'on'
                and all(os.access(path, os.W_OK) and (os.name == 'nt' or path.stat().st_mode & 0o200)
                        for path in (ctx.vault, ctx.state, ctx.state / 'selective',
                                     ctx.state / 'selective/suggestions.sqlite3'))):
            reconcile_pending(ctx)
    except _QUEUE_ERRORS:
        pass


def _skip_queue(path, signing_key, envelope, reason):
    if reason in _QUEUE_TERMINAL:
        # Once skipped, even a later configuration change cannot resume the request.
        # Drop the content from the active file and retain only authenticated status.
        _write_queue_envelope(path, signing_key, {'key': envelope['key'], 'status': 'skipped', 'reason': reason})
    return _queue_result(reason)


def _replay_queue(ctx, path, signing_key, envelope, *, dismiss=False):
    from beyin_v3_selection_publish import _admission, _create_parents, _missing_parents, _transaction
    from beyin_v3_selection_publish import _reconcile, publish, snapshot
    from beyin_v3_selection_store import _mac, _microseconds, finish, reserve
    from beyin_v3_timed import parse_instant
    from beyin_v3_selection_content import _excluded

    key = tuple(envelope['key'])
    _expect(path == _queue_path(ctx, signing_key, key))
    if envelope['status'] == 'skipped':
        _expect(envelope['reason'] in _QUEUE_TERMINAL)
        return _queue_result(envelope['reason'])
    request = envelope['request']
    _queue_request(envelope['action'], request)
    op, selection, payload = (request[name] for name in ('op', 'selection', 'payload'))
    _expect(key == (inspect_state(ctx)['vault_id'], selection['harness'], selection['request_id']))

    now = _microseconds(ctx.now())
    expiry = parse_instant(envelope.get('expires_at'))
    expiry_us = _microseconds(expiry) if expiry else None
    record = sessions.lookup(ctx, selection['harness'], selection['session'], closed=True)
    if record and record['closed']:
        return _skip_queue(path, signing_key, envelope, 'session_closed')
    if now >= envelope['accept_until'] or expiry_us is not None and now >= expiry_us:
        return _skip_queue(path, signing_key, envelope, 'expired')

    with _transaction(ctx) as (db, _):
        row = _queue_row(db, key)
        if (row is None or row['accepted_at'] != envelope['accepted_at']
                or row['accept_until'] != envelope['accept_until'] or row['expires_at'] != expiry_us):
            return _queue_result('conflict')
        seal = db.execute('SELECT proof FROM queue_admissions WHERE id=?', (path.stem,)).fetchone()
        if seal is None or not hmac.compare_digest(seal[0], _mac(signing_key, 'queue-acceptance', envelope)):
            return _queue_result('conflict')

    decision = evaluate(ctx, selection, op, payload, check_freshness=False, check_source=False, report=False)
    if not decision.get('accepted'):
        if decision['reason'] in _QUEUE_TERMINAL:
            return _skip_queue(path, signing_key, envelope, decision['reason'])
        return _queue_reply(decision)
    target = decision['target']
    if _queue_authority(ctx, request, decision, signing_key) != envelope['authority']:
        return _queue_result('conflict')
    with _transaction(ctx) as (db, _):
        accepted = reserve(db, ctx, request, 'queue', target or {}, resume=True)
    if reason := accepted.get('reason'):
        return _queue_result(reason)
    if 'key' not in accepted or tuple(accepted['key']) != key:
        return _queue_result('conflict')
    if reason := _source_policy(ctx, inspect_state(ctx), payload, target, replay=True):
        return _queue_result(reason)

    proof = envelope['target']
    source = _publication_target(ctx, op, payload, target, selection)
    if proof['source'] != source or proof['identity'] != _root(ctx.vault / proof['parent']):
        return _queue_result('conflict')
    if _excluded(ctx, source, work_receipt=op == 'receipt'):
        return _queue_result('sensitive')
    if dismiss:
        if row['status'] not in ('reserved', 'queued'):
            return _queue_result('conflict')
        return _skip_queue(path, signing_key, envelope, 'dismissed')
    # The authenticated file can survive a stop between its rename and acknowledgment.
    if accepted.get('state') == 'reserved':
        with _transaction(ctx) as (db, _):
            finish(db, key, 'queued')
        accepted['accepted'] = True
    admission = {'route': 'queue', 'request': request}
    _, ref, marker, state = _admission(ctx, admission)
    if marker is not None and any(item['published'] for item in marker['targets']):
        result = _reconcile(ctx, ref, report=False, work_request=request if op == 'receipt' else None)
        return _queue_reply(result)
    plan = _missing_parents((ctx.vault / source).parent)
    previous = None if plan[2] else snapshot(ctx, source)
    if state in ('written', 'unchanged'):
        if proof['final'] is not None and (previous is None or previous['digest'] != proof['final']):
            return _queue_result('conflict')
        return _queue_result('unchanged', status='unchanged')
    if not accepted['accepted'] or previous != proof['previous']:
        return _queue_result('conflict')
    if reason := _source_policy(ctx, inspect_state(ctx), payload, target):
        return _queue_result(reason)
    change = _queue_change(ctx, request, target, decision['session'], accepted)
    if reason := change.get('reason'):
        if reason != 'unchanged' or proof['final'] is not None:
            return _queue_result(reason if reason != 'unchanged' else 'conflict')
        with _transaction(ctx) as (db, _):
            finish(db, key, 'unchanged')
        return _queue_result('unchanged', status='unchanged')
    if hashlib.sha256(change['final']).hexdigest() != proof['final']:
        return _queue_result('conflict')
    if plan[2]:
        _create_parents(plan)
    return _queue_reply(publish(ctx, admission, (change,)))


def replay_selected(ctx, key: tuple) -> dict:
    return _run_selected_queue_item(ctx, key=key)


def _run_selected_queue_item(ctx, *, key=None, item_id=None, dismiss=False, prepare=True):
    from beyin_v3_selection_publish import _key_and_marker, _locks

    if prepare:
        prepare_selected_queue(ctx)
    try:
        if reason := _queue_switch(ctx):
            return _queue_result(reason)
        with _locks(ctx, 'queue'):
            if reason := _queue_switch(ctx):
                return _queue_result(reason)
            signing_key, _ = _key_and_marker(ctx)
            if item_id is None:
                path = _queue_path(ctx, signing_key, key)
            elif _hex(item_id, 32):
                path = _queue_dir(ctx) / (item_id + '.json')
            else:
                return _queue_result('invalid_request')
            envelope = _read_queue_envelope(path, signing_key)
            if not envelope or key is not None and tuple(envelope['key']) != key:
                return _queue_result('conflict')
            return _replay_queue(ctx, path, signing_key, envelope, dismiss=dismiss)
    except (notes.NoteConflict, TimeoutError):
        return _queue_result('lock_timeout')
    except (_Invalid, KeyError, TypeError, json.JSONDecodeError, UnicodeError, OverflowError, RecursionError):
        return _queue_result('conflict')
    except _QUEUE_ERRORS:
        return _queue_result('storage_error')


def queue_display_args(argv):
    """Extract display flags without reinterpreting a path or a queue argument."""
    args, display = [], []
    tokens = iter(argv)
    for arg in tokens:
        if arg in ('--human', '--json'):
            display.append(arg)
            continue
        args.append(arg)
        if arg in ('--vault', '--state', '--file', '--status', '--retry', '--dismiss'):
            value = next(tokens, None)
            if value is not None:
                args.append(value)
    return args, display


def queue_cli(ctx, mode, flags, stream, *, read_only=False):
    """Interpret the selected queue's fixed grammar before the full parser."""
    import beyin_v3_mutation as mutation

    if not flags:
        return mutation.status(ctx.state, vault=ctx.vault, read_only=read_only)
    if flags == ['--list'] or (
            len(flags) == 3 and flags[:2] == ['--list', '--status']
            and flags[2] in (*mutation.VALID_STATUSES, 'skipped')):
        return mutation.list_mutations(ctx.state, flags[2] if len(flags) == 3 else None,
                                       vault=ctx.vault, read_only=read_only)
    if mode == 'config_error' or read_only:
        return _queue_result('config_error' if mode == 'config_error' else 'invalid_request')
    if flags in (['--enqueue', '--file', '-'], ['--enqueue', '--file=-']):
        try:
            if reason := _queue_switch(ctx):
                return _queue_result(reason)
            if stream.isatty():
                return _queue_result('invalid_request')
            raw = stream.buffer.read(MAX_REQUEST_BYTES + 1)
            _expect(len(raw) <= MAX_REQUEST_BYTES)
            value = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique)
            _expect(isinstance(value, dict) and value.keys() == {'action', 'selection', 'op', 'payload'})
            action = value.pop('action')
            return enqueue_selected(ctx, action, value)
        except (AttributeError, ValueError, TypeError, RecursionError):
            return _queue_result('invalid_request')
        except OSError:
            return _queue_result('storage_error')
    if flags == ['--replay']:
        return mutation._replay_selected_queue(ctx, mode)
    if len(flags) == 2 and flags[0] in ('--retry', '--dismiss'):
        return _run_selected_queue_item(ctx, item_id=flags[1], dismiss=flags[0] == '--dismiss')
    if flags in (['--enable'], ['--disable']):
        from beyin_v3_selection_publish import _locks
        try:
            with _locks(ctx, 'queue'):
                if inspect_state(ctx)['mode'] != 'on':
                    return _queue_result('config_error')
                return mutation.set_enabled(ctx.state, flags == ['--enable'], vault=ctx.vault)
        except (notes.NoteConflict, *_QUEUE_ERRORS):
            return _queue_result('storage_error')
    return _queue_result('invalid_request')


def queue_human(result):
    """Render only the public queue result, including on a restricted entry."""
    if 'pending_count' in result:
        return ('Çevrimdışı kuyruk ' + ('açık' if result['enabled'] else 'kapalı') +
                f". {result['pending_count']} bekleyen, {result.get('skipped_count', 0)} atlanan, "
                f"{result.get('failed_count', 0)} başarısız, {result.get('legacy_count', 0)} eski kayıt."
                + (' Kuyruk durumu doğrulanamadı.' if result['reason'] == 'config_error' else ''))
    if 'replayed' in result:
        return (f"{result['applied']} uygulandı, {result['skipped']} atlandı, "
                f"{result['conflicts']} çakışma, {result['failed']} başarısız.")
    return {
        'queued': 'İş kuyruğa alındı.',
        'written': 'Bekleyen iş uygulandı.',
        'unchanged': 'İş zaten uygulanmış.',
        'expired': 'Bekleyen işin süresi doldu.',
        'session_closed': 'Oturum kapandığı için iş atlandı.',
        'queue_disabled': 'Çevrimdışı kuyruk kapalı.',
        'config_error': 'Çevrimdışı kuyruk ayarı doğrulanamadı.',
        'invalid_request': 'Kuyruk isteği geçersiz. Kuyruğa eklemek için standart girdiyi kullanın.',
        'conflict': 'Bekleyen işin kabulü veya hedefi doğrulanamadı.',
    }.get(result.get('reason'), 'Bekleyen iş uygulanmadı.')


def queue_cli_response(result, *, embedded=False, human=False):
    if not embedded and human:
        print(queue_human(result))
        return cli_response(result, embedded=True)[1]
    return cli_response(result, embedded=embedded)
