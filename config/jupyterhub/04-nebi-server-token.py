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

Who may ask: a token that holds the custom scope below for the user. The
`user` role holds it, and so does the API token of each of the user's
servers. An OAuth token that a server or an app gets for a visitor does not,
so an app shared with other users cannot read their tokens.
"""
# ruff: noqa: F821 - `c` is a magic global provided by JupyterHub

import logging

log = logging.getLogger(__name__)

NEBI_TOKEN_SCOPE = "custom:nebi:server-token"

# What JupyterHub's built-in `server` role gives a server's API token. A
# server's token gets these and NEBI_TOKEN_SCOPE.
_SERVER_ROLE_SCOPES = ("users:activity!user", "access:servers!server")


def scope_covers_user(parsed_scopes, username):
    """Whether a token's scopes hold NEBI_TOKEN_SCOPE for `username`.

    `parsed_scopes` is JupyterHub's parsed form: scope name to either the
    "all" marker, or a dict of filter name to the set of values it is
    limited to.
    """
    entry = (parsed_scopes or {}).get(NEBI_TOKEN_SCOPE)
    if entry is None:
        return False
    if not isinstance(entry, dict):
        # scopes.Scope.ALL: the scope without a filter.
        return True
    return username in entry.get("user", ())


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


def server_token_scopes(spawner):
    """The scopes of a server's API token: the `server` role's, as when
    nothing is asked for, and NEBI_TOKEN_SCOPE for its owner.

    JupyterHub leaves out a scope the owner does not hold, so a user without
    it (a deployment that replaced the `user` role) gets a server whose Nebi
    is not connected, not a failed spawn.
    """
    scopes = list(_SERVER_ROLE_SCOPES)
    try:
        from jupyterhub import orm

        role = orm.Role.find(spawner.db, "server")
        if role is not None and role.scopes:
            scopes = list(role.scopes)
    except Exception:
        log.exception("nebi-token: could not read the `server` role, using its defaults")
    return scopes + [f"{NEBI_TOKEN_SCOPE}!user"]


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
            if not scope_covers_user(self.parsed_scopes, user.name):
                raise web.HTTPError(403, f"the token lacks the scope {NEBI_TOKEN_SCOPE}")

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
        # An unset traitlet reads as a lazy placeholder, not as a value.
        _scope_definition = {
            NEBI_TOKEN_SCOPE: {
                "description": "Read the user's own access token for the Nebi server.",
            },
        }
        _scopes = getattr(c.JupyterHub, "custom_scopes", None)
        c.JupyterHub.custom_scopes = {
            **(_scopes if isinstance(_scopes, dict) else {}),
            **_scope_definition,
        }
        # jhub-apps loads this config in its own process and expands the
        # scopes of the user's token there with jupyterhub.scopes, which
        # knows a custom scope only once it is defined in that process: the
        # hub does that from custom_scopes at startup, jhub-apps never does,
        # and an undefined scope is a KeyError (a 500 on every jhub-apps
        # request). Defining the same scope twice is allowed.
        from jupyterhub.scopes import define_custom_scopes

        define_custom_scopes(_scope_definition)
        # Extend, in place, the `user` role install_jhub_apps appended to
        # load_roles (see 02-jhub-apps.py for why not a second definition).
        _roles = getattr(c.JupyterHub, "load_roles", None)
        for _role in _roles if isinstance(_roles, list) else []:
            if _role.get("name") == "user":
                _role["scopes"] = sorted(set(_role["scopes"]) | {f"{NEBI_TOKEN_SCOPE}!user"})
                break
        else:
            log.warning("nebi-token: no `user` role in load_roles to extend with %s", NEBI_TOKEN_SCOPE)
        c.KubeSpawner.server_token_scopes = server_token_scopes
        _authenticator.hub_handlers = [
            *_authenticator.hub_handlers,
            (r"/api/nebi/server-token", _handler_class()),
        ]
        log.info("nebi-token: /hub/api/nebi/server-token enabled")
