"""The MCP's listener, and how it stops.

A client may hold a request open for as long as it likes: the MCP's listen stream has no end
of its own. Told to stop, uvicorn waits for the open requests, then cancels their tasks and
logs each as an application error with a traceback. A rollout is no error, so this server ends
them itself once the limit has passed, each with a whole response, and uvicorn's own cancel
stays behind it for a request that does not end when it is told to.
"""

from __future__ import annotations

import asyncio
import logging
import socket

import anyio
import uvicorn
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

# How long a request that is open when the server is told to stop has to finish.
STOP_SECONDS = 2
# How much later uvicorn cancels what is still open.
BACKSTOP_SECONDS = 3


class OpenRequests:
    """The app, with its open HTTP requests at hand so that they can be ended."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._open: set[anyio.CancelScope] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        started = complete = False

        async def watched(message: Message) -> None:
            nonlocal started, complete
            await send(message)
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body":
                complete = not message.get("more_body", False)

        with anyio.CancelScope() as request:
            self._open.add(request)
            try:
                await self._app(scope, receive, watched)
            finally:
                self._open.discard(request)
        if not request.cancel_called or complete:
            return
        if not started:
            await send({"type": "http.response.start", "status": 503, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    def end(self) -> None:
        if self._open:
            log.info("ending %d request(s) still open at shutdown", len(self._open))
        for request in self._open:
            request.cancel()


class Listener(uvicorn.Server):
    """Serves the app, and at shutdown ends the requests that are open past STOP_SECONDS."""

    def __init__(self, app: ASGIApp, host: str, port: int) -> None:
        self._requests = OpenRequests(app)
        super().__init__(
            uvicorn.Config(
                self._requests,
                host=host,
                port=port,
                lifespan="on",
                timeout_graceful_shutdown=STOP_SECONDS + BACKSTOP_SECONDS,
            )
        )

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        ending = asyncio.get_running_loop().call_later(STOP_SECONDS, self._requests.end)
        try:
            await super().shutdown(sockets)
        finally:
            ending.cancel()
