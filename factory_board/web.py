"""The overview pages and their browser sign-in.

The operator signs in to the pages with an authorization-code flow against Pocket ID, with
the board's own client and a callback of its own, and gets a short-lived signed cookie. The
member check is the MCP operator tier's: the user must be in `operator_group`.

The page paths, all under `PREFIX`:

- `/board` (You), `/board/floor`, `/board/streams`, `/board/decide`, `/board/issues` and
  `/board/factory`: the pages. Signed out, each starts the sign-in.
- `/board/board.css`: the pages' stylesheet. It holds no board data and needs no sign-in.
- `/board/login`: starts the sign-in.
- `/board/callback`: where Pocket ID sends the browser back. The operator adds
  `<FACTORY_BOARD_BASE_URL>/board/callback` to the client's callback URLs.

On every page path, and before anything else:

- With no session key configured, the answer is 404: the pages are off.
- A request whose route header is not exactly `private` gets 404, so the pages are served on
  the private route only, and nothing off it is ever sent on to Pocket ID.

What the pages show is read by factory_board/overview.py, as the signed-in operator, and only
for them. The pages only read: they have no form.

Every page response carries `SECURITY_HEADERS`, among them a Content-Security-Policy that
allows no script, and no style but the board's own stylesheet. The MCP endpoint and its auth
(factory_board/auth.py) know nothing of this module.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from typing import Any, cast
from urllib.parse import quote, urlencode

import httpx
import jwt
import psycopg
from fastmcp import FastMCP
from jinja2 import Environment, PackageLoader, select_autoescape
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from factory_board.config import ServerSettings
from factory_board.overview import Overview, relative, stamp
from factory_board.store import Caller, StoreError, Tier

log = logging.getLogger(__name__)

PREFIX = "/board"
# You, the first page: where a sign-in ends.
PAGE = PREFIX
FLOOR = f"{PREFIX}/floor"
STREAMS = f"{PREFIX}/streams"
DECIDE = f"{PREFIX}/decide"
ISSUES = f"{PREFIX}/issues"
FACTORY = f"{PREFIX}/factory"
STYLESHEET = f"{PREFIX}/board.css"
LOGIN = f"{PREFIX}/login"
CALLBACK = f"{PREFIX}/callback"
# Each page's template. These show board data, so they need the session.
PAGES = {
    PAGE: "you.html",
    FLOOR: "floor.html",
    STREAMS: "streams.html",
    DECIDE: "decide.html",
    ISSUES: "issues.html",
    FACTORY: "factory.html",
}
PATHS = (*PAGES, STYLESHEET, LOGIN, CALLBACK)

# The session: the username and its expiry, signed with the session key.
SESSION_COOKIE = "board_session"
SESSION_SECONDS = 8 * 60 * 60
# The pre-login cookie: the state, nonce and PKCE verifier of one sign-in, signed the same way.
LOGIN_COOKIE = "board_login"
LOGIN_SECONDS = 10 * 60
# Each cookie's MAC covers what it is for, so one is never taken for the other.
_SESSION = "session"
_LOGIN = "login"

SCOPES = "openid profile groups"
# Asymmetric only: never `none`, never an HMAC algorithm keyed with something public. Each with
# the JWK key type it verifies with (RFC 7518 3.1, RFC 8037 3.1).
KEY_TYPES = {
    **dict.fromkeys(("RS256", "RS384", "RS512", "PS256", "PS384", "PS512"), "RSA"),
    **dict.fromkeys(("ES256", "ES384", "ES512"), "EC"),
    "EdDSA": "OKP",
}
ALGORITHMS = frozenset(KEY_TYPES)
LEEWAY_SECONDS = 30
HTTP_TIMEOUT_SECONDS = 10.0

# No script, no inline style, nothing from elsewhere: a page is its HTML and STYLESHEET.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'none'; style-src 'self'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "Cache-Control": "no-store",
    # The callback's URL carries the code: it is never sent on as a referrer.
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

# A username as factory_board/auth.py takes it for `human:<username>`.
USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")

_TEMPLATES = Environment(
    loader=PackageLoader("factory_board", "templates"),
    autoescape=select_autoescape(default=True, default_for_string=True),
)
# The paths the templates link to.
_LINKS = {
    "you": PAGE,
    "floor": FLOOR,
    "streams": STREAMS,
    "decide": DECIDE,
    "issues": ISSUES,
    "factory": FACTORY,
    "stylesheet": STYLESHEET,
}
_CSS = (files("factory_board") / "templates" / "board.css").read_text(encoding="utf-8")


# Reads the pages' data as the caller, at the time given (factory_board/overview.py).
type Reader = Callable[[Caller, datetime], Awaitable[Overview]]


def render_page(path: str, username: str, overview: Overview, lobby_url: str | None = None) -> str:
    """The page at `path` for a signed-in member. The template escapes every value. Without
    `lobby_url` no decision has a link to the lobby."""

    def when(at: datetime) -> str:
        return stamp(at, overview.read_at)

    def ago(at: datetime) -> str:
        return relative(at, overview.read_at)

    return _TEMPLATES.get_template(PAGES[path]).render(
        path=path,
        links=_LINKS,
        username=username,
        overview=overview,
        lobby_url=lobby_url,
        when=when,
        ago=ago,
    )


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class Signer:
    """Signs a cookie's value with the session key (HMAC-SHA256), and opens it again."""

    def __init__(self, key: str) -> None:
        self._key = key.encode()

    def _mac(self, purpose: str, payload: str) -> str:
        message = f"{purpose}.{payload}".encode()
        return _b64(hmac.new(self._key, message, hashlib.sha256).digest())

    def sign(self, purpose: str, data: dict[str, Any]) -> str:
        """`data` must hold `exp`, the Unix time it stops counting."""
        payload = _b64(json.dumps(data, separators=(",", ":"), sort_keys=True).encode())
        return f"{payload}.{self._mac(purpose, payload)}"

    def open(self, purpose: str, value: str | None, now: float) -> dict[str, Any] | None:
        """What the value holds, or None when it is absent, tampered with, signed for another
        purpose or expired."""
        if not value:
            return None
        payload, dot, mac = value.partition(".")
        if not dot or not _same(mac, self._mac(purpose, payload)):
            return None
        try:
            data: object = json.loads(_unb64(payload))
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        opened = cast(dict[str, Any], data)
        expires = opened.get("exp")
        if not isinstance(expires, int) or isinstance(expires, bool) or expires <= now:
            return None
        return opened


