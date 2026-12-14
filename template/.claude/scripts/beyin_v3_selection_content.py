"""Build and verify single-item rules without writing their Markdown."""
import hashlib
from pathlib import Path
import re
import unicodedata

from beyin_v3 import _untrusted, sensitive_excluded
import beyin_v3_companion as companion
from beyin_v3_index import dir_key, read as read_exclusions
import beyin_v3_notes as notes
from beyin_v3_projects import read_project_scopes
from beyin_v3_selection_scope import _table
from beyin_v3_selection_state import _root, inspect_state
from beyin_v3_sync import parse


_RULE_OPS = ('rule_add', 'rule_update')
_RULE_NAMES = ('Kurallar.md', '.rules.md', 'rules.md')
_LIST = re.compile(r'(?:[-*+]|\d+[.)])[ \t]+')
_DATE = re.compile(r'(?:\*\*\d{4}-\d{2}-\d{2}[ \t]+·\*\*|\d{4}-\d{2}-\d{2}[ \t]+·)[ \t]+')
_HORIZONTAL = re.compile(r'[^\S\r\n\v\f\x1c-\x1f\x85\u2028\u2029]+')
_GLOBAL = {'global', 'genel', 'all', 'herkes'}
_EMPTY_MARKUP = re.compile(r'(?:[-+*]|\d+[.)]|#{1,6}|(?:[ \t]*[-*_]){3,})$')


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


def _excluded(ctx, source):
    from beyin_v3_source_paths import scan_skips_dir

    excluded, error, _ = read_exclusions(ctx.state, ctx.vault)
    if error:
        raise ValueError
    excluded = {dir_key(name) for name in excluded}
    return any(dir_key(part) in excluded or scan_skips_dir(part, sensitive_excluded)
               for part in Path(source).parts[:-1])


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
