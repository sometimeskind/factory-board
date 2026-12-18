"""The overview page's browser sign-in, against a stub Pocket ID over HTTP: the code flow
with PKCE, the ID token's check, the session cookie, and the page paths' gate.

Every key, token, name and URL here is invented.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import threading
import time
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qs, urlencode

import httpx
import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastmcp import FastMCP
from key_value.aio.stores.memory import MemoryStore

from factory_board.auth import build_auth
from factory_board.config import ServerSettings
from factory_board.web import (
    CALLBACK,
    LOGIN,
    LOGIN_COOKIE,
    PAGE,
    PATHS,
    SESSION_COOKIE,
    SESSION_SECONDS,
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
    threading.Thread(target=server.serve_forever, daemon=True).start()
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


@asynccontextmanager
async def served(
    settings: ServerSettings, clock: Callable[[], float] = time.time, *, proxy: bool = False
) -> AsyncGenerator[httpx.AsyncClient]:
    """The pages on a FastMCP app, over ASGI; with `proxy`, beside the real login proxy."""
    if proxy:
        auth, _ = build_auth(settings, MemoryStore())
        mcp = FastMCP("test", auth=auth)
    else:
        mcp = FastMCP("test")
    add_pages(mcp, settings, clock)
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


def assert_secured(response: httpx.Response) -> None:
    policy = response.headers["content-security-policy"]
    assert "unsafe-inline" not in policy
    assert "unsafe-eval" not in policy
    assert "script-src 'none'" in policy
    assert "default-src 'none'" in policy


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


@pytest.mark.parametrize("path", [PAGE, LOGIN])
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


# --- The page ---------------------------------------------------------------------------


def test_the_page_escapes_the_username() -> None:
    page = render_page('<script>alert("x")</script>')
    assert "<script>" not in page
    assert "&lt;script&gt;" in page
