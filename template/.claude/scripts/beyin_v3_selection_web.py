"""In-memory approval grants for the local browser, scoped to one displayed operation."""
from copy import deepcopy
from dataclasses import dataclass
import secrets
import time

from beyin_v3_selection_scope import (
    _inspect_bindings, change_binding, inspect_bindings, preview_binding, recovery_bindings,
)
from beyin_v3_selection_state import _digest, _encode, _hex, _root, inspect_state, set_mode


ACTION_SECONDS = 300
MAX_ACTIONS = 8192
SUGGESTIONS_PATH = '/api/oneriler'
SETTINGS_PATH = '/api/secici/durum'
_SETTINGS_FIELDS = {'mod': {'mode'}, 'kurtar': {'mode'},
                    'bagla': {'root', 'folder'}, 'ayir': {'id', 'generation'}}
SETTINGS_ACTIONS = {f'/api/secici/{action}': action for action in _SETTINGS_FIELDS}
_BINDING_ACTIONS = {'bagla': 'bind', 'ayir': 'unbind'}
SUGGESTION_ACTIONS = {f'{SUGGESTIONS_PATH}/{action}': action for action in ('duzenle', 'reddet', 'onayla')}


class ActionError(Exception):
    """An approval-boundary failure carrying a fixed HTTP reason."""

    def __init__(self, reason, *, result=None):
        super().__init__(reason)
        self.reason = reason
        self.result = result


@dataclass(frozen=True)
class _Grant:
    session: str
    action: str
    roots: tuple[str, str | None]
    version: str | None
    expires: float
    view: dict


def _roots(core):
    try:
        vault = _root(core.vault)
        return (vault, _root(core.state)) if vault else None
    except (OSError, ValueError):
        return None


def _session(server, session, now):
    if server.closing or session not in server.sessions or server.sessions[session].expires <= now:
        raise ActionError('session_unverified')
    if server.read_only:
        raise ActionError('read_only')
    if server.core.runtime_changed():
        raise ActionError('runtime_changed')
    return server.sessions[session]


def issue(server, session, action, view: dict) -> str:
    """Bind the canonical action endpoint and a private copy of its displayed view."""
    with server.session_lock:
        now = time.monotonic()
        browser = _session(server, session, now)
        roots = _roots(server.core)
        if roots is None:
            raise ActionError('storage_error')
        grants = server.action_tokens
        for token, grant in list(grants.items()):
            if grant.expires <= now or grant.session not in server.sessions:
                del grants[token]
        if len(grants) >= MAX_ACTIONS:
            del grants[next(iter(grants))]
        token = secrets.token_urlsafe(32)
        grants[token] = _Grant(session, action, roots, server.core.started_version,
                               min(now + ACTION_SECONDS, browser.expires), deepcopy(view))
        return token


def consume(server, session, action, token: str) -> dict:
    """Remove a matching grant once. Callers must still validate its view against live state."""
    if not isinstance(token, str) or len(token) != 43:
        raise ActionError('invalid_request')
    with server.session_lock:
        now = time.monotonic()
        _session(server, session, now)
        grant = server.action_tokens.get(token)
        if grant is None:
            raise ActionError('conflict')
        if grant.expires <= now:
            del server.action_tokens[token]
            raise ActionError('expired')
        if (grant.session != session or grant.action != action or grant.roots != _roots(server.core)
                or grant.version != server.core.started_version):
            raise ActionError('conflict')
        del server.action_tokens[token]
        return grant.view


def _render_suggestion(server, session, review):
    display, shown, actions = review
    if actions:
        display['tokens'] = {action: issue(server, session, f'{SUGGESTIONS_PATH}/{action}', shown)
                             for action in actions}
    return display


def suggestion_list(server, session):
    from beyin_v3_selection import cli_context
    from beyin_v3_suggestions import review_views

    context = cli_context(server.core.vault, server.core.state)
    reviews = review_views(context, readonly=server.read_only)
    return {'suggestions': [_render_suggestion(server, session, review) for review in reviews]}


def perform_suggestion_action(server, session, path, data):
    from beyin_v3_selection import cli_context
    from beyin_v3_selection_publish import ApprovalRefused
    from beyin_v3_suggestions import review_views, suggestion_action

    action = SUGGESTION_ACTIONS[path]
    fields = {'id', 'revision', 'token'} | ({'text'} if action == 'duzenle' else set())
    if (data.keys() != fields or not _hex(data['id'], 32)
            or type(data['revision']) is not int or not 0 < data['revision'] < 2**63
            or action == 'duzenle' and not isinstance(data['text'], str)):
        raise ActionError('invalid_request')
    shown = consume(server, session, path, data['token'])
    if (data['id'], data['revision']) != (shown['row']['id'], shown['row']['revision']):
        raise ActionError('conflict')
    if action == 'onayla':
        # A review interrupted before replacement needs a new display and click,
        # including when this process survives the interruption.
        with server.session_lock:
            for token, grant in list(server.action_tokens.items()):
                if (grant.action == path
                        and grant.view.get('row', {}).get('id') == data['id']
                        and grant.view['row']['revision'] == data['revision']):
                    del server.action_tokens[token]

    def live_session():
        try:
            with server.session_lock:
                _session(server, session, time.monotonic())
        except ActionError as exc:
            raise ApprovalRefused(exc.reason) from None

    shown['live_session'] = live_session
    context = cli_context(server.core.vault, server.core.state)
    result = suggestion_action(context, action, shown, data)
    if action == 'duzenle':
        review, = review_views(context, edited=result)
        return {'suggestion': _render_suggestion(server, session, review)}
    if result['status'] not in ('written', 'unchanged', 'partial', 'rejected'):
        raise ActionError(result['reason'], result=result if result['status'] == 'error' else None)
    return result