class SignInError(Exception):
    """A sign-in that can't go on: the status to answer with, and why."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class Provider:
    """The parts of Pocket ID's discovery document the sign-in uses."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


def _text(document: dict[str, Any], name: str) -> str:
    value = document.get(name)
    if not isinstance(value, str) or not value:
        raise SignInError(502, f"Pocket ID's discovery document has no {name}")
    return value


class PocketId:
    """The board's client at Pocket ID: discovery, the code exchange and the ID token's
    check. The discovery document and the key set are read once and kept; an ID token
    signed with a key the set does not hold reads the set again, once."""

    def __init__(self, config_url: str, client_id: str, client_secret: str) -> None:
        self._config_url = config_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._provider: Provider | None = None
        self._keys: list[jwt.PyJWK] | None = None

    async def _get(self, url: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                response = await client.get(url)
            response.raise_for_status()
            document: object = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SignInError(502, f"could not read {url} from Pocket ID") from exc
        if not isinstance(document, dict):
            raise SignInError(502, f"{url} from Pocket ID is not a JSON object")
        return cast(dict[str, Any], document)

    async def provider(self) -> Provider:
        if self._provider is None:
            document = await self._get(self._config_url)
            self._provider = Provider(
                issuer=_text(document, "issuer"),
                authorization_endpoint=_text(document, "authorization_endpoint"),
                token_endpoint=_text(document, "token_endpoint"),
                jwks_uri=_text(document, "jwks_uri"),
            )
        return self._provider

    async def exchange(self, code: str, redirect_uri: str, verifier: str) -> str:
        """The ID token for this code, with the client secret and the PKCE verifier."""
        provider = await self.provider()
        # client_secret_basic: the ID and the secret are form-encoded first (RFC 6749 2.3.1).
        username = quote(self._client_id, safe="")
        password = quote(self._client_secret, safe="")
        auth = httpx.BasicAuth(username, password)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
                response = await client.post(provider.token_endpoint, data=form, auth=auth)
            if response.status_code != 200:
                raise SignInError(502, f"Pocket ID refused the code ({response.status_code})")
            answer: object = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SignInError(502, "could not exchange the code at Pocket ID") from exc
        if not isinstance(answer, dict):
            raise SignInError(502, "Pocket ID's token response is not a JSON object")
        id_token = cast(dict[str, Any], answer).get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise SignInError(502, "Pocket ID's token response has no ID token")
        return id_token

    async def _read_keys(self) -> list[jwt.PyJWK]:
        provider = await self.provider()
        listed = (await self._get(provider.jwks_uri)).get("keys")
        if not isinstance(listed, list):
            raise SignInError(502, "Pocket ID's key set has no keys")
        keys: list[jwt.PyJWK] = []
        for entry in cast(list[Any], listed):
            if not isinstance(entry, dict):
                continue
            try:
                keys.append(jwt.PyJWK(cast(dict[str, Any], entry)))
            except (jwt.PyJWTError, ValueError, KeyError, TypeError):
                # A key of a type this check can't use is no key to it.
                continue
        return keys

    async def _key(self, kid: str | None, refresh: bool) -> jwt.PyJWK | None:
        if self._keys is None or refresh:
            self._keys = await self._read_keys()
        keys = self._keys
        if kid is None:
            return keys[0] if len(keys) == 1 else None
        return next((key for key in keys if key.key_id == kid), None)

    async def verify(self, id_token: str, nonce: str) -> dict[str, Any]:
        """The ID token's claims, once its signature (against Pocket ID's key set), issuer,
        audience, expiry and nonce are checked."""
        provider = await self.provider()
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise SignInError(401, "the ID token is not a JWT") from exc
        algorithm = header.get("alg")
        if not isinstance(algorithm, str) or algorithm not in ALGORITHMS:
            raise SignInError(401, "the ID token is not signed with an allowed algorithm")
        kid = header.get("kid")
        if kid is not None and not isinstance(kid, str):
            raise SignInError(401, "the ID token's key ID is not a string")
        key = await self._key(kid, refresh=False) or await self._key(kid, refresh=True)
        if key is None:
            raise SignInError(401, "the ID token's key is not in Pocket ID's key set")
        # PyJWT raises TypeError, not one of its own errors, for a key of another type.
        if key.key_type != KEY_TYPES[algorithm]:
            raise SignInError(401, "the ID token's algorithm does not fit its key's type")
        try:
            claims: dict[str, Any] = jwt.decode(
                id_token,
                key.key,
                algorithms=[algorithm],
                audience=self._client_id,
                issuer=provider.issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "nonce"]},
            )
        except jwt.PyJWTError as exc:
            raise SignInError(401, f"the ID token was refused ({type(exc).__name__})") from exc
        audience = claims.get("aud")
        # Issued to several parties, it must say it is ours (OIDC Core 3.1.3.7).
        several = isinstance(audience, list) and len(cast(list[Any], audience)) > 1
        if several and claims.get("azp") != self._client_id:
            raise SignInError(401, "the ID token was issued to another client")
        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not _same(token_nonce, nonce):
            raise SignInError(401, "the ID token's nonce is not this sign-in's")
        return claims


