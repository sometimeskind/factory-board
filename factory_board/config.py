"""Settings, read from the environment once at start-up."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from factory_board.kinds import ALERT_STAGES, StageKind

# A source checkout keeps migrations/ beside the package. The image installs the package
# into a venv, so its Dockerfile sets FACTORY_BOARD_MIGRATIONS_DIR instead.
DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


class ConfigError(Exception):
    """A setting is missing or unusable."""


SERVE_URL_VAR = "FACTORY_BOARD_DATABASE_URL"
MIGRATE_URL_VAR = "FACTORY_BOARD_MIGRATE_DATABASE_URL"


@dataclass(frozen=True)
class Settings:
    """The two database URLs are for two roles, and a process needs only its own.

    The server connects as board_app, which can do nothing until it takes a tier. The
    migrations connect as the role that owns the tables. Neither URL is read at start-up:
    ask for the one the command needs, and it fails by name if it is missing.
    """

    database_url: str
    migrate_database_url: str
    migrations_dir: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        migrations_dir = env.get("FACTORY_BOARD_MIGRATIONS_DIR", "")
        return cls(
            database_url=env.get(SERVE_URL_VAR, ""),
            migrate_database_url=env.get(MIGRATE_URL_VAR, ""),
            migrations_dir=Path(migrations_dir) if migrations_dir else DEFAULT_MIGRATIONS_DIR,
        )

    def serve_url(self) -> str:
        """The URL the store connects with, as board_app."""
        if not self.database_url:
            raise ConfigError(f"{SERVE_URL_VAR} is not set")
        return self.database_url

    def migrate_url(self) -> str:
        """The URL the migrations run with, as the tables' owner."""
        if not self.migrate_database_url:
            raise ConfigError(f"{MIGRATE_URL_VAR} is not set")
        return self.migrate_database_url


_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_IDENTITY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_HEADER_NAME = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}")

CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
# The overview page's session key signs its cookies: a short one is guessable.
MIN_SESSION_KEY_LENGTH = 32

TEST_OPERATOR_TOKEN_VAR = "FACTORY_BOARD_TEST_OPERATOR_TOKEN_SHA256"
# How the operator of a board that takes a test operator's token is named. The real board's
# operator is a person's username, so that board can't be given such a token by mistake.
TEST_OPERATOR_PREFIX = "test-"

MATRIX_URL_VAR = "FACTORY_BOARD_MATRIX_URL"
MATRIX_USER_ID_VAR = "FACTORY_BOARD_MATRIX_USER_ID"
MATRIX_TOKEN_FILE_VAR = "FACTORY_BOARD_MATRIX_TOKEN_FILE"
MATRIX_VARS = (MATRIX_URL_VAR, MATRIX_USER_ID_VAR, MATRIX_TOKEN_FILE_VAR)
# What can go into a request's header as it is.
_TOKEN = re.compile(r"[!-~]+")
# A Matrix user ID: `@<localpart>:<server name>`. The server name may carry a port.
_MATRIX_USER_ID = re.compile(r"@(?P<localpart>[a-z0-9._=/+-]+):(?P<server>[A-Za-z0-9.:\[\]-]+)")
_HTTP_URL = re.compile(r"https?://[^\s/?#]+(/[^\s?#]*)?")

LOBBY_URL_VAR = "FACTORY_BOARD_LOBBY_URL"
# A link a browser follows, with its query and fragment: a `matrix.to` link has both.
_HTTPS_LINK = re.compile(r"https://[^\s/?#]+([/?#]\S*)?")

OPERATIONS_ALIAS_VAR = "FACTORY_BOARD_MATRIX_OPERATIONS_ALIAS"
OPERATIONS_MAKER_VAR = "FACTORY_BOARD_MATRIX_OPERATIONS_MAKER"
# A room alias: `#<name>:<server name>`, as for a user ID.
_MATRIX_ALIAS = re.compile(r"#[^\s:]+:[A-Za-z0-9.:\[\]-]+")