def _public_binding(row):
    return {key: row[key] for key in ('id', 'generation', 'root', 'folder')}


def _public_settings(snapshot):
    return {'view': _digest(_encode(snapshot)), 'mode': snapshot['mode'],
            'generation': snapshot['generation'], 'config_readable': snapshot['config']['readable'],
            'marker_readable': snapshot['marker']['readable'],
            'bindings_generation': snapshot['bindings_generation'],
            'bindings': [_public_binding(row) for row in snapshot['bindings']]}


def settings_status(server):
    from beyin_v3_selection import cli_context

    ctx = cli_context(server.core.vault, server.core.state)
    return _public_settings(inspect_bindings(ctx, verify_store=True))


def _prepare_settings(ctx, action, data):
    fields = _SETTINGS_FIELDS[action]
    if data.keys() != fields | {'view'} or not _hex(data['view'], 64):
        return {'reason': 'invalid_request'}
    state = inspect_state(ctx, verify_store=True)
    snapshot = _inspect_bindings(ctx, state)
    display = _public_settings(snapshot)
    if display['view'] != data['view']:
        return {'reason': 'conflict'}
    values = {key: data[key] for key in fields}
    grant = {'state': state, 'snapshot': snapshot, 'values': values}
    if action in _BINDING_ACTIONS:
        if state['mode'] not in ('on', 'off') or snapshot['bindings_generation'] is None:
            return {'reason': 'config_error'}
        binding = preview_binding(ctx, snapshot, _BINDING_ACTIONS[action], values)
        if 'code' in binding:
            return binding
        grant['binding'] = binding
        result = (_public_binding(binding) if action == 'ayir' else
                  {key: binding[key] for key in ('root', 'folder')})
    else:
        mode = values['mode']
        if mode not in ('on', 'off'):
            return {'reason': 'invalid_request'}
        if action == 'kurtar':
            if state['mode'] != 'config_error':
                return {'reason': 'conflict'}
            if not state['vault_id']:
                return {'reason': 'config_error'}
            grant['kept'] = recovery_bindings(ctx, snapshot)
            result = {'mode': mode, 'bindings': [_public_binding(row) for row in grant['kept']]}
        else:
            if state['mode'] == 'config_error' or (state['mode'] != 'legacy'
                                                  and snapshot['bindings_generation'] is None):
                return {'reason': 'config_error'}
            if state['mode'] == 'legacy' and mode != 'on':
                return {'reason': 'conflict'}
            result = {'mode': mode}
    return {'view': display, 'result': result, 'grant': grant}


def settings_action(ctx, action: str, data: dict, *, shown=None) -> dict:
    """Prepare an owner change, or apply the server-held preview under the vault lock."""
    if action not in _SETTINGS_FIELDS or not isinstance(data, dict):
        return {'reason': 'invalid_request'}
    if shown is None:
        return _prepare_settings(ctx, action, data)
    if data.keys() != {'token'}:
        return {'reason': 'invalid_request'}

    def check(snapshot, kept):
        if snapshot != shown['snapshot'] or kept != shown.get('kept'):
            return {'code': 409, 'reason': 'conflict'}
        shown['authorize']()
        return None

    if action in _BINDING_ACTIONS:
        updated = change_binding(ctx, shown['snapshot'], _BINDING_ACTIONS[action], shown['values'],
                                 shown=shown['binding'], authorize=shown['authorize'])
    else:
        # Reject already stale confirmations before the lock can create local state.
        if inspect_bindings(ctx, verify_store=True) != shown['snapshot']:
            return {'code': 409, 'reason': 'conflict'}
        updated = set_mode(ctx, shown['state'], shown['values']['mode'],
                           recover=action == 'kurtar', check=check)
    if 'code' in updated:
        return updated
    return _public_settings(inspect_bindings(ctx, verify_store=True))


def perform_settings_action(server, session, path, data):
    from beyin_v3_selection import cli_context

    action = SETTINGS_ACTIONS[path]
    ctx = cli_context(server.core.vault, server.core.state)

    def authorize():
        with server.session_lock:
            _session(server, session, time.monotonic())

    if data.keys() == {'token'}:
        shown = consume(server, session, path, data['token'])
        shown['authorize'] = authorize
        result = settings_action(ctx, action, data, shown=shown)
    else:
        authorize()
        result = settings_action(ctx, action, data)
    if 'reason' in result:
        raise ActionError(result['reason'])
    if 'grant' in result:
        result['token'] = issue(server, session, path, result.pop('grant'))
    return result
