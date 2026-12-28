from __future__ import annotations
import asyncio
from json import dumps as json_dumps
from ssl import SSLContext
from typing import AsyncIterator, Dict, NoReturn, Optional, Set, Union

from aiosonic.client import _IDEMPOTENT_METHODS, HeadersType, HTTPClient, HttpHeaders, _is_replayable
from aiosonic.exceptions import SSEConnectionError, SSEParsingError, StreamConsumed
from aiosonic.http_parser import _BAD_VALUE_RE, validate_method
from aiosonic.multipart import MultipartFile, MultipartForm

# TYPES
from aiosonic.sse_config import RequestConfig
from aiosonic.timeout import Timeouts
from aiosonic.types import DataType, ParamsType, SSEEvent


async def _request_stream(client: HTTPClient, config: RequestConfig, headers: Dict[str, str]):
    """Send the request of an SSE connection with the given headers."""
    return await client.request(
        method=config.method,
        url=config.url,
        headers=headers,
        params=config.params,
        data=config.data,
        json=config.json,
        **(config.request_kwargs or {}),
    )


def _is_safe_to_repeat(config: RequestConfig) -> bool:
    """Tell whether the request may be sent again by itself, as its method is idempotent."""
    return config.method.upper() in _IDEMPOTENT_METHODS


def _can_send_again(config: RequestConfig) -> bool:
    """Tell whether the body can be sent once more, which iterators and files not given by path can not."""
    data = config.data
    if config.method.upper() == "GET":
        return True
    if isinstance(data, MultipartForm):
        values = [field[1] for field in data.fields]
    elif (config.request_kwargs or {}).get("multipart") and isinstance(data, dict):
        values = list(data.values())
    else:
        return _is_replayable(data)
    return all(isinstance(v, str) or isinstance(v, MultipartFile) and v.file_path is not None for v in values)


def _failed_before_sending(config: RequestConfig, error: Exception) -> bool:
    """Tell whether the connection was never made, so the body was not read.

    Not known with ``follow``, as an earlier hop may have read it, and a ``MultipartForm`` is read before connecting.
    """
    if (config.request_kwargs or {}).get("follow") or isinstance(config.data, MultipartForm):
        return False
    return getattr(error, "before_send", False)


def _refuse_to_send_again(error: Optional[BaseException]) -> NoReturn:
    """Raise the error of a connection that is not opened again because of its body."""
    consumed = StreamConsumed("the request body can not be sent again")
    consumed.__cause__ = error
    raise SSEConnectionError(f"Can not connect again to SSE endpoint: {consumed}") from consumed


