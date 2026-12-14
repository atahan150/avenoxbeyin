"""In-memory approval grants for the local browser, scoped to one displayed operation."""
from copy import deepcopy
from dataclasses import dataclass
import secrets
import time

from beyin_v3_selection_state import _root


ACTION_SECONDS = 300
MAX_ACTIONS = 8192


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
