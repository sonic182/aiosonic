import asyncio
import gc
import os
import platform
import socket
import ssl
import sys
import weakref
from typing import AsyncIterator

import h2.errors
import h2.events
import h2.exceptions
import h2.settings
import pytest
from hyperframe.frame import PingFrame

import aiosonic
from aiosonic.connectors import TCPConnector
from aiosonic.exceptions import ConnectionDisconnected, HttpParsingError, MissingEvent
from aiosonic.http2 import Http2Config, Http2Handler
from aiosonic.pools import PoolConfig
from aiosonic.timeout import Timeouts
from tests.h2_server import H2Server


# Integration tests with real HTTP2 server


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_get_python(http2_serv):
    """Test simple get."""
    url = http2_serv

    connector = TCPConnector(timeouts=Timeouts(sock_connect=3, sock_read=4))
    async with aiosonic.HTTPClient(connector) as client:
        res = await client.get(
            url,
            verify=False,
            headers={
                "user-agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10.14; rv:70.0) Gecko/20100101 Firefox/70.0")
            },
            http2=True,
        )
        assert "Hello World" in await res.text()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_post_http2(http2_serv):
    """Test simple post."""
    url = f"{http2_serv}/post"

    # connector = TCPConnector(timeouts=Timeouts(sock_connect=3, sock_read=4))
    connector = TCPConnector()
    async with aiosonic.HTTPClient(connector) as client:
        res = await client.post(
            url,
            json={"foo": "bar"},
            verify=False,
            http2=True,
        )
        assert "Hello World" in await res.text()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_get_http2(http2_serv):
    """Test simple get to node http2 server."""
    url = http2_serv
    connector = TCPConnector(timeouts=Timeouts(sock_connect=3, sock_read=4))

    async with aiosonic.HTTPClient(connector) as client:
        res = await client.get(url, verify=False)
        assert res.status_code == 200
        assert "Hello World" == await res.text()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_method_lower(http2_serv):
    """Test simple get to node http2 server."""
    url = http2_serv
    async with aiosonic.HTTPClient() as client:
        res = await client.request(url, method="get", verify=False)
        assert res.status_code == 200
        assert "Hello World" == await res.text()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_simple_get_ssl(http2_serv):
    """Test simple get with https."""
    url = http2_serv

    async with aiosonic.HTTPClient() as client:
        res = await client.get(url, verify=False)
        assert res.status_code == 200
        assert await res.text() == "Hello World"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_simple_get_ssl_ctx(http2_serv):
    """Test simple get with https and ctx."""
    url = http2_serv

    ssl_context = ssl.create_default_context(
        ssl.Purpose.SERVER_AUTH,
    )
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.CERT_NONE
    async with aiosonic.HTTPClient() as client:
        res = await client.get(url, ssl=ssl_context)
        assert res.status_code == 200
        assert await res.text() == "Hello World"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_simple_get_ssl_no_valid(http2_serv):
    """Test simple get with https no valid."""
    url = http2_serv
    async with aiosonic.HTTPClient() as client:
        with pytest.raises(ssl.SSLError):
            await client.get(url)


