"""In-memory approval grants for the local browser, scoped to one displayed operation."""
from copy import deepcopy
from dataclasses import dataclass
import secrets
import time

from beyin_v3_selection_state import _hex, _root


ACTION_SECONDS = 300
MAX_ACTIONS = 8192
SUGGESTIONS_PATH = '/api/oneriler'
SUGGESTION_ACTIONS = {f'{SUGGESTIONS_PATH}/{action}': action for action in ('duzenle', 'reddet', 'onayla')}


class ActionError(Exception):
    """An approval-boundary failure carrying a fixed HTTP reason."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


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
        raise ActionError(result['reason'])
    return result
