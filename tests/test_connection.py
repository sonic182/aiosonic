import asyncio
from urllib.parse import urlparse
from unittest.mock import MagicMock

import pytest

import aiosonic
from aiosonic.connection import Connection
from aiosonic.connectors import TCPConnector
from aiosonic.exceptions import MissingReaderException, MissingWriterException, RequestTimeout
from aiosonic.pools import PoolConfig


class IdleTrackingConnection(Connection):
    """Connection class that tracks creation with unique IDs."""

    next_id = 0

    def __init__(self, pool):
        super().__init__(pool)
        self.id = IdleTrackingConnection.next_id
        IdleTrackingConnection.next_id += 1


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_max_conn_idle_ms(http_serv):
    """Test that connections idle longer than max_conn_idle_ms are closed and recreated."""
    url = http_serv

    IdleTrackingConnection.next_id = 0

    # Create a pool with a 500ms idle timeout
    pool_config = PoolConfig(size=1, max_conn_idle_ms=500)
    connector = TCPConnector({":default": pool_config}, connection_cls=IdleTrackingConnection)

    async with aiosonic.HTTPClient(connector) as client:
        # First request - creates connection #0
        res1 = await client.get(url)
        assert res1.status_code == 200
        await res1.text()

        # Check we have connection #0
        conn1_id = None
        async with await connector.pools[":default"].acquire() as conn:
            conn1_id = conn.id
        assert conn1_id == 0

        # Wait a short time (not exceeding idle timeout)
        await asyncio.sleep(0.2)

        # Second request - should reuse the same connection
        res2 = await client.get(url)
        assert res2.status_code == 200
        await res2.text()

        # Verify same connection was used
        async with await connector.pools[":default"].acquire() as conn:
            assert conn.id == conn1_id

        # Now wait longer than the idle timeout
        await asyncio.sleep(0.6)

        # Third request - should create a new connection
        res3 = await client.get(url)
        assert res3.status_code == 200
        await res3.text()

        # Verify a new connection was created
        async with await connector.pools[":default"].acquire() as conn:
            assert conn.id > conn1_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "max_requests,close_writer,expect_reuse",
    [(None, False, True), (0, False, False), (None, True, False)],
)
async def test_keepalive_reuse_respects_connection_lifecycle(http_serv, max_requests, close_writer, expect_reuse):
    """Keep-alive reuses healthy connections but replaces closed or exhausted ones."""
    connector = TCPConnector({":default": PoolConfig(size=1, max_conn_requests=max_requests)})
    client = aiosonic.HTTPClient(connector)
    try:
        first = await client.get(http_serv)
        assert await first.content() == b"Hello, world"
        first_writer = first._connection.writer
        if close_writer:
            first_writer.close()
            await first_writer.wait_closed()

        second = await client.get(http_serv)
        assert second.status_code == 200
        assert await second.content() == b"Hello, world"
        assert (second._connection.writer is first_writer) == expect_reuse
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_max_conn_requests_recycles_the_connection_once_per_limit():
    accepted = 0

    async def handle(reader, writer):
        nonlocal accepted
        accepted += 1
        try:
            while True:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    client = aiosonic.HTTPClient(TCPConnector({":default": PoolConfig(size=1, max_conn_requests=2)}))
    connections = []
    async with server:
        try:
            for _ in range(6):
                response = await client.get(url)
                assert await response.text() == "ok"
                connections.append(accepted)
        finally:
            await client.aclose()
    assert connections == [1, 1, 2, 2, 3, 3]


def test_is_connected_false_before_connect():
    from aiosonic.pools import CyclicQueuePool, PoolConfig

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    assert not conn.is_connected


def test_close_resets_proxy_tunnel_state():
    """Test closing a connection clears its proxy tunnel state."""
    from aiosonic.pools import CyclicQueuePool

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    conn.proxy_connected = True
    conn.proxy_target = ("https", "second.example", 443)

    conn.close()

    assert not conn.proxy_connected
    assert conn.proxy_target is None


@pytest.mark.asyncio
async def test_upgrade_passes_server_hostname(mocker):
    """Test TLS upgrades pass the destination hostname for verification."""
    from aiosonic.pools import CyclicQueuePool

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    conn.writer = mocker.MagicMock()
    conn.writer.start_tls = mocker.AsyncMock()
    ssl_context = mocker.MagicMock()

    await conn.upgrade(ssl_context, server_hostname="second.example")

    conn.writer.start_tls.assert_awaited_once_with(ssl_context, server_hostname="second.example")


@pytest.mark.asyncio
async def test_write_without_writer():
    from aiosonic.pools import CyclicQueuePool, PoolConfig

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    with pytest.raises(MissingWriterException):
        conn.write(b"data")