class WrongEvent:
    pass


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_http2_wrong_event(mocker):
    """Test json response parsing."""
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda x: None)
    mocker.patch("aiosonic.http2.Http2Handler.h2conn")

    handler = Http2Handler()
    handler.connection = mocker.MagicMock()

    async def coro():
        pass

    with pytest.raises(MissingEvent):
        await handler.handle_events([WrongEvent])


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_with_explicit_http2_flag(http2_serv):
    """Assert that http2=True explicitly negotiates HTTP/2."""
    url = http2_serv
    async with aiosonic.HTTPClient() as client:
        res = await client.get(url, verify=False, http2=True)
        assert res.status_code == 200
        assert res.http_version == "2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_client_level_flag(http2_serv):
    """Assert that http2=True at client level applies to all requests."""
    url = http2_serv
    async with aiosonic.HTTPClient(http2=True) as client:
        res1 = await client.get(url, verify=False)
        assert res1.status_code == 200
        assert res1.http_version == "2", "Client-level http2=True must negotiate HTTP/2"

        res2 = await client.post(url, verify=False)
        assert res2.status_code == 200
        assert res2.http_version == "2", "Client-level http2=True must apply to POST too"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_verify_false_applies_to_h2_ssl_context(http2_serv):
    """verify=False must disable cert verification even when http2=True.

    Bug: get_default_ssl_context returns early from the http2 branch before
    applying the verify=False override, so self-signed certs are rejected.
    """
    url = http2_serv
    async with aiosonic.HTTPClient(http2=True) as client:
        res = await client.get(url, verify=False)
        assert res.status_code == 200
        assert res.http_version == "2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_custom_ssl_ctx_gets_alpn(http2_serv):
    """A user-supplied ssl context must have 'h2' added to ALPN when http2=True.

    Bug: custom contexts passed via ssl= don't advertise h2 in ALPN, so
    the TLS handshake never negotiates h2 and the connection silently falls
    back to HTTP/1.1.
    """
    import ssl as _ssl

    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    url = http2_serv
    async with aiosonic.HTTPClient() as client:
        res = await client.get(url, ssl=ctx, http2=True)
        assert res.status_code == 200
        assert res.http_version == "2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_connection_reused_across_requests(http2_serv):
    """h2conn must NOT be torn down between keep-alive requests.

    Both sequential requests on the same client must use HTTP/2 via the
    same underlying connection (h2handler kept alive across releases).
    """
    url = http2_serv
    connector = TCPConnector(timeouts=Timeouts(sock_connect=3, sock_read=4))
    async with aiosonic.HTTPClient(connector) as client:
        res1 = await client.get(url, verify=False, http2=True)
        assert res1.status_code == 200
        assert res1.http_version == "2", "First request must use HTTP/2"

        res2 = await client.get(url, verify=False, http2=True)
        assert res2.status_code == 200
        assert res2.http_version == "2", "Second request must still use HTTP/2 (connection was reused)"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_get_image(http2_serv):
    """Test get image."""
    url = f"{http2_serv}/sample.png"

    async with aiosonic.HTTPClient() as client:
        res = await client.get(url, verify=False, http2=True)
        assert res.status_code == 200
        with open("tests/sample.png", "rb") as _file:
            assert (await res.content()) == _file.read()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_stream_request_body_h2(http2_serv):
    """Async-iterator request body must be sent and echoed back correctly over HTTP/2."""
    url = f"{http2_serv}/posted"

    async def body_gen():
        yield b"foo"
        yield b"bar"
        yield b"baz"

    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=body_gen(), verify=False, http2=True)
        assert res.status_code == 200
        assert res.http_version == "2"
        text = await res.text()
        assert text == "foobarbaz"


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_h2_empty_upload_iterator(http2_serv: str, asynchronous: bool) -> None:
    """Empty iterators and empty chunks still end the request stream."""

    async def empty_chunks() -> AsyncIterator[bytes]:
        yield b""
        yield b""

    async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:
        body = empty_chunks() if asynchronous else iter(())
        response = await client.post(http2_serv + "/posted", data=body, timeouts=Timeouts(request_timeout=2))
        assert response.http_version == "2"
        assert response.status_code == 200
        assert await response.content() == b""


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_get_image_stream_h2(http2_serv):
    """HTTP/2 image download via read_chunks() must produce the same bytes as content()."""
    url = f"{http2_serv}/sample.png"

    async with aiosonic.HTTPClient() as client:
        res = await client.get(url, verify=False, http2=True)
        assert res.status_code == 200
        assert res.http_version == "2"
        assert res.chunked is True

        res.read_chunks()
        chunks = []
        async for chunk in res.read_chunks():
            assert isinstance(chunk, bytes)
            chunks.append(chunk)

        streamed = b"".join(chunks)
        assert [chunk async for chunk in res.read_chunks()] == []

    with open("tests/sample.png", "rb") as f:
        expected = f.read()

    assert len(chunks) >= 1
    assert streamed == expected