class SSEConnection:
    """Manages an active SSE connection."""

    def __init__(self, response, client: HTTPClient, config: RequestConfig):
        self._response = response
        self._connection = getattr(response, "_connection", None)
        self._client = client
        self._config = config
        self._headers = dict(config.headers) if config.headers else {}
        self._last_event_id: Optional[str] = None
        self._closed = False
        self._closing = asyncio.Event()
        self._failure: Optional[str] = None
        self._seen_ids: Set[str] = set()
        self._last_yielded_data: Optional[str] = None

    async def __aiter__(self) -> AsyncIterator[SSEEvent]:
        """Iterate over SSE events, handling reconnection when configured.

        Raises:
            SSEConnectionError: If the stream fails and is not followed by a new one. When that is because the request
                is not sent again, or with ``reconnect=False``, iterating again raises it again.
        """
        if self._failure is not None:
            raise SSEConnectionError(self._failure)
        error: Optional[Exception] = None
        while not self._closed:
            buffer = b""
            try:
                if self._response is None:
                    await self._reconnect(error)
                    if self._closed:
                        break
                error = None
                async for chunk in self._response.read_chunks():
                    buffer += chunk
                    while b"\n\n" in buffer:
                        event_data, buffer = buffer.split(b"\n\n", 1)
                        try:
                            event = self._parse_event(event_data.decode())
                        except Exception as e:
                            raise SSEParsingError(f"Error parsing SSE event: {e}")
                        # deduplicate by id
                        eid = event.get("id")
                        if eid is not None:
                            if eid in self._seen_ids:
                                # skip duplicate
                                continue
                            self._seen_ids.add(eid)
                            self._last_event_id = eid
                        # Deduplicate by last yielded data to avoid dupes after reconnect
                        if hasattr(self, "_last_yielded_data") and self._last_yielded_data is not None:
                            if event.get("data") == self._last_yielded_data:
                                # skip this duplicate
                                continue
                        self._last_yielded_data = event.get("data")
                        yield event
            except (SSEParsingError, SSEConnectionError):
                raise
            except Exception as e:
                if not (self._config.reconnect and (self._closed or _is_safe_to_repeat(self._config))):
                    self._response = self._connection = None
                    self._failure = f"SSE connection error: {e}"
                    raise SSEConnectionError(self._failure) from e
                error = e
            if not self._config.reconnect:
                self._closed = True
                break
            self._response = self._connection = None
            if not _is_safe_to_repeat(self._config):
                self._closed = True
                break
            await self._wait_retry_delay()

    async def _wait_retry_delay(self):
        """Wait before connecting again, ending early if the connection is closed."""
        closing = asyncio.ensure_future(self._closing.wait())
        try:
            await asyncio.wait([closing], timeout=self._config.retry_delay / 1000)
        finally:
            closing.cancel()

    async def _reconnect(self, error: Optional[Exception]):
        """Open a new stream, discarding it if the connection was closed meanwhile.

        Raises:
            SSEConnectionError: If the body can not be sent again, or the answer is not a ``200`` event stream.
        """
        if not _can_send_again(self._config):
            _refuse_to_send_again(error)
        if self._last_event_id:
            self._headers["Last-Event-ID"] = self._last_event_id
        response = await _request_stream(self._client, self._config, self._headers)
        if self._closed:
            await response.aclose()
            return
        if response.status_code != 200 or "text/event-stream" not in response.headers.get("content-type", ""):
            await response.aclose()
            raise SSEConnectionError(f"Failed to reconnect to SSE endpoint: {response.status_code}")
        self._response = response
        self._connection = getattr(response, "_connection", None)

    def _parse_event(self, event_data: str) -> SSEEvent:
        """Parse a single SSE event.

        Raises SSEParsingError for malformed lines.
        """
        event: SSEEvent = {"data": "", "event": None, "id": None, "retry": None}
        last_field: Optional[str] = None
        for line in event_data.splitlines():
            if not line:
                continue
            if line.startswith(":"):
                continue
            if ":" not in line:
                # treat as continuation of previous data field if present
                if last_field == "data":
                    # append raw continuation
                    event["data"] += line + "\n"
                    continue
                raise SSEParsingError(f"Malformed SSE line: '{line}'")
            field, value = line.split(":", 1)
            field = field.strip()
            value = value.lstrip()
            last_field = field
            if field == "data":
                event["data"] += value + "\n"
            elif field == "event":
                event["event"] = value
            elif field == "id":
                if not _BAD_VALUE_RE.search(value):
                    event["id"] = value
            elif field == "retry":
                try:
                    event["retry"] = int(value)
                except ValueError:
                    raise SSEParsingError(f"Invalid retry value: '{value}'")
        if event["data"].endswith("\n"):
            event["data"] = event["data"][:-1]
        return event

    async def close(self):
        """Close the connection."""
        self._closed = True
        self._closing.set()
        if self._connection and not self._config.keep_connection:
            self._connection.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()


class _ConnectAwaitable:
    """Object returned by SSEClient.connect that is both awaitable and an async context manager."""

    def __init__(
        self,
        client: HTTPClient,
        config: RequestConfig,
    ):
        self._client = client
        self._config = config
        self._conn_obj: Optional[SSEConnection] = None

    def __await__(self):
        return self._do_connect().__await__()

    async def _do_connect(self) -> SSEConnection:
        while True:
            try:
                response = await _request_stream(self._client, self._config, self._config.headers)
                content_type = response.headers.get("content-type", "")
                if response.status_code != 200 or "text/event-stream" not in content_type:
                    await response.aclose()
                    if response.status_code != 200:
                        raise SSEConnectionError(f"Failed to connect to SSE endpoint: {response.status_code}")
                    raise SSEConnectionError("Endpoint did not return 'text/event-stream'")
                conn = SSEConnection(response, self._client, self._config.with_headers_copy())
                self._conn_obj = conn
                return conn
            except SSEConnectionError:
                raise
            except Exception as e:
                if not self._config.reconnect:
                    raise SSEConnectionError(f"SSE connection failed: {e}")
                repeatable = _is_safe_to_repeat(self._config)
                sendable = repeatable and _can_send_again(self._config)
                if not (sendable or _failed_before_sending(self._config, e)):
                    if repeatable:
                        _refuse_to_send_again(e)
                    raise SSEConnectionError(f"SSE connection failed: {e}") from e
                await asyncio.sleep(self._config.retry_delay / 1000)

    async def __aenter__(self):
        self._conn_obj = await self._do_connect()
        return self._conn_obj

    async def __aexit__(self, exc_type, exc, tb):
        if self._conn_obj is not None:
            await self._conn_obj.close()


