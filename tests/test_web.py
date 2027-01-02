"""The overview pages' browser sign-in, against a stub Pocket ID over HTTP: the code flow
with PKCE, the ID token's check, the session cookie, and the page paths' gate. And what the
pages show a signed-in member, from a seeded store.

Every key, token, name, repo, item and URL here is invented.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import re
import threading
import time
import tomllib
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlencode

import httpx
import jwt
import psycopg
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastmcp import FastMCP
from helpers import (
    DISPATCHER,
    OPERATOR,
    RECONCILER,
    REPO,
    RUN,
    SESSION,
    SHA_A,
    issue,
    keyed,
    manual,
    pr,
    stage,
)
from key_value.aio.stores.memory import MemoryStore
from test_incident_fold import HOLDER, held_page

from factory_board import overview
from factory_board.auth import build_auth
from factory_board.config import ServerSettings
from factory_board.overview import (
    REPLAY,
    STREAM_COLOURS,
    Factory,
    Floor,
    Overview,
    Replay,
    Waiting,
)
from factory_board.server import Verbs
from factory_board.store import (
    Caller,
    IssueSnapshot,
    Item,
    NewItem,
    NewRunRecord,
    NewSnapshotIssue,
    Resolution,
    SnapshotOrderLine,
    Store,
    Subject,
    Tier,
)
from factory_board.web import (
    CALLBACK,
    DECIDE,
    FACTORY,
    FLOOR,
    ISSUES,
    LOGIN,
    LOGIN_COOKIE,
    PAGE,
    PAGES,
    PATHS,
    REVIEW,
    SCRIPT,
    SESSION_COOKIE,
    SESSION_SECONDS,
    STREAMS,
    STYLESHEET,
    Reader,
    Signer,
    add_pages,
    render_page,
)

BASE = "https://board.example.test"
ROUTE_HEADER = "X-Board-Route"
PRIVATE = {ROUTE_HEADER: "private"}
GROUP = "factory-operators"
CLIENT_ID = "factory-board"
CLIENT_SECRET = "s3cret"
SESSION_KEY = "session-key-for-tests-0123456789abcdef"
KID = "stub-key-1"
CODE = "code-from-the-stub"
NOW = 1_900_000_000
# Off the private route: none of these is exactly one `private`.
NOT_PRIVATE: list[list[tuple[str, str]]] = [
    [],
    [(ROUTE_HEADER, "public")],
    [(ROUTE_HEADER, "Private")],
    [(ROUTE_HEADER, "private ")],
    [(ROUTE_HEADER, "private,private")],
    [(ROUTE_HEADER, "private"), (ROUTE_HEADER, "private")],
    [(ROUTE_HEADER, "public"), (ROUTE_HEADER, "private")],
    [("X-Other-Route", "private")],
]

# Made once: an RSA key takes a while to generate.
PUBLISHED_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
# An allowed asymmetric algorithm's key, of another type than the published one.
EC_KEY = ec.generate_private_key(ec.SECP256R1())
# The published key's public text, as anyone can read it from the key set.
PUBLISHED_PEM = PUBLISHED_KEY.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64_int(value: int) -> str:
    return b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def s256(verifier: str) -> str:
    return b64(hashlib.sha256(verifier.encode()).digest())


# --- Forged ID tokens -------------------------------------------------------------------
# Each takes the claims the stub would sign and returns a token the board must refuse.


def compact(
    header: dict[str, Any], payload: dict[str, Any], signature: Callable[[bytes], bytes]
) -> str:
    """A JWS in compact form, put together by hand: PyJWT's encoder refuses some of these."""
    signing_input = ".".join(b64(json.dumps(part).encode()) for part in (header, payload))
    return f"{signing_input}.{b64(signature(signing_input.encode()))}"


def hs256_keyed_with_the_public_key(payload: dict[str, Any]) -> str:
    """Algorithm confusion: an HMAC whose secret is the published public key's text."""
    header: dict[str, Any] = {"alg": "HS256", "typ": "JWT", "kid": KID}
    return compact(
        header, payload, lambda data: hmac.new(PUBLISHED_PEM, data, hashlib.sha256).digest()
    )


def unsigned(payload: dict[str, Any]) -> str:
    """Header alg `none`, and no signature."""
    header: dict[str, Any] = {"alg": "none", "typ": "JWT", "kid": KID}
    return compact(header, payload, lambda _: b"")


def es256_naming_the_rsa_key(payload: dict[str, Any]) -> str:
    """An allowed algorithm (ES256), signed with an EC key, whose kid names the published
    RSA key."""
    return jwt.encode(payload, EC_KEY, algorithm="ES256", headers={"kid": KID})


def with_junk_in(segment: int) -> Callable[[dict[str, Any]], str]:
    """A token signed with the published key whose `segment` (0 the header, 1 the payload, 2
    the signature) then carries characters outside the Base64URL alphabet."""

    def forge(payload: dict[str, Any]) -> str:
        token = jwt.encode(payload, PUBLISHED_KEY, algorithm="RS256", headers={"kid": KID})
        parts = token.split(".")
        parts[segment] = f"{parts[segment][:8]}!!!!{parts[segment][8:]}"
        return ".".join(parts)

    return forge


@dataclass
class PocketId:
    """A stub Pocket ID: discovery, a key set of one RSA key, and a token endpoint that
    takes `CODE` with the client's secret and the verifier of `challenge`, and answers with
    an ID token of `claims` over the defaults (a claim set to None is left out)."""

    url: str = ""
    claims: dict[str, Any] = field(default_factory=dict[str, Any])
    challenge: str = ""
    # The key the ID token is signed with, when it is not the published one.
    signing_key: rsa.RSAPrivateKey | None = None
    # Builds the ID token from its claims, in place of signing them with a key.
    forge: Callable[[dict[str, Any]], str] | None = None
    token_requests: list[dict[str, list[str]]] = field(default_factory=list[dict[str, list[str]]])
    discovery_reads: int = 0

    def documents(self) -> dict[str, dict[str, Any]]:
        numbers = PUBLISHED_KEY.public_key().public_numbers()
        jwk = {
            "kty": "RSA",
            "kid": KID,
            "use": "sig",
            "alg": "RS256",
            "n": b64_int(numbers.n),
            "e": b64_int(numbers.e),
        }
        return {
            "/.well-known/openid-configuration": {
                "issuer": self.url,
                "authorization_endpoint": f"{self.url}/authorize",
                "token_endpoint": f"{self.url}/api/oidc/token",
                "jwks_uri": f"{self.url}/.well-known/jwks.json",
                "response_types_supported": ["code"],
                "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
            },
            "/.well-known/jwks.json": {"keys": [jwk]},
        }

    def id_token(self) -> str:
        now = int(time.time())
        defaults: dict[str, Any] = {
            "iss": self.url,
            "aud": CLIENT_ID,
            "sub": "user-1",
            "iat": now,
            "exp": now + 300,
            "preferred_username": "olive",
            "groups": [GROUP, "other"],
        }
        claims = defaults | self.claims
        payload = {name: value for name, value in claims.items() if value is not None}
        if self.forge is not None:
            return self.forge(payload)
        key = self.signing_key or PUBLISHED_KEY
        return jwt.encode(payload, key, algorithm="RS256", headers={"kid": KID})

    def token(self, form: dict[str, list[str]], authorization: str | None) -> tuple[int, Any]:
        self.token_requests.append(form)
        basic = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        if authorization != basic:
            return 401, {"error": "invalid_client"}
        verifier = form.get("code_verifier", [""])[0]
        if (
            form.get("grant_type") != ["authorization_code"]
            or form.get("code") != [CODE]
            or form.get("redirect_uri") != [f"{BASE}{CALLBACK}"]
            or s256(verifier) != self.challenge
        ):
            return 400, {"error": "invalid_grant"}
        return 200, {"access_token": "at", "token_type": "Bearer", "id_token": self.id_token()}


@pytest.fixture
def pocket_id() -> Iterator[PocketId]:
    stub = PocketId()

    class Handler(http.server.BaseHTTPRequestHandler):
        def answer(self, status: int, body: Any) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            documents = stub.documents()
            if self.path == "/.well-known/openid-configuration":
                stub.discovery_reads += 1
            if self.path in documents:
                self.answer(200, documents[self.path])
            else:
                self.answer(404, {})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            form = parse_qs(self.rfile.read(length).decode())
            if self.path != "/api/oidc/token":
                self.answer(404, {})
                return
            self.answer(*stub.token(form, self.headers.get("Authorization")))

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    stub.url = f"http://127.0.0.1:{server.server_port}"
    # shutdown() waits for the next poll, which is half a second apart by default.
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield stub
    server.shutdown()


@pytest.fixture
def settings(pocket_id: PocketId) -> ServerSettings:
    return ServerSettings(
        base_url=BASE,
        oidc_config_url=f"{pocket_id.url}/.well-known/openid-configuration",
        oidc_client_id=CLIENT_ID,
        oidc_client_secret=CLIENT_SECRET,
        jwt_signing_key="jwt-key",
        storage_key=Fernet.generate_key().decode(),
        operator_group=GROUP,
        allowed_redirects=("https://claude.ai/api/mcp/auth_callback",),
        route_header=ROUTE_HEADER,
        operator="olive",
        session_key=SESSION_KEY,
    )


class Clock:
    """The time the page signs and checks its cookies at."""

    def __init__(self) -> None:
        self.now: float = NOW

    def __call__(self) -> float:
        return self.now


def nothing(now: datetime) -> Overview:
    """The pages' data on an empty board."""
    factory = Factory(
        pause=None,
        seats=(),
        tick=None,
        ready=(),
        waiting=Waiting(open=0, now=0, oldest=None, urgent=0, deferred=0, waiting=0),
        counted_since=None,
        periods=(),
    )
    return Overview(
        read_at=now,
        groups=(),
        streams=(),
        lines=(),
        queue=(),
        resting=(),
        grants=(),
        issues=IssueSnapshot((), ()),
        factory=factory,
        floor=Floor(line=(), beside=(), tray=(), replay=Replay(now - REPLAY, now, ()), marks=()),
    )


async def read_nothing(caller: Caller, now: datetime) -> Overview:
    return nothing(now)


# Verbs with no store behind them: one that is called fails.
NO_VERBS = Verbs(cast(Store, None), gateway=False)


@asynccontextmanager
async def served(
    settings: ServerSettings,
    clock: Callable[[], float] = time.time,
    *,
    proxy: bool = False,
    read: Reader = read_nothing,
    verbs: Verbs = NO_VERBS,
) -> AsyncGenerator[httpx.AsyncClient]:
    """The pages on a FastMCP app, over ASGI; with `proxy`, beside the real login proxy."""
    if proxy:
        auth, _ = build_auth(settings, MemoryStore())
        mcp = FastMCP("test", auth=auth)
    else:
        mcp = FastMCP("test")
    add_pages(mcp, settings, read, verbs, clock)
    asgi = mcp.http_app()
    async with (
        asgi.router.lifespan_context(asgi),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url=BASE) as client,
    ):
        yield client


async def get(
    client: httpx.AsyncClient,
    path: str,
    headers: dict[str, str] | list[tuple[str, str]],
    cookies: dict[str, str] | None = None,
) -> httpx.Response:
    """One request with exactly these headers and cookies: nothing from the client's jar."""
    client.cookies.clear()
    sent = list(headers.items()) if isinstance(headers, dict) else list(headers)
    if cookies:
        sent.append(("Cookie", "; ".join(f"{name}={value}" for name, value in cookies.items())))
    return await client.get(path, headers=sent)


def set_cookies(response: httpx.Response) -> dict[str, str]:
    """Each Set-Cookie header by the cookie's name."""
    return {header.split("=", 1)[0]: header for header in response.headers.get_list("set-cookie")}


def value_of(header: str) -> str:
    return header.split(";", 1)[0].split("=", 1)[1]


def attributes(header: str) -> dict[str, str]:
    """A Set-Cookie header's attributes, by lower-cased name; a flag's value is ""."""
    found: dict[str, str] = {}
    for part in header.split(";")[1:]:
        name, _, value = part.strip().partition("=")
        found[name.lower()] = value
    return found


def assert_secured(response: httpx.Response, scripts: str = "'none'") -> None:
    """The whole policy: no script, no style but the board's own, nothing from another host.
    Floor's own has `'self'` for `scripts`, the board's: still no inline one, which would need
    `'unsafe-inline'`, a nonce or a hash."""
    policy = response.headers["content-security-policy"]
    directives = {part.split()[0]: part.split()[1:] for part in policy.split(";")}
    assert directives == {
        "default-src": ["'none'"],
        "script-src": [scripts],
        "style-src": ["'self'"],
        "base-uri": ["'none'"],
        "form-action": ["'self'"],
        "frame-ancestors": ["'none'"],
    }