@pytest.mark.asyncio
async def test_readline_without_reader():
    from aiosonic.pools import CyclicQueuePool, PoolConfig

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    with pytest.raises(MissingReaderException):
        await conn.readline()


@pytest.mark.asyncio
async def test_readexactly_without_reader():
    from aiosonic.pools import CyclicQueuePool, PoolConfig

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    with pytest.raises(MissingReaderException):
        await conn.readexactly(4)


@pytest.mark.asyncio
async def test_read_without_reader():
    from aiosonic.pools import CyclicQueuePool, PoolConfig

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    with pytest.raises(MissingReaderException):
        await conn.read(4)


@pytest.mark.asyncio
async def test_readuntil_without_reader():
    from aiosonic.pools import CyclicQueuePool, PoolConfig

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    with pytest.raises(MissingReaderException):
        await conn.readuntil(b"\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "expected_port", "expects_tls"),
    [
        ("https://example.com/resource", 443, True),
        ("wss://example.com/socket", 443, True),
        ("http://example.com/resource", 80, False),
        ("ws://example.com/socket", 80, False),
    ],
)
async def test_connect_uses_expected_default_port_and_tls_for_scheme(mocker, url, expected_port, expects_tls):
    from aiosonic.pools import CyclicQueuePool, PoolConfig

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    reader = object()
    writer = MagicMock()
    writer.get_extra_info.return_value = None
    open_connection = mocker.patch(
        "aiosonic.connection.open_connection",
        new=mocker.AsyncMock(return_value=(reader, writer)),
    )

    await conn.connect(
        urlparse(url),
        {"hostname": "example.com", "family": 0, "proto": 0, "flags": 0},
        verify=True,
        ssl_context=None,
    )

    assert open_connection.await_count == 1
    kwargs = open_connection.await_args.kwargs
    assert kwargs["port"] == expected_port
    if expects_tls:
        assert kwargs["server_hostname"] == "example.com"
        assert kwargs["ssl"] is not None
    else:
        assert "server_hostname" not in kwargs
        assert kwargs["ssl"] is None


@pytest.mark.asyncio
async def test_connect_reopens_when_scheme_changes_on_same_host(mocker):
    from aiosonic.pools import CyclicQueuePool, PoolConfig

    pool = CyclicQueuePool(PoolConfig(size=1), Connection)
    conn = Connection(pool)
    writer = MagicMock()
    writer.get_extra_info.return_value = None
    writer.is_closing.return_value = False
    open_connection = mocker.patch(
        "aiosonic.connection.open_connection",
        new=mocker.AsyncMock(return_value=(object(), writer)),
    )
    dns_info = {"hostname": "example.com", "family": 0, "proto": 0, "flags": 0}

    await conn.connect(urlparse("http://example.com/"), dns_info, verify=True, ssl_context=None)
    await conn.connect(urlparse("http://example.com:80/"), dns_info, verify=True, ssl_context=None)
    assert open_connection.await_count == 1

    await conn.connect(urlparse("https://example.com/"), dns_info, verify=True, ssl_context=None)
    assert open_connection.await_count == 2
    assert open_connection.await_args.kwargs["port"] == 443


async def _late_answer_server():
    async def handle(reader, writer):
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                path = head.split(b" ")[1]
                body = b"response for " + path
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body))
                if path == b"/slow-headers":
                    await asyncio.sleep(0.5)
                elif path == b"/slow-body":
                    writer.write(body[:5])
                    await writer.drain()
                    await asyncio.sleep(0.5)
                    body = body[5:]
                writer.write(body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"


@pytest.mark.asyncio
@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "timeout_kind, slow_path",
    [("cancel", "/slow-headers"), ("request_timeout", "/slow-headers"), ("cancel", "/slow-body")],
)
async def test_timed_out_request_on_reused_connection_does_not_leak_response(timeout_kind, slow_path):
    server, url = await _late_answer_server()
    client = aiosonic.HTTPClient(connector=TCPConnector(pool_configs={":default": PoolConfig(size=1)}))
    async with server:
        try:
            await client.get(url + "/first")
            with pytest.raises((asyncio.TimeoutError, RequestTimeout)):
                if timeout_kind == "cancel":
                    await asyncio.wait_for(client.get(url + slow_path), 0.1)
                else:
                    await client.get(url + slow_path, timeouts=aiosonic.Timeouts(request_timeout=0.1))
            await asyncio.sleep(0.6)
            response = await asyncio.wait_for(client.get(url + "/after"), 1)
            assert await response.text() == "response for /after"
        finally:
            await client.aclose()
