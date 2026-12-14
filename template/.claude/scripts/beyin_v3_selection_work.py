"""Prepare selective work sources and verify their scope in continuity readers."""
import hashlib
import json
import sqlite3

from beyin_v3 import MAX_REVISION, _receipt_lf, _receipt_same_summary, _untrusted, effective_visibility, receipt_forgotten
import beyin_v3_notes as notes
from beyin_v3_projections import render, render_receipt
from beyin_v3_sync import SyncEngine, _check_source_size, parse
from beyin_v3_timed import is_timed

WORK_FIELDS = ('work_scope', 'project_id', 'project')
RECEIPT_FIELDS = (*WORK_FIELDS, 'next_step')


def work_scope(target):
    if target is None:
        return {'work_scope': 'global'}
    return {'work_scope': 'project', 'project_id': target['project_id'], 'project': target['project']}


def matches_scope(record, target):
    if target is None:
        return record.get('work_scope') == 'global' and not any(key in record for key in WORK_FIELDS[1:])
    return record.get('work_scope') == 'project' and record.get('project_id') == target['project_id']


def task_source_matches(ctx, record):
    """A managed task's indexed result and scope must agree with its live source."""
    from beyin_v3_selection import _read_source

    ident, source = record.get('id'), record['source']
    if not isinstance(ident, str) or source != f'tasks/{ident}.md' or record.get('kind') != 'task':
        return False
    try:
        raw = _read_source(ctx, source)
        if raw is None or ('source_sha256' in record
                           and hashlib.sha256(raw).hexdigest() != record['source_sha256']):
            return False
        metadata, body = parse(notes.decode_utf8(raw))
        fields = ('id', 'kind', 'owner', 'status', 'next_action', *WORK_FIELDS)
        return ('text' not in record or body == record['text']) and all(
            metadata.get(key) == record.get(key) for key in fields)
    except (OSError, ValueError, TypeError):
        return False


def _indexed(engine, table, ident):
    if engine.store is None:
        return None
    with engine.store._connect() as db:
        row = db.execute(f'SELECT payload FROM {table} WHERE id=?', (ident,)).fetchone()
    return json.loads(row[0]) if row else None


def _task_document(ctx, engine, source, target, op, payload, harness, raw):
    from beyin_v3_selection import _source_policy
    from beyin_v3_selection_state import inspect_state

    ident = payload['id']
    indexed = _indexed(engine, 'records', ident)
    if op == 'task_create':
        # A new task has no pre-existing strict criterion against which to judge completion.
        if raw is not None or indexed or 'next_step' not in payload or len(ident) > 100:
            return {'reason': 'conflict'}
        day = ctx.now().date().isoformat()
        metadata = {'kind': 'task', 'id': ident, 'owner': harness, 'revision': 1,
                    'created_at': day, 'updated_at': day}
        linked = set()
    else:
        if raw is None or payload['expected_revision'] >= MAX_REVISION:
            return {'reason': 'conflict'}
        metadata, _ = parse(notes.decode_utf8(raw))
        version = payload['expected_revision']
        if (metadata.get('kind') != 'task' or metadata.get('id') != ident
                or type(metadata.get('revision')) is not int or not 0 < metadata['revision'] <= version
                or metadata.get('owner') != harness or _untrusted(metadata)):
            return {'reason': 'conflict'}
        if indexed is None:
            if metadata['revision'] != version:
                return {'reason': 'conflict'}
        elif (indexed.get('source') != source or indexed.get('revision') != version
              or indexed.get('source_sha256') != hashlib.sha256(raw).hexdigest()):
            return {'reason': 'conflict'}
        if 'work_scope' in metadata:
            if not matches_scope(metadata, target):
                return {'reason': 'conflict'}
        elif target is None:
            if any(key in metadata for key in WORK_FIELDS[1:]):
                return {'reason': 'conflict'}
        elif (metadata.get('project_id') != target['project_id']
              or metadata.get('project') not in (None, target['project'])):
            return {'reason': 'conflict'}
        if metadata.get('generated') or is_timed(metadata):
            return {'reason': 'conflict'}
        linked = (engine._ref_identities(metadata.get('evidence_refs'))
                  if metadata.get('status') == 'done' and metadata.get('completion_contract') == 'strict'
                  else set())
        metadata['revision'] = version + 1

    metadata.update(work_scope(target))
    if 'refs' in payload:
        metadata['evidence_refs'] = payload['refs']
    refs = metadata.get('evidence_refs', [])
    if refs:
        if not isinstance(refs, list):
            return {'reason': 'conflict'}
        if reason := _source_policy(ctx, inspect_state(ctx), {'refs': refs}, target):
            return {'reason': reason}
    next_step = payload.get('next_step')
    if next_step is not None:
        metadata.update(status='active', next_action=next_step)
    else:
        if metadata.get('completion_contract') != 'strict':
            return {'reason': 'conflict'}
        metadata['status'] = 'done'
        metadata.pop('next_action', None)
    if engine._completion_issue(metadata, source, linked):
        return {'reason': 'conflict'}
    engine._canonical_refs(metadata)
    return {'document': render(metadata, payload['result'] + '\n')}