def test_h2_custom_connector_requires_explicit_http2_flag_on_client():
    """Regression: TCPConnector(http2=True) does NOT propagate http2 to HTTPClient.

    http2=True must be passed to HTTPClient explicitly. Without it, client.http2
    stays False: ALPN never advertises h2, TLS negotiates HTTP/1.1, and
    Http2MultiplexPool's shared connection is used for HTTP/1.1 reads. Concurrent
    requests then crash with RuntimeError because asyncio StreamReader.readuntil()
    cannot be awaited by two coroutines simultaneously.
    """
    from aiosonic.pools import Http2MultiplexPool

    connector = TCPConnector(http2=True)
    assert connector.pool_cls is Http2MultiplexPool

    wrong = aiosonic.HTTPClient(connector)
    assert wrong.http2 is False, "footgun: http2 is not inferred from the connector"

    correct = aiosonic.HTTPClient(connector, http2=True)
    assert correct.http2 is True
    assert correct.connector.pool_cls is Http2MultiplexPool


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="concurrent HTTP/2 streams deadlock with WindowsSelectorEventLoopPolicy",
)
async def test_h2_multiplexing_concurrent_requests(http2_serv):
    """10 concurrent requests must all complete over a single shared TCP connection.

    Verifies two traits at once:
    - Multiplexing: parallel streams interleaved on one connection.
    - Single connection per host: Http2MultiplexPool opens exactly one TCP connection
      regardless of how many streams are in flight simultaneously.
    """
    url = http2_serv
    async with aiosonic.HTTPClient(http2=True) as client:
        responses = await asyncio.gather(*[client.get(url, verify=False) for _ in range(10)])
        texts = [await res.text() for res in responses]
        open_connections = len(client.connector.pools[":default"].connections)

    for res, text in zip(responses, texts):
        assert res.status_code == 200
        assert res.http_version == "2"
        assert text == "Hello World"

    assert open_connections == 1


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_custom_config_reaches_live_connection(http2_serv):
    """A Http2Config passed at HTTPClient creation must reach the real
    Http2Handler through HTTPClient -> TCPConnector -> pool -> Connection.

    Uses a deliberately low max_streams so the local stream semaphore actually
    throttles concurrency; requests must still all complete successfully,
    proving the setting was applied rather than silently ignored.
    """
    url = http2_serv
    config = Http2Config(max_streams=2)

    async def get_and_read():
        res = await client.get(url, verify=False)
        return res, await res.text()

    async with aiosonic.HTTPClient(http2=True, http2_config=config) as client:
        # Each task must read its own body (releasing its stream slot) rather than
        # collecting all responses first, otherwise requests 3-10 deadlock waiting
        # on a semaphore slot that only frees up once an earlier body is drained.
        results = await asyncio.gather(*[get_and_read() for _ in range(10)])
        pool = client.connector.pools[":default"]
        connection = next(iter(pool.connections.values()))

        for res, text in results:
            assert res.status_code == 200
            assert res.http_version == "2"
            assert text == "Hello World"

        assert connection.h2handler.http2_config == config
        assert connection.h2handler._max_streams == 2


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.skipif(sys.platform == "win32", reason="large body flow-control unreliable on Windows CI")
async def test_h2_flow_control_large_body(http2_serv):
    """POST a 1 MB body and verify the server echoes it back intact.

    Exercises the window-wait send loop in Http2Handler._send_bytes() under real
    flow-control backpressure from the Node server.
    """
    url = f"{http2_serv}/posted"
    body = b"x" * (1024 * 1024)
    async with aiosonic.HTTPClient() as client:
        res = await client.post(url, data=body, verify=False, http2=True)

        assert res.status_code == 200
        assert res.http_version == "2"
        assert await res.content() == body


# Unit tests for HTTP2Handler with mocked components


@pytest.mark.asyncio
async def test_h2_handler_init_enlarges_flow_control_window(mocker):
    """__init__ must raise both the per-stream and connection-level flow-control
    window past the HTTP/2 default of 65535 bytes, otherwise download throughput
    is capped at roughly window_size / RTT (see aiosonic#579). With no explicit
    Http2Config, the Http2Config() defaults must be applied."""
    connection = mocker.MagicMock()
    connection.h2conn = mocker.MagicMock()
    connection.writer.drain = mocker.AsyncMock()
    connection.reader.read = mocker.AsyncMock(return_value=b"")

    defaults = Http2Config()
    handler = Http2Handler(connection)
    await asyncio.sleep(0)  # let the fire-and-forget reader/drain tasks run once

    connection.h2conn.update_settings.assert_called_once_with(
        {h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: defaults.initial_window_size + 1}
    )
    connection.h2conn.increment_flow_control_window.assert_called_once_with(2**31 - 1 - 65535)
    assert handler._max_streams == defaults.max_streams
    assert handler._stream_sem._value == defaults.max_streams

    handler.cleanup()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_h2_handler_init_uses_custom_http2_config(mocker):
    """A custom Http2Config passed at construction must override the defaults,
    so callers can tune the window size / concurrency at client creation time."""
    connection = mocker.MagicMock()
    connection.h2conn = mocker.MagicMock()
    connection.writer.drain = mocker.AsyncMock()
    connection.reader.read = mocker.AsyncMock(return_value=b"")

    custom = Http2Config(initial_window_size=123, max_streams=5)
    handler = Http2Handler(connection, custom)
    await asyncio.sleep(0)

    connection.h2conn.update_settings.assert_called_once_with({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 125})
    connection.h2conn.increment_flow_control_window.assert_called_once_with(2**31 - 1 - 65535)
    assert handler._max_streams == 5
    assert handler._stream_sem._value == 5

    handler.cleanup()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_reader_receive_data_exception(mocker):
    """If h2conn.receive_data raises, reader_t should exit gracefully."""
    # Prevent __init__ from starting tasks
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda self: None)
    handler = Http2Handler()
    handler.loop = asyncio.get_event_loop()

    class DummyReader:
        def __init__(self):
            self._calls = 0

        async def read(self, n):
            # First call return some data, second call return b'' to stop loop
            self._calls += 1
            if self._calls == 1:
                return b"data"
            return b""

    handler.reader = DummyReader()

    class BadH2:
        def receive_data(self, data):
            raise RuntimeError("h2 failure")

    handler.h2conn = BadH2()

    # Should not raise
    await handler.reader_t()