@dataclass(frozen=True)
class Started:
    """A sign-in as the browser holds it after the redirect to Pocket ID."""

    params: dict[str, str]
    login: str


async def start(client: httpx.AsyncClient, path: str = LOGIN) -> Started:
    response = await get(client, path, PRIVATE)
    assert response.status_code == 302, response.text
    assert_secured(response)
    params = dict(httpx.URL(response.headers["location"]).params)
    return Started(params, value_of(set_cookies(response)[LOGIN_COOKIE]))


async def come_back(
    client: httpx.AsyncClient, started: Started, **query: str | None
) -> httpx.Response:
    """Pocket ID's redirect to the callback, with the pre-login cookie."""
    sent = {"code": CODE, "state": started.params["state"]} | query
    kept = {name: value for name, value in sent.items() if value is not None}
    return await get(
        client, f"{CALLBACK}?{urlencode(kept)}", PRIVATE, {LOGIN_COOKIE: started.login}
    )


async def sign_in(client: httpx.AsyncClient, pocket_id: PocketId) -> httpx.Response:
    """A whole sign-in; the callback's response."""
    started = await start(client)
    pocket_id.challenge = started.params["code_challenge"]
    pocket_id.claims = {"nonce": started.params["nonce"]} | pocket_id.claims
    return await come_back(client, started)


def session_of(response: httpx.Response) -> str:
    return value_of(set_cookies(response)[SESSION_COOKIE])


# --- Login ------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [*PAGES, LOGIN])
async def test_a_signed_out_request_goes_to_pocket_id_with_state_nonce_and_pkce(
    settings: ServerSettings, pocket_id: PocketId, path: str
) -> None:
    async with served(settings, Clock()) as client:
        response = await get(client, path, PRIVATE)
        again = await start(client, path)
    assert response.status_code == 302
    assert_secured(response)
    location = response.headers["location"]
    assert location.split("?", 1)[0] == f"{pocket_id.url}/authorize"
    params = dict(httpx.URL(location).params)
    assert params["response_type"] == "code"
    assert params["client_id"] == CLIENT_ID
    assert params["redirect_uri"] == f"{BASE}{CALLBACK}"
    assert params["scope"] == "openid profile groups"
    assert params["code_challenge_method"] == "S256"
    # A SHA-256, base64url without padding.
    assert len(params["code_challenge"]) == 43
    for fresh in ("state", "nonce", "code_challenge"):
        assert len(params[fresh]) >= 32
        assert params[fresh] != again.params[fresh], fresh

    # The three are bound to a short-lived pre-login cookie, which holds the verifier.
    cookie = set_cookies(response)[LOGIN_COOKIE]
    flags = attributes(cookie)
    assert flags["max-age"] == "600"
    assert flags["path"] == "/board"
    assert {"secure", "httponly"} <= flags.keys()
    assert flags["samesite"] == "Lax"
    login = Signer(SESSION_KEY).open("login", value_of(cookie), NOW)
    assert login is not None
    assert login["state"] == params["state"]
    assert login["nonce"] == params["nonce"]
    assert s256(login["verifier"]) == params["code_challenge"]
    assert login["exp"] == NOW + 600


# --- The callback -----------------------------------------------------------------------


async def test_a_good_sign_in_sets_the_session_cookie_and_shows_the_page(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    async with served(settings, Clock()) as client:
        response = await sign_in(client, pocket_id)
        assert response.status_code == 303, response.text
        assert response.headers["location"] == PAGE
        assert_secured(response)
        page = await get(client, PAGE, PRIVATE, {SESSION_COOKIE: session_of(response)})

    # The code went to Pocket ID once, with the verifier the challenge was made from.
    assert len(pocket_id.token_requests) == 1
    cookies = set_cookies(response)
    flags = attributes(cookies[SESSION_COOKIE])
    assert {"secure", "httponly"} <= flags.keys()
    assert flags["samesite"] == "Lax"
    assert flags["path"] == "/board"
    assert flags["max-age"] == str(8 * 60 * 60)
    session = Signer(SESSION_KEY).open("session", session_of(response), NOW)
    assert session == {"username": "olive", "exp": NOW + SESSION_SECONDS}
    # The pre-login cookie is spent.
    assert attributes(cookies[LOGIN_COOKIE])["max-age"] == "0"

    assert page.status_code == 200, page.text
    assert_secured(page)
    assert page.headers["content-type"].startswith("text/html")
    assert "olive" in page.text
    assert "<script" not in page.text


@pytest.mark.parametrize(
    "case",
    ["missing state", "wrong state", "no login cookie", "another sign-in's cookie", "tampered"],
)
async def test_a_callback_whose_state_does_not_match_is_refused(
    settings: ServerSettings, pocket_id: PocketId, case: str
) -> None:
    async with served(settings, Clock()) as client:
        started = await start(client)
        other = await start(client)
        pocket_id.challenge = started.params["code_challenge"]
        pocket_id.claims = {"nonce": started.params["nonce"]}
        if case == "missing state":
            response = await come_back(client, started, state=None)
        elif case == "wrong state":
            response = await come_back(client, started, state=other.params["state"])
        elif case == "no login cookie":
            response = await get(
                client, f"{CALLBACK}?code={CODE}&state={started.params['state']}", PRIVATE
            )
        elif case == "another sign-in's cookie":
            response = await come_back(client, Started(started.params, other.login))
        else:
            payload, mac = started.login.split(".")
            first = "B" if payload[0] == "A" else "A"
            forged = Started(started.params, f"{first}{payload[1:]}.{mac}")
            response = await come_back(client, forged)
    assert response.status_code == 400, response.text
    assert_secured(response)
    assert SESSION_COOKIE not in set_cookies(response)
    # Refused before the code goes anywhere.
    assert pocket_id.token_requests == []


async def test_a_pre_login_cookie_older_than_ten_minutes_is_refused(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    clock = Clock()
    async with served(settings, clock) as client:
        started = await start(client)
        pocket_id.challenge = started.params["code_challenge"]
        pocket_id.claims = {"nonce": started.params["nonce"]}
        clock.now = NOW + 600
        response = await come_back(client, started)
    assert response.status_code == 400
    assert pocket_id.token_requests == []


@pytest.mark.parametrize(
    "groups",
    [None, [], ["factory-operators-2"], ["other"], "factory-operators"],
)
async def test_a_user_outside_the_operator_group_gets_403_and_no_cookie(
    settings: ServerSettings, pocket_id: PocketId, groups: Any
) -> None:
    pocket_id.claims = {"groups": groups}
    async with served(settings, Clock()) as client:
        response = await sign_in(client, pocket_id)
    assert response.status_code == 403, response.text
    assert_secured(response)
    assert SESSION_COOKIE not in set_cookies(response)
    assert "location" not in response.headers
    assert "olive" not in response.text


@pytest.mark.parametrize("username", [None, "", "olive oyl", "human:olive", 7])
async def test_a_sign_in_without_a_usable_username_gets_403_and_no_cookie(
    settings: ServerSettings, pocket_id: PocketId, username: Any
) -> None:
    pocket_id.claims = {"preferred_username": username}
    async with served(settings, Clock()) as client:
        response = await sign_in(client, pocket_id)
    assert response.status_code == 403, response.text
    assert SESSION_COOKIE not in set_cookies(response)


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "not-this-sign-in-s"},
        {"aud": "another-client"},
        {"aud": [CLIENT_ID, "another-client"]},
        {"iss": "https://elsewhere.example.test"},
        {"exp": 1_000_000_000, "iat": 999_999_000},
        {"exp": None},
        {"sub": None},
    ],
)
async def test_an_id_token_that_fails_its_check_is_refused(
    settings: ServerSettings, pocket_id: PocketId, claims: dict[str, Any]
) -> None:
    pocket_id.claims = claims
    async with served(settings, Clock()) as client:
        response = await sign_in(client, pocket_id)
    assert response.status_code == 401, response.text
    assert_secured(response)
    assert SESSION_COOKIE not in set_cookies(response)