def _receipt_document(engine, source, target, payload, harness, session, created_at, raw):
    ident = payload['event_id']
    if receipt_forgotten(engine.root, hashlib.sha256(ident.encode()).hexdigest()):
        return {'reason': 'conflict'}
    event = {'event_id': ident, 'summary': _receipt_lf(payload['result']), 'refs': payload['refs'],
             'harness': harness, 'session': session[:24], 'created_at': created_at, **work_scope(target)}
    if 'next_step' in payload:
        event['next_step'] = payload['next_step']
    indexed = _indexed(engine, 'receipts', ident)
    if raw is not None:
        old = engine._receipt_event(source, raw=raw)
        keys = ('refs', *RECEIPT_FIELDS)
        if (not matches_scope(old, target) or old.get('links')
                or not _receipt_same_summary(old['summary'], event['summary'])
                or any(old.get(key) != event.get(key) for key in keys)
                or indexed is not None and indexed != old):
            return {'reason': 'conflict'}
        return {'reason': 'unchanged'}
    if indexed is not None:
        return {'reason': 'conflict'}
    return {'document': render_receipt(event)}


def work_changes(ctx, target, op, payload, *, harness=None, session=None, created_at=None) -> tuple[dict, ...]:
    """Build one exact source under the vault lock from verified session information."""
    from beyin_v3_selection import _Invalid, _lock_owner, _payload_schema, _publication_target, _read_source, _scan
    from beyin_v3_selection_content import _excluded
    from beyin_v3_selection_publish import _Conflict, snapshot
    from beyin_v3_selection_state import _root

    if _lock_owner(ctx) is None or op not in ('task_create', 'task_update', 'receipt') or harness is None:
        return ({'reason': 'invalid_request'},)
    try:
        _payload_schema(op, payload, 'project' if target else 'global')
        source = _publication_target(ctx, op, payload, target, {})
        if _excluded(ctx, source, work_receipt=op == 'receipt'):
            return ({'reason': 'sensitive'},)
        engine = SyncEngine.source_reader(ctx)
        path = engine._path(source)
        notes.refuse_unicode_alias(ctx.vault, source)
        raw = _read_source(ctx, source)
        previous = snapshot(ctx, source) if _root(path.parent) else None
        if (hashlib.sha256(raw).hexdigest() if raw is not None else None) != (
                previous['digest'] if previous else None):
            return ({'reason': 'conflict'},)
        refs = notes.evidence_refs(engine, payload.get('refs'), source)
        if 'refs' in payload and refs != payload['refs']:
            return ({'reason': 'conflict'},)
        if raw is not None and (reason := _scan(ctx, notes.decode_utf8(raw))):
            return ({'reason': reason},)
        if op == 'receipt':
            from beyin_v3_selection import _source_policy
            from beyin_v3_selection_state import inspect_state
            built = _receipt_document(engine, source, target, payload, harness, session, created_at, raw)
            if built.get('reason') != 'conflict':
                if reason := _source_policy(ctx, inspect_state(ctx), payload, target):
                    return ({'reason': reason},)
        else:
            built = _task_document(ctx, engine, source, target, op, payload, harness, raw)
        if 'reason' in built:
            return (built,)
        document = built['document']
        parse(document)
        if reason := _scan(ctx, {'target': source, 'document': document}):
            return ({'reason': reason},)
        final = document.encode('utf-8')
        _check_source_size(len(final))
        return ({'target': source, 'previous': previous, 'final': final},)
    except _Invalid:
        return ({'reason': 'invalid_request'},)
    except (ValueError, _Conflict):
        return ({'reason': 'conflict'},)


def receipt_visible(db, scope, source, event):
    """Require live source identity, a matching checkpoint and in-scope references."""
    from beyin_v3_selection import _read_source, _scan

    target = scope.target
    try:
        raw = _read_source(scope.ctx, source)
        if raw is None:
            return False
        document = notes.decode_utf8(raw)
        metadata, body = parse(document)
        if (_untrusted(metadata) or effective_visibility(metadata) == 'private' or _scan(scope.ctx, document)
                or not _receipt_same_summary(body.removesuffix('\n'), event['summary'])):
            return False
        if matches_scope(event, target):
            if _receipt_lf(document) != _receipt_lf(render_receipt(event)):
                return False
            row = db.execute('SELECT project_id, work_scope FROM selective_receipt_checkpoints '
                             'WHERE digest=? AND harness=? AND session=?',
                             (hashlib.sha256(event['event_id'].encode()).hexdigest(),
                              event['harness'], event.get('session'))).fetchone()
            identity = target['project_id'] if target else None
            if row is None or tuple(row) != (identity, event['work_scope']):
                return False
        elif ('work_scope' in event or not target
              or metadata.get('project_id') not in (None, target['project_id'])):
            return False
        else:
            # Older project receipts need a witness for this exact client/session.
            row = db.execute('SELECT project_id FROM receipt_checkpoints WHERE harness=? AND session=?',
                             (event['harness'], event.get('session'))).fetchone()
            if row is None or row[0] != target['project_id']:
                return False
        for ref in event.get('refs', ()):
            if not ref.casefold().endswith('.md'):
                return False
            raw = _read_source(scope.ctx, ref)
            if raw is None:
                return False
            document = notes.decode_utf8(raw)
            meta, _ = parse(document)
            if (is_timed(meta) or _untrusted(meta) or effective_visibility(meta) == 'private'
                    or _scan(scope.ctx, document)
                    or scope.record_scope(dict(meta, source=ref)) is None):
                return False
        return scope.target == target
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return False