@pytest.mark.asyncio
async def test_cleanup_cancels_reader_task(mocker):
    """cleanup() should cancel the reader_task."""
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda self: None)
    handler = Http2Handler()
    handler.loop = asyncio.get_event_loop()

    # Create a task that waits forever
    async def sleeper():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # exit on cancel
            raise

    task = handler.loop.create_task(sleeper())
    handler.reader_task = task

    handler.cleanup()

    # Allow the loop to process the cancellation
    await asyncio.sleep(0)

    # The task should be cancelled or finished
    assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_send_body_waits_for_window_then_sends(mocker):
    """send_body must wait for a non-zero flow-control window before sending data.

    The sender must block while the window is 0 and only proceed once
    _state_changed is set (simulating a WindowUpdated event from the peer).
    Data must never be sent while the window is exhausted.
    """
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda self: None)
    handler = Http2Handler()
    handler.loop = asyncio.get_event_loop()
    handler._state_changed = asyncio.Event()

    class FakeH2:
        def __init__(self):
            self.max_outbound_frame_size = 4
            self._sent = []
            self._window = 0

        def local_flow_control_window(self, stream_id):
            return self._window

        def data_to_send(self):
            return b""

        def send_headers(self, stream_id, headers, end_stream=False):
            pass

        def send_data(self, stream_id, chunk, end_stream=False):
            self._sent.append(bytes(chunk))

    fake = FakeH2()
    handler.h2conn = fake

    class DummyWriter:
        def write(self, data):
            pass

        async def drain(self):
            return None

    handler.writer = DummyWriter()

    stream_id = 1
    body = b"abcdefgh"  # 8 bytes
    handler.requests = {
        stream_id: {
            "body": body,
            "headers": [(b":method", b"POST")],
            "future": handler.loop.create_future(),
            "data_sent": False,
        }
    }

    async def open_window():
        await asyncio.sleep(0.01)
        fake._window = 65535
        handler._state_changed.set()

    await asyncio.gather(handler.send_body(stream_id), open_window())

    assert handler.requests[stream_id]["data_sent"] is True
    assert fake._sent == [b"abcd", b"efgh"]
    assert b"".join(fake._sent) == body


@pytest.mark.asyncio
async def test_concurrent_streams(mocker):
    """Send two streams concurrently and verify both complete independently."""
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda self: None)
    handler = Http2Handler()
    handler.loop = asyncio.get_event_loop()

    class FakeH2:
        def __init__(self):
            self.max_outbound_frame_size = 4
            self._sent = []

        def local_flow_control_window(self, stream_id):
            return 65535

        def data_to_send(self):
            return b""

        def send_headers(self, stream_id, headers, end_stream=False):
            pass

        def send_data(self, stream_id, chunk, end_stream=False):
            # record (stream_id, bytes)
            self._sent.append((stream_id, bytes(chunk)))

    fake = FakeH2()
    handler.h2conn = fake

    class DummyWriter:
        def write(self, data):
            pass

        async def drain(self):
            return None

    handler.writer = DummyWriter()

    # Create two requests with different bodies
    handler.requests = {
        1: {
            "body": b"AAAAAAA",
            "headers": [(b":method", b"POST")],
            "future": handler.loop.create_future(),
            "data_sent": False,
        },
        3: {
            "body": b"BBBBBBB",
            "headers": [(b":method", b"POST")],
            "future": handler.loop.create_future(),
            "data_sent": False,
        },
    }

    # Run both senders concurrently
    await asyncio.gather(handler.send_body(1), handler.send_body(3))

    assert handler.requests[1]["data_sent"] is True
    assert handler.requests[3]["data_sent"] is True

    # Ensure both streams sent their chunks
    sent_streams = {sid: b"" for sid in (1, 3)}
    for sid, chunk in fake._sent:
        sent_streams[sid] += chunk

    assert sent_streams[1] == b"AAAAAAA"
    assert sent_streams[3] == b"BBBBBBB"


@pytest.mark.asyncio
async def test_stream_semaphore_limits_concurrency(mocker):
    """_stream_sem must block request() when max concurrent streams are in-flight."""
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda self: None)
    handler = Http2Handler()
    handler.loop = asyncio.get_event_loop()
    handler.requests = {}
    handler._max_streams = 1
    handler._stream_sem = asyncio.Semaphore(1)

    acquired_order = []

    original_acquire = handler._stream_sem.acquire

    async def tracking_acquire():
        acquired_order.append("acquire")
        return await original_acquire()

    handler._stream_sem.acquire = tracking_acquire

    # Manually occupy the semaphore (simulates one stream in-flight)
    await handler._stream_sem.acquire()
    assert handler._stream_sem._value == 0

    # A second acquire must block until released
    released = asyncio.Event()

    async def waiter():
        await handler._stream_sem.acquire()
        released.set()
        handler._stream_sem.release()

    task = asyncio.get_event_loop().create_task(waiter())
    await asyncio.sleep(0.01)
    assert not released.is_set(), "Second acquire must block while semaphore is held"

    handler._stream_sem.release()
    await asyncio.wait_for(task, timeout=1)
    assert released.is_set(), "Second acquire must proceed after release"