@dataclass(frozen=True)
class OperationsRoom:
    """The one room the board posts incidents to (homelab#4822), which it never makes: the
    room's alias, and the Matrix ID of the bot that must have made it. A room another account
    made under the alias is not it."""

    alias: str
    maker: str

    def __post_init__(self) -> None:
        if not _MATRIX_ALIAS.fullmatch(self.alias):
            raise ConfigError(f"{OPERATIONS_ALIAS_VAR} is not a Matrix room alias")
        if not _MATRIX_USER_ID.fullmatch(self.maker):
            raise ConfigError(f"{OPERATIONS_MAKER_VAR} is not a Matrix user ID")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> OperationsRoom | None:
        """Both settings, or None when neither is set. One alone is refused."""
        alias = env.get(OPERATIONS_ALIAS_VAR, "").strip()
        maker = env.get(OPERATIONS_MAKER_VAR, "").strip()
        if not alias and not maker:
            return None
        if not alias or not maker:
            missing = OPERATIONS_MAKER_VAR if alias else OPERATIONS_ALIAS_VAR
            raise ConfigError(
                f"{missing} is not set: the Operations room's alias and maker are both set or none"
            )
        return cls(alias, maker)


@dataclass(frozen=True)
class MatrixSettings:
    """How the board reaches Synapse as its bot (factory_board/matrix.py).

    The token is the bot's application-service token: every request sends it as the bearer
    with `user_id` set to `user_id`, and there is no login. It is read from its file for each
    request, so a file that is missing or empty at start-up stops nothing but the requests, and
    one that is written or changed later is picked up.
    """

    url: str
    user_id: str
    token_file: Path
    # Where incidents are posted. None while its two settings are unset: each alert group then
    # has a room of its own.
    operations: OperationsRoom | None = None

    def __post_init__(self) -> None:
        if not _HTTP_URL.fullmatch(self.url):
            raise ConfigError(f"{MATRIX_URL_VAR} is not an http(s) URL")
        if not _MATRIX_USER_ID.fullmatch(self.user_id):
            raise ConfigError(f"{MATRIX_USER_ID_VAR} is not a Matrix user ID")

    def token(self) -> str | None:
        """The token the file holds now, or None while it holds none that can be sent: it is
        missing, unreadable or empty, or its content is not one printable ASCII word."""
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        return token if _TOKEN.fullmatch(token) else None

    @property
    def server_name(self) -> str:
        """The bot's server, the part of its user ID after the first colon."""
        return self.user_id.partition(":")[2]

    def user_on_server(self, localpart: str) -> str:
        """The Matrix ID of `localpart` on the bot's server."""
        return f"@{localpart}:{self.server_name}"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> MatrixSettings | None:
        """All three settings, with the Operations room's when those are set too, or None when
        none is set. A partial set is refused."""
        values = {name: env.get(name, "").strip() for name in MATRIX_VARS}
        missing = [name for name, value in values.items() if not value]
        operations = OperationsRoom.from_env(env)
        if len(missing) == len(MATRIX_VARS):
            if operations is not None:
                raise ConfigError(f"{OPERATIONS_ALIAS_VAR} is set without the Matrix settings")
            return None
        if missing:
            raise ConfigError(
                f"{', '.join(missing)} not set: the Matrix settings are all three or none"
            )
        return cls(
            url=values[MATRIX_URL_VAR].rstrip("/"),
            user_id=values[MATRIX_USER_ID_VAR],
            token_file=Path(values[MATRIX_TOKEN_FILE_VAR]),
            operations=operations,
        )


