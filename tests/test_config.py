"""Settings from the environment, and the migrate command that reads them."""

from __future__ import annotations

import hashlib
from pathlib import Path

import psycopg
import pytest

from factory_board.__main__ import main
from factory_board.config import (
    DEFAULT_MIGRATIONS_DIR,
    ConfigError,
    OperationsRoom,
    ServerSettings,
    Settings,
)


def test_each_url_is_required_only_when_asked_for() -> None:
    settings = Settings.from_env({})
    with pytest.raises(ConfigError, match="FACTORY_BOARD_DATABASE_URL is not set"):
        settings.serve_url()
    with pytest.raises(ConfigError, match="FACTORY_BOARD_MIGRATE_DATABASE_URL is not set"):
        settings.migrate_url()


def test_the_two_urls_are_separate() -> None:
    settings = Settings.from_env(
        {
            "FACTORY_BOARD_DATABASE_URL": "postgresql://board_app@example/board",
            "FACTORY_BOARD_MIGRATE_DATABASE_URL": "postgresql://board_owner@example/board",
        }
    )
    assert settings.serve_url() == "postgresql://board_app@example/board"
    assert settings.migrate_url() == "postgresql://board_owner@example/board"


def test_migrate_does_not_need_the_serve_url() -> None:
    settings = Settings.from_env(
        {"FACTORY_BOARD_MIGRATE_DATABASE_URL": "postgresql://board_owner@example/board"}
    )
    assert settings.migrate_url() == "postgresql://board_owner@example/board"
    with pytest.raises(ConfigError):
        settings.serve_url()


def test_migrations_dir_defaults_to_the_checkout() -> None:
    settings = Settings.from_env({})
    assert settings.migrations_dir == DEFAULT_MIGRATIONS_DIR
    assert (settings.migrations_dir / "README.md").is_file()


def test_migrations_dir_can_be_set() -> None:
    settings = Settings.from_env({"FACTORY_BOARD_MIGRATIONS_DIR": "/somewhere/else"})
    assert settings.migrations_dir == Path("/somewhere/else")


def test_migrate_command(
    database_url: str,
    conn: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "0001_widgets.sql").write_text("CREATE TABLE widgets (id integer);")
    monkeypatch.setenv("FACTORY_BOARD_MIGRATE_DATABASE_URL", database_url)
    monkeypatch.setenv("FACTORY_BOARD_MIGRATIONS_DIR", str(tmp_path))

    assert main(["migrate"]) == 0
    assert capsys.readouterr().out == "applied 0001_widgets\n"
    assert main(["migrate"]) == 0
    assert capsys.readouterr().out == "nothing to apply\n"
    assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone() == (1,)


def test_migrate_command_reports_a_refusal(
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "0002_widgets.sql").write_text("SELECT 1;")
    monkeypatch.setenv("FACTORY_BOARD_MIGRATE_DATABASE_URL", database_url)
    monkeypatch.setenv("FACTORY_BOARD_MIGRATIONS_DIR", str(tmp_path))

    assert main(["migrate"]) == 1
    assert "gap in the migrations" in capsys.readouterr().err


def test_migrate_command_without_a_database_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The serve URL is no substitute: the migrations need the owner's.
    monkeypatch.setenv("FACTORY_BOARD_DATABASE_URL", "postgresql://board_app@example/board")
    monkeypatch.delenv("FACTORY_BOARD_MIGRATE_DATABASE_URL", raising=False)
    assert main(["migrate"]) == 1
    assert "FACTORY_BOARD_MIGRATE_DATABASE_URL is not set" in capsys.readouterr().err


SERVER_ENV = {
    "FACTORY_BOARD_BASE_URL": "https://board.example.test",
    "FACTORY_BOARD_OIDC_CONFIG_URL": "https://id.example.test/.well-known/openid-configuration",
    "FACTORY_BOARD_OIDC_CLIENT_ID": "factory-board",
    "FACTORY_BOARD_OIDC_CLIENT_SECRET": "s3cret",
    "FACTORY_BOARD_JWT_SIGNING_KEY": "jwt-key",
    "FACTORY_BOARD_STORAGE_KEY": "storage-key",
    "FACTORY_BOARD_ROUTE_HEADER": "X-Board-Route",
    "FACTORY_BOARD_OPERATOR": "olive",
}