@pytest.mark.asyncio
async def test_disconnect_event_marks_connection_non_reusable(mocker):
    """ConnectionTerminated should fail pending streams and mark connection closing."""
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda self, connection: None)
    handler = Http2Handler(mocker.MagicMock())
    handler.loop = asyncio.get_event_loop()
    handler.connection = mocker.MagicMock()
    handler.connection.keep = True
    handler.h2conn = mocker.MagicMock()

    fut = handler.loop.create_future()
    handler.requests = {
        1: {
            "future": fut,
            "chunk_queue": asyncio.Queue(),
            "headers": [],
            "data_sent": False,
            "send_scheduled": False,
        }
    }

    event = h2.events.ConnectionTerminated()
    await handler.handle_events([event])

    assert handler.connection.keep is False
    assert fut.done()
    assert isinstance(fut.exception(), ConnectionDisconnected)


@pytest.mark.asyncio
async def test_request_rejected_when_connection_is_closing(mocker):
    """No new streams should be accepted after disconnect has been observed."""
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda self, connection: None)
    handler = Http2Handler(mocker.MagicMock())
    handler.loop = asyncio.get_event_loop()
    handler._max_streams = 1
    handler._stream_sem = asyncio.Semaphore(1)
    handler._closing = True

    with pytest.raises(ConnectionDisconnected):
        await handler.request([], b"")


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_closing_client_fails_pending_stream_instead_of_hanging(http2_serv):
    """Reading a streamed HTTP/2 response whose client was closed raises instead of waiting forever."""
    client = aiosonic.HTTPClient(http2=True)
    async with client.stream("GET", f"{http2_serv}/never-ends", verify=False) as res:
        await client.aclose()
        with pytest.raises(ConnectionDisconnected):
            await asyncio.wait_for(res.content(), 5)


@pytest.mark.asyncio
@pytest.mark.skipif(platform.python_implementation() != "CPython", reason="needs reference counting")
async def test_h2_failed_body_read_frees_response():
    """A response whose HTTP/2 body read failed is freed when dropped, without waiting for a garbage collection."""
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(b"partial")
    queue.put_nowait(ConnectionDisconnected())
    response = aiosonic.HttpResponse()
    response._set_h2_queue(queue, None, None)
    gc.disable()
    try:
        with pytest.raises(ConnectionDisconnected):
            await response.content()
        alive = weakref.ref(response)
        del response
        assert alive() is None
    finally:
        gc.enable()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_stream_reset_leaves_client_usable(http2_serv):
    """A reset stream is retried once on a new connection, and later requests still work."""
    async with aiosonic.HTTPClient(http2=True) as client:
        assert (await client.get(http2_serv, verify=False)).status_code == 200
        with pytest.raises(ConnectionDisconnected) as exc_info:
            await client.get(f"{http2_serv}/reset", verify=False)
        assert exc_info.value.reused_connection is False
        res = await asyncio.wait_for(client.get(http2_serv, verify=False), 5)
        assert await res.text() == "Hello World"


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_h2_stream_reset_after_headers_interrupts_body(http2_serv: str) -> None:
    """A reset after a partial response wakes its reader and keeps the session usable."""
    config = Http2Config(max_streams=1)
    async with aiosonic.HTTPClient(http2=True, http2_config=config, verify_ssl=False) as client:
        response = await client.get(http2_serv + "/reset-body")
        assert response.status_code == 200
        (connection,) = client.connector.pools[":default"].connections.values()
        session = connection.h2handler
        chunks = response.read_chunks()
        assert await anext(chunks) == b"partial body"
        with pytest.raises(ConnectionDisconnected):
            await asyncio.wait_for(anext(chunks), 2)
        with pytest.raises(ConnectionDisconnected):
            await asyncio.wait_for(response.content(), 2)

        after = await client.get(http2_serv)
        assert await after.content() == b"Hello World"
        assert connection.h2handler is session


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "abandon, path", [("timeout", "/never-ends"), ("break", "/never-ends"), ("break", "/two-chunks")]
)
async def test_h2_body_read_after_an_abandoned_one_raises(http2_serv: str, abandon: str, path: str) -> None:
    """Reading again an HTTP/2 body whose read was abandoned raises instead of waiting forever."""
    async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:
        response = await client.get(http2_serv + path)
        if path == "/two-chunks":
            queued = response._h2_chunk_queue._queue
            while None not in queued:
                await asyncio.sleep(0.01)
            assert len(queued) == 2
        if abandon == "timeout":
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(response.content(), 0.5)
        else:
            async for _ in response.read_chunks():
                break
        with pytest.raises(ConnectionDisconnected, match="interrupted"):
            await asyncio.wait_for(response.content(), 2)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_response_cookies_are_kept(http2_serv):
    """Cookies set by an HTTP/2 response are parsed, kept by the client and sent back; a malformed one is skipped."""
    url = f"{http2_serv}/cookies"
    async with aiosonic.HTTPClient(http2=True, handle_cookies=True) as client:
        res = await client.get(url, verify=False)
        assert res.http_version == "2"
        assert await res.text() == "no cookies"
        assert {name: morsel.value for name, morsel in res.cookies.items()} == {"sid": "h2-session"}
        assert client.cookies_map["127.0.0.1"]["sid"]["secure"]

        res = await asyncio.wait_for(client.get(url, verify=False), 5)
        assert await res.text() == "sid=h2-session"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_stream_aclose_releases_slot(http2_serv):
    """Leaving a stream block early frees the only HTTP/2 stream slot so the next request completes."""
    config = Http2Config(max_streams=1)
    async with aiosonic.HTTPClient(http2=True, http2_config=config) as client:
        async with client.stream("GET", f"{http2_serv}/sample.png", verify=False) as res:
            assert res.http_version == "2"
            async for _ in res.iter_bytes():
                break

        res = await client.get(http2_serv, verify=False)
        assert await res.text() == "Hello World"
        assert res.http_version == "2"


