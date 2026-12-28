from __future__ import annotations
from asyncio.exceptions import TimeoutError as TimeoutException  # noqa: F401
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiosonic.client import HttpResponse


class AiosonicError(Exception):
    """Base class of all aiosonic exceptions."""


# General
class MissingWriterException(AiosonicError):
    pass


class MissingReaderException(AiosonicError):
    pass


# timeouts
class BaseTimeout(AiosonicError):
    pass


class ConnectTimeout(BaseTimeout):
    pass


class ReadTimeout(BaseTimeout):
    pass


class RequestTimeout(BaseTimeout):
    pass


class ConnectionPoolAcquireTimeout(BaseTimeout):
    pass


# parsing
class HttpParsingError(AiosonicError):
    pass


# Redirects
class MaxRedirects(AiosonicError):
    pass


# Reconnect
class ConnectionDisconnected(AiosonicError):
    """Raised when the connection is closed before the response is received.

    Attributes:
        reused_connection (bool): Whether the request was sent over a reused keep-alive connection.
    """

    def __init__(self, *args, reused_connection: bool = False) -> None:
        super().__init__(*args)
        self.reused_connection = reused_connection


class WebSocketMessageTooBig(ConnectionDisconnected):
    """Raised when a received WebSocket frame is bigger than ``max_msg_size``.

    Also raised for a control frame bigger than 125 bytes. The frame is not read: the connection is closed with
    code 1009.
    """


# HTTP2
class MissingEvent(AiosonicError):
    pass


# SSE
class SSEConnectionError(AiosonicError):
    pass


class SSEParsingError(AiosonicError):
    pass


# Decompression
class DecompressionError(AiosonicError):
    pass


# Status
class HTTPStatusError(AiosonicError):
    """Raised by ``HttpResponse.raise_for_status`` for 4xx and 5xx responses.

    Attributes:
        response: The response that triggered the error.
    """

    def __init__(self, message: str, response: HttpResponse):
        super().__init__(message)
        self.response = response


# httpx compatible client
class ResponseNotRead(AiosonicError):
    """Raised when the body of a streamed response is accessed before reading it."""

    def __init__(self):
        super().__init__("attempted to access the content of a streamed response without reading it, call aread()")


class StreamConsumed(AiosonicError):
    """Raised when a body that was already consumed is needed again.

    It is a streamed response body read after it was iterated, or a request body that can not be sent again to
    follow a redirect.
    """

    def __init__(self, message: str = "attempted to read or iterate a response body that was already consumed"):
        super().__init__(message)