@dataclass(frozen=True)
class ServerSettings:
    """What the server needs to know who is calling. All of it is required to serve.

    The operator signs in through Pocket ID and must be in `operator_group`. The static
    tokens are configured as SHA-256 hashes only, and are accepted only on a request whose
    `route_header` says `private`: the private HTTPRoute sets that header, overwriting
    whatever the client sent, and the public one sets `public`. Alertmanager's token is
    configured the same way and accepted on the hook's own port only, which no route serves.
    """

    base_url: str
    oidc_config_url: str
    oidc_client_id: str
    oidc_client_secret: str
    jwt_signing_key: str
    storage_key: str
    operator_group: str
    allowed_redirects: tuple[str, ...]
    route_header: str
    # The operator's Pocket ID username: a new item for the operator is held by
    # `human:<operator>`, whoever wrote it.
    operator: str
    # Interactive sessions on pilot share one token; the nightly, the reconciler and the
    # dispatcher have one each.
    session_token_sha256: str | None = None
    nightly_token_sha256: str | None = None
    reconciler_token_sha256: str | None = None
    dispatcher_token_sha256: str | None = None
    # The tool gateway's (homelab#3241): it takes the runs the operator asked for.
    gateway_token_sha256: str | None = None
    # The operator tier without a sign-in, for a script that plays the operator on a second
    # board (homelab#3107). Only on a board whose operator is named `test-…`.
    test_operator_token_sha256: str | None = None
    # Alertmanager's, on the hook's port only (factory_board/hook.py). Unset, the hook
    # refuses every request.
    alertmanager_token_sha256: str | None = None
    # The HMAC key of the overview page's cookies (factory_board/web.py). Unset, the page is
    # off: every page path is 404.
    session_key: str | None = None
    # The link to the lobby, the Matrix room where a line makes an issue's working room
    # (homelab#4763). The overview page shows it with a decision that has a ticket. Unset, the
    # page has no such link.
    lobby_url: str | None = None
    # "" binds every address of both families (uvicorn makes "::" IPv6-only).
    host: str = ""
    port: int = 8000
    metrics_port: int = 9090
    # The Alertmanager hook's own port, never the gateway's.
    hook_port: int = 9091
    # The stage an alert-born item goes to: `assess`, or `incident` once that stage runs
    # (homelab#3696). The default changes nothing the hook did before.
    alert_stage: str = StageKind.ASSESS.value
    # How the board acts as its Matrix bot (homelab#4066). None while the three
    # FACTORY_BOARD_MATRIX_* settings are unset: the board then has no Matrix client.
    matrix: MatrixSettings | None = None
    # The commit the image was built from, which result_schemas reports (homelab#4117): the
    # Dockerfile sets it from its build argument. None when the build named none.
    revision: str | None = None

    def __post_init__(self) -> None:
        if not _IDENTITY_NAME.fullmatch(self.operator):
            raise ConfigError("FACTORY_BOARD_OPERATOR is not a username")
        if self.revision is not None and not _COMMIT.fullmatch(self.revision):
            raise ConfigError("FACTORY_BOARD_REVISION is not a full commit SHA")
        if self.alert_stage not in ALERT_STAGES:
            raise ConfigError(
                f"FACTORY_BOARD_ALERT_STAGE is {' or '.join(ALERT_STAGES)}, not {self.alert_stage}"
            )
        hashes = (
            ("FACTORY_BOARD_SESSION_TOKEN_SHA256", self.session_token_sha256),
            ("FACTORY_BOARD_NIGHTLY_TOKEN_SHA256", self.nightly_token_sha256),
            ("FACTORY_BOARD_RECONCILER_TOKEN_SHA256", self.reconciler_token_sha256),
            ("FACTORY_BOARD_DISPATCHER_TOKEN_SHA256", self.dispatcher_token_sha256),
            ("FACTORY_BOARD_GATEWAY_TOKEN_SHA256", self.gateway_token_sha256),
            ("FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256", self.alertmanager_token_sha256),
            (TEST_OPERATOR_TOKEN_VAR, self.test_operator_token_sha256),
        )
        seen: dict[str, str] = {}
        for name, value in hashes:
            if value is None:
                continue
            if not _SHA256_HEX.fullmatch(value):
                raise ConfigError(f"{name} must be 64 lower-case hex characters")
            # An empty secret must never become a token that works.
            if value == _EMPTY_SHA256:
                raise ConfigError(f"{name} is the hash of an empty token")
            # One token for two identities would give each the other's tools.
            if value in seen:
                raise ConfigError(f"{seen[value]} and {name} must differ")
            seen[value] = name
        if self.test_operator_token_sha256 is not None and not self.operator.startswith(
            TEST_OPERATOR_PREFIX
        ):
            raise ConfigError(
                f"{TEST_OPERATOR_TOKEN_VAR} is for a test board only: FACTORY_BOARD_OPERATOR "
                f"does not begin with {TEST_OPERATOR_PREFIX}"
            )
        if self.session_key is not None and len(self.session_key) < MIN_SESSION_KEY_LENGTH:
            raise ConfigError(
                f"FACTORY_BOARD_SESSION_KEY must be at least {MIN_SESSION_KEY_LENGTH} characters"
            )
        if self.lobby_url is not None and not _HTTPS_LINK.fullmatch(self.lobby_url):
            raise ConfigError(f"{LOBBY_URL_VAR} is not an https URL")
        if not _HEADER_NAME.fullmatch(self.route_header):
            raise ConfigError("FACTORY_BOARD_ROUTE_HEADER is not a header name")
        if not self.allowed_redirects:
            raise ConfigError("FACTORY_BOARD_ALLOWED_REDIRECTS names no redirect URI")
        if len({self.port, self.metrics_port, self.hook_port}) != 3:
            raise ConfigError(
                "FACTORY_BOARD_PORT, FACTORY_BOARD_METRICS_PORT and FACTORY_BOARD_HOOK_PORT "
                "must differ"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ServerSettings:
        env = os.environ if env is None else env

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ConfigError(f"{name} is not set")
            return value

        def optional(name: str) -> str | None:
            return env.get(name, "").strip() or None

        def port(name: str, default: int) -> int:
            try:
                return int(env.get(name, "").strip() or default)
            except ValueError:
                raise ConfigError(f"{name} is not a number") from None

        redirects = env.get("FACTORY_BOARD_ALLOWED_REDIRECTS", CLAUDE_REDIRECT)
        return cls(
            base_url=required("FACTORY_BOARD_BASE_URL"),
            oidc_config_url=required("FACTORY_BOARD_OIDC_CONFIG_URL"),
            oidc_client_id=required("FACTORY_BOARD_OIDC_CLIENT_ID"),
            oidc_client_secret=required("FACTORY_BOARD_OIDC_CLIENT_SECRET"),
            jwt_signing_key=required("FACTORY_BOARD_JWT_SIGNING_KEY"),
            storage_key=required("FACTORY_BOARD_STORAGE_KEY"),
            operator_group=env.get("FACTORY_BOARD_OPERATOR_GROUP", "").strip()
            or "factory-operators",
            allowed_redirects=tuple(uri.strip() for uri in redirects.split(",") if uri.strip()),
            route_header=required("FACTORY_BOARD_ROUTE_HEADER"),
            operator=required("FACTORY_BOARD_OPERATOR"),
            port=port("FACTORY_BOARD_PORT", 8000),
            metrics_port=port("FACTORY_BOARD_METRICS_PORT", 9090),
            hook_port=port("FACTORY_BOARD_HOOK_PORT", 9091),
            session_token_sha256=optional("FACTORY_BOARD_SESSION_TOKEN_SHA256"),
            nightly_token_sha256=optional("FACTORY_BOARD_NIGHTLY_TOKEN_SHA256"),
            reconciler_token_sha256=optional("FACTORY_BOARD_RECONCILER_TOKEN_SHA256"),
            dispatcher_token_sha256=optional("FACTORY_BOARD_DISPATCHER_TOKEN_SHA256"),
            gateway_token_sha256=optional("FACTORY_BOARD_GATEWAY_TOKEN_SHA256"),
            alertmanager_token_sha256=optional("FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256"),
            test_operator_token_sha256=optional(TEST_OPERATOR_TOKEN_VAR),
            session_key=optional("FACTORY_BOARD_SESSION_KEY"),
            lobby_url=optional(LOBBY_URL_VAR),
            alert_stage=optional("FACTORY_BOARD_ALERT_STAGE") or StageKind.ASSESS.value,
            matrix=MatrixSettings.from_env(env),
            revision=optional("FACTORY_BOARD_REVISION"),
        )

    @property
    def test_operator(self) -> str | None:
        """The username the test operator's token stands for: this board's operator. None
        without that token."""
        return self.operator if self.test_operator_token_sha256 is not None else None

    def matrix_operator(self) -> str | None:
        """The operator's Matrix ID, which the bot invites: Synapse takes a user's localpart
        from the Pocket ID username, so it is the operator's on the bot's server. None
        without the Matrix settings."""
        if self.matrix is None:
            return None
        return self.matrix.user_on_server(self.operator)