async def _soon(awaitable):
    return await asyncio.wait_for(awaitable, 5)


async def _until(condition):
    async def poll():
        while not condition():
            await asyncio.sleep(0.01)

    await _soon(poll())


def _aiosonic_tasks():
    package = os.path.dirname(aiosonic.__file__)
    return [
        task
        for task in asyncio.all_tasks()
        if getattr(getattr(task.get_coro(), "cr_code", None), "co_filename", "").startswith(package)
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_responses_read_late_or_never_leave_the_connection_usable():
    """More than the connection window in responses nobody reads in time neither stalls nor closes the connection."""
    config = Http2Config(initial_window_size=16384)
    async with H2Server(max_streams=1) as server:
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False, http2_config=config) as client:

            def ended():
                connection = next(iter(client.connector.pools[":default"].connections.values()))
                return not connection.h2conn.open_outbound_streams

            for _ in range(8):
                late = await _soon(client.get(f"{server.url}/bytes/16000"))
                await _until(ended)
                assert len(await _soon(late.content())) == 16000

                unread = await _soon(client.get(f"{server.url}/bytes/16000"))
                await _until(ended)
                await unread.aclose()

                unfinished = await _soon(client.get(f"{server.url}/bytes/100000"))
                await unfinished.aclose()

            response = await _soon(client.get(f"{server.url}/bytes/100000"))
            assert len(await _soon(response.content())) == 100000

        assert server.connections == 1
        assert [code for _, code in server.resets] == [h2.errors.ErrorCodes.CANCEL] * 8
        assert len({stream_id for stream_id, _ in server.resets}) == 8


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_unread_bodies_can_be_read_in_any_order():
    config = Http2Config(initial_window_size=16384)
    async with H2Server() as server:
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False, http2_config=config) as client:
            responses = await _soon(asyncio.gather(*(client.get(f"{server.url}/bytes/16000") for _ in range(10))))
            await asyncio.sleep(0.05)
            assert max(response._h2_chunk_queue.qsize() for response in responses) <= 2
            for response in reversed(responses):
                assert len(await _soon(response.content())) == 16000


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("multiplex", [True, False])
async def test_h2_request_limit_lets_requests_in_flight_finish(multiplex):
    """The connection replaced at max_conn_requests serves what it has open without touching the new one."""
    async with H2Server() as server:
        connector = TCPConnector({":default": PoolConfig(size=1, max_conn_requests=3)}, http2=multiplex)
        async with aiosonic.HTTPClient(connector, http2=True, verify_ssl=False) as client:

            async def quick():
                response = await _soon(client.get(f"{server.url}/bytes/10"))
                assert len(await _soon(response.content())) == 10

            slow_body = await _soon(client.get(f"{server.url}/hold-body"))
            waiting = ("/hold-headers", "/hold-reset", "/hold-headers") if multiplex else ()
            tasks = [asyncio.ensure_future(client.post(server.url + path, data=b"x")) for path in waiting]
            await _soon(server.received(1 + len(tasks)))

            for _ in range(4):
                await quick()
            assert server.connections == 2

            if tasks:
                tasks[2].cancel()
                await asyncio.gather(tasks[2], return_exceptions=True)
            server.release.set()
            assert await _soon(slow_body.text()) == "first last"
            if tasks:
                held = await _soon(tasks[0])
                assert await _soon(held.text()) == "held"
                with pytest.raises(ConnectionDisconnected):
                    await _soon(tasks[1])

            await quick()
            assert server.connections == 2
            assert server.paths.count("/hold-body") == 1
            assert [server.paths.count(path) for path in ("/hold-headers", "/hold-reset")] == (
                [2, 1] if multiplex else [0, 0]
            )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("uploading", [True, False])
