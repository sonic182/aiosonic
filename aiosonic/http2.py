from __future__ import annotations
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, AsyncIterator, Dict, Iterable, Iterator, List, Optional, Set, Tuple, Union

import h2.errors
import h2.events
import h2.exceptions
import h2.settings

from aiosonic.exceptions import ConnectionDisconnected, HttpParsingError, MissingEvent
from aiosonic.types import ParsedBodyType
from aiosonic.utils import get_debug_logger

dlogger = get_debug_logger()

_RST_STREAM_FRAME_TYPE = 3
_MAX_UNSENT_REPLIES = 1024 * 1024
_MERGED_CHUNK_SIZE = 16 * 1024
_MAX_WINDOW_SIZE = 2**31 - 1


@dataclass(frozen=True, eq=True)
class Http2Config:
    """Configuration options for HTTP/2 connections.

    This class is immutable and hashable, allowing it to be used as a dictionary key.

    Unread response bodies are held in memory, up to about ``max_streams * initial_window_size`` per connection
    (400 MiB with the defaults). Lower either of them to lower that bound.
    """

    initial_window_size: int = field(
        default=2**22,  # 4 MiB
        metadata={"description": "Flow-control window (bytes) of new streams, advertised as 1 or 2 bytes more"},
    )
    max_streams: int = field(
        default=100,
        metadata={"description": "Local cap on concurrent in-flight streams per connection"},
    )

    def __hash__(self):
        """Make Http2Config hashable for use as dictionary keys.

        Returns:
            int: Hash value based on the configuration values
        """
        return hash((self.initial_window_size, self.max_streams))


IGNORED_EVENTS = tuple(
    evt
    for evt in (
        getattr(h2.events, "PriorityUpdated", None),
        getattr(h2.events, "UnknownFrameReceived", None),
        h2.events.PingAckReceived,
        getattr(h2.events, "AlternativeServiceAvailable", None),
        getattr(h2.events, "PushPromiseReceived", None),
        getattr(h2.events, "PushedStreamReset", None),
        getattr(h2.events, "PushedStreamClosed", None),
    )
    if evt is not None
)

DISCONNECT_EVENTS = tuple(
    evt
    for evt in (
        getattr(h2.events, "GoAwayReceived", None),
        getattr(h2.events, "ConnectionTerminated", None),
    )
    if evt is not None
)

if TYPE_CHECKING:
    import aiosonic
    from aiosonic.connection import Connection


def _normalize_body(body: Optional[ParsedBodyType]) -> Union[bytes, AsyncIterator[bytes], Iterator[bytes]]:
    if body is None:
        return b""
    if isinstance(body, (bytes, bytearray, memoryview)):
        return bytes(body) if not isinstance(body, bytes) else body
    if isinstance(body, (AsyncIterator, Iterator)):
        return body
    raise ValueError("HTTP/2 body must be bytes-like or an (async) iterator")


def _resolve_body(request: dict) -> Union[bytes, AsyncIterator[bytes], Iterator[bytes]]:
    body = request.get("request_body")
    return _normalize_body(body if body is not None else request.get("body"))


def _drop_stream_resets(data: bytes) -> bytes:
    """Drop from serialized frames the STREAM_CLOSED resets of our own (odd) streams."""
    kept = bytearray()
    start = 0
    while start < len(data):
        end = start + 9 + int.from_bytes(data[start : start + 3], "big")
        is_reset = data[start + 3] == _RST_STREAM_FRAME_TYPE and data[start + 8] & 1
        if not is_reset or int.from_bytes(data[start + 9 : end], "big") != h2.errors.ErrorCodes.STREAM_CLOSED:
            kept += data[start:end]
        start = end
    return bytes(kept)


def _declared_length(
    request_headers: Iterable[Tuple[str, str]], response_headers: Iterable[Tuple[bytes, bytes]]
) -> Optional[int]:
    """Body size declared by a final response, or None when it does not tell where the body ends."""
    response = dict(response_headers)
    if dict(request_headers).get(":method", "").upper() == "HEAD" or response.get(b":status") in (b"204", b"304"):
        return None
    length = response.get(b"content-length")
    return None if length is None else int(length)


