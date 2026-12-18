"""The hub API a user's pod asks for a Nebi server token.

Nebi in a user's pod talks to the Nebi team server as the user, with the
Keycloak sign-in the user already gave JupyterHub: there is no second
sign-in. The hub holds the user's Keycloak tokens (auth_state) and the
client secret that refreshes them; the pod holds neither. So the pod asks
the hub:

    GET /hub/api/nebi/server-token
    Authorization: token $JUPYTERHUB_API_TOKEN

and gets the user's current access token, refreshed first when it is about
to expire. images/nebi/bin/nebi-server-token makes the request; it is what
NEBI_SERVER_TOKEN_HELPER names, so Nebi runs it at connect time and again
whenever its token is about to expire.

Who may ask: a token that belongs to the user and may enter one of the
user's own servers (the built-in scope `access:servers`). The API token of
each of the user's servers is one, and so is the user's own session. Such a
token can already open a terminal in the user's server and use Nebi there as
the user, so the endpoint gives it nothing it could not reach. An OAuth token
that somebody else's shared app gets for a visitor names that app's server,
not one of the visitor's, so a shared app cannot read its visitors' tokens.

No custom scope is used. jhub-apps expands the scopes of the user's token in
its own process, where a custom scope is not defined, and fails on it.
"""
# ruff: noqa: F821 - `c` is a magic global provided by JupyterHub

import logging

log = logging.getLogger(__name__)

_ACCESS_SCOPE = "access:servers"


def may_enter_own_server(parsed_scopes, username):
    """Whether a token's scopes let it enter a server of `username`.

    `parsed_scopes` is JupyterHub's parsed form: scope name to either the
    "all" marker, or a dict of filter name to the set of values it is
    limited to. A server is named `<user>/<server name>`, the default server
    `<user>/`. A group filter is not looked at: it is refused.
    """
    entry = (parsed_scopes or {}).get(_ACCESS_SCOPE)
    if entry is None:
        return False
    if not isinstance(entry, dict):
        # scopes.Scope.ALL: the scope without a filter.
        return True
    if username in entry.get("user", ()):
        return True
    return any(server.split("/", 1)[0] == username for server in entry.get("server", ()))


async def nebi_token_for(user, refresh, nebi_client_id):
    """Return (access token, seconds left) for `user`, or ("", 0).

    `refresh` is called, and awaited, when the stored token is not usable;
    it returns False when the user has to sign in again. It is the hub's
    own refresh (BaseHandler.refresh_auth), which saves what Keycloak
    issues, a rotated refresh token included.
    """
    auth_state = await user.get_auth_state() or {}
    token = auth_state.get("access_token") or ""
    if not nebi_accepts(token, nebi_client_id):
        if not await refresh():
            log.warning("nebi-token: %s has to sign in again", user.name)
            return "", 0
        auth_state = await user.get_auth_state() or {}
        token = auth_state.get("access_token") or ""
    if not token:
        log.warning("nebi-token: no access token for %s", user.name)
        return "", 0
    if nebi_client_id not in _token_audiences(token):
        log.error(
            "nebi-token: the Keycloak token of %s does not name %s in aud (aud=%s). "
            "The hub's Keycloak client needs the client scope %s-audience, which "
            "nebi-pack creates and this chart asks for in nebariapp.auth.scopes.",
            user.name, nebi_client_id, _token_audiences(token), nebi_client_id,
        )
        return "", 0
    return token, int(_token_seconds_left(token))


def _handler_class():
    """Build the Tornado handler. Imported here so this file loads without JupyterHub."""
    from jupyterhub.apihandlers.base import APIHandler
    from tornado import web

    class NebiServerTokenHandler(APIHandler):
        async def get(self):
            user = self.current_user
            # A service has no auth_state, and no Keycloak tokens.
            if user is None or not hasattr(user, "get_auth_state"):
                raise web.HTTPError(403, "a user's token is required")
            if not may_enter_own_server(self.parsed_scopes, user.name):
                raise web.HTTPError(403, "the token may not enter a server of its user")

            async def refresh():
                return await self.refresh_auth(user, force=True) is not None

            token, seconds_left = await nebi_token_for(
                user, refresh, get_chart_config("nebi-client-id"),
            )
            if not token:
                raise web.HTTPError(
                    503, "no Nebi server token for this user; signing in to JupyterHub again may help",
                )
            self.set_header("Cache-Control", "no-store")
            self.write({"access_token": token, "expires_in": seconds_left})

    return NebiServerTokenHandler


# In production `c` is injected by JupyterHub; the guard lets tests import
# this file. _nebi_server_configured is set in 01-spawner.py, and
# KeyCloakOAuthenticator in 00-gateway-auth.py.
try:
    c  # noqa: B018
except NameError:
    pass
else:
    _authenticator = globals().get("KeyCloakOAuthenticator")
    if not _nebi_server_configured:
        log.info("nebi-token: no Nebi server configured, token endpoint disabled")
    elif _authenticator is None:
        log.warning("nebi-token: no Keycloak authenticator, token endpoint disabled")
    else:
        _authenticator.hub_handlers = [
            *_authenticator.hub_handlers,
            (r"/api/nebi/server-token", _handler_class()),
        ]
        log.info("nebi-token: /hub/api/nebi/server-token enabled")