async def test_h2_cleanup_closes_detached_connections(uploading):
    """Closing the client ends every request and body left on a replaced connection, queued ones included."""
    async with H2Server(max_streams=2 if uploading else 1) as server:
        connector = TCPConnector({":default": PoolConfig(max_conn_requests=2)}, http2=True)
        client = aiosonic.HTTPClient(connector, http2=True, verify_ssl=False)
        await _soon((await _soon(client.get(f"{server.url}/bytes/10"))).content())

        uploads = []
        if uploading:
            uploads.append(asyncio.ensure_future(client.post(f"{server.url}/stall", data=b"x" * 200000)))
        body = asyncio.ensure_future(client.get(f"{server.url}/hold-body"))
        queued = asyncio.ensure_future(client.post(f"{server.url}/hold-headers", data=b"x"))
        response = await _soon(body)
        await _soon(client.get(f"{server.url}/bytes/10"))
        assert server.connections == 2 and server.open_connections() == 2
        assert "/hold-headers" not in server.paths
        assert _aiosonic_tasks()

        await client.aclose()

        for pending in (*uploads, queued, response.content()):
            with pytest.raises(ConnectionDisconnected):
                await _soon(pending)
        await _until(lambda: not server.open_connections() and not _aiosonic_tasks())


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_queued_requests_survive_a_dropped_connection():
    """Requests waiting for a stream slot are all retried on one new connection."""
    async with H2Server(max_streams=5) as server:
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:

            async def get(path):
                return await (await client.get(server.url + path)).content()

            await _soon(get("/bytes/10"))
            tasks = [asyncio.ensure_future(get("/hold-headers")) for _ in range(200)]
            await _soon(server.received(1 + 5))
            server.abort()
            server.release.set()
            assert await _soon(asyncio.gather(*tasks)) == [b"held"] * 200
        assert server.connections == 2


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_requests_over_the_stream_limits_wait_for_a_slot():
    """The local limit holds under a higher server one, and a lowered server limit is waited for."""
    async with H2Server() as server:
        config = Http2Config(max_streams=4)
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False, http2_config=config) as client:

            async def get(path):
                return await (await client.get(server.url + path)).content()

            await _soon(get("/bytes/10"))
            tasks = [asyncio.ensure_future(get("/queued")) for _ in range(8)]
            await _soon(server.received(5))
            await asyncio.sleep(0.05)
            assert len(server.paths) == 5

            (connection,) = client.connector.pools[":default"].connections.values()
            server.limit(2)
            await _until(lambda: connection.h2conn.remote_settings.max_concurrent_streams == 2)
            for _ in tasks:
                await _until(lambda: server.queued)
                server.answer()
            assert await _soon(asyncio.gather(*tasks)) == [b"held"] * 8
        assert server.connections == 1


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("path", ["/stall", "/bytes/10"])
async def test_h2_error_while_sending_reaches_the_caller(path):
    """With or without a response already received."""

    async def body():
        yield b"partial"
        await asyncio.sleep(0.05)
        raise ValueError("broken body")

    async with H2Server() as server:
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:
            with pytest.raises(ValueError, match="broken body"):
                await _soon(client.post(server.url + path, data=body()))
            with pytest.raises(HttpParsingError) as error:
                await _soon(client.get(server.url + path, headers={"TE": "gzip"}))
            assert isinstance(error.value.__cause__, h2.exceptions.ProtocolError)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_stream_error_is_answered_with_its_reset():
    async with H2Server() as server:
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:
            with pytest.raises(ConnectionDisconnected):
                await _soon(client.get(server.url + "/overflow"))
            await _until(lambda: server.resets)
            assert server.resets == [(1, h2.errors.ErrorCodes.FLOW_CONTROL_ERROR)]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("path", ["/flood", "/ping-upload"])
async def test_h2_only_a_peer_that_does_not_read_the_replies_is_disconnected(path, mocker):
    """The limit counts unsent replies, not the upload waiting in the same write buffer."""
    mocker.patch("aiosonic.http2._MAX_UNSENT_REPLIES", 16 * 1024)
    async with H2Server(window=2**22) as server:
        server.server.sockets[0].setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:
            await _soon((await _soon(client.get(f"{server.url}/bytes/10"))).content())
            (connection,) = client.connector.pools[":default"].connections.values()
            connection.writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)

            if path == "/flood":
                response = await _soon(client.get(server.url + path))
                with pytest.raises(ConnectionDisconnected):
                    await _soon(response.content())
            else:
                response = await _soon(client.post(server.url + path, data=b"x" * 2_000_000))
                assert await _soon(response.content()) == b"uploaded"
                assert server.connections == 1


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("path", ["/early-response", "/early-reset", "/held-upload"])
async def test_h2_blocked_upload_is_woken(path):
    """By a reset of its stream, with or without a response, and by a bigger initial window."""
    async with H2Server() as server:
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:
            upload = asyncio.ensure_future(client.post(server.url + path, data=b"x" * 200000))
            await _soon(server.received(1))
            if path == "/early-reset":
                with pytest.raises(ConnectionDisconnected):
                    await _soon(upload)
                return
            if path == "/held-upload":
                await asyncio.sleep(0.05)
                server.initial_window(2**20)
            response = await _soon(upload)
            assert response.status_code == (413 if path == "/early-response" else 200)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("building", ["works", "fails"])