async def test_an_id_token_signed_with_an_unpublished_key_is_refused(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    pocket_id.signing_key = OTHER_KEY
    async with served(settings, Clock()) as client:
        response = await sign_in(client, pocket_id)
    assert response.status_code == 401, response.text
    assert SESSION_COOKIE not in set_cookies(response)


@pytest.mark.parametrize(
    "forge",
    [
        pytest.param(hs256_keyed_with_the_public_key, id="hs256-keyed-with-the-public-key"),
        pytest.param(unsigned, id="alg-none"),
        pytest.param(es256_naming_the_rsa_key, id="es256-naming-the-rsa-key"),
        pytest.param(with_junk_in(0), id="junk-in-the-header"),
        pytest.param(with_junk_in(1), id="junk-in-the-payload"),
        pytest.param(with_junk_in(2), id="junk-in-the-signature"),
    ],
)
async def test_a_forged_or_malformed_id_token_is_refused(
    settings: ServerSettings, pocket_id: PocketId, forge: Callable[[dict[str, Any]], str]
) -> None:
    pocket_id.forge = forge
    async with served(settings, Clock()) as client:
        response = await sign_in(client, pocket_id)
    # The code was exchanged: it is the ID token's check that refuses the sign-in.
    assert len(pocket_id.token_requests) == 1
    assert response.status_code == 401, response.text
    assert_secured(response)
    assert SESSION_COOKIE not in set_cookies(response)


async def test_a_code_pocket_id_refuses_signs_nobody_in(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    async with served(settings, Clock()) as client:
        started = await start(client)
        # The verifier does not match: Pocket ID refuses the code.
        pocket_id.challenge = s256("another verifier")
        pocket_id.claims = {"nonce": started.params["nonce"]}
        response = await come_back(client, started)
        denied = await come_back(client, started, code=None, error="access_denied")
    assert response.status_code == 502, response.text
    assert SESSION_COOKIE not in set_cookies(response)
    assert denied.status_code == 400
    assert SESSION_COOKIE not in set_cookies(denied)


# --- The session ------------------------------------------------------------------------


def forge(cookie: str, **changes: Any) -> str:
    """The cookie with its payload changed and its MAC kept."""
    payload, mac = cookie.split(".")
    data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    changed = json.dumps(data | changes, separators=(",", ":"), sort_keys=True).encode()
    return f"{b64(changed)}.{mac}"


async def test_a_tampered_or_foreign_session_cookie_is_signed_out(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    async with served(settings, Clock()) as client:
        good = session_of(await sign_in(client, pocket_id))
        started = await start(client)
        payload, mac = good.split(".")
        flipped = "A" if mac[0] != "A" else "B"
        other_key = "another-session-key-0123456789abcdef"
        later = {"username": "olive", "exp": NOW + SESSION_SECONDS}
        bad = [
            forge(good, username="mallory"),
            forge(good, exp=NOW + 10 * SESSION_SECONDS),
            f"{payload}.{flipped}{mac[1:]}",
            f"{payload}.",
            payload,
            "",
            "not-a-cookie",
            Signer(other_key).sign("session", later),
            # The pre-login cookie is signed with the same key, for another purpose.
            started.login,
            Signer(SESSION_KEY).sign("login", later),
        ]
        assert (await get(client, PAGE, PRIVATE, {SESSION_COOKIE: good})).status_code == 200
        for cookie in bad:
            response = await get(client, PAGE, PRIVATE, {SESSION_COOKIE: cookie})
            assert response.status_code == 302, cookie
            assert response.headers["location"].startswith(f"{pocket_id.url}/authorize?")
            assert "olive" not in response.text


async def test_an_expired_session_cookie_is_signed_out(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    clock = Clock()
    async with served(settings, clock) as client:
        cookie = {SESSION_COOKIE: session_of(await sign_in(client, pocket_id))}
        clock.now = NOW + SESSION_SECONDS - 1
        assert (await get(client, PAGE, PRIVATE, cookie)).status_code == 200
        clock.now = NOW + SESSION_SECONDS
        response = await get(client, PAGE, PRIVATE, cookie)
    assert response.status_code == 302
    assert response.headers["location"].startswith(f"{pocket_id.url}/authorize?")


# --- The gate ---------------------------------------------------------------------------


@pytest.mark.parametrize("headers", NOT_PRIVATE)
@pytest.mark.parametrize("path", PATHS)
async def test_every_page_path_is_404_off_the_private_route(
    settings: ServerSettings, pocket_id: PocketId, path: str, headers: list[tuple[str, str]]
) -> None:
    async with served(settings, Clock()) as client:
        # A browser that holds a good session and a started sign-in, so only the route differs.
        session = session_of(await sign_in(client, pocket_id))
        started = await start(client)
        reads = pocket_id.discovery_reads
        tokens = len(pocket_id.token_requests)
        target = path
        if path == CALLBACK:
            target = f"{CALLBACK}?code={CODE}&state={started.params['state']}"
        cookies = {SESSION_COOKIE: session, LOGIN_COOKIE: started.login}
        response = await get(client, target, headers, cookies)
        # Nothing off the route reached Pocket ID.
        assert pocket_id.discovery_reads == reads
        assert len(pocket_id.token_requests) == tokens
        # The same request on the private route is served.
        served_privately = await get(client, target, PRIVATE, cookies)
    assert response.status_code == 404, response.text
    assert_secured(response)
    assert "location" not in response.headers
    assert set_cookies(response) == {}
    assert "olive" not in response.text
    assert served_privately.status_code != 404


async def test_every_page_path_is_404_with_the_session_key_unset(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    async with served(replace(settings, session_key=None), Clock(), proxy=True) as client:
        for path in PATHS:
            response = await get(client, path, PRIVATE)
            assert response.status_code == 404, path
            assert "location" not in response.headers
            assert set_cookies(response) == {}
        # The MCP endpoint and its login proxy are as they were.
        mcp = await client.post("/mcp", json={}, headers=PRIVATE)
        assert mcp.status_code == 401
        metadata = await client.get("/.well-known/oauth-authorization-server")
        assert metadata.status_code == 200
    assert pocket_id.token_requests == []


async def test_the_pages_work_beside_the_login_proxy(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    async with served(settings, Clock(), proxy=True) as client:
        response = await sign_in(client, pocket_id)
        assert response.status_code == 303, response.text
        session = session_of(response)
        page = await get(client, PAGE, PRIVATE, {SESSION_COOKIE: session})
        assert page.status_code == 200
        # The session cookie is no MCP token.
        client.cookies.clear()
        cookie = {"Cookie": f"{SESSION_COOKIE}={session}"}
        mcp = await client.post("/mcp", json={}, headers=PRIVATE | cookie)
        assert mcp.status_code == 401


# --- The pages --------------------------------------------------------------------------


HOSTILE = "<script>alert(1)</script>"
ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"


@pytest.mark.parametrize("path", PAGES)
def test_a_page_escapes_the_username(path: str) -> None:
    username = '<script>alert("x")</script>'
    page = render_page(path, username, nothing(datetime.now(UTC)), csrf="token", gateway=True)
    assert "<script>" not in page
    assert "&lt;script&gt;" in page


async def test_the_stylesheet_is_served_to_any_browser_on_the_private_route(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    async with served(settings, Clock()) as client:
        response = await get(client, STYLESHEET, PRIVATE)
    assert response.status_code == 200
    assert_secured(response)
    # The browser takes it for a stylesheet by this type alone.
    assert response.headers["content-type"].startswith("text/css")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert set_cookies(response) == {}
    assert pocket_id.discovery_reads == 0
    # It loads nothing, from the board or from another host.
    assert "url(" not in response.text
    assert "@import" not in response.text


async def test_floor_s_script_is_served_to_any_browser_on_the_private_route(
    settings: ServerSettings, pocket_id: PocketId
) -> None:
    async with served(settings, Clock()) as client:
        response = await get(client, SCRIPT, PRIVATE)
    assert response.status_code == 200
    assert_secured(response)
    # With nosniff the browser runs it by this type alone.
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert set_cookies(response) == {}
    assert pocket_id.discovery_reads == 0
    # It loads nothing, and makes no HTML or code of a text that it reads from the page.
    loads = ("://", "fetch", "XMLHttpRequest", "import")
    makes = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval", "Function(")
    for word in (*loads, *makes):
        assert word not in response.text, word


def test_the_package_holds_every_template_the_stylesheet_and_the_script() -> None:
    """The tests run from the source tree; the image installs only what this table names."""
    root = Path(__file__).resolve().parent.parent
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = project["tool"]["setuptools"]["package-data"]["factory_board"]
    names = {file.name for file in (root / "factory_board" / "templates").iterdir()}
    assert {"board.css", "floor.js", *PAGES.values()} <= names
    for name in names:
        assert any(fnmatch(f"templates/{name}", pattern) for pattern in patterns), name


def signed_in() -> dict[str, str]:
    """The cookie of a member whose session is good now."""
    session = {"username": "olive", "exp": int(time.time()) + SESSION_SECONDS}
    return {SESSION_COOKIE: Signer(SESSION_KEY).sign("session", session)}


async def page_of(settings: ServerSettings, store: Store, path: str = PAGE) -> str:
    """The page at `path` as a signed-in member gets it from this store."""
    cookies = signed_in()
    async with served(settings, read=partial(overview.read, store)) as client:
        response = await get(client, path, PRIVATE, cookies)
    assert response.status_code == 200, response.text
    assert_secured(response, scripts="'self'" if path == FLOOR else "'none'")
    # Each form on it is a POST to a verb's path and carries this session's CSRF token. Two
    # pages have such forms, and Decide has one, which goes to its review.
    token = Signer(SESSION_KEY).csrf(cookies[SESSION_COOKIE])
    forms = response.text.split("<form")[1:]
    action = REVIEW if path == DECIDE else r"/board/verbs/[a-z]+"
    for form in forms:
        assert re.match(rf' method="post" action="{action}">', form)
        assert f'<input type="hidden" name="csrf" value="{token}">' in form.split("</form>")[0]
    assert not forms or path in (PAGE, FACTORY, DECIDE)
    assert path != DECIDE or len(forms) <= 1
    # It holds no script, whatever the store holds, but Floor's one tag for the board's own.
    tag = f'<script src="{SCRIPT}" defer></script>'
    assert response.text.count(tag) == (path == FLOOR)
    assert "<script" not in response.text.replace(tag, "")
    # The policy refuses a style in the page: it has the board's stylesheet, and no other.
    assert "<style" not in response.text
    assert ' style="' not in response.text
    assert re.findall(r"<link [^>]*>", response.text) == [
        f'<link rel="stylesheet" href="{STYLESHEET}">'
    ]
    return response.text


def for_operator(number: int, fields: dict[str, Any], **change: Any) -> NewItem:
    """An operator's item on a made-up issue, with fields that fit its kind."""
    new = NewItem(
        assignee="operator",
        kind=fields["kind"],
        subject=issue(number),
        fields=fields,
        machine=fields.get("machine"),
        claimed_by=OPERATOR.identity,
    )
    return replace(new, **change)


def step(number: int, command: str = "make widgets", **change: Any) -> NewItem:
    fields = {
        "kind": "manual",
        "summary": f"Restock the widgets of {number}",
        "command": command,
        "machine": "workstation",
    }
    return for_operator(number, fields, **change)


def choice(number: int, *options: str, **change: Any) -> NewItem:
    fields = {"kind": "decision", "summary": "The press runs hot", "options": list(options)}
    return for_operator(number, fields, **change)


def restart(number: int) -> NewItem:
    fields = {
        "kind": "kubectl",
        "summary": "Restart the press",
        "action": {
            "verb": "rollout restart",
            "namespace": "widgets",
            "resource": "deployment",
            "name": "press",
        },
    }
    return for_operator(number, fields, machine="phone-vm")


def merge(number: int) -> NewItem:
    fields = {
        "kind": "pr-merge",
        "summary": "Touches the widget press",
        "repo": REPO,
        "number": number,
        "head_sha": SHA_A,
    }
    return for_operator(number, fields, subject=pr(number), machine="browser")


async def written(store: Store, caller: Caller, new: NewItem) -> Item:
    return (await store.create_item(caller, new)).item


def shown(page: str) -> list[str]:
    """The IDs of the items on the page, in its order."""
    return [part.split('"', 1)[0] for part in page.split('id="item-')[1:]]


def entry_of(page: str, item: Item) -> str:
    """The part of the page about one item."""
    _, _, rest = page.partition(f'id="item-{item.id}"')
    assert rest, f"{item.id} is not on the page"
    return rest.split('id="item-', 1)[0].split("</section>", 1)[0]


def text_of(html: str) -> str:
    """Its text, without the tags."""
    return re.sub(r"<[^>]+>", "", html)


def options_in(entry: str) -> list[str]:
    """The HTML of each option of a decision, with what stands under it."""
    listed = entry.split('<ol class="options">', 1)[1].split("</ol>", 1)[0]
    return [part.split("</li>", 1)[0] for part in listed.split("<li>")[1:]]


def options_of(entry: str) -> list[str]:
    """The text of each option of a decision, with what stands under it."""
    return [" ".join(text_of(option).split()) for option in options_in(entry)]


def headings_of(page: str) -> list[str]:
    return [text_of(heading) for heading in re.findall(r"<h2>(.*?)</h2>", page)]


@pytest.mark.parametrize("path", PAGES)
async def test_every_page_has_the_tab_bar_and_its_age(
    settings: ServerSettings, store: Store, path: str
) -> None:
    page = await page_of(settings, store, path)
    # At the bottom: after everything else, and once.
    _, *bars = page.split("<nav")
    assert len(bars) == 1
    bar, after = bars[0].split("</nav>")
    assert text_of(after).strip() == ""
    tabs = re.findall(r'<a href="([^"]+)"( aria-current="page")?>.*?<span>(\w+)</span></a>', bar)
    assert [(link, name) for link, _, name in tabs] == [
        (PAGE, "You"),
        (FLOOR, "Floor"),
        (STREAMS, "Streams"),
        (DECIDE, "Decide"),
    ]
    # The tab of the page it is on is marked, and none on a page behind the links.
    assert [link for link, current, _ in tabs if current] == [
        tab for tab in (PAGE, FLOOR, STREAMS, DECIDE) if tab == path
    ]
    if path == ISSUES:
        # Its data is the reconciler's: with no report there is no age to show.
        assert "No issue snapshot yet" in page
    else:
        assert "UTC (just now)" in page


async def test_you_and_decide_are_each_a_page_of_their_own(
    settings: ServerSettings, store: Store
) -> None:
    await written(store, SESSION, step(101))
    await written(store, SESSION, choice(102, "cool it", "leave it"))
    you = await page_of(settings, store)
    decide = await page_of(settings, store, DECIDE)
    assert "<title>You - Factory board</title>" in you
    assert "<h1>2 things need you</h1>" in you
    assert "<title>Decide - Factory board</title>" in decide
    assert "<h1>1 decision</h1>" in decide
    assert "Restock the widgets" not in decide


async def test_you_lists_the_urgent_items_first_and_then_the_others_by_kind(
    settings: ServerSettings, store: Store
) -> None:
    ahead = datetime.now(UTC) + timedelta(days=2, hours=1)
    # Written in another order than they are shown in.
    approval = await written(store, SESSION, merge(202))
    plain = await written(store, SESSION, step(101))
    later = await written(store, SESSION, step(102, not_before=ahead))
    waiting = await written(store, SESSION, step(103, after=(plain.id,), urgent=True))
    fields = {"kind": "session", "summary": "Look at the press", "prompt": "Walk through it"}
    talk = await written(store, SESSION, for_operator(104, fields, machine="pilot"))
    command = await written(store, SESSION, restart(105))
    decision = await written(store, SESSION, choice(106, "cool it", "leave it"))
    urgent_step = await written(store, SESSION, step(107, urgent=True))
    urgent = await written(store, SESSION, choice(108, "cool it", "leave it", urgent=True))
    # A closed one is gone. It does not hold its issue, so its close wakes no assess item.
    closed = await written(store, SESSION, step(109, holds=False))
    await store.close_item(OPERATOR, closed.id, Resolution.DONE)

    page = await page_of(settings, store)
    order = [urgent_step, urgent, decision, talk, plain, command, approval, waiting, later]
    assert shown(page) == [item.id for item in order]
    assert headings_of(page) == [
        "Urgent",
        "Decisions",
        "Sessions",
        "By hand",
        "Approvals",
        "Waiting on another item",
        "Deferred",
        "More",
    ]
    # The waiting one and the deferred one don't count.
    assert "<h1>7 things need you</h1>" in page

    marks = {
        item.id: [mark for mark in ("urgent", "deferred", "waiting") if f"[{mark}]" in entry]
        for item in order
        for entry in [entry_of(page, item)]
    }
    assert marks == {item.id: [] for item in order} | {
        urgent_step.id: ["urgent"],
        urgent.id: ["urgent"],
        waiting.id: ["urgent", "waiting"],
        later.id: ["deferred"],
    }
    assert f"{ahead:%Y-%m-%d %H:%M} UTC (in 2 d)" in entry_of(page, later)
    assert f"on {plain.id}" in entry_of(page, waiting)


async def test_an_item_on_you_is_one_line_that_opens_without_a_script(
    settings: ServerSettings, store: Store
) -> None:
    plain = await written(store, SESSION, step(101))
    decision = await written(store, SESSION, choice(102, "cool it", "leave it"))
    approval = await written(store, SESSION, merge(202))
    page = await page_of(settings, store)
    for item, kind in ((plain, "manual"), (decision, ""), (approval, "pr-merge")):
        # Closed until it is tapped.
        assert f'<details id="item-{item.id}">' in page
        line = entry_of(page, item).split("<summary>", 1)[1].split("</summary>", 1)[0]
        text = f"{kind} {item.fields['summary']} just now"
        assert text_of(line).split() == text.split()

    # Opened, each has its command, a decision its options, and a link to what it is about.
    entry = entry_of(page, plain)
    assert ">make widgets</pre>" in entry
    assert "Free text" in entry
    assert "(workstation)" in entry
    assert f'href="https://github.com/{REPO}/issues/101"' in entry
    entry = entry_of(page, decision)
    assert entry.index("<li>cool it</li>") < entry.index("<li>leave it</li>")
    assert f'href="https://github.com/{REPO}/pull/202"' in entry_of(page, approval)


def by_the_book(number: int, heading: str, **change: Any) -> NewItem:
    """A step that names where its steps are written (homelab#4866)."""
    fields = {
        "kind": "manual",
        "summary": "Oil the widget press",
        "machine": "workstation",
        "steps": {"repo": "example/other", "path": "docs/press.md", "heading": heading},
    }
    return for_operator(number, fields | change)


async def test_an_item_with_steps_names_where_they_are_written_and_no_command(
    settings: ServerSettings, store: Store
) -> None:
    item = await written(store, SESSION, by_the_book(101, "Oil the press"))
    command = await written(store, SESSION, step(102))
    page = await page_of(settings, store)
    entry = entry_of(page, item)
    assert (
        "No command. The steps (workstation) are written under the heading Oil the press in "
        "docs/press.md of example/other, on its default branch:"
    ) in text_of(entry)
    link = "https://github.com/example/other/blob/HEAD/docs/press.md"
    assert f'<a href="{link}">{link}</a>' in entry
    assert "<pre>make" not in entry
    assert "Free text" not in entry
    # The other form is shown as before.
    assert "<pre>make widgets</pre>" in entry_of(page, command)
    assert "No command" not in entry_of(page, command)


async def test_you_says_in_one_line_whether_the_factory_runs_and_what(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    async def line() -> str:
        """The line, which is above the first item."""
        page = await page_of(settings, store)
        above, _, _ = page.partition('id="item-')
        # Why it is paused, and the numbers, are on the factory's page.
        for text in ("on fire", "Usage windows", "Throughput and cost"):
            assert text not in page
        return above.split('<p id="state">', 1)[1].split("</p>", 1)[0]

    await written(store, SESSION, step(104, urgent=True))
    assert text_of(await line()) == "Factory running: no run is going."

    await running(store, "20260101-review-01", "tokyo", 202)
    work = await written(store, RECONCILER, stage("work", 101))
    await store.claim_item(
        DISPATCHER, work.id, "20260101-work-01", 30, seat="canberra", seat_type="normal"
    )
    going = "review on repo#202, work on repo#101"
    state = await line()
    assert text_of(state) == f"Factory running: {going}."
    assert f'<a href="https://github.com/{REPO}/pull/202">repo#202</a>' in state
    assert f'<a href="https://github.com/{REPO}/issues/101">repo#101</a>' in state

    await store.set_pause(OPERATOR, "The press is on fire")
    assert text_of(await line()) == f"Factory paused: {going}."

    # A run past its cap is still there until the dispatcher counts it.
    conn.execute(
        "UPDATE claims SET claimed_at = claimed_at - interval '1 hour', "
        "expires_at = expires_at - interval '1 hour' WHERE run = '20260101-review-01'"
    )
    assert "review on repo#202 (ran out)" in text_of(await line())


async def test_you_names_a_run_on_neither_an_issue_nor_a_pull_request_by_its_stage(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    await held_page(store, conn)
    assert "Factory running: incident." in text_of(await page_of(settings, store))


def streams_of(page: str) -> dict[str, list[str]]:
    """The IDs of the decisions on Decide by their stream's heading, in its order."""
    sections = [part.split("</section>", 1)[0] for part in page.split("<section>")[1:]]
    return {headings_of(section)[0]: shown(section) for section in sections}


async def test_decide_lists_every_open_decision_under_its_stream_or_other(
    settings: ServerSettings, store: Store
) -> None:
    now = datetime.now(UTC)

    def entry(number: int, title: str, parent: int | None = None, outside: int = 0) -> Any:
        return NewSnapshotIssue(REPO, number, title, now, "queue", "ready", (), parent, outside)

    await store.report_issues(
        RECONCILER,
        [REPO],
        [
            entry(10, "Widget press"),
            entry(11, "Cool the press", parent=10),
            entry(12, "Oil the press", parent=10),
            # Its open sub-issues are all in a repo the snapshot does not cover.
            entry(20, "Widget belt", outside=2),
            entry(30, "Paint the door"),
            # Its parent is closed, so the snapshot does not hold it.
            entry(41, "Sweep the floor", parent=40),
        ],
    )
    options = ("cool it", "leave it")
    alone = await written(store, SESSION, choice(30, *options))
    child = await written(store, SESSION, choice(11, *options))
    belt = await written(store, SESSION, choice(20, *options))
    parent = await written(store, SESSION, choice(10, *options))
    ahead = now + timedelta(days=1)
    later = await written(store, SESSION, choice(12, *options, not_before=ahead))
    orphan = await written(store, SESSION, choice(41, *options))
    on_pr = await written(store, SESSION, choice(202, *options, subject=pr(202)))
    key = "finding:widget-press"
    on_finding = await written(
        store, SESSION, choice(1, *options, subject=Subject("finding", key), key=key)
    )
    # Not in the snapshot. Other is last though its first decision is urgent.
    unknown = await written(store, SESSION, choice(50, *options, urgent=True))
    # Only decisions are here, and only open ones.
    await written(store, SESSION, step(11))
    closed = await written(store, SESSION, choice(13, *options, holds=False))
    await store.close_item(OPERATOR, closed.id, Resolution.REJECTED)

    page = await page_of(settings, store, DECIDE)
    assert list(streams_of(page).items()) == [
        ("Widget press repo#10", [child.id, parent.id, later.id]),
        ("Widget belt repo#20", [belt.id]),
        ("repo#40", [orphan.id]),
        ("Other", [unknown.id, alone.id, on_pr.id, on_finding.id]),
    ]
    assert "<h1>9 decisions</h1>" in page
    assert f'<a href="https://github.com/{REPO}/issues/10">repo#10</a>' in page
    for item in (alone, child, belt, parent, later, orphan, on_pr, on_finding, unknown):
        entry_text = entry_of(page, item)
        assert "The press runs hot</h3>" in entry_text
        assert options_of(entry_text) == ["cool it", "leave it"]
    assert "[urgent]" in entry_of(page, unknown)
    assert "[deferred]" in entry_of(page, later)
    # The streams are as old as the snapshot they come from.
    assert f"<li>{REPO}: " in page


async def test_decide_without_a_snapshot_has_every_decision_under_other(
    settings: ServerSettings, store: Store
) -> None:
    item = await written(store, SESSION, choice(101, "cool it", "leave it"))
    page = await page_of(settings, store, DECIDE)
    assert streams_of(page) == {"Other": [item.id]}
    assert "No issue snapshot yet" in page


def reported(
    number: int,
    title: str,
    parent: int | None = None,
    *,
    state: str = "queue",
    reason: str = "ready",
    outside: int = 0,
    order: tuple[SnapshotOrderLine, ...] = (),
) -> NewSnapshotIssue:
    """An open issue of the snapshot. They are all as old, so the lowest number comes first."""
    opened = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
    return NewSnapshotIssue(REPO, number, title, opened, state, reason, (), parent, outside, order)


def planned(
    number: int,
    text: str,
    sub_issue: int | None = None,
    *,
    struck: bool = False,
    closed: bool = False,
) -> SnapshotOrderLine:
    """A line of a parent's Order list."""
    return SnapshotOrderLine(number, text, sub_issue, struck, closed)


def words_of(html: str) -> str:
    return " ".join(text_of(html).split())


def lines_of(page: str) -> list[tuple[str, list[str]]]:
    """Each line of Streams as the text it shows, with that of each issue it opens to."""
    found: list[tuple[str, list[str]]] = []
    # Closed until it is tapped, and no script opens it.
    for part in page.split('<details class="stream">')[1:]:
        line, _, body = part.split("</details>", 1)[0].partition("</summary>")
        issues = [words_of(entry.split("</li>", 1)[0]) for entry in body.split("<li>")[1:]]
        found.append((words_of(line), issues))
    return found


def session_on(number: int) -> NewItem:
    fields = {"kind": "session", "summary": "Look at the press", "prompt": "Walk through it"}
    return for_operator(number, fields, machine="pilot")


def merge_for(number: int, ticket: int) -> NewItem:
    """A `pr-merge` item, which is about its pull request and names its issue as its ticket."""
    item = merge(number)
    return replace(item, fields=item.fields | {"ticket": {"repo": REPO, "number": ticket}})


async def work_on(store: Store, number: int) -> None:
    """A run that works on a made-up issue."""
    item = await written(store, RECONCILER, stage("work", number))
    await store.claim_item(
        DISPATCHER, item.id, "20260101-work-01", 30, seat="canberra", seat_type="normal"
    )


# What holds an issue up, in the order Streams looks for it: the issue, its state in the
# snapshot and the state's reason, and what Streams says.
HOLDERS = [
    (11, "operator", "a decision", "Decision The press runs hot repo#11 just now"),
    (12, "operator", "a session", "Session Look at the press repo#12 just now"),
    (13, "operator", "a step", "By hand Restart the press repo#13 just now"),
    (14, "review", "an approval", "Approval Touches the widget press repo#14 just now"),
    (15, "pipeline", "work is open", "Agents work running for 0 min repo#15"),
    (16, "pipeline", "work is open", "Agents queued for work repo#16 just now"),
    # Its item is on its pull request, so only the snapshot ties it to the issue.
    (17, "pipeline", "review is open", "Agents review is open repo#17"),
    (18, "waiting", "until 2026-02-01", "Date until 2026-02-01 repo#18"),
    (19, "parked", "parked by a label", "parked by a label repo#19"),
]


@pytest.mark.parametrize("first", range(len(HOLDERS)))
async def test_a_stream_s_line_names_the_first_holder_that_applies(
    settings: ServerSettings, store: Store, first: int
) -> None:
    # A sub-issue for this holder and for each one after it. The items are written in the
    # opposite order, so it is no item's age that puts one first.
    there = HOLDERS[first:]
    numbers = [number for number, *_ in there]
    await store.report_issues(
        RECONCILER,
        [REPO],
        [
            # Its own state is not what its line says.
            reported(10, "Widget press", state="blocked", reason="by its sub-issues"),
            *(
                reported(number, f"Part {number}", 10, state=state, reason=reason)
                for number, state, reason, _ in there
            ),
        ],
    )
    if 16 in numbers:
        await written(store, RECONCILER, stage("work", 16))
    if 15 in numbers:
        await work_on(store, 15)
    if 14 in numbers:
        await written(store, SESSION, merge_for(202, 14))
    if 13 in numbers:
        await written(store, SESSION, restart(13))
    if 12 in numbers:
        await written(store, SESSION, session_on(12))
    if 11 in numbers:
        await written(store, SESSION, choice(11, "cool it", "leave it"))

    page = await page_of(settings, store, STREAMS)
    ((line, issues),) = lines_of(page)
    assert line == f"Widget press repo#10 {there[0][3]}"
    # Opened, each sub-issue has its own holder, and its number once: beside its title.
    for (number, _, _, text), shown_issue in zip(there, issues, strict=True):
        ref = f" repo#{number}"
        assert shown_issue == f"Part {number}{ref} {text.replace(ref, '')}"
    # The first four are the operator's.
    mine = "1 of 1 stream waits" if first < 4 else "0 of 1 stream wait"
    assert f"<h1>{mine} on you</h1>" in page


async def test_streams_lists_sub_issues_under_their_parent_and_the_rest_under_other(
    settings: ServerSettings, store: Store
) -> None:
    await store.report_issues(
        RECONCILER,
        [REPO],
        [
            reported(10, "Widget press"),
            reported(11, "Cool the press", 10),
            # A sub-issue that is a parent, with some of its own in a repo that is not covered.
            reported(12, "Widget belt", 10, outside=2),
            reported(13, "Oil the belt", 12),
            # All of its open sub-issues are in such a repo.
            reported(20, "Widget motor", outside=1),
            reported(30, "Paint the door"),
            # Its parent is closed, so no line is its parent's.
            reported(41, "Sweep the floor", 40),
        ],
    )
    await written(store, SESSION, choice(13, "cool it", "leave it"))
    await written(store, SESSION, step(41, urgent=True))
    # About no open issue of the snapshot: on You only.
    await written(store, SESSION, step(99))

    page = await page_of(settings, store, STREAMS)
    assert "<title>Streams - Factory board</title>" in page
    assert "<h1>2 of 3 streams wait on you</h1>" in page
    hot = "Decision The press runs hot"
    restock = "By hand [urgent] Restock the widgets of 41"
    outside = "Open sub-issues only in repositories the snapshot does not cover"
    assert lines_of(page) == [
        (
            f"Widget press repo#10 {hot} repo#13 just now",
            [
                "Cool the press repo#11 ready",
                f"Widget belt repo#12 [incomplete] {hot} repo#13 just now",
            ],
        ),
        (
            f"Widget belt [incomplete] repo#12 {hot} repo#13 just now",
            [f"Oil the belt repo#13 {hot} just now"],
        ),
        (f"Widget motor [incomplete] repo#20 {outside}", []),
        # Last, though an urgent item is on one of its issues.
        (
            f"Other 2 open {restock} repo#41 just now",
            ["Paint the door repo#30 ready", f"Sweep the floor repo#41 {restock} just now"],
        ),
    ]
    assert "not listed here: 2." in page
    assert "not listed here: 1." in page
    for number in (10, 11, 13, 41):
        assert f'<a href="https://github.com/{REPO}/issues/{number}">' in page
    assert "widgets of 99" not in page
    # The issues are as old as the snapshot they come from.
    assert f"<li>{REPO}: " in page


async def test_streams_shows_how_many_chunks_are_done_which_is_next_and_lists_them(
    settings: ServerSettings, store: Store
) -> None:
    # homelab#4908.
    order = (
        planned(1, "Cool the press", 11, closed=True),
        planned(2, "Sell the press", struck=True),
        planned(3, "Oil the press", 12),
        planned(4, "Paint the press"),
    )
    await store.report_issues(
        RECONCILER,
        [REPO],
        [
            reported(10, "Widget press", order=order),
            reported(12, "Find some oil", 10),
            # On no line of the list.
            reported(13, "Sweep under the press", 10),
            # A parent without a list.
            reported(20, "Widget belt"),
            reported(21, "Cut the belt", 20),
        ],
    )
    await written(store, SESSION, choice(12, "cool it", "leave it"))

    page = await page_of(settings, store, STREAMS)
    hot = "Decision The press runs hot"
    progress = "1 of 3 chunks done. Next is 3: Oil the press"
    assert lines_of(page) == [
        (
            f"Widget press repo#10 {hot} repo#12 just now {progress}",
            [
                "1. Cool the press repo#11 Done",
                f"3. Oil the press repo#12 {hot} just now",
                "4. Paint the press Not filed yet",
                "Sweep under the press repo#13 ready",
            ],
        ),
        ("Widget belt repo#20 ready repo#21", ["Cut the belt repo#21 ready"]),
    ]
    assert "Sell the press" not in page
    for number in (11, 12):
        assert f'<a href="https://github.com/{REPO}/issues/{number}">repo#{number}</a>' in page


async def test_a_parent_with_chunks_keeps_its_line_while_it_has_no_open_sub_issue(
    settings: ServerSettings, store: Store
) -> None:
    await store.report_issues(
        RECONCILER,
        [REPO],
        [
            # The next chunk is the first in the list's order, not the lowest number.
            reported(
                10,
                "Widget press",
                order=(
                    planned(1, "Cool the press", 11, closed=True),
                    planned(3, "Paint the press"),
                    planned(2, "Oil the press"),
                ),
            ),
            reported(20, "Widget belt", order=(planned(1, "Cut the belt", 21, closed=True),)),
            # Nothing is left of its plan.
            reported(30, "Widget motor", order=(planned(1, "Turn the motor", struck=True),)),
        ],
    )
    page = await page_of(settings, store, STREAMS)
    assert "<h1>0 of 2 streams wait on you</h1>" in page
    assert lines_of(page) == [
        (
            "Widget press repo#10 ready 1 of 3 chunks done. Next is 3: Paint the press",
            [
                "1. Cool the press repo#11 Done",
                "3. Paint the press Not filed yet",
                "2. Oil the press Not filed yet",
            ],
        ),
        ("Widget belt repo#20 ready 1 of 1 chunk done", ["1. Cut the belt repo#21 Done"]),
        ("Other 1 open ready repo#30", ["Widget motor repo#30 ready"]),
    ]


async def test_streams_leaves_out_no_open_sub_issue_when_the_list_does_not_fit_the_snapshot(
    settings: ServerSettings, store: Store
) -> None:
    order = (
        planned(1, "Cool the press", 11, struck=True),
        planned(2, "Oil the press", 12),
        planned(3, "Paint the press", 13),
        planned(4, "Turn the press", 14),
        planned(5, "Lift the press", 15, closed=True),
    )
    await store.report_issues(
        RECONCILER,
        [REPO],
        [
            reported(10, "Widget press", order=order),
            # Its line is struck, and it is still open.
            reported(11, "Cool it", 10),
            # It is not linked to the parent.
            reported(12, "Oil it", state="parked", reason="parked by a label"),
            reported(14, "Turn it", 10, outside=1),
            # Its line says that it is closed.
            reported(15, "Lift it", 10),
        ],
    )
    line, issues = lines_of(await page_of(settings, store, STREAMS))[0]
    progress = "1 of 4 chunks done. Next is 2: Oil the press"
    assert line == f"Widget press repo#10 ready repo#11 {progress}"
    outside = "Open sub-issues only in repositories the snapshot does not cover"
    assert issues == [
        "2. Oil the press repo#12 parked by a label",
        "3. Paint the press repo#13 Open, and not in the snapshot",
        f"4. Turn the press repo#14 [incomplete] {outside}",
        "5. Lift the press repo#15 Done",
        "Cool it repo#11 ready",
        "Lift it repo#15 ready",
    ]


async def test_streams_has_the_operator_s_lines_first_and_the_urgent_ones_before_them(
    settings: ServerSettings, store: Store
) -> None:
    await store.report_issues(
        RECONCILER,
        [REPO],
        [
            reported(10, "Parked"),
            reported(11, "One", 10, state="parked", reason="parked by a label"),
            reported(20, "Dated"),
            reported(21, "Two", 20, state="waiting", reason="until 2026-02-01"),
            reported(30, "Queued"),
            reported(31, "Three", 30, state="pipeline", reason="work is open"),
            reported(40, "Yours"),
            reported(41, "Four", 40),
            reported(50, "Yours and urgent"),
            reported(51, "Five", 50),
            reported(52, "Six", 50),
        ],
    )
    await written(store, RECONCILER, replace(stage("work", 31), urgent=True))
    await written(store, SESSION, choice(41, "cool it", "leave it"))
    await written(store, SESSION, choice(51, "cool it", "leave it"))
    await written(store, SESSION, step(52, urgent=True))

    lines = [line for line, _ in lines_of(await page_of(settings, store, STREAMS))]
    assert lines == [
        # The decision is named, and the mark is the urgent step's.
        "Yours and urgent repo#50 Decision [urgent] The press runs hot repo#51 just now",
        "Yours repo#40 Decision The press runs hot repo#41 just now",
        # An urgent item of a stage's moves no line.
        "Queued repo#30 Agents queued for work repo#31 just now",
        "Dated repo#20 Date until 2026-02-01 repo#21",
        "Parked repo#10 parked by a label repo#11",
    ]


async def test_streams_tells_which_of_the_operator_s_items_hold_a_stream(
    settings: ServerSettings, store: Store
) -> None:
    async def line() -> str:
        ((text, _),) = lines_of(await page_of(settings, store, STREAMS))
        return text

    parent = reported(10, "Widget press", state="pipeline", reason="work is open")
    await store.report_issues(RECONCILER, [REPO], [parent, reported(11, "Cool the press", 10)])
    options = ("cool it", "leave it")

    # Neither a run on the parent itself nor an item its issue can go on without.
    await work_on(store, 10)
    await written(store, SESSION, choice(11, *options, holds=False))
    assert await line() == "Widget press repo#10 ready repo#11"

    # A deferred one is a date until then, urgent or not.
    ahead = datetime.now(UTC) + timedelta(days=1, hours=1)
    await written(store, SESSION, choice(11, *options, not_before=ahead, urgent=True))
    until = f"until {ahead:%Y-%m-%d %H:%M} UTC (in 1 d)"
    assert await line() == f"Widget press repo#10 Date The press runs hot repo#11 {until}"

    # One on the parent counts, by its subject or its ticket.
    await written(store, SESSION, merge_for(202, 10))
    assert await line() == "Widget press repo#10 Approval Touches the widget press just now"
    plain = await written(store, SESSION, step(10))
    assert await line() == "Widget press repo#10 By hand Restock the widgets of 10 just now"

    # One that waits on another item says so.
    await written(store, SESSION, choice(11, *options, after=(plain.id,)))
    hot = "Decision [waiting] The press runs hot"
    assert await line() == f"Widget press repo#10 {hot} repo#11 just now"

    # One whose fields don't fit its kind is named by what it is about.
    await written(store, SESSION, replace(choice(11, *options), fields={"options": list(options)}))
    unread = f"Decision issue {REPO}#11"
    assert await line() == f"Widget press repo#10 {unread} repo#11 just now"


@pytest.mark.parametrize("path", [PAGE, DECIDE])
async def test_a_decision_s_recommended_option_is_marked(
    settings: ServerSettings, store: Store, path: str
) -> None:
    decision = choice(101, "cool it", "leave it", "sell it")
    advice = {"recommended": 2, "recommended_reason": f"It cools by itself {HOSTILE}"}
    advised = replace(decision, fields={**decision.fields, **advice})
    item = await written(store, SESSION, advised)
    plain = await written(store, SESSION, choice(102, "cool it", "leave it"))

    page = await page_of(settings, store, path)
    entry = entry_of(page, item)
    # The mark and the reason are inside the second option, and on no other.
    first, second, third = options_of(entry)
    assert (first, third) == ("cool it", "sell it")
    assert second == f"leave it Recommended: It cools by itself {ESCAPED}"
    assert "<strong>Recommended:</strong>" in options_in(entry)[1]
    assert "Recommended" not in entry_of(page, plain)
    # Nothing is preselected, the recommended one included.
    for control in ("<select", "<option", "checkbox", "checked", "selected"):
        assert control not in page
    assert ("radio" in page) == (path == DECIDE)


@pytest.mark.parametrize("path", [PAGE, DECIDE])
async def test_an_option_shows_the_label_of_the_fact_it_asks_for(
    settings: ServerSettings, store: Store, path: str
) -> None:
    # homelab#4899.
    decision = choice(101, "cool it", "leave it", "sell it")
    asking = {
        "fact_labels": [{"option": 2, "label": f"press room {HOSTILE}"}],
        "recommended": 2,
        "recommended_reason": "It cools by itself",
    }
    item = await written(store, SESSION, replace(decision, fields={**decision.fields, **asking}))
    plain = await written(store, SESSION, choice(102, "cool it", "leave it"))

    page = await page_of(settings, store, path)
    entry = entry_of(page, item)
    first, second, third = options_of(entry)
    assert (first, third) == ("cool it", "sell it")
    assert second.startswith("leave it ")
    assert f"Asks for: press room {ESCAPED}" in second
    assert "Recommended: It cools by itself" in second
    assert "Asks for" not in entry_of(page, plain)
    # On Decide that option, and no other, has a field for it.
    fields = [re.findall(r'<textarea name="([^"]+)"', option) for option in options_in(entry)]
    assert fields == [[], [f"fact.{item.id}.2"] if path == DECIDE else [], []]


# A `matrix.to` link: a fragment with a query in it, and a character HTML escapes.
LOBBY = "https://matrix.to/#/!lobby:example.test?via=example.test&via=other.example.test"
LOBBY_LINK = f'<a href="{LOBBY.replace("&", "&amp;")}">discuss</a>'


@pytest.mark.parametrize("path", [PAGE, DECIDE])
async def test_a_decision_with_a_ticket_links_to_the_lobby_with_the_line_to_send(
    settings: ServerSettings, store: Store, path: str
) -> None:
    settings = replace(settings, lobby_url=LOBBY)
    ahead = datetime.now(UTC) + timedelta(days=1)
    options = ("cool it", "leave it")
    first = await written(store, SESSION, choice(101, *options))
    # Under other headings on You, and an issue of another repo.
    urgent = await written(store, SESSION, choice(102, *options, urgent=True))
    later = await written(store, SESSION, choice(103, *options, not_before=ahead))
    other = issue(7, "example/other")
    elsewhere = await written(store, SESSION, choice(7, *options, subject=other))
    # Its fields don't fit a decision any more, but it is still about its issue.
    unread = replace(choice(104, *options), fields={"options": list(options)})
    misfit = await written(store, SESSION, unread)
    page = await page_of(settings, store, path)
    for item, line in (
        (first, f"new {REPO} 101"),
        (urgent, f"new {REPO} 102"),
        (later, f"new {REPO} 103"),
        (elsewhere, "new example/other 7"),
        (misfit, f"new {REPO} 104"),
    ):
        entry = entry_of(page, item)
        assert entry.count(LOBBY_LINK) == 1
        assert re.findall(r"<pre>(.*?)</pre>", entry) == [line]
    assert "do not fit its kind" in entry_of(page, misfit)


@pytest.mark.parametrize("path", [PAGE, DECIDE])
async def test_nothing_else_links_to_the_lobby(
    settings: ServerSettings, store: Store, path: str
) -> None:
    options = ("cool it", "leave it")
    key = "finding:widget-press"
    # Decisions without a ticket: a finding's, and a pull request's.
    await written(store, SESSION, choice(1, *options, subject=Subject("finding", key), key=key))
    await written(store, SESSION, choice(202, *options, subject=pr(202)))
    # Other kinds, on an issue as a decision with a ticket is.
    await written(store, SESSION, step(101))
    await written(store, SESSION, restart(102))
    fields = {"kind": "session", "summary": "Look at the press", "prompt": "Walk through it"}
    await written(store, SESSION, for_operator(103, fields, machine="pilot"))
    await written(store, SESSION, merge(203))

    page = await page_of(replace(settings, lobby_url=LOBBY), store, path)
    assert len(shown(page)) == (6 if path == PAGE else 2)
    for text in ("matrix.to", "discuss", "lobby", "<pre>new "):
        assert text not in page


@pytest.mark.parametrize("path", [PAGE, DECIDE])
async def test_without_the_lobby_s_link_a_decision_has_neither_link_nor_line(
    settings: ServerSettings, store: Store, path: str
) -> None:
    assert settings.lobby_url is None
    item = await written(store, SESSION, choice(101, "cool it", "leave it"))
    page = await page_of(settings, store, path)
    assert options_of(entry_of(page, item)) == ["cool it", "leave it"]
    for text in ("discuss", "lobby", "<pre>", f"new {REPO} 101"):
        assert text not in page


async def test_you_shows_a_command_built_from_checked_fields(
    settings: ServerSettings, store: Store
) -> None:
    item = await written(store, SESSION, restart(101))
    entry = entry_of(await page_of(settings, store), item)
    assert ">kubectl rollout restart deployment/press -n widgets</pre>" in entry
    assert "(phone-vm)" in entry
    assert "Free text" not in entry


async def test_everything_else_is_reached_through_links_from_you(
    settings: ServerSettings, store: Store
) -> None:
    title = NewSnapshotIssue(REPO, 10, "Widget press", datetime.now(UTC), "queue", "ready")
    await store.report_issues(RECONCILER, [REPO], [title])
    queued = await written(store, RECONCILER, stage("work", 101))
    await running(store, "20260101-review-01", "tokyo", 202)
    await store.set_pause(OPERATOR, "The press is on fire")

    async with served(settings, read=partial(overview.read, store)) as client:
        you = await get(client, PAGE, PRIVATE, signed_in())
        links = set(re.findall(r'href="(/[^"]*)"', you.text))
        found = {link: await get(client, link, PRIVATE, signed_in()) for link in links}
    assert links == {*PAGES, STYLESHEET}
    assert {response.status_code for response in found.values()} == {200}

    assert "Widget press: <strong>queue</strong>" in found[ISSUES].text
    factory = found[FACTORY].text
    assert headings_of(factory) == [
        "Seats",
        "The stages' queue",
        "Usage windows",
        "Queue and gates",
        "Waiting on the operator, in numbers",
        "Throughput and cost",
    ]
    assert "The press is on fire" in factory
    assert "<strong>tokyo</strong>" in group_of(factory, "Seats")
    assert shown(factory) == [queued.id]
    # The numbers are not on the four screens.
    for screen in (PAGE, FLOOR, STREAMS, DECIDE):
        for heading in ("Usage windows", "Throughput and cost"):
            assert heading not in found[screen].text


async def test_the_factory_page_shows_the_queue_in_the_order_it_is_taken(
    settings: ServerSettings, store: Store
) -> None:
    work = await written(store, RECONCILER, stage("work", 101))
    assess = await written(store, RECONCILER, replace(stage("assess", 101), reasons=("new",)))
    review = await written(store, RECONCILER, replace(stage("review"), subject=pr(202)))
    urgent = await written(store, RECONCILER, replace(stage("work", 102), urgent=True))
    ahead = datetime.now(UTC) + timedelta(days=1)
    await written(store, RECONCILER, replace(stage("work", 103), not_before=ahead))
    await written(store, SESSION, step(104))

    page = await page_of(settings, store, FACTORY)
    assert shown(page) == [urgent.id, review.id, assess.id, work.id]
    assert [item.item.id for item in await store.list_claimable(OPERATOR)] == shown(page)
    assert "[urgent]" in entry_of(page, urgent)
    assert "[urgent]" not in entry_of(page, work)
    assert "<strong>assess</strong>" in entry_of(page, assess)
    assert "(new)" in entry_of(page, assess)
    assert f"pr {REPO}#202" in entry_of(page, review)


async def test_the_issues_page_shows_the_snapshot_oldest_first_with_sub_issues_nested(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    opened = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)

    def entry(number: int, days: int, state: str, parent: int | None = None) -> NewSnapshotIssue:
        at = opened + timedelta(days=days)
        title = f"Widget press {number}"
        return NewSnapshotIssue(REPO, number, title, at, state, f"because {number}", (), parent)

    await store.report_issues(
        RECONCILER,
        [REPO, "example/other"],
        [
            entry(14, 5, "blocked"),
            entry(12, 3, "queue", parent=10),
            entry(10, 1, "operator"),
            entry(11, 0, "pipeline"),
        ],
    )
    conn.execute(
        "UPDATE issue_snapshots SET received_at = now() - interval '2 hours' WHERE repo = %s",
        (REPO,),
    )
    page = await page_of(settings, store, ISSUES)
    places = [page.index(f"{REPO}#{number}</a>") for number in (11, 10, 12, 14)]
    assert places == sorted(places)
    # 12 is in a list inside 10's entry, and 14 is outside it.
    assert "<ul>" in page[places[1] : places[2]]
    assert "</li>" not in page[places[1] : places[2]]
    assert "</ul>" in page[places[2] : places[3]]
    assert "</ul>" not in page[places[0] : places[1]]
    for number, state in ((11, "pipeline"), (10, "operator"), (12, "queue"), (14, "blocked")):
        title = f"Widget press {number}: <strong>{state}</strong> (because {number})"
        assert title in page
    assert "opened 2026-01-01 08:00 UTC" in page

    # Each repo's snapshot has its own age; one with no open issue has it too.
    ages = {
        repo: page.split(f"<li>{repo}: ", 1)[1].split("</li>", 1)[0]
        for repo in (REPO, "example/other")
    }
    assert ages[REPO].endswith("UTC (2 h ago)")
    assert ages["example/other"].endswith("UTC (just now)")


def group_of(page: str, heading: str) -> str:
    """The factory page's part under one heading."""
    return page.split(f"<h2>{heading}</h2>", 1)[1].split("</section>", 1)[0]


async def running(store: Store, run: str, seat: str, number: int) -> Item:
    """A review of a made-up PR, claimed for `run` with a cap of 30 minutes."""
    item = await written(store, RECONCILER, replace(stage("review"), subject=pr(number)))
    await store.claim_item(DISPATCHER, item.id, run, 30, seat=seat, seat_type="normal")
    return item


def a_seat(seat: str, run: str, **change: Any) -> dict[str, Any]:
    """A seat's progress as the tick reports it."""
    plain: dict[str, Any] = {"seat": seat, "run": run, "turns": 14}
    return plain | change


async def ticked(store: Store, at: datetime, gate: str | None = None, **more: Any) -> None:
    """A pass's status, stored as `report_status` stores it."""
    decision = {"action": "none" if gate else "start", "gate": gate, "item": None}
    await store.report_status(
        DISPATCHER, at, gate, {"at": at.isoformat(), "decision": decision} | more
    )


async def test_the_factory_page_shows_each_seat_s_claim_and_progress(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    going = await running(store, "20260101-review-01", "tokyo", 202)
    late = await running(store, "20260101-review-02", "seoul", 203)
    for run, minutes in (("20260101-review-01", 12), ("20260101-review-02", 45)):
        conn.execute(
            "UPDATE claims SET claimed_at = claimed_at - make_interval(mins => %(minutes)s), "
            "expires_at = expires_at - make_interval(mins => %(minutes)s) WHERE run = %(run)s",
            {"minutes": minutes, "run": run},
        )
    await ticked(
        store,
        datetime.now(UTC) - timedelta(minutes=3),
        seats=[
            a_seat(
                "tokyo",
                "20260101-review-01",
                tool_calls={"Read": 3, "Bash": 6, "mcp__grafana__grafana_execute": 3},
                last_event_age_seconds=120,
            ),
            # The run that sat in this seat before: its progress is not the claim's.
            a_seat("seoul", "20260101-review-09", turns=99),
        ],
    )
    page = await page_of(settings, store, FACTORY)
    assert "Progress, usage and gate from the tick's last pass: " in page
    assert "UTC (3 min ago)" in page
    # The claim made first comes first.
    first, second = group_of(page, "Seats").split("<li>")[1:]
    assert f"<strong>seoul</strong>: review {late.id} <strong>[ran out]</strong>" in first
    assert "45 of 30 min" in first
    assert "No progress reported yet." in first
    assert "99 turns" not in page

    assert f"<strong>tokyo</strong>: review {going.id}, " in second
    assert f'href="https://github.com/{REPO}/pull/202"' in second
    assert "12 of 30 min" in second
    assert "[ran out]" not in second
    assert "14 turns; tool calls: Bash 6, Read 3, mcp__grafana__grafana_execute 3" in second
    # Two minutes before a pass that was three minutes ago.
    assert "UTC (5 min ago)" in second.split("last activity", 1)[1]


async def test_the_factory_page_shows_the_four_metric_groups_with_their_ages(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    now = datetime.now(UTC)
    # Three runs: two recorded now, one three days ago.
    runs = [
        NewRunRecord(
            "20260101-review-01", "ready", 12, 1.25, w7_start=11, w7_end=13, model="model-a"
        ),
        # No cost, and the weekly window was reset while it went.
        NewRunRecord("20260101-review-02", "gave-up", 30, None, w7_start=60, w7_end=2),
        NewRunRecord("20260101-review-03", "ready", 5, 2.0, w7_start=1, w7_end=2, model="model-a"),
    ]
    seats = ("tokyo", "seoul", "hanoi")
    for number, (record, seat) in enumerate(zip(runs, seats, strict=True), start=201):
        await running(store, record.run, seat, number)
        await store.report_run(DISPATCHER, record)
    conn.execute(
        "UPDATE run_records SET recorded_at = now() - interval '3 days' WHERE run = %s",
        (runs[2].run,),
    )
    await written(store, RECONCILER, stage("work", 101))
    await written(store, RECONCILER, stage("work", 102))
    await written(store, RECONCILER, replace(stage("assess", 103), urgent=True))
    plain = await written(store, SESSION, step(104))
    await written(store, SESSION, step(105, not_before=now + timedelta(days=1)))
    await written(store, SESSION, step(106, after=(plain.id,)))
    await written(store, SESSION, choice(107, "cool it", "leave it", urgent=True))
    usage = {
        "w5": {"points": 41.5, "resets_at": (now + timedelta(hours=3, minutes=1)).isoformat()},
        "w7": {"points": 12},
    }
    await ticked(store, now - timedelta(minutes=9), gate="start-limit", usage=usage)
    await ticked(store, now - timedelta(minutes=2), gate="start-limit", usage=usage)

    page = await page_of(settings, store, FACTORY)
    # The age of what the board holds, and of what the tick reported.
    assert "Read from the board's claims, items and run records: " in page
    assert "UTC (just now)" in page
    assert "UTC (2 min ago)" in page
    assert "Not paused." in page

    windows = group_of(page, "Usage windows")
    assert "5-hour: <strong>41.5</strong> points, resets " in windows
    assert "UTC (in 3 h)" in windows
    assert "Weekly: <strong>12</strong> points</li>" in windows

    gates = group_of(page, "Queue and gates")
    # The gate has held since the first of the two passes.
    assert "Last action: <strong>none</strong>. Gate: <strong>start-limit</strong>, since" in gates
    assert "UTC (9 min ago)" in gates
    first, second = gates.split("<li>")[1:]
    assert first.startswith("assess: <strong>1</strong> ready, 1 urgent, the oldest written")
    assert second.startswith("work: <strong>2</strong> ready, the oldest written")

    waiting = group_of(page, "Waiting on the operator, in numbers")
    assert "<strong>2</strong> can be done now, the oldest written" in waiting
    assert "Of 4 open: 1 urgent, 1 deferred, 1 waiting on another item." in waiting

    spent = group_of(page, "Throughput and cost")
    assert "Counts the runs recorded since" in spent
    assert "UTC (3 d ago)" in spent.split("<h3>", 1)[0]
    day, week = spent.split("<h3>")[1:]
    assert "<strong>review</strong>: 2 runs (gave-up 1, ready 1), 42 min, $1.25" in day
    assert "$1.25 (1 without a cost), 2.0 points" in day
    assert "Models: model-a 1, not named 1" in day
    assert "<strong>all</strong>: 3 runs (ready 2, gave-up 1), 47 min, $3.25" in week
    assert "$3.25 (1 without a cost), 3.0 points" in week


async def test_the_factory_page_shows_the_pause_and_a_pass_no_gate_held(
    settings: ServerSettings, store: Store
) -> None:
    await store.set_pause(OPERATOR, "The press is on fire")
    await ticked(store, datetime.now(UTC))
    page = await page_of(settings, store, FACTORY)
    assert f"by {OPERATOR.identity}: The press is on fire" in page
    assert "[paused]" in page
    assert "<strong>start</strong>. No gate, since" in group_of(page, "Queue and gates")
    assert "No usage reading." in group_of(page, "Usage windows")


async def test_the_factory_page_names_an_incident_s_pause_s_incidents_and_merges(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    await store.pause_for_incident(HOLDER, held.id, REPO, 202, f"The merge broke it {HOSTILE}")
    page = await page_of(settings, store, FACTORY)
    assert f"by {HOLDER.identity}: The merge broke it {ESCAPED}" in page
    link = f'<a href="https://github.com/{REPO}/pull/202">{REPO}#202</a>'
    assert f"For incident {held.id}, which blames {link}" in page

    # The operator's pause over it names none.
    await store.set_pause(OPERATOR, "The press is on fire")
    page = await page_of(settings, store, FACTORY)
    assert f"by {OPERATOR.identity}: The press is on fire" in page
    assert "For incident" not in page


LINE = ["assess", "plan", "work", "review", "deploy-check"]
BESIDE = ["retro", "health", "digest", "incident", "approver", "postmortem"]


def stations_of(page: str) -> dict[str, str]:
    """Each stage's part of Floor, in the page's order."""
    parts = page.split('id="stage-')[1:]
    return {part.split('"', 1)[0]: part.split("</li>", 1)[0] for part in parts}


def crates_of(html: str) -> dict[str, str]:
    """The classes of each item in this part of Floor, by the item's ID, in its order."""
    found = re.findall(r'<(?:a|span) id="item-(\w+)" class="([^"]*)"', html)
    return {item_id: classes for item_id, classes in found}


async def test_floor_shows_each_stage_s_item_its_time_against_the_cap_and_its_queue(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    await store.report_issues(RECONCILER, [REPO], [reported(101, "Oil the press")])
    going = await running(store, "20260101-review-01", "tokyo", 202)
    await work_on(store, 101)
    for run, minutes in (("20260101-review-01", 45), ("20260101-work-01", 12)):
        conn.execute(
            "UPDATE claims SET claimed_at = claimed_at - make_interval(mins => %(minutes)s), "
            "expires_at = expires_at - make_interval(mins => %(minutes)s) WHERE run = %(run)s",
            {"minutes": minutes, "run": run},
        )
    plain = await written(store, RECONCILER, stage("work", 102))
    urgent = await written(store, RECONCILER, replace(stage("work", 103), urgent=True))
    assess = await written(store, RECONCILER, stage("assess", 104))
    # Not a run's to start on yet, and the merge script's.
    ahead = datetime.now(UTC) + timedelta(days=1)
    await written(store, RECONCILER, replace(stage("work", 105), not_before=ahead))
    await written(store, RECONCILER, replace(stage("merge"), subject=pr(203)))

    page = await page_of(settings, store, FLOOR)
    assert "<title>Floor - Factory board</title>" in page
    assert "Running: 2 runs going, 3 queued." in page
    stations = stations_of(page)
    assert list(stations) == LINE + BESIDE

    def heading(name: str) -> str:
        return words_of(stations[name].split("<h3>", 1)[1].split("</h3>", 1)[0])

    # What it works on is in the machine, and what it has queued on the belt.
    machine, belt = stations["work"].split('<div class="belt">')
    assert ">repo#101</a>" in machine
    assert f'href="https://github.com/{REPO}/issues/101"' in machine
    assert list(crates_of(belt)) == [urgent.id, plain.id]
    assert ">repo#103 [urgent]</a>" in belt
    assert heading("work") == "work 2 queued"
    assert '<progress max="30" value="12"' in stations["work"]
    assert "12 of 30 min: Oil the press</p>" in stations["work"]

    # A run past its cap fills the bar and no more. It has no title: its issue is not known.
    assert list(crates_of(stations["review"])) == [going.id]
    assert '<progress max="30" value="30"' in stations["review"]
    assert "45 of 30 min <strong>[ran out]</strong></p>" in stations["review"]

    # A stage without a run is idle, whether it has a queue or not.
    assert heading("assess") == "assess idle, 1 queued"
    assert list(crates_of(stations["assess"])) == [assess.id]
    for name in set(stations) - {"work", "review", "assess"}:
        assert heading(name) == f"{name} idle"
        assert crates_of(stations[name]) == {}
        assert "<progress" not in stations[name]


async def test_floor_has_the_operator_s_items_in_the_tray_and_marks_a_stream_s_items_alike(
    settings: ServerSettings, store: Store
) -> None:
    await store.report_issues(
        RECONCILER,
        [REPO],
        [
            reported(10, "Widget press"),
            reported(11, "Cool the press", 10),
            reported(12, "Oil the press", 10),
            reported(20, "Widget belt"),
            reported(21, "Mend the belt", 20),
            reported(30, "Paint the door"),
        ],
    )
    # A run on issue 11 opened pull request 202, which is now in review; 204 is nobody's.
    await work_on(store, 11)
    (claim,) = await store.running_claims(OPERATOR)
    opened = {"outcome": "ready", "pr": {"repo": REPO, "number": 202}}
    await store.close_item(RUN, claim.item_id, Resolution.DONE, opened)
    review = await running(store, "20260101-review-01", "tokyo", 202)
    unknown = await written(store, RECONCILER, replace(stage("review"), subject=pr(204)))
    fields = {"kind": "deploy-check", "issues": [{"repo": REPO, "number": 21}]}
    check = await written(
        store, RECONCILER, replace(stage("deploy-check"), subject=pr(205), fields=fields)
    )
    queued = await written(store, RECONCILER, stage("work", 12))

    decision = await written(store, SESSION, choice(12, "cool it", "leave it"))
    approval = await written(store, SESSION, merge_for(206, 21))
    alone = await written(store, SESSION, step(30))
    urgent = await written(store, SESSION, step(10, urgent=True))
    ahead = datetime.now(UTC) + timedelta(days=1)
    await written(store, SESSION, step(11, not_before=ahead))
    await written(store, SESSION, step(11, after=(alone.id,)))

    page = await page_of(settings, store, FLOOR)
    tray = page.split('<section class="tray">', 1)[1].split("</section>", 1)[0]
    assert list(crates_of(tray)) == [urgent.id, decision.id, approval.id, alone.id]
    assert "<h2>Waiting on you: 4</h2>" in tray
    assert "2 more: deferred, or waiting on another item." in tray
    # A tap leads to the item on You, where its command is.
    assert f'href="{PAGE}#item-{decision.id}"' in tray

    press, belt = "crate c1", "crate c2"
    assert crates_of(page) == {
        urgent.id: f"{press} hot",
        decision.id: press,
        queued.id: press,
        # By the run that opened the pull request.
        review.id: press,
        approval.id: belt,
        # By the issue it lists.
        check.id: belt,
        alone.id: "crate",
        unknown.id: "crate",
    }
    # The colour is not all that tells them apart.
    assert "<b>A</b> repo#202</a>" in page
    assert "<b>B</b> repo#206</a>" in tray
    assert "0 of 30 min: Cool the press</p>" in page
    marks = page.split('<ul class="marks">', 1)[1].split("</ul>", 1)[0].split("<li>")[1:]
    assert [words_of(mark) for mark in marks] == ["A Widget press repo#10", "B Widget belt repo#20"]


async def test_floor_gives_each_stream_a_letter_when_the_colours_run_out(
    settings: ServerSettings, store: Store
) -> None:
    parents = [10 * number for number in range(1, STREAM_COLOURS + 2)]
    issues = [
        entry
        for parent in parents
        for entry in (reported(parent, f"Part {parent}"), reported(parent + 1, "Do it", parent))
    ]
    await store.report_issues(RECONCILER, [REPO], issues)
    items = [await written(store, RECONCILER, stage("work", parent + 1)) for parent in parents]
    page = await page_of(settings, store, FLOOR)
    classes = crates_of(page)
    assert [classes[item.id] for item in items] == [
        *(f"crate c{number}" for number in range(1, STREAM_COLOURS + 1)),
        "crate c1",
    ]
    letters = re.findall(r'id="item-\w+"[^>]*><b>(\w+)</b>', page)
    assert letters == list("ABCDEFGHIJ")[: len(parents)]
    # The stylesheet has each colour, and no other.
    css = (Path(overview.__file__).parent / "templates" / "board.css").read_text(encoding="utf-8")
    assert re.findall(r"^\.c(\d+) ", css, re.MULTILINE) == [
        str(number) for number in range(1, STREAM_COLOURS + 1)
    ]


async def test_floor_shows_a_run_on_neither_an_issue_nor_a_pull_request(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    incident = stations_of(await page_of(settings, store, FLOOR))["incident"]
    assert list(crates_of(incident)) == [held.id]
    assert "idle" not in incident
    # An alert has no page to lead to.
    assert "href=" not in incident


def replay_of(page: str) -> tuple[dict[str, str], list[dict[str, str]]]:
    """The data of Floor's replay as the page has it, escapes and all: its own, and each run's."""
    section = page.split('id="replay"', 1)[1].split("</section>", 1)[0]
    own, _, listed = section.partition("<ol hidden>")
    data = [
        {name: value for name, value in re.findall(r'data-(\w+)="([^"]*)"', part)}
        for part in (own, *listed.split("<li ")[1:])
    ]
    return data[0], data[1:]


def went(conn: psycopg.Connection, run: str, began: int, ended: int | None = None) -> None:
    """Move time: the run began this many minutes ago with a cap of 30, and ended this many
    minutes ago or is still going."""
    conn.execute(
        "UPDATE claims SET claimed_at = now() - make_interval(mins => %(began)s), "
        "expires_at = now() - make_interval(mins => %(began)s) + interval '40 minutes', "
        "ended_at = now() - make_interval(mins => %(ended)s::int) WHERE run = %(run)s",
        {"began": began, "ended": ended, "run": run},
    )


async def test_floor_s_replay_holds_the_claims_of_the_last_hours(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    # Issue 12 has closed, so only the Order list of its parent still names it.
    order = (planned(1, "Oil the press", 12, closed=True),)
    await store.report_issues(
        RECONCILER,
        [REPO],
        [reported(10, "Widget press", order=order), reported(11, f"Cool {HOSTILE}", 10)],
    )
    # A run on issue 11 opened pull request 202, which a run reviews now.
    await work_on(store, 11)
    (claim,) = await store.running_claims(OPERATOR)
    opened = {"outcome": "ready", "pr": {"repo": REPO, "number": 202}}
    await store.close_item(RUN, claim.item_id, Resolution.DONE, opened)
    went(conn, "20260101-work-01", 150, 100)
    await running(store, "20260101-review-01", "tokyo", 202)
    went(conn, "20260101-review-01", 12)
    # One that was going when the window began, and one that had ended by then.
    for run, seat, number, began, ended in (
        ("20260101-review-02", "seoul", 203, 7 * 60, 5 * 60),
        ("20260101-review-03", "hanoi", 204, 8 * 60, 6 * 60 + 5),
    ):
        item = await running(store, run, seat, number)
        await store.release_claim(DISPATCHER, item.id, "stopped")
        went(conn, run, began, ended)
    done = await written(store, RECONCILER, replace(stage("assess", 12), urgent=True))
    await store.claim_item(
        DISPATCHER, done.id, "20260101-assess-01", 30, "hash-1", seat="cairo", seat_type="normal"
    )
    await store.release_claim(DISPATCHER, done.id, "stopped")
    went(conn, "20260101-assess-01", 90, 80)

    page = await page_of(settings, store, FLOOR)
    window, runs = replay_of(page)
    until = int(window["until"])
    assert until - int(window["since"]) == 6 * 60 * 60

    # In the order they began, each with the minutes before now that it began and ended.
    def ago(run: dict[str, str]) -> tuple[int, int]:
        return round((until - int(run["start"])) / 60), round((until - int(run["end"])) / 60)

    assert [(run["stage"], *ago(run)) for run in runs] == [
        ("review", 420, 300),
        ("work", 150, 100),
        ("assess", 90, 80),
        ("review", 12, 0),
    ]
    assert {run["cap"] for run in runs} == {"30"}
    other, work, assess, review = runs
    # The runs on issue 11 and on its pull request have one crate, with the stream's mark.
    crate = {"crate": f"{REPO}#11", "label": "repo#11", "letter": "A", "colour": "1"}
    title = {"title": f"Cool {ESCAPED}", "urgent": "no"}
    for run in (work, review):
        assert run.items() >= (crate | title).items()
    # So has the closed issue, whose title is not known any more.
    closed = {"crate": f"{REPO}#12", "label": "repo#12", "title": "", "urgent": "yes"}
    assert assess.items() >= (closed | {"letter": "A", "colour": "1"}).items()
    # A pull request that no run opened is its own crate, and in no stream.
    alone = {"crate": f"pr {REPO}#203", "label": "repo#203", "letter": "", "colour": ""}
    assert other.items() >= alone.items()
    assert "one crate for each issue" in page


async def test_floor_s_replay_is_hidden_until_the_script_shows_it(
    settings: ServerSettings, store: Store
) -> None:
    page = await page_of(settings, store, FLOOR)
    assert 'id="replay"' not in page
    assert "No run in the last 6 hours, so there is nothing to replay." in page
    await running(store, "20260101-review-01", "tokyo", 202)
    page = await page_of(settings, store, FLOOR)
    (section,) = re.findall(r'<section [^>]*id="replay"[^>]*>', page)
    assert section.endswith(" hidden>")
    assert "nothing to replay" not in page


async def test_a_stored_status_that_does_not_read_as_one_does_not_cost_the_page(
    settings: ServerSettings, store: Store
) -> None:
    await running(store, "20260101-review-01", "tokyo", 202)
    await store.report_status(DISPATCHER, datetime.now(UTC), "seat", {"later": "shape"})
    page = await page_of(settings, store, FACTORY)
    assert "status can't be read any more" in page
    assert "Gate: <strong>seat</strong>, since" in group_of(page, "Queue and gates")
    assert "<strong>tokyo</strong>" in group_of(page, "Seats")


async def test_text_an_agent_wrote_is_escaped(settings: ServerSettings, store: Store) -> None:
    command = await written(store, SESSION, step(101, command=f"echo {HOSTILE}"))
    fields = {"kind": "session", "summary": f"Ask {HOSTILE}", "prompt": f"Look {HOSTILE}"}
    prompt = await written(store, SESSION, for_operator(102, fields, machine="pilot"))
    options = await written(store, SESSION, choice(103, f"take {HOSTILE}", "leave it"))
    fields = {"kind": "decision", "summary": f"Pick {HOSTILE}", "options": ["cool it", "leave it"]}
    question = await written(store, SESSION, for_operator(104, fields))
    elsewhere = {"machine": "other", "place": f"shed {HOSTILE}", "summary": f"Oil {HOSTILE}"}
    steps = await written(store, SESSION, by_the_book(106, f"Oil it {HOSTILE}", **elsewhere))
    now = datetime.now(UTC)
    order = (planned(1, f"Sell {HOSTILE}"),)
    issues = [
        NewSnapshotIssue(
            REPO, 10, f"Press {HOSTILE}", now, "queue", f"for {HOSTILE}", order_list=order
        ),
        # So the issue above is the stream of the decision on this one.
        NewSnapshotIssue(REPO, 103, "Cool it", now, "queue", "ready", (), 10),
        # And this one is a stream's, and the last one no stream's.
        NewSnapshotIssue(REPO, 104, f"Oil {HOSTILE}", now, "queue", "ready", (), 10),
        NewSnapshotIssue(REPO, 105, "Wait", now, "parked", f"till {HOSTILE}"),
    ]
    await store.report_issues(RECONCILER, [REPO], issues)
    await store.set_pause(OPERATOR, f"Stop {HOSTILE}")

    # page_of finds no `<script` in any of them but Floor's own.
    you = await page_of(settings, store)
    assert f"echo {ESCAPED}" in entry_of(you, command)
    assert f"Ask {ESCAPED}" in entry_of(you, prompt)
    assert f"Look {ESCAPED}" in entry_of(you, prompt)
    assert f"take {ESCAPED}" in entry_of(you, options)
    for text in ("<strong>Oil it", "shed", "Oil"):
        assert f"{text} {ESCAPED}" in entry_of(you, steps)
    decide = await page_of(settings, store, DECIDE)
    assert f"take {ESCAPED}" in entry_of(decide, options)
    assert f"Pick {ESCAPED}" in entry_of(decide, question)
    assert f"<h2>Press {ESCAPED} " in decide
    streams = await page_of(settings, store, STREAMS)
    # A chunk's text is on the line as the next one, and in the list.
    for text in ("Press", "Oil", "Pick", "till", "Next is 1: Sell", "<li>1. Sell"):
        assert f"{text} {ESCAPED}" in streams
    await store.lift_pause(OPERATOR)
    await work_on(store, 104)
    floor = await page_of(settings, store, FLOOR)
    # The title of the item a stage works on, and of its work stream.
    for text in ("Oil", "Press"):
        assert f"{text} {ESCAPED}" in floor
    await store.set_pause(OPERATOR, f"Stop {HOSTILE}")
    issues_page = await page_of(settings, store, ISSUES)
    assert f"Press {ESCAPED}" in issues_page
    assert f"for {ESCAPED}" in issues_page
    assert f"Stop {ESCAPED}" in await page_of(settings, store, FACTORY)


async def test_an_item_that_does_not_fit_its_kind_does_not_cost_the_page(
    settings: ServerSettings, store: Store
) -> None:
    # The helper's item has no summary and no kind in its fields.
    misfit = await written(store, SESSION, manual(101))
    good = await written(store, SESSION, step(102))
    page = await page_of(settings, store)
    assert shown(page) == [misfit.id, good.id]
    assert "do not fit its kind" in entry_of(page, misfit)
    assert ">make widgets</pre>" in entry_of(page, good)

    # Nor a decision that has no summary: it is listed by what it is about.
    unread = await written(store, SESSION, keyed())
    page = await page_of(settings, store, DECIDE)
    assert streams_of(page) == {"Other": [unread.id]}
    assert "finding:widget-press-hot</h3>" in entry_of(page, unread)
    assert "do not fit its kind" in entry_of(page, unread)


async def test_an_empty_store_shows_pages_that_say_so(
    settings: ServerSettings, store: Store
) -> None:
    page = await page_of(settings, store)
    assert "<h1>Nothing needs you now</h1>" in page
    assert "Nothing waits on the operator." in page
    assert "<h1>No open decision</h1>" in await page_of(settings, store, DECIDE)
    assert "No issue snapshot yet" in await page_of(settings, store, ISSUES)
    page = await page_of(settings, store, STREAMS)
    assert "<h1>No open stream</h1>" in page
    assert "No issue snapshot yet" in page
    page = await page_of(settings, store, FLOOR)
    assert "Running: no runs going, 0 queued." in page
    assert "<h2>Waiting on you: 0</h2>" in page
    assert "No item here is in a work stream." in page
    assert "No issue snapshot yet" in page

    page = await page_of(settings, store, FACTORY)
    assert "No item is ready for a run." in page
    assert "No tick status yet" in page
    assert "Not paused." in page
    assert "No run is going." in page
    assert "No usage reading." in page
    assert "No gate reported." in page
    assert "The queue is empty." in page
    assert "<strong>0</strong> can be done now. Of 0 open" in page
    assert "No run record yet" in page


async def test_nothing_is_read_for_a_signed_out_browser_or_off_the_private_route(
    settings: ServerSettings, store: Store
) -> None:
    await written(store, SESSION, step(101))
    await written(store, RECONCILER, stage("work", 102))
    title = NewSnapshotIssue(REPO, 10, "Widget press", datetime.now(UTC), "queue", "ready")
    await store.report_issues(RECONCILER, [REPO], [title])
    await running(store, "20260101-review-01", "tokyo", 202)
    await ticked(store, datetime.now(UTC), gate="start-limit")
    await store.set_pause(OPERATOR, "The widget press is on fire")
    readers: list[Caller] = []

    async def read(caller: Caller, now: datetime) -> Overview:
        readers.append(caller)
        return await overview.read(store, caller, now)

    async with served(settings, read=read) as client:
        signed_out = [await get(client, path, PRIVATE) for path in PATHS]
        off_route = [
            await get(client, path, headers, signed_in())
            for path in PATHS
            for headers in NOT_PRIVATE
        ]
        assert readers == []
        pages = [(await get(client, path, PRIVATE, signed_in())).text for path in PAGES]
    # The same store, read once for each page, as the member who signed in.
    assert readers == [Caller(Tier.OPERATOR, "human:olive")] * len(PAGES)
    kept = (REPO, "idget", "tokyo", "start-limit")
    assert all(any(text in page for page in pages) for text in kept)
    # Each page and the login start the sign-in; the stylesheet and the script are the same for
    # everyone.
    statuses = [response.status_code for response in signed_out]
    assert dict(zip(PATHS, statuses, strict=True)) == {
        **dict.fromkeys((*PAGES, LOGIN), 302),
        STYLESHEET: 200,
        SCRIPT: 200,
        CALLBACK: 400,
    }
    assert {response.status_code for response in off_route} == {404}
    for response in signed_out + off_route:
        assert_secured(response)
        assert not any(text in response.text for text in kept)


@pytest.mark.parametrize("path", PAGES)
async def test_a_database_that_can_t_be_read_is_a_503_that_says_no_more(
    settings: ServerSettings, path: str
) -> None:
    async def read(caller: Caller, now: datetime) -> Overview:
        raise psycopg.OperationalError("connection to widget-db failed")

    async with served(settings, read=read) as client:
        response = await get(client, path, PRIVATE, signed_in())
    assert response.status_code == 503
    assert_secured(response)
    assert "widget-db" not in response.text


@pytest.mark.parametrize(
    "seconds, text",
    [
        (0, "just now"),
        (-59, "just now"),
        (59, "in less than 1 min"),
        (-60, "1 min ago"),
        (3599, "in 59 min"),
        (-3600, "1 h ago"),
        (-86399, "23 h ago"),
        (86400, "in 1 d"),
        (-10 * 86400, "10 d ago"),
    ],
)
def test_a_relative_time_is_in_its_largest_whole_unit(seconds: int, text: str) -> None:
    now = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
    assert overview.relative(now + timedelta(seconds=seconds), now) == text


def test_a_time_is_shown_in_utc() -> None:
    now = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
    at = datetime.fromisoformat("2026-01-01T06:30:00+01:00")
    assert overview.stamp(at, now) == "2026-01-01 05:30 UTC (2 h ago)"