def _secured(response: Response) -> Response:
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


def _set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    response.headers.append(
        "set-cookie",
        f"{name}={value}; Max-Age={max_age}; Path={PREFIX}; Secure; HttpOnly; SameSite=Lax",
    )


def _clear_cookie(response: Response, name: str) -> None:
    _set_cookie(response, name, "", 0)


def _plain(status: int, text: str) -> Response:
    return _secured(PlainTextResponse(text, status_code=status))


def _not_found() -> Response:
    return _plain(404, "Not Found")


def _challenge(verifier: str) -> str:
    return _b64(hashlib.sha256(verifier.encode()).digest())


class Pages:
    """The page paths' handlers. `read` reads what the pages show. `clock` is the time the
    cookies are signed and checked at, and a page is read at."""

    def __init__(
        self, settings: ServerSettings, read: Reader, clock: Callable[[], float] = time.time
    ) -> None:
        self._read = read
        self._route_header = settings.route_header
        self._operator_group = settings.operator_group
        self._client_id = settings.oidc_client_id
        self._lobby_url = settings.lobby_url
        self._signer = None if settings.session_key is None else Signer(settings.session_key)
        self._clock = clock
        self._callback_url = settings.base_url.rstrip("/") + CALLBACK
        self._pocket_id = PocketId(
            settings.oidc_config_url, settings.oidc_client_id, settings.oidc_client_secret
        )

    def _open(self, request: Request) -> Signer | None:
        """The signer, when this request may reach a page at all: the pages are configured and
        the route header is exactly one `private`. A client-supplied duplicate never passes."""
        if self._signer is None:
            return None
        if request.headers.getlist(self._route_header) != ["private"]:
            return None
        return self._signer

    async def _start(self, signer: Signer) -> Response:
        """Send the browser to Pocket ID, with a fresh state, nonce and PKCE challenge bound
        to the pre-login cookie."""
        try:
            provider = await self._pocket_id.provider()
        except SignInError as exc:
            log.warning("a web sign-in could not start: %s", exc.reason)
            return _plain(exc.status, "Pocket ID can't be reached; try again later")
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._client_id,
                "redirect_uri": self._callback_url,
                "scope": SCOPES,
                "state": state,
                "nonce": nonce,
                "code_challenge": _challenge(verifier),
                "code_challenge_method": "S256",
            },
            quote_via=quote,
        )
        endpoint = provider.authorization_endpoint
        separator = "&" if "?" in endpoint else "?"
        response = RedirectResponse(f"{endpoint}{separator}{query}", status_code=302)
        expires = int(self._clock()) + LOGIN_SECONDS
        login = {"state": state, "nonce": nonce, "verifier": verifier, "exp": expires}
        _set_cookie(response, LOGIN_COOKIE, signer.sign(_LOGIN, login), LOGIN_SECONDS)
        return _secured(response)

    def page(self, path: str) -> Callable[[Request], Awaitable[Response]]:
        """The handler of the page at `path`."""

        async def show(request: Request) -> Response:
            signer = self._open(request)
            if signer is None:
                return _not_found()
            session = signer.open(_SESSION, request.cookies.get(SESSION_COOKIE), self._clock())
            username = None if session is None else session.get("username")
            if not isinstance(username, str) or not USERNAME.fullmatch(username):
                return await self._start(signer)
            # Only now is anything read: never for a signed-out browser or off the private
            # route.
            caller = Caller(Tier.OPERATOR, f"human:{username}")
            now = datetime.fromtimestamp(self._clock(), UTC)
            try:
                overview = await self._read(caller, now)
            except (StoreError, psycopg.Error):
                log.exception("the page %s could not be read", path)
                return _plain(503, "The board's data can't be read; try again later")
            page = render_page(path, username, overview, self._lobby_url)
            return _secured(HTMLResponse(page))

        return show

    async def stylesheet(self, request: Request) -> Response:
        """The pages' stylesheet, the same for everyone on the private route."""
        if self._open(request) is None:
            return _not_found()
        return _secured(Response(_CSS, media_type="text/css"))

    async def login(self, request: Request) -> Response:
        signer = self._open(request)
        if signer is None:
            return _not_found()
        return await self._start(signer)

    async def callback(self, request: Request) -> Response:
        signer = self._open(request)
        if signer is None:
            return _not_found()
        response = await self._finish(signer, request)
        # The pre-login cookie is spent, whatever came of it.
        _clear_cookie(response, LOGIN_COOKIE)
        return _secured(response)

    async def _finish(self, signer: Signer, request: Request) -> Response:
        login = signer.open(_LOGIN, request.cookies.get(LOGIN_COOKIE), self._clock())
        state = request.query_params.get("state")
        expected = None if login is None else login.get("state")
        matched = state is not None and isinstance(expected, str) and _same(state, expected)
        if login is None or not matched:
            log.warning("a web sign-in was refused: its state does not match")
            text = f"This sign-in is not one this browser started. Start again at {LOGIN}."
            return PlainTextResponse(text, status_code=400)
        if request.query_params.get("error"):
            log.warning("a web sign-in was refused by Pocket ID")
            return PlainTextResponse("Pocket ID did not sign you in.", status_code=400)
        code = request.query_params.get("code")
        nonce = login.get("nonce")
        verifier = login.get("verifier")
        if not code or not isinstance(nonce, str) or not isinstance(verifier, str):
            return PlainTextResponse("The callback carries no code.", status_code=400)
        try:
            id_token = await self._pocket_id.exchange(code, self._callback_url, verifier)
            claims = await self._pocket_id.verify(id_token, nonce)
        except SignInError as exc:
            log.warning("a web sign-in was refused: %s", exc.reason)
            return PlainTextResponse("The sign-in failed.", status_code=exc.status)
        groups = claims.get("groups")
        if not isinstance(groups, list) or self._operator_group not in cast(list[Any], groups):
            log.warning("a web sign-in was refused: not in the %s group", self._operator_group)
            return PlainTextResponse(
                f"Your account is not in the {self._operator_group} group.", status_code=403
            )
        username = claims.get("preferred_username")
        if not isinstance(username, str) or not USERNAME.fullmatch(username):
            log.warning("a web sign-in was refused: the ID token has no usable username")
            return PlainTextResponse("The sign-in carries no usable username.", status_code=403)
        response = RedirectResponse(PAGE, status_code=303)
        session = {"username": username, "exp": int(self._clock()) + SESSION_SECONDS}
        _set_cookie(response, SESSION_COOKIE, signer.sign(_SESSION, session), SESSION_SECONDS)
        log.info("web sign-in of human:%s", username)
        return response


def add_pages(
    mcp: FastMCP,
    settings: ServerSettings,
    read: Reader,
    clock: Callable[[], float] = time.time,
) -> Pages:
    """Serve the page paths beside the MCP. Off (404) until the session key is set."""
    pages = Pages(settings, read, clock)
    for path in PAGES:
        mcp.custom_route(path, methods=["GET"])(pages.page(path))
    mcp.custom_route(STYLESHEET, methods=["GET"])(pages.stylesheet)
    mcp.custom_route(LOGIN, methods=["GET"])(pages.login)
    mcp.custom_route(CALLBACK, methods=["GET"])(pages.callback)
    return pages