class SSEClient:
    """SSE client for aiosonic.

    Examples:
        Basic usage with async context manager:

        >>> import asyncio
        >>> from aiosonic import SSEClient
        >>>
        >>> async def main():
        ...     async with SSEClient() as client:
        ...         async with client.connect("http://example.com/sse") as sse_conn:
        ...             async for event in sse_conn:
        ...                 print(f"Event: {event['event']}, Data: {event['data']}")
        ...                 if event['data'] == 'stop':
        ...                     break
        >>>
        >>> asyncio.run(main())

        POST request with JSON body (OpenAI-style streaming):

        >>> async def main():
        ...     async with SSEClient() as client:
        ...         async with client.connect(
        ...             "https://api.openai.com/v1/chat/completions",
        ...             method="POST",
        ...             json={"model": "gpt-4", "messages": [...], "stream": True},
        ...             headers={"Authorization": "Bearer token"}
        ...         ) as sse_conn:
        ...             async for event in sse_conn:
        ...                 print(event['data'])
        >>>
        >>> asyncio.run(main())
    """

    def __init__(self, http_client: Optional[HTTPClient] = None):
        """Initialize the SSE client."""
        self._client = http_client or HTTPClient()

    def connect(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[HeadersType] = None,
        params: Optional[ParamsType] = None,
        data: Optional[DataType] = None,
        json: Optional[Union[dict, list]] = None,
        multipart: bool = False,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: bool = False,
        http2: bool = False,
        reconnect: bool = True,
        retry_delay: int = 3000,
        json_serializer=json_dumps,
        keep_connection: bool = False,
    ) -> _ConnectAwaitable:
        """Return an awaitable/async-context-manager that establishes an SSE connection.

        Args:
            url: The URL to connect to
            method: HTTP method to use (GET, POST, PUT, PATCH, DELETE, etc.)
            headers: HTTP headers to send
            params: Query parameters to include in the URL
            data: Request body data
            json: JSON data to send as request body
            multipart: Whether to send data as multipart form
            verify: Whether to verify SSL certificates
            ssl: Custom SSL context
            timeouts: Request timeout settings
            follow: Whether to follow redirects
            http2: Whether to use HTTP/2
            reconnect: Whether to automatically reconnect when the stream ends or is cut. Only requests with an
                idempotent method (GET, HEAD, OPTIONS, TRACE, PUT, DELETE) are sent again. With any other, like
                POST, a stream that ends just ends the iteration, a cut one raises ``SSEConnectionError``, and
                the first connection is retried only while it could not be made
            retry_delay: Delay between reconnection attempts in milliseconds
            json_serializer: Custom JSON serializer function
            keep_connection: Whether to keep the connection open after the SSE stream ends
                (experimental)

        Usage:
          - `sse_conn = await client.connect(url, method="POST", json=data)`
          - `async with client.connect(url, method="POST", json=data) as sse_conn:`

        Raises:
            ValueError: When ``method`` is not an http token, like one with spaces or line breaks.
        """
        validate_method(method)
        # Convert headers to dict format
        if headers is None:
            headers_dict = {}
        elif isinstance(headers, dict):
            headers_dict = dict(headers)
        elif isinstance(headers, list):
            headers_dict = dict(headers)
        elif isinstance(headers, HttpHeaders):
            headers_dict = dict(headers)

        headers_dict.setdefault("Accept", "text/event-stream")
        headers_dict.setdefault("Cache-Control", "no-cache")

        # Build request kwargs for HTTPClient.request()
        request_kwargs = {
            "multipart": multipart,
            "verify": verify,
            "ssl": ssl,
            "timeouts": timeouts,
            "follow": follow,
            "http2": http2,
            "json_serializer": json_serializer,
        }

        config = RequestConfig(
            method=method,
            url=url,
            headers=headers_dict,
            params=params,
            data=data,
            json=json,
            request_kwargs=request_kwargs,
            reconnect=reconnect,
            retry_delay=retry_delay,
            keep_connection=keep_connection,
        )

        return _ConnectAwaitable(self._client, config)
