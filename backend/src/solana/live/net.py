"""The only Solana module that opens network connections.

Imported lazily, and only by `src.solana.live.run live` after its approval
check; no other module imports it (enforced by `tests/solana`). It adapts
httpx and websockets to the `HttpPort` and `WsPort` the bounded clients use:
responses are read up to a cap, frames are limited to 1 MiB, no redirects
are followed (neither by httpx nor by the WebSocket handshake: a 3xx answer
is reported, not obeyed), no compression is negotiated (so the counted bytes
are the billed, uncompressed bytes), and the WebSocket pings every 20 s
(providers close idle connections).
"""

import logging
from typing import Final

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus, InvalidURI

from src.solana.live.rpc import MAX_RESPONSE_BYTES, HttpReply, HttpTransportError
from src.solana.live.ws import WsClosed, WsHandshakeRefused

MAX_FRAME_BYTES: Final = 1024 * 1024
USER_AGENT: Final = "rh-agents-solana-observer/0.3"


class HttpxPort:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        # `transport` is for tests only (httpx.MockTransport): the same client,
        # the same reading of the answer, no socket.
        self._client = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,  # no proxy or .netrc from the environment
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            headers={"user-agent": USER_AGENT, "content-type": "application/json"},
            transport=transport,
        )

    async def post(self, url: str, body: bytes, *, timeout_seconds: float) -> HttpReply:
        try:
            request = self._client.stream("POST", url, content=body, timeout=timeout_seconds)
            async with request as reply:
                chunks: list[bytes] = []
                size = 0
                async for chunk in reply.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        break  # the client refuses an over-long body
                return HttpReply(
                    reply.status_code,
                    b"".join(chunks),
                    dict(reply.headers),  # repeated names joined by httpx
                    header_items=tuple(reply.headers.multi_items()),  # kept apart
                )
        except httpx.HTTPError as error:
            raise HttpTransportError(type(error).__name__) from None

    async def aclose(self) -> None:
        await self._client.aclose()


class _Bounded(ClientConnection):
    """A connection whose bytes are bounded. It counts what it is given, and it takes nothing
    more after the first fault: `websockets` itself would go on reading, and drop, all the
    rest of a message it has refused. What the TLS layer holds at the end is not counted; the
    reserve of the caller covers it (`watchpolicy.SOCKET_READ`)."""

    taken = 0

    def data_received(self, data: bytes) -> None:
        self.taken += len(data)
        super().data_received(data)
        if self.protocol.parser_exc is not None:
            self.transport.abort()


class _Connection:
    def __init__(self, inner: ClientConnection) -> None:
        self._inner = inner

    @property
    def taken_bytes(self) -> int | None:
        """What came out of the socket and its TLS layer, read or not. None: not counted."""
        return self._inner.taken if isinstance(self._inner, _Bounded) else None

    async def send(self, text: str) -> None:
        try:
            await self._inner.send(text)
        except ConnectionClosed as error:
            raise WsClosed(str(error.rcvd)) from None

    async def recv(self) -> str:
        try:
            frame = await self._inner.recv()
        except ConnectionClosed as error:
            raise WsClosed(str(error.rcvd)) from None
        return frame if isinstance(frame, str) else frame.decode("utf-8", errors="replace")

    async def close(self) -> None:
        if isinstance(self._inner, _Bounded):
            # The closing handshake would read all that is still on its way.
            self._inner.transport.abort()
            await self._inner.wait_closed()
            return
        await self._inner.close()


class _NoRedirect(connect):
    """`websockets` follows up to ten redirects on its own; here a redirect is
    an answer to report (and stop on), never a hop to make."""

    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


class _Trace(logging.Handler):
    def __init__(self, lines: list[str]) -> None:
        super().__init__(logging.DEBUG)
        self._lines = lines

    def emit(self, record: logging.LogRecord) -> None:
        if len(self._lines) < 200:
            self._lines.append(record.getMessage()[:300])


class WebsocketsPort:
    """`trace`, when given, collects the handshake's debug lines (request
    line, status line, headers: the URL carries no key) for a diagnosis.
    `max_frame_bytes` lowers the frame cap (a larger frame closes the
    connection): the stream probe bounds its byte budget with it."""

    def __init__(
        self, *, trace: list[str] | None = None, max_frame_bytes: int = MAX_FRAME_BYTES,
        max_queue: int = 16,
    ) -> None:  # fmt: skip
        if not 0 < max_frame_bytes <= MAX_FRAME_BYTES:
            raise ValueError("max_frame_bytes must be positive and at most MAX_FRAME_BYTES")
        self._max_frame = max_frame_bytes
        self._max_queue = max_queue  # frames read from the socket before anybody asks
        self._bounded = False
        self._logger: logging.Logger | None = None
        if trace is not None:
            logger = logging.getLogger(f"rh.solana.ws.trace.{id(trace)}")
            logger.setLevel(logging.DEBUG)
            logger.propagate = False
            logger.addHandler(_Trace(trace))
            self._logger = logger

    def limited(self, max_frame_bytes: int) -> "WebsocketsPort":
        """The same port for connections that end at a larger frame, read no more than one
        ahead and count what they take: what one can receive beyond a limit is then bounded."""
        port = WebsocketsPort(max_frame_bytes=max_frame_bytes, max_queue=1)
        port._bounded = True
        port._logger = self._logger
        return port

    async def connect(self, url: str, *, timeout_seconds: float) -> _Connection:
        try:
            inner = await _NoRedirect(
                url,
                open_timeout=timeout_seconds,
                max_size=self._max_frame,
                max_queue=self._max_queue,
                ping_interval=20,
                ping_timeout=20,
                close_timeout=5,
                compression=None,
                user_agent_header=USER_AGENT,
                proxy=None,  # no proxy from the environment
                logger=self._logger,  # None: the library's own (quiet) logger
                create_connection=_Bounded if self._bounded else None,
            )
        except InvalidStatus as error:
            raise WsHandshakeRefused(error.response.status_code) from None
        except (InvalidHandshake, InvalidURI) as error:
            raise WsClosed(type(error).__name__) from None
        return _Connection(inner)


__all__ = ["HttpxPort", "WebsocketsPort"]