class _ChunkQueue(asyncio.Queue):
    """The unread body of a stream. Small chunks are merged, so that each one does not cost an object."""

    def _put(self, item) -> None:
        tail = self._queue[-1] if self._queue else None
        mergeable = isinstance(item, bytes) and isinstance(tail, (bytes, bytearray))
        if mergeable and len(tail) + len(item) <= _MERGED_CHUNK_SIZE:
            if isinstance(tail, bytes):
                tail = self._queue[-1] = bytearray(tail)
            tail += item
        else:
            self._queue.append(item)

    def _get(self):
        item = self._queue.popleft()
        return bytes(item) if isinstance(item, bytearray) else item


def _build_response(res: dict, queue, sem_release, flow_cb) -> aiosonic.HttpResponse:
    from aiosonic import HttpResponse

    response = HttpResponse()
    for key, val in res.get("headers", []):
        k = key.decode(errors="replace") if isinstance(key, (bytes, bytearray)) else key
        v = val.decode(errors="replace") if isinstance(val, (bytes, bytearray)) else val
        if k == ":status":
            response.response_initial = {"version": "2", "code": v}
        else:
            response._set_header(k, v)
            if k == "set-cookie":
                response._update_cookies((k, v))

    response._set_h2_queue(queue, sem_release, flow_cb)
    return response