def test_the_server_settings_have_their_defaults() -> None:
    settings = ServerSettings.from_env(SERVER_ENV)
    assert settings.operator_group == "factory-operators"
    assert settings.allowed_redirects == ("https://claude.ai/api/mcp/auth_callback",)
    assert settings.session_token_sha256 is None
    assert settings.nightly_token_sha256 is None
    assert settings.reconciler_token_sha256 is None
    assert settings.alertmanager_token_sha256 is None
    # The overview page is off until its session key is set.
    assert settings.session_key is None
    assert (settings.port, settings.metrics_port, settings.hook_port) == (8000, 9090, 9091)


def test_the_session_key_is_read_and_a_short_one_refused() -> None:
    key = "k" * 32
    settings = ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_SESSION_KEY": f" {key} "})
    assert settings.session_key == key
    blank = ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_SESSION_KEY": "  "})
    assert blank.session_key is None
    with pytest.raises(ConfigError, match="FACTORY_BOARD_SESSION_KEY must be at least 32"):
        ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_SESSION_KEY": "k" * 31})


@pytest.mark.parametrize(
    "link",
    [
        # A room ID's link: everything after the `#` is the fragment, its `?` included.
        "https://matrix.to/#/!lobby:example.test?via=example.test",
        "https://matrix.to/#/!lobby:example.test?via=example.test&via=other.example.test",
        "https://chat.example.test",
        "https://chat.example.test:8443/lobby?from=board#latest",
    ],
)
def test_the_lobby_s_link_is_read_with_its_fragment_and_query(link: str) -> None:
    settings = ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_LOBBY_URL": f" {link} "})
    assert settings.lobby_url == link


def test_without_the_lobby_s_link_there_is_none() -> None:
    assert ServerSettings.from_env(SERVER_ENV).lobby_url is None
    blank = ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_LOBBY_URL": "  "})
    assert blank.lobby_url is None


@pytest.mark.parametrize(
    "value",
    [
        "http://matrix.to/#/!lobby:example.test",
        "javascript:alert(1)",
        "javascript:alert(1)//https://matrix.to/",
        "matrix:roomid/lobby:example.test",
        "matrix.to/#/!lobby:example.test",
        "//matrix.to/#/!lobby:example.test",
        "!lobby:example.test",
        "https://",
        "https:///lobby",
        "https://#/!lobby:example.test",
        "https://matrix.to/#/!lobby:example.test and more",
        "https://matrix.to/\nhttps://matrix.to/",
    ],
)
def test_a_lobby_s_link_that_is_not_an_https_url_is_refused(value: str) -> None:
    with pytest.raises(ConfigError, match="FACTORY_BOARD_LOBBY_URL is not an https URL"):
        ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_LOBBY_URL": value})


def test_the_hook_s_port_and_token_are_read() -> None:
    settings = ServerSettings.from_env(
        SERVER_ENV
        | {
            "FACTORY_BOARD_HOOK_PORT": "9191",
            "FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256": f" {'d' * 64} ",
        }
    )
    assert settings.hook_port == 9191
    assert settings.alertmanager_token_sha256 == "d" * 64


def test_the_alert_stage_is_assess_unless_set_to_incident() -> None:
    assert ServerSettings.from_env(SERVER_ENV).alert_stage == "assess"
    blank = ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_ALERT_STAGE": "  "})
    assert blank.alert_stage == "assess"
    for stage in ("assess", "incident"):
        env = SERVER_ENV | {"FACTORY_BOARD_ALERT_STAGE": f" {stage} "}
        assert ServerSettings.from_env(env).alert_stage == stage
    for wrong in ("review", "Incident", "operator"):
        with pytest.raises(ConfigError, match="FACTORY_BOARD_ALERT_STAGE is assess or incident"):
            ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_ALERT_STAGE": wrong})


def test_the_image_s_revision_is_read_and_a_wrong_one_refused() -> None:
    # homelab#4117: the Dockerfile sets it from its build argument, empty when none was given.
    assert ServerSettings.from_env(SERVER_ENV).revision is None
    assert ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_REVISION": ""}).revision is None
    commit = "c" * 40
    env = SERVER_ENV | {"FACTORY_BOARD_REVISION": f" {commit} "}
    assert ServerSettings.from_env(env).revision == commit
    for wrong in ("main", "c" * 12, "C" * 40, "c" * 41):
        with pytest.raises(ConfigError, match="FACTORY_BOARD_REVISION is not a full commit SHA"):
            ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_REVISION": wrong})