async def test_h2_replaced_connection_ends_after_a_response_with_odd_headers(building, mocker):
    """A header that is not UTF-8 is replaced, and a response that can not be built releases its stream."""
    async with H2Server() as server:
        connector = TCPConnector({":default": PoolConfig(max_conn_requests=2)}, http2=True)
        async with aiosonic.HTTPClient(connector, http2=True, verify_ssl=False) as client:

            async def quick():
                await _soon((await _soon(client.get(f"{server.url}/bytes/10"))).content())

            await quick()
            slow = asyncio.ensure_future(client.get(f"{server.url}/queued-open"))
            await _soon(server.received(2))
            await quick()
            await quick()
            assert server.open_connections() == 2

            if building == "fails":
                mocker.patch("aiosonic.http2._build_response", side_effect=RuntimeError("broken"))
                server.answer()
                with pytest.raises(RuntimeError, match="broken"):
                    await _soon(slow)
            else:
                server.answer()
                response = await _soon(slow)
                assert response.headers["x-trace"] == "\ufffd\ufffd"
                await response.aclose()
            await _until(lambda: server.open_connections() == 1)


@pytest.mark.asyncio
async def test_h2_reader_ends_quietly_when_the_transport_is_lost(mocker):
    """Python 3.10 keeps reporting it as open, and raises AttributeError for the size of its write buffer."""
    mocker.patch("aiosonic.http2.Http2Handler.__init__", lambda self: None)
    handler = Http2Handler()
    handler.loop = asyncio.get_event_loop()
    handler.reader = mocker.MagicMock()
    handler.reader.read = mocker.AsyncMock(side_effect=[b"data", ConnectionResetError()])
    handler.h2conn = mocker.MagicMock()
    handler.h2conn.receive_data.return_value = []
    handler.h2conn.data_to_send.return_value = bytes(9)
    handler.writer = writer = mocker.MagicMock()
    writer.is_closing.return_value = False
    writer.transport.get_write_buffer_size.side_effect = AttributeError

    await handler.reader_t()

    writer.write.assert_not_called()
    writer.transport.abort.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("streams,size", [(1, 4 * 2**20), (1, 5 * 2**20), (16, 2**20)])
async def test_h2_bodies_filling_a_window_are_not_reset_by_node(http2_serv, streams, size):
    async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:

        async def download():
            response = await _soon(client.get(f"{http2_serv}/drain/{size}"))
            await asyncio.sleep(0.2)
            return len(await _soon(response.content()))

        assert await asyncio.gather(*(download() for _ in range(streams))) == [size] * streams


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_h2_unsolicited_ping_ack_is_ignored():
    async with H2Server() as server:
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:
            await _soon(client.get(f"{server.url}/bytes/10"))
            server.writer.write(PingFrame(0, b"12345678", flags=["ACK"]).serialize())
            response = await _soon(client.get(f"{server.url}/bytes/10"))
            assert len(await _soon(response.content())) == 10
        assert server.connections == 1


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "path,complete", [("reset-after/100", True), ("reset-after/99", False), ("cancel-after/100", False)]
)
async def test_h2_reset_without_error_ends_only_a_complete_body(path, complete):
    async with H2Server(max_streams=1) as server:
        async with aiosonic.HTTPClient(http2=True, verify_ssl=False) as client:
            for _ in range(2):
                response = await _soon(client.get(f"{server.url}/{path}"))
                await asyncio.sleep(0.05)
                if complete:
                    assert await _soon(response.content()) == b"a" * 100
                else:
                    with pytest.raises(ConnectionDisconnected):
                        await _soon(response.content())
            await _soon((await _soon(client.get(f"{server.url}/bytes/10"))).content())
            connection = next(iter(client.connector.pools[":default"].connections.values()))
            assert not connection.h2handler.requests
        assert server.connections == 1
        assert not server.resets


@pytest.mark.asyncio
async def test_h2_stream_credits_are_even(mocker):
    connection = mocker.MagicMock()
    connection.h2conn = mocker.MagicMock()
    connection.writer.drain = mocker.AsyncMock()
    connection.reader.read = mocker.AsyncMock(return_value=b"")
    handler = Http2Handler(connection, Http2Config(initial_window_size=100))
    lengths = [1, 3, 25, 7, 99, 101]

    flow_cb = handler._make_flow_cb(1)
    for length in lengths:
        flow_cb(length)

    calls = connection.h2conn.increment_flow_control_window.call_args_list
    credits = [call.args[0] for call in calls if call.args[1:] == (1,)]
    assert credits and not any(credit % 2 for credit in credits)
    assert 0 <= sum(lengths) - sum(credits) < 100 // 4

    handler.cleanup()
    await asyncio.sleep(0)