class Http2Handler(object):
    """HTTP/2 handler attached to a Connection.

    This class is protocol-like: it consumes bytes read from the underlying
    StreamReader, feeds them to the h2 connection and handles events.
    It uses loop-bound futures and events to coordinate flow-control and
    stream lifetime.
    """

    detached = False
    _closing = False
    _waiting = 0
    _received = 0
    _unsent_replies = 0
    _written = 0
    _reply_mark = 0
    _registry: Optional[Set[Http2Handler]] = None

    def __init__(self, connection: Connection, http2_config: Optional[Http2Config] = None):
        assert connection
        self.connection = connection
        self._reader, self._writer = connection.reader, connection.writer
        self._h2conn = h2conn = connection.h2conn
        assert h2conn
        self.http2_config = http2_config or Http2Config()

        self.loop = asyncio.get_event_loop()
        h2conn.initiate_connection()
        h2conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: self._stream_window_size()})
        h2conn.increment_flow_control_window(_MAX_WINDOW_SIZE - 65535)

        self.requests: Dict[int, dict] = {}
        self._released: List[int] = []

        self._state_changed = asyncio.Event()
        self._opening = asyncio.Lock()
        self._max_streams = self.http2_config.max_streams
        self._stream_sem = asyncio.Semaphore(self._max_streams)

        self.writer.write(h2conn.data_to_send())
        try:
            self.loop.create_task(self.writer.drain())
        except Exception:
            pass

        self.reader_task = self.loop.create_task(self.reader_t())

    @property
    def writer(self):
        w = getattr(self, "_writer", None)
        if w is not None:
            return w
        assert self.connection.writer
        return self.connection.writer

    @writer.setter
    def writer(self, value):
        self._writer = value

    @property
    def reader(self):
        r = getattr(self, "_reader", None)
        if r is not None:
            return r
        assert self.connection.reader
        return self.connection.reader

    @reader.setter
    def reader(self, value):
        self._reader = value

    @property
    def h2conn(self):
        h = getattr(self, "_h2conn", None)
        if h is not None:
            return h
        assert self.connection.h2conn
        return self.connection.h2conn

    @h2conn.setter
    def h2conn(self, value):
        self._h2conn = value

    def _register_stream(self, stream_id: int, headers, body: Union[bytes, AsyncIterator, Iterator]) -> asyncio.Future:
        headers_future = self.loop.create_future()
        chunk_queue: asyncio.Queue = _ChunkQueue()
        self.requests[stream_id] = {
            "request_body": body,
            "headers": headers,
            "future": headers_future,
            "chunk_queue": chunk_queue,
            "data_sent": False,
            "send_scheduled": True,
            "send_started": False,
        }
        return headers_future

    def _deregister_stream(self, stream_id: int) -> dict:
        return self.requests.pop(stream_id, {})

    async def request(self, headers: aiosonic.HeadersType, body: Optional[ParsedBodyType]):
        if getattr(self, "_closing", False):
            raise ConnectionDisconnected()

        if not hasattr(self, "_stream_sem"):
            self._stream_sem = asyncio.Semaphore(getattr(self, "_max_streams", 100))

        normalized_body = _normalize_body(body)
        headers_param = headers.items() if isinstance(headers, dict) else headers

        self._waiting += 1
        try:
            await self._acquire_stream()
        except BaseException:
            self._waiting -= 1
            self._close_if_drained()
            raise
        self._waiting -= 1

        self._reset_released()
        stream_id = self.h2conn.get_next_available_stream_id()
        headers_future = self._register_stream(stream_id, headers_param, normalized_body)

        try:
            try:
                await self._send_stream(stream_id)
            except ConnectionDisconnected:
                if not headers_future.done():
                    raise
            except h2.exceptions.ProtocolError as exc:
                if not headers_future.done():
                    raise HttpParsingError(f"invalid HTTP/2 request: {exc}") from exc
            self._close_if_drained()
            await headers_future

            req = self.requests.get(stream_id, {})
            chunk_queue = req.get("chunk_queue", asyncio.Queue())
            sem_release = self._make_sem_release(stream_id)
            flow_cb = self._make_flow_cb(stream_id)
            return _build_response(req, chunk_queue, sem_release, flow_cb)
        except BaseException:
            self._release_stream(stream_id)
            raise

    async def _acquire_stream(self) -> None:
        """Take one of our stream slots, then wait until the server allows one more open stream."""
        await self._stream_sem.acquire()
        try:
            async with self._opening:
                while not self._closing and (
                    self.h2conn.open_outbound_streams >= self.h2conn.remote_settings.max_concurrent_streams
                ):
                    self._state_changed.clear()
                    await self._state_changed.wait()
            if self._closing:
                raise ConnectionDisconnected()
        except BaseException:
            self._stream_sem.release()
            raise

    def _make_sem_release(self, stream_id: int):
        def release():
            self._release_stream(stream_id)

        return release

    def _release_stream(self, stream_id: int) -> None:
        self.requests.pop(stream_id, None)
        stream = self.h2conn.streams.get(stream_id)
        if self.detached or (stream is not None and not stream.closed):
            self._released.append(stream_id)
            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self._finish_released)
        self._stream_sem.release()

    def _reset_released(self) -> None:
        while self._released:
            stream_id = self._released.pop()
            stream = self.h2conn.streams.get(stream_id)
            if stream is not None and not stream.closed:
                with suppress(h2.exceptions.ProtocolError):
                    self.h2conn.reset_stream(stream_id, h2.errors.ErrorCodes.CANCEL)
        self._flush()

    def _finish_released(self) -> None:
        self._reset_released()
        self._close_if_drained()

    def _make_flow_cb(self, stream_id: int):
        consumed = 0

        def flow_cb(length: int):
            nonlocal consumed
            consumed += length
            step = self._window_update_size()
            if consumed >= step:
                self._credit(consumed - consumed % step, stream_id)
                self._flush()
                consumed %= step

        return flow_cb

    def _stream_window_size(self) -> int:
        """Odd, and from a window of 8 bytes grown in even steps, so that a body of an even size never fills it.

        A Node server that has no window left when its body ends resets the stream without ``END_STREAM``.
        """
        return min((self.http2_config.initial_window_size + 1) | 1, _MAX_WINDOW_SIZE)

    def _window_update_size(self) -> int:
        return max(self.http2_config.initial_window_size // 4 & ~1, 1)

    def _credit(self, length: int, stream_id: Optional[int] = None) -> None:
        if length:
            with suppress(h2.exceptions.ProtocolError, KeyError):
                self.h2conn.increment_flow_control_window(length, stream_id)

    def _flush(self, replying: bool = False) -> None:
        self._state_changed.set()
        data = self.h2conn.data_to_send()
        if not data or self.writer.is_closing():
            return
        if replying:
            data = _drop_stream_resets(data)
            if not self._count_unsent_reply(len(data)):
                return
        self._written += len(data)
        self.writer.write(data)

    def _count_unsent_reply(self, size: int) -> bool:
        """Count the reply bytes written since the oldest counted one left the write buffer.

        Returns:
            bool: False if the transport is lost, which Python 3.10 reports with an AttributeError.
        """
        try:
            pending = self.writer.transport.get_write_buffer_size()
        except AttributeError:
            return False
        if self._written - pending >= self._reply_mark:
            self._unsent_replies = 0
            self._reply_mark = self._written + size
        self._unsent_replies += size
        return True

    async def _send_stream(self, stream_id: int) -> None:
        request = self.requests.get(stream_id)
        if not request:
            dlogger.debug("_send_stream called for unknown stream %s", stream_id)
            return

        request.setdefault("send_started", False)
        request.setdefault("send_scheduled", False)
        request.setdefault("data_sent", False)
        if request["send_started"]:
            return
        request["send_started"] = True

        body = _resolve_body(request)
        headers = request["headers"]
        has_body = bool(body) if isinstance(body, bytes) else True

        await self._send_headers(stream_id, headers, end_stream=not has_body)

        if not has_body:
            request["data_sent"] = True
            request["request_body"] = None
            request["send_scheduled"] = False
            return

        await self._send_data(stream_id, body)

        request["data_sent"] = True
        request["request_body"] = None
        request["send_scheduled"] = False

    async def _send_headers(self, stream_id: int, headers, end_stream: bool) -> None:
        self.h2conn.send_headers(stream_id, headers, end_stream=end_stream)
        await self.check_to_write()

    async def _send_data(self, stream_id: int, body: Union[bytes, AsyncIterator[bytes], Iterator[bytes]]) -> None:
        if isinstance(body, bytes):
            await self._send_bytes(stream_id, body)
        elif isinstance(body, AsyncIterator):
            await self._send_async_iter(stream_id, body)
        else:
            await self._send_sync_iter(stream_id, body)

    async def _send_bytes(self, stream_id: int, body_bytes: bytes) -> None:
        if not body_bytes:
            self.h2conn.end_stream(stream_id)
            await self.check_to_write()
            return

        max_frame = getattr(self.h2conn, "max_outbound_frame_size", 65535)
        remaining = len(body_bytes)
        offset = 0

        while remaining > 0:
            await self._wait_for_window(stream_id)

            win = self.h2conn.local_flow_control_window(stream_id)
            to_send = min(win, max_frame, remaining)
            chunk = body_bytes[offset : offset + to_send]
            last = (offset + to_send) >= len(body_bytes)

            self.h2conn.send_data(stream_id, chunk, end_stream=last)
            offset += to_send
            remaining -= to_send
            await self.check_to_write()

    async def _send_async_iter(self, stream_id: int, body: AsyncIterator[bytes]) -> None:
        chunks = []
        async for chunk in body:
            if chunk:
                chunks.append(chunk if isinstance(chunk, bytes) else bytes(chunk))
        await self._send_bytes(stream_id, b"".join(chunks))

    async def _send_sync_iter(self, stream_id: int, body: Iterator[bytes]) -> None:
        chunks = [chunk if isinstance(chunk, bytes) else bytes(chunk) for chunk in body if chunk]
        await self._send_bytes(stream_id, b"".join(chunks))

    async def _wait_for_window(self, stream_id: int) -> None:
        while not self._closing and not self.requests.get(stream_id, {}).get("reset"):
            if self.h2conn.local_flow_control_window(stream_id) > 0:
                return
            self._state_changed.clear()
            await self._state_changed.wait()
        raise ConnectionDisconnected()

    async def check_to_write(self) -> None:
        data_to_send = self.h2conn.data_to_send()
        if data_to_send:
            self._state_changed.set()
            dlogger.debug(("writing data", data_to_send))
            self._written += len(data_to_send)
            self.writer.write(data_to_send)
            try:
                await self.writer.drain()
            except Exception:
                pass

    async def reader_t(self) -> None:
        if not hasattr(self, "loop"):
            self.loop = asyncio.get_event_loop()
        if not hasattr(self, "_state_changed"):
            self._state_changed = asyncio.Event()
        if not hasattr(self, "requests"):
            self.requests = {}
        try:
            await self._read_events()
        finally:
            self._mark_closing()
            self._fail_all_pending(ConnectionDisconnected())
            writer = getattr(self, "_writer", None)
            if writer is not None and not writer.is_closing():
                writer.transport.abort()
            self._close_if_drained()

    async def _read_events(self) -> None:
        read_size = 16 * 1024

        while True:
            try:
                data = await self.reader.read(read_size)
            except (asyncio.CancelledError, OSError):
                break

            if not data:
                self._fail_all_pending(ConnectionDisconnected())
                break

            try:
                events = self.h2conn.receive_data(data)
            except Exception:
                dlogger.debug("h2 receive_data failed", exc_info=True)
                self._fail_all_pending(ConnectionDisconnected())
                break

            if events:
                dlogger.debug(("received events", events))
                try:
                    await self.handle_events(events)
                except Exception:
                    dlogger.debug("--- Some Exception!", exc_info=True)
                    raise
            self._flush(replying=True)
            if self._unsent_replies > _MAX_UNSENT_REPLIES:
                dlogger.debug("closing a connection whose peer does not read our replies")
                self._on_disconnect()
                self.writer.transport.abort()
                break
            self._close_if_drained()

    async def handle_events(self, events: List) -> None:
        for event in events:
            if isinstance(event, h2.events.StreamEnded):
                self._on_stream_ended(event)
            elif isinstance(event, h2.events.DataReceived):
                self._on_data_received(event)
            elif isinstance(event, h2.events.ResponseReceived):
                self._on_response_received(event)
            elif isinstance(event, h2.events.SettingsAcknowledged):
                self._on_settings_acknowledged()
            elif isinstance(event, h2.events.WindowUpdated):
                self._on_window_updated()
            elif isinstance(event, h2.events.StreamReset):
                self._on_stream_reset(event)
            elif isinstance(event, DISCONNECT_EVENTS):
                self._on_disconnect()
            elif isinstance(event, h2.events.TrailersReceived):
                self._on_trailers_received(event)
            elif isinstance(event, IGNORED_EVENTS):
                dlogger.debug("ignoring http2 event %s", event.__class__.__name__)
            elif isinstance(event, (h2.events.RemoteSettingsChanged, h2.events.PingReceived)):
                pass
            else:
                raise MissingEvent(f"another event {event.__class__.__name__}")

    def _on_stream_ended(self, event: h2.events.StreamEnded) -> None:
        dlogger.debug(f"--- exit stream, id: {event.stream_id}")
        req = self.requests.get(event.stream_id)
        if not req:
            return
        if not req["future"].done():
            req["future"].set_result(None)
        req["chunk_queue"].put_nowait(None)

    def _on_data_received(self, event: h2.events.DataReceived) -> None:
        self._received += event.flow_controlled_length
        if self._received >= self._window_update_size():
            self._credit(self._received)
            self._received = 0
        req = self.requests.get(event.stream_id)
        if not req:
            dlogger.debug("data for unknown stream %s", event.stream_id)
            return

        self._credit(event.flow_controlled_length - len(event.data), event.stream_id)
        if req.get("body_left") is not None:
            req["body_left"] -= len(event.data)
        if event.data:
            req["chunk_queue"].put_nowait(bytes(event.data))
            dlogger.debug(f"queued {len(event.data)} bytes for stream {event.stream_id}")

    def _on_response_received(self, event: h2.events.ResponseReceived) -> None:
        req = self.requests.get(event.stream_id)
        if not req:
            dlogger.debug("response for unknown stream %s", event.stream_id)
            return

        req["body_left"] = _declared_length(req.get("headers", ()), event.headers)
        req["headers"] = event.headers
        if not req["future"].done():
            req["future"].set_result(None)

    def _on_settings_acknowledged(self) -> None:
        for stream_id, req in list(self.requests.items()):
            if not req["data_sent"] and not req["send_scheduled"]:
                req["send_scheduled"] = True
                try:
                    self.loop.create_task(self._send_stream(stream_id))
                except Exception:
                    req["send_scheduled"] = False

    def _on_window_updated(self) -> None:
        self._state_changed.set()

    def _on_stream_reset(self, event: h2.events.StreamReset) -> None:
        req = self.requests.get(event.stream_id)
        if not req:
            return
        req["reset"] = True
        if not req["future"].done():
            req["future"].set_exception(ConnectionDisconnected())
        elif event.error_code == h2.errors.ErrorCodes.NO_ERROR and req.get("body_left") == 0:
            req["chunk_queue"].put_nowait(None)
        else:
            req["chunk_queue"].put_nowait(ConnectionDisconnected())

    def _on_disconnect(self) -> None:
        self._mark_closing()
        if not self.detached:
            try:
                self.connection.keep = False
            except Exception:
                pass
        self._fail_all_pending(ConnectionDisconnected())

    def _on_trailers_received(self, event: h2.events.TrailersReceived) -> None:
        req = self.requests.get(event.stream_id)
        if req:
            try:
                req["headers"] = list(req.get("headers", [])) + list(event.headers)
            except Exception:
                pass

    def _mark_closing(self) -> None:
        self._closing = True
        if hasattr(self, "_state_changed"):
            self._state_changed.set()
        if self._waiting:
            self._stream_sem.release()

    def _is_busy(self) -> bool:
        return not self._closing and bool(self._waiting or self.h2conn.open_outbound_streams)

    def detach(self, registry: Set[Http2Handler]) -> bool:
        """Keep the socket for the streams still open on it, and close it when the last one ends.

        Args:
            registry (Set[Http2Handler]): Where the handler stays until its socket is closed.

        Returns:
            bool: False, doing nothing, when no stream needs the socket.
        """
        if self.writer.is_closing() or not self._is_busy():
            return False
        self.detached = True
        self._registry = registry
        registry.add(self)
        return True

    def close(self, abort: bool = True) -> None:
        """Close the socket of a detached handler, failing the streams still open on it."""
        if self._registry is None:
            return
        self._registry.discard(self)
        self._registry = None
        if abort:
            self.writer.transport.abort()
        else:
            self.writer.close()
        self.cleanup()

    def _close_if_drained(self) -> None:
        if self._registry is not None and not self._is_busy():
            self.close(abort=False)

    def cleanup(self) -> None:
        try:
            self.reader_task.cancel()
        except Exception:
            pass
        self._mark_closing()
        self._fail_all_pending(ConnectionDisconnected())
        try:
            self.loop.create_task(self._wait_reader_cancel())
        except Exception:
            pass

    async def _wait_reader_cancel(self) -> None:
        try:
            await self.reader_task
        except asyncio.CancelledError:
            pass

    def _fail_all_pending(self, exc: Exception) -> None:
        reqs = getattr(self, "requests", {}) or {}
        for stream_id, req in list(reqs.items()):
            future = req.get("future")
            if future and not future.done():
                future.set_exception(exc)
            queue = req.get("chunk_queue")
            if queue:
                queue.put_nowait(exc)

    # kept for backward compatibility with tests that call send_body directly
    async def send_body(self, stream_id: int) -> None:
        await self._send_stream(stream_id)
