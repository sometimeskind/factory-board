"""Who is calling, and at which tier.

Eight ways in, and the tier belongs to the token:

- **The operator** signs in through FastMCP's OIDCProxy in front of Pocket ID (claude.ai).
  A user in the operator group is `human:<username>` at the operator tier.
- **The session token** (interactive sessions on pilot) is `session:<id>` at the agent
  tier. The ID comes from a request header and is asserted, not proven: every session
  holds the same token.
- **The nightly token** is `process:nightly` at the process tier.
- **The reconciler token** is `process:reconciler` at the process tier.
- **The dispatcher token** is `process:dispatcher` at the process tier.
- **The gateway token** is `process:gateway` at the process tier: the tool gateway, which
  takes the `kubectl` items the operator ran and records how each ended (homelab#3241), and
  serves the factory's history to assess runs (homelab#3540). The four processes share a
  tier and not their tools: the server tells them apart by identity.

- **A run's token**, which the board mints at a claim and returns once, is `run:<id>` at
  the agent tier, with the item it holds and its stage. The board keeps only its SHA-256,
  and the database says whose it is while the claim runs: the token is dead once the item
  closes or the claim is released or runs out. Any coding harness can hold one: it is a
  plain bearer token.

- **The test operator's token** is `human:<operator>` at the operator tier, for a second
  board on which a script plays the operator (homelab#3107). It has no sign-in behind it,
  so a board takes one only when its operator's name begins with `test-` and refuses to
  start otherwise (factory_board/config.py). The real board's operator has no such name.

Alertmanager's token is no way in here: it is `process:alertmanager` on the hook's own
port only (factory_board/hook.py), and the MCP does not know it.

A static token is accepted only when its SHA-256 matches the configured hash *and* the
route header (set by the private HTTPRoute, overwriting the client's) is exactly `private`.
A run's token is looked up on the private route only: off it, it is an unknown token.

All of it is checked again on every tool call, not only at the HTTP layer. Nothing here
reads a tool's input: the caller, and whether the operator typed into its run, come from
the token and the request.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.auth.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token, get_http_request

from factory_board import metrics
from factory_board.config import ServerSettings
from factory_board.store import Caller, RunToken, Tier

log = logging.getLogger(__name__)

SESSION = "session"
NIGHTLY = "nightly"
RECONCILER = "reconciler"
DISPATCHER = "dispatcher"
GATEWAY = "gateway"
TEST_OPERATOR = "test-operator"
# The client name of a run's token: no configured token's, since a run's is minted.
RUN = "run"
# The refused-token counter's label for an empty bearer token: no token has this name.
EMPTY = "empty"

# The header an interactive session names itself with.
SESSION_HEADER = "X-Factory-Board-Session"

NIGHTLY_IDENTITY = "process:nightly"
# The identity migrations/0007_reconciler.sql names.
RECONCILER_IDENTITY = "process:reconciler"
# The identity migrations/0008_claims.sql names.
DISPATCHER_IDENTITY = "process:dispatcher"
# The identity migrations/0021_item_runs.sql names.
GATEWAY_IDENTITY = "process:gateway"
# The identity migrations/0019_alert_hook.sql names. Its token is the hook's alone
# (factory_board/hook.py): on the MCP it is an unknown token.
ALERTMANAGER_IDENTITY = "process:alertmanager"

# The part of an identity after the colon, as the database accepts it (set_pr_head_sha).
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


@dataclass(frozen=True)
class Identity:
    """The authenticated caller, and what the server knows about its run."""

    caller: Caller
    # The operator typed into the run that is calling: true for an interactive session.
    operator_typed: bool
    # For a stage's run: the run, the item it holds and its stage, as its token says.
    run: RunToken | None = None


class StaticTokens(TokenVerifier):
    """The session, nightly, reconciler, dispatcher, gateway and test operator's tokens, and with
    `run_for_token` the runs' tokens, on the private route only."""

    def __init__(
        self,
        sha256_by_name: Mapping[str, str],
        route_header: str,
        required_scopes: list[str] | None = None,
        run_for_token: Callable[[str], Awaitable[RunToken | None]] | None = None,
    ) -> None:
        super().__init__(required_scopes=required_scopes)
        self._sha256_by_name = {name: sha.lower() for name, sha in sha256_by_name.items()}
        self._route_header = route_header
        self._run_for_token = run_for_token

    def _named(self, token: str) -> str | None:
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        found: str | None = None
        # Every hash is compared, so the time taken does not say which one matched.
        for name, sha256 in self._sha256_by_name.items():
            if hmac.compare_digest(digest, sha256):
                found = name
        return found

    def _on_private_route(self) -> bool:
        try:
            request = get_http_request()
        except RuntimeError:
            return False
        # Exactly one value, exactly "private". A client-supplied duplicate never passes.
        return request.headers.getlist(self._route_header) == ["private"]

    def accepts(self, token: str) -> str | None:
        """The token's name (`session`, `nightly`, `reconciler`, `dispatcher`, `gateway` or
        `test-operator`), or None when it is not accepted."""
        name = self._named(token)
        if name is None:
            return None
        if not self._on_private_route():
            metrics.STATIC_TOKEN_REFUSED.labels(name).inc()
            log.warning(
                "the %s token was presented without %s: private; refused",
                name,
                self._route_header,
            )
            return None
        return name

    async def run_of(self, token: str) -> RunToken | None:
        """The run whose token this is, while its claim runs; None for any other token, and
        for every token off the private route. A configured token is never a run's."""
        if not token or self._run_for_token is None or self._named(token) is not None:
            return None
        if not self._on_private_route():
            return None
        return await self._run_for_token(token)

    async def verify_token(self, token: str) -> AccessToken | None:
        # Refused before it is hashed, on any route: an empty secret is never a token.
        if not token:
            metrics.STATIC_TOKEN_REFUSED.labels(EMPTY).inc()
            log.warning("an empty bearer token was presented; refused")
            return None
        name = self.accepts(token)
        subject = name
        if name is None:
            run = await self.run_of(token)
            if run is None:
                return None
            name, subject = RUN, f"run:{run.run}"
        return AccessToken(
            token=token,
            client_id=name,
            # The HTTP layer enforces the server's required scopes on every token.
            scopes=list(self.required_scopes),
            expires_at=None,
            claims={"sub": subject},
        )