@pytest.mark.parametrize("name", sorted(SERVER_ENV))
def test_each_server_setting_is_required(name: str) -> None:
    env = {key: value for key, value in SERVER_ENV.items() if key != name}
    with pytest.raises(ConfigError, match=f"{name} is not set"):
        ServerSettings.from_env(env)
    with pytest.raises(ConfigError, match=f"{name} is not set"):
        ServerSettings.from_env(env | {name: "  "})


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"FACTORY_BOARD_SESSION_TOKEN_SHA256": "A" * 64}, "SESSION_TOKEN_SHA256 must be"),
        ({"FACTORY_BOARD_NIGHTLY_TOKEN_SHA256": "abc"}, "NIGHTLY_TOKEN_SHA256 must be"),
        (
            {
                "FACTORY_BOARD_SESSION_TOKEN_SHA256": "a" * 64,
                "FACTORY_BOARD_NIGHTLY_TOKEN_SHA256": "a" * 64,
            },
            "SESSION_TOKEN_SHA256 and FACTORY_BOARD_NIGHTLY_TOKEN_SHA256 must differ",
        ),
        ({"FACTORY_BOARD_RECONCILER_TOKEN_SHA256": "abc"}, "RECONCILER_TOKEN_SHA256 must be"),
        ({"FACTORY_BOARD_RECONCILER_TOKEN_SHA256": "C" * 64}, "RECONCILER_TOKEN_SHA256 must be"),
        ({"FACTORY_BOARD_RECONCILER_TOKEN_SHA256": "c" * 65}, "RECONCILER_TOKEN_SHA256 must be"),
        (
            {
                "FACTORY_BOARD_SESSION_TOKEN_SHA256": "a" * 64,
                "FACTORY_BOARD_RECONCILER_TOKEN_SHA256": "a" * 64,
            },
            "SESSION_TOKEN_SHA256 and FACTORY_BOARD_RECONCILER_TOKEN_SHA256 must differ",
        ),
        (
            {
                "FACTORY_BOARD_SESSION_TOKEN_SHA256": "a" * 64,
                "FACTORY_BOARD_NIGHTLY_TOKEN_SHA256": "b" * 64,
                "FACTORY_BOARD_RECONCILER_TOKEN_SHA256": "b" * 64,
            },
            "NIGHTLY_TOKEN_SHA256 and FACTORY_BOARD_RECONCILER_TOKEN_SHA256 must differ",
        ),
        ({"FACTORY_BOARD_ROUTE_HEADER": "X Board Route"}, "not a header name"),
        ({"FACTORY_BOARD_ALLOWED_REDIRECTS": " , "}, "names no redirect URI"),
        ({"FACTORY_BOARD_OPERATOR": "human:olive"}, "not a username"),
        ({"FACTORY_BOARD_PORT": "http"}, "FACTORY_BOARD_PORT is not a number"),
        ({"FACTORY_BOARD_HOOK_PORT": "hook"}, "FACTORY_BOARD_HOOK_PORT is not a number"),
        ({"FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256": "D" * 64}, "ALERTMANAGER_TOKEN_SHA256 must"),
        (
            {
                "FACTORY_BOARD_DISPATCHER_TOKEN_SHA256": "d" * 64,
                "FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256": "d" * 64,
            },
            "DISPATCHER_TOKEN_SHA256 and FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256 must differ",
        ),
        # The hook never shares the gateway's port, nor the metrics'.
        ({"FACTORY_BOARD_HOOK_PORT": "8000"}, "must differ"),
        ({"FACTORY_BOARD_HOOK_PORT": "9090"}, "must differ"),
        ({"FACTORY_BOARD_METRICS_PORT": "8000"}, "must differ"),
    ],
)
def test_an_unusable_server_setting_is_refused(extra: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        ServerSettings.from_env(SERVER_ENV | extra)


@pytest.mark.parametrize(
    "name",
    [
        "FACTORY_BOARD_SESSION_TOKEN_SHA256",
        "FACTORY_BOARD_NIGHTLY_TOKEN_SHA256",
        "FACTORY_BOARD_RECONCILER_TOKEN_SHA256",
        "FACTORY_BOARD_DISPATCHER_TOKEN_SHA256",
        "FACTORY_BOARD_GATEWAY_TOKEN_SHA256",
        "FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256",
        "FACTORY_BOARD_TEST_OPERATOR_TOKEN_SHA256",
    ],
)
def test_the_hash_of_an_empty_token_is_refused(name: str) -> None:
    """An empty secret must never become a token that works."""
    empty = hashlib.sha256(b"").hexdigest()
    with pytest.raises(ConfigError, match=f"^{name} is the hash of an empty token$"):
        ServerSettings.from_env(SERVER_ENV | {name: empty})


def test_the_token_hashes_and_redirects_are_read() -> None:
    settings = ServerSettings.from_env(
        SERVER_ENV
        | {
            "FACTORY_BOARD_SESSION_TOKEN_SHA256": "a" * 64,
            "FACTORY_BOARD_NIGHTLY_TOKEN_SHA256": "b" * 64,
            "FACTORY_BOARD_RECONCILER_TOKEN_SHA256": f" {'c' * 64} ",
            "FACTORY_BOARD_OPERATOR_GROUP": "board-people",
            "FACTORY_BOARD_ALLOWED_REDIRECTS": "https://one.example/cb, http://localhost:*",
        }
    )
    assert settings.session_token_sha256 == "a" * 64
    assert settings.nightly_token_sha256 == "b" * 64
    assert settings.reconciler_token_sha256 == "c" * 64
    assert settings.operator_group == "board-people"
    assert settings.allowed_redirects == ("https://one.example/cb", "http://localhost:*")


def test_the_reconciler_token_alone_is_enough_and_blank_is_unset() -> None:
    settings = ServerSettings.from_env(
        SERVER_ENV | {"FACTORY_BOARD_RECONCILER_TOKEN_SHA256": "c" * 64}
    )
    assert settings.reconciler_token_sha256 == "c" * 64
    assert settings.session_token_sha256 is None
    assert settings.nightly_token_sha256 is None
    blank = ServerSettings.from_env(SERVER_ENV | {"FACTORY_BOARD_RECONCILER_TOKEN_SHA256": "  "})
    assert blank.reconciler_token_sha256 is None


MATRIX_TOKEN = "as-token-for-tests"


def matrix_env(token_file: Path) -> dict[str, str]:
    """The three Matrix settings, the token in `token_file`."""
    return {
        "FACTORY_BOARD_MATRIX_URL": "http://synapse.example.test",
        "FACTORY_BOARD_MATRIX_USER_ID": "@factory:example.test",
        "FACTORY_BOARD_MATRIX_TOKEN_FILE": str(token_file),
    }


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "as_token"
    path.write_text(f"  {MATRIX_TOKEN}\n")
    return path


def test_without_the_matrix_settings_there_is_no_matrix_part() -> None:
    settings = ServerSettings.from_env(SERVER_ENV)
    assert settings.matrix is None
    assert settings.matrix_operator() is None
    blank = {name: "  " for name in matrix_env(Path("unused"))}
    assert ServerSettings.from_env(SERVER_ENV | blank).matrix is None


def test_the_matrix_settings_are_read(token_file: Path) -> None:
    env = matrix_env(token_file) | {"FACTORY_BOARD_MATRIX_URL": " http://synapse.example.test/ "}
    settings = ServerSettings.from_env(SERVER_ENV | env)
    assert settings.matrix is not None
    assert settings.matrix.url == "http://synapse.example.test"
    assert settings.matrix.user_id == "@factory:example.test"
    # From the file, without the whitespace around it.
    assert settings.matrix.token() == MATRIX_TOKEN
    assert settings.matrix.server_name == "example.test"
    # The operator's Pocket ID username, on the bot's server: no fourth setting.
    assert settings.matrix_operator() == "@olive:example.test"
    assert MATRIX_TOKEN not in repr(settings)
    # The file is read each time: another token in it is the one in use.
    token_file.write_text("another-token")
    assert settings.matrix.token() == "another-token"


@pytest.mark.parametrize(
    "present",
    [
        ("FACTORY_BOARD_MATRIX_URL",),
        ("FACTORY_BOARD_MATRIX_USER_ID",),
        ("FACTORY_BOARD_MATRIX_TOKEN_FILE",),
        ("FACTORY_BOARD_MATRIX_URL", "FACTORY_BOARD_MATRIX_USER_ID"),
        ("FACTORY_BOARD_MATRIX_URL", "FACTORY_BOARD_MATRIX_TOKEN_FILE"),
        ("FACTORY_BOARD_MATRIX_USER_ID", "FACTORY_BOARD_MATRIX_TOKEN_FILE"),
    ],
)
def test_a_partial_set_of_matrix_settings_is_refused(
    token_file: Path, present: tuple[str, ...]
) -> None:
    full = matrix_env(token_file)
    partial = {name: full[name] for name in present}
    with pytest.raises(ConfigError, match="the Matrix settings are all three or none"):
        ServerSettings.from_env(SERVER_ENV | partial)
    blanked = full | {name: " " for name in full if name not in present}
    with pytest.raises(ConfigError, match="the Matrix settings are all three or none"):
        ServerSettings.from_env(SERVER_ENV | blanked)


@pytest.mark.parametrize(
    "content", [b"", b" \n", b"\xff\xfe\xfa", b"two\nlines", "t\u00f6ken".encode()]
)
def test_a_token_file_without_a_token_refuses_nothing(token_file: Path, content: bytes) -> None:
    token_file.write_bytes(content)
    settings = ServerSettings.from_env(SERVER_ENV | matrix_env(token_file))
    assert settings.matrix is not None
    assert settings.matrix.token() is None


def test_a_token_file_that_is_not_there_yet_refuses_nothing(tmp_path: Path) -> None:
    # A directory is what can't be read as a file.
    settings = ServerSettings.from_env(SERVER_ENV | matrix_env(tmp_path))
    assert settings.matrix is not None
    assert settings.matrix.token() is None
    later = tmp_path / "later"
    settings = ServerSettings.from_env(SERVER_ENV | matrix_env(later))
    assert settings.matrix is not None
    assert settings.matrix.token() is None
    later.write_text(MATRIX_TOKEN)
    assert settings.matrix.token() == MATRIX_TOKEN


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("FACTORY_BOARD_MATRIX_URL", "synapse.example.test", "MATRIX_URL is not an http"),
        ("FACTORY_BOARD_MATRIX_URL", "ftp://synapse.example.test", "MATRIX_URL is not an http"),
        ("FACTORY_BOARD_MATRIX_USER_ID", "factory:example.test", "not a Matrix user ID"),
        ("FACTORY_BOARD_MATRIX_USER_ID", "@factory", "not a Matrix user ID"),
        ("FACTORY_BOARD_MATRIX_USER_ID", "@Factory:example.test", "not a Matrix user ID"),
    ],
)
def test_an_unusable_matrix_setting_is_refused(
    token_file: Path, name: str, value: str, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        ServerSettings.from_env(SERVER_ENV | matrix_env(token_file) | {name: value})


OPERATIONS_ENV = {
    "FACTORY_BOARD_MATRIX_OPERATIONS_ALIAS": "#operations:example.test",
    "FACTORY_BOARD_MATRIX_OPERATIONS_MAKER": "@pilot:example.test",
}


def test_the_operations_room_is_off_until_it_is_set(token_file: Path) -> None:
    env = SERVER_ENV | matrix_env(token_file)
    unset = ServerSettings.from_env(env).matrix
    assert unset is not None and unset.operations is None
    blank = ServerSettings.from_env(env | dict.fromkeys(OPERATIONS_ENV, "  ")).matrix
    assert blank is not None and blank.operations is None
    padded = {name: f" {value} " for name, value in OPERATIONS_ENV.items()}
    named = ServerSettings.from_env(env | padded).matrix
    assert named is not None and named.operations == OperationsRoom(
        alias="#operations:example.test", maker="@pilot:example.test"
    )


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"FACTORY_BOARD_MATRIX_OPERATIONS_MAKER": " "}, "OPERATIONS_MAKER is not set"),
        ({"FACTORY_BOARD_MATRIX_OPERATIONS_ALIAS": " "}, "OPERATIONS_ALIAS is not set"),
        ({"FACTORY_BOARD_MATRIX_OPERATIONS_ALIAS": "!room:example.test"}, "not a Matrix room al"),
        ({"FACTORY_BOARD_MATRIX_OPERATIONS_ALIAS": "#operations"}, "not a Matrix room alias"),
        ({"FACTORY_BOARD_MATRIX_OPERATIONS_MAKER": "pilot"}, "not a Matrix user ID"),
    ],
)
def test_an_unusable_operations_room_is_refused(
    token_file: Path, extra: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        ServerSettings.from_env(SERVER_ENV | matrix_env(token_file) | OPERATIONS_ENV | extra)


def test_the_operations_room_needs_the_matrix_settings() -> None:
    with pytest.raises(ConfigError, match="OPERATIONS_ALIAS is set without the Matrix settings"):
        ServerSettings.from_env(SERVER_ENV | OPERATIONS_ENV)