def postgres_store(pool: Any) -> Any:
    """The login proxy's store: the oauth_proxy_kv table, which a migration creates."""
    from key_value.aio.stores.postgresql import PostgreSQLStore

    return PostgreSQLStore(pool=pool, table_name="oauth_proxy_kv", auto_create=False)


def build_auth(
    settings: ServerSettings,
    key_value: Any,
    run_for_token: Callable[[str], Awaitable[RunToken | None]] | None = None,
) -> tuple[Any, StaticTokens | None]:
    """OIDCProxy in front of Pocket ID, its state Fernet-encrypted in `key_value`
    (postgres_store in production), plus the static tokens that are configured and, with
    `run_for_token` (the store's), the runs' tokens. Returns (auth, static verifier).

    The runs' tokens are accepted only where a static token is configured: a board with
    none has no dispatcher to claim for a run."""
    from cryptography.fernet import Fernet
    from fastmcp.server.auth import MultiAuth
    from fastmcp.server.auth.oidc_proxy import OIDCProxy
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    proxy = OIDCProxy(
        config_url=settings.oidc_config_url,
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret,
        base_url=settings.base_url,
        # Pocket ID's id_token carries the groups and the username the tools check.
        verify_id_token=True,
        required_scopes=["openid", "profile", "email", "groups"],
        # Matched by parsed scheme, host and port, never as a string glob.
        allowed_client_redirect_uris=list(settings.allowed_redirects),
        # The client's `resource` names this server, whose tokens the proxy issues itself.
        # Pocket ID only logs the user in, and rejects a resource that isn't one of its APIs.
        forward_resource=False,
        jwt_signing_key=settings.jwt_signing_key,
        client_storage=FernetEncryptionWrapper(
            key_value=key_value,
            fernet=Fernet(settings.storage_key),
            # A rotated key reads old rows as missing: the operator reconnects, nothing crashes.
            raise_on_decryption_error=False,
        ),
    )
    hashes = {
        name: sha256
        for name, sha256 in (
            (SESSION, settings.session_token_sha256),
            (NIGHTLY, settings.nightly_token_sha256),
            (RECONCILER, settings.reconciler_token_sha256),
            (DISPATCHER, settings.dispatcher_token_sha256),
            (GATEWAY, settings.gateway_token_sha256),
            (TEST_OPERATOR, settings.test_operator_token_sha256),
        )
        if sha256 is not None
    }
    if not hashes:
        return proxy, None
    static = StaticTokens(hashes, settings.route_header, proxy.required_scopes, run_for_token)
    return MultiAuth(server=proxy, verifiers={"static": static}), static


def _session_identity() -> Identity:
    try:
        values = get_http_request().headers.getlist(SESSION_HEADER)
    except RuntimeError:
        values = []
    if len(values) != 1 or not _ID.fullmatch(values[0]):
        raise ToolError(
            f"the session token needs one {SESSION_HEADER} header: the session's ID, as "
            "letters, digits, '.', '_' or '-'"
        )
    return Identity(Caller(Tier.AGENT, f"session:{values[0]}"), operator_typed=True)


def identity_resolver(
    operator_group: str, static: StaticTokens | None, test_operator: str | None = None
) -> Callable[[], Awaitable[Identity]]:
    """The per-call identity check every tool runs before it touches the store. A run's
    token is looked up again here, so a call made after its claim ended is refused.

    `test_operator` is the username the test operator's token stands for, None on a board
    that has no such token (ServerSettings.test_operator)."""

    async def resolve() -> Identity:
        token = get_access_token()
        if token is None:
            raise ToolError("not signed in")
        if static is not None:
            name = static.accepts(token.token)
            if name == SESSION:
                return _session_identity()
            if name == NIGHTLY:
                return Identity(Caller(Tier.PROCESS, NIGHTLY_IDENTITY), operator_typed=False)
            if name == RECONCILER:
                return Identity(Caller(Tier.PROCESS, RECONCILER_IDENTITY), operator_typed=False)
            if name == DISPATCHER:
                return Identity(Caller(Tier.PROCESS, DISPATCHER_IDENTITY), operator_typed=False)
            if name == GATEWAY:
                return Identity(Caller(Tier.PROCESS, GATEWAY_IDENTITY), operator_typed=False)
            if name == TEST_OPERATOR:
                if test_operator is None:
                    raise ToolError("this board has no test operator")
                return Identity(
                    Caller(Tier.OPERATOR, f"human:{test_operator}"), operator_typed=True
                )
            run = await static.run_of(token.token)
            if run is not None:
                return Identity(Caller(Tier.AGENT, f"run:{run.run}"), operator_typed=False, run=run)
        claims = token.claims or {}
        groups = claims.get("groups")
        if not isinstance(groups, list) or operator_group not in groups:
            raise ToolError(f"your account is not in the {operator_group!r} group")
        username = claims.get("preferred_username")
        if not isinstance(username, str) or not _ID.fullmatch(username):
            raise ToolError("the sign-in carries no usable username")
        return Identity(Caller(Tier.OPERATOR, f"human:{username}"), operator_typed=True)

    return resolve
