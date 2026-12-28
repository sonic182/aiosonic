import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator, List, Tuple

import pytest

from aiosonic import HTTPClient, HttpResponse, SSEClient, connection
from aiosonic.connectors import TCPConnector
from aiosonic.exceptions import SSEConnectionError, SSEParsingError, StreamConsumed  # noqa: F401
from aiosonic.pools import PoolConfig
from aiosonic.sse_client import SSEConnection
from aiosonic.sse_config import RequestConfig


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_connection(sse_serv):
    """Test basic SSE connection and event parsing."""
    client = SSEClient()
    async with client.connect(sse_serv) as sse_conn:
        events = []
        async for event in sse_conn:
            events.append(event)
            if len(events) == 3:  # Expecting 3 events from the test server
                break

        assert len(events) == 3
        assert events[0]["data"] == "hello"
        assert events[0]["event"] == "message"
        assert events[0]["id"] == "1"
        assert events[1]["data"] == "world"
        assert events[1]["event"] == "message"
        assert events[1]["id"] == "2"
        assert events[2]["data"] == "test data\nwith two lines"
        assert events[2]["event"] == "custom"
        assert events[2]["id"] == "3"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_reconnection(sse_serv_reconnect):
    """Test SSE client with reconnection logic."""
    client = SSEClient()
    # The test server will close the connection after 1 event, then reconnect
    sse_conn = await client.connect(sse_serv_reconnect, reconnect=True, retry_delay=100)

    events = []
    async for event in sse_conn:
        events.append(event)
        if len(events) == 2:  # Expecting 2 events after reconnection
            break

    assert len(events) == 2
    assert events[0]["data"] == "event 1"
    assert events[1]["data"] == "event 2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_no_reconnection(sse_serv_reconnect):
    """Test SSE client without reconnection logic."""
    client = SSEClient()
    conn = await client.connect(sse_serv_reconnect, reconnect=False)
    events = []
    async for event in conn:
        events.append(event)
    assert len(events) == 1
    # The test server keeps a per-URL reconnect counter across the session, so
    # this test can receive either the first or second event depending on order
    # of execution. Accept either to keep the test stable.
    assert events[0]["data"] in ("event 1", "event 2")


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_parsing_error(sse_serv_malformed):
    """Test SSE client with malformed events."""
    client = SSEClient()
    sse_conn = await client.connect(sse_serv_malformed)

    with pytest.raises(SSEParsingError):
        async for _ in sse_conn:
            pass


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_connection_error(http_serv):
    """Test SSE client with a non-SSE endpoint."""
    client = SSEClient()
    with pytest.raises(SSEConnectionError):
        await client.connect(http_serv)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_post_request_with_json(sse_serv_post):
    """Test POST request with JSON body returning SSE stream."""
    client = SSEClient()
    async with client.connect(
        sse_serv_post, method="POST", json={"message": "hello world", "model": "gpt-4"}
    ) as sse_conn:
        events = []
        async for event in sse_conn:
            events.append(event)
            if len(events) == 2:  # Expecting 2 events from the test server
                break

        assert len(events) == 2
        assert "POST received: hello world" in events[0]["data"]
        assert events[0]["event"] == "post-response"
        assert events[0]["id"] == "1"
        assert "Stream data for: gpt-4" in events[1]["data"]
        assert events[1]["event"] == "post-response"
        assert events[1]["id"] == "2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_put_request_with_data(sse_serv_put):
    """Test PUT request with data returning SSE stream."""
    client = SSEClient()
    async with client.connect(sse_serv_put, method="PUT", data="updated content") as sse_conn:
        events = []
        async for event in sse_conn:
            events.append(event)
            if len(events) == 2:  # Expecting 2 events from the test server
                break

        assert len(events) == 2
        assert "PUT received: updated content" in events[0]["data"]
        assert events[0]["event"] == "put-response"
        assert events[0]["id"] == "1"
        assert "PUT update confirmed" in events[1]["data"]
        assert events[1]["event"] == "put-response"
        assert events[1]["id"] == "2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_patch_request(sse_serv_patch):
    """Test PATCH request returning SSE stream."""
    client = SSEClient()
    async with client.connect(sse_serv_patch, method="PATCH", data='{"field": "new value"}') as sse_conn:
        events = []
        async for event in sse_conn:
            events.append(event)
            if len(events) == 2:  # Expecting 2 events from the test server
                break

        assert len(events) == 2
        assert 'PATCH received: {"field": "new value"}' in events[0]["data"]
        assert events[0]["event"] == "patch-response"
        assert events[0]["id"] == "1"
        assert "PATCH applied" in events[1]["data"]
        assert events[1]["event"] == "patch-response"
        assert events[1]["id"] == "2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_delete_request(sse_serv_delete):
    """Test DELETE request returning SSE stream."""
    client = SSEClient()
    async with client.connect(sse_serv_delete, method="DELETE") as sse_conn:
        events = []
        async for event in sse_conn:
            events.append(event)
            if len(events) == 2:  # Expecting 2 events from the test server
                break

        assert len(events) == 2
        assert "DELETE initiated" in events[0]["data"]
        assert events[0]["event"] == "delete-response"
        assert events[0]["id"] == "1"
        assert "DELETE completed" in events[1]["data"]
        assert events[1]["event"] == "delete-response"
        assert events[1]["id"] == "2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_get_with_query_params(sse_serv_params):
    """Test GET request with query parameters returning SSE stream."""
    client = SSEClient()
    async with client.connect(
        sse_serv_params,
        method="GET",
        params={"channel": "updates", "since": "2023-01-01", "limit": "10"},
    ) as sse_conn:
        events = []
        async for event in sse_conn:
            events.append(event)
            if len(events) == 2:  # Expecting 2 events from the test server
                break

        assert len(events) == 2
        # Check that params are included in the response
        assert "channel" in events[0]["data"]
        assert "updates" in events[0]["data"]
        assert "Channel: updates" in events[1]["data"]
        assert events[1]["event"] == "params-response"
        assert events[1]["id"] == "2"


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_put_reconnection_with_body(sse_serv_post_reconnect):
    """Test PUT request reconnection preserving request body."""
    client = SSEClient()
    sse_conn = await client.connect(
        sse_serv_post_reconnect,
        method="PUT",
        json={"test": "reconnect"},
        reconnect=True,
        retry_delay=100,
    )

    events = []
    async for event in sse_conn:
        events.append(event)
        if len(events) == 2:  # Expecting 2 events after reconnection
            break

    assert len(events) == 2
    assert "First POST:" in events[0]["data"]
    assert "Reconnected POST:" in events[1]["data"]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_sse_keep_connection(sse_serv):
    """Test SSE client with keep_connection=True does not close the connection."""
    client = SSEClient()
    async with client.connect(sse_serv, keep_connection=True) as sse_conn:
        events = []
        async for event in sse_conn:
            events.append(event)
            if len(events) == 2:  # Collect a few events
                break

        assert len(events) == 2
        # After exiting context, connection should not be closed
        # We can't directly check, but ensure no exceptions and behavior is as expected


def test_sse_parse_invalid_retry():
    """SSEConnection._parse_event raises SSEParsingError for a non-numeric retry value."""
    config = RequestConfig(method="GET", url="http://example.com")
    conn = SSEConnection.__new__(SSEConnection)
    conn._config = config
    with pytest.raises(SSEParsingError, match="retry"):
        conn._parse_event("retry: abc\n\n")


_STREAM_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"


def _stream(events: bytes, end: bytes = b"0\r\n\r\n") -> bytes:
    return b"%s%x\r\n%s\r\n%s" % (_STREAM_HEAD, len(events), events, end)


@asynccontextmanager
async def _answering_server(*answers: bytes) -> AsyncIterator[Tuple[str, List[bytes]]]:
    """Read each request, give it the next answer and close its connection."""
    requests: List[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        if b"chunked" in request:
            try:
                request += await reader.readuntil(b"0\r\n\r\n")
            except asyncio.IncompleteReadError:
                writer.close()
                return
        requests.append(request)
        writer.write(answers[len(requests) - 1])
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", requests


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_sse_opens_new_connections_after_a_cut_and_a_failed_attempt() -> None:
    cut_in_chunk = _stream(b"id: 1\ndata: one\n\nid: 9\ndata: partial", end=b"100\r\ndata: half")
    cut_between_chunks = _stream(b"id: 2\ndata: two\n\n", end=b"")
    answers = (cut_in_chunk, b"", cut_between_chunks, _stream(b"id: 3\ndata: three\n\n"))
    kept_responses: List[HttpResponse] = []
    connector = TCPConnector(pool_configs={":default": PoolConfig(size=1)})
    async with _answering_server(*answers) as (url, requests):
        async with HTTPClient(connector, event_hooks={"response": [kept_responses.append]}) as client:
            async with SSEClient(client).connect(url, retry_delay=20) as conn:

                async def first_three() -> List[str]:
                    events = []
                    async for event in conn:
                        events.append(event["data"])
                        if len(events) == 3:
                            break
                    return events

                assert await asyncio.wait_for(first_three(), 3) == ["one", "two", "three"]

    assert len(requests) == 4
    assert b"Last-Event-ID" not in requests[0]
    assert all(b"Last-Event-ID: 1\r\n" in request for request in requests[1:3])
    assert b"Last-Event-ID: 2\r\n" in requests[3]


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_sse_raises_on_refused_answers_and_releases_their_connections() -> None:
    refused = b"HTTP/1.1 503 Unavailable\r\nTransfer-Encoding: chunked\r\n\r\n4\r\nbusy\r\n0\r\n\r\n"
    ok = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    connector = TCPConnector(pool_configs={":default": PoolConfig(size=1)})
    async with _answering_server(refused, _stream(b"data: one\n\n"), refused, ok) as (url, _):
        async with HTTPClient(connector) as client:
            with pytest.raises(SSEConnectionError) as refused_connect:
                await asyncio.wait_for(SSEClient(client).connect(url), 3)
            conn = await asyncio.wait_for(SSEClient(client).connect(url, retry_delay=20), 3)

            async def consume() -> None:
                async for _ in conn:
                    pass

            with pytest.raises(SSEConnectionError) as refused_reconnect:
                await asyncio.wait_for(consume(), 3)
            response = await asyncio.wait_for(client.get(url), 3)
            assert await response.text() == "ok"
            assert "503" in str(refused_connect.value)
            assert "503" in str(refused_reconnect.value)


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize("failing", ["connect", "reconnect"])
async def test_sse_does_not_send_a_consumed_body_again(failing: str) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield b"payload"

    stream = _stream(b"data: one\n\n")
    first = b"" if failing == "connect" else stream
    async with _answering_server(first, stream) as (url, requests):

        async def consume() -> None:
            conn = await SSEClient().connect(url, method="PUT", data=body(), retry_delay=20)
            async for _ in conn:
                pass

        with pytest.raises(SSEConnectionError, match="can not be sent again") as refused:
            await asyncio.wait_for(consume(), 3)

    assert isinstance(refused.value.__cause__, StreamConsumed)
    assert len(requests) == 1
    assert b"payload" in requests[0]


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_sse_close_ends_the_wait_to_reconnect() -> None:
    async with _answering_server(_stream(b"data: one\n\n")) as (url, requests):
        conn = await SSEClient().connect(url, retry_delay=60_000)
        events = conn.__aiter__()
        assert (await anext(events))["data"] == "one"
        following = asyncio.ensure_future(anext(events, None))
        await asyncio.sleep(0.2)
        await conn.close()
        assert await asyncio.wait_for(following, 3) is None

    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "failure, asking", [(ConnectionRefusedError, False), (asyncio.TimeoutError, False), (ConnectionRefusedError, True)]
)
async def test_sse_retries_the_first_connection_while_the_body_is_not_read(mocker, failure, asking) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield b"payload"

    open_connection = connection.open_connection
    attempts = []

    async def refuse_once(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise failure()
        return await open_connection(**kwargs)

    pending = [asking]

    async def ask_elsewhere_once(*_) -> None:
        if pending.pop() if pending else False:
            await HTTPClient().get("http://127.0.0.1:1")

    mocker.patch("aiosonic.connection.open_connection", refuse_once)
    async with _answering_server(_stream(b"data: one\n\n")) as (url, requests):
        async with HTTPClient(event_hooks={"request": [ask_elsewhere_once]}) as client:
            connect = SSEClient(client).connect(url, method="POST", data=body(), retry_delay=20)
            async with await asyncio.wait_for(connect, 3):
                pass

    assert len(attempts) == 2
    assert b"payload" in requests[0]


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize("ending", ["clean", "cut", "no_answer"])
async def test_sse_does_not_send_a_post_again(ending) -> None:
    stream = _stream(b"data: one\n\n", b"0\r\n\r\n" if ending == "clean" else b"")
    async with _answering_server(b"" if ending == "no_answer" else stream, stream) as (url, requests):
        events = []
        opened: List[SSEConnection] = []

        async def consume() -> None:
            if not opened:
                opened.append(await SSEClient().connect(url, method="POST", json={"buy": 1}, retry_delay=20))
            async for event in opened[0]:
                events.append(event["data"])

        if ending == "clean":
            await asyncio.wait_for(consume(), 3)
            await asyncio.wait_for(consume(), 3)
        else:
            with pytest.raises(SSEConnectionError) as error:
                await asyncio.wait_for(consume(), 3)
            assert error.value.__cause__ is not None
        if ending == "cut":
            for _ in range(2):
                with pytest.raises(SSEConnectionError):
                    await asyncio.wait_for(consume(), 3)

    assert events == ([] if ending == "no_answer" else ["one"])
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize("asking", ["request_body", "response_hook"])
async def test_sse_does_not_send_a_post_again_when_another_request_it_runs_is_refused(mocker, asking) -> None:
    open_connection = connection.open_connection
    ports = []

    async def refuse_port_1(**kwargs):
        ports.append(kwargs["port"])
        if kwargs["port"] == 1:
            raise ConnectionRefusedError()
        return await open_connection(**kwargs)

    async def ask_elsewhere(*_) -> None:
        await HTTPClient().get("http://127.0.0.1:1")

    async def body() -> AsyncIterator[bytes]:
        await ask_elsewhere()
        yield b"payload"

    mocker.patch("aiosonic.connection.open_connection", refuse_port_1)
    hooks = {"response": [ask_elsewhere]} if asking == "response_hook" else {}
    data = body() if asking == "request_body" else b"payload"
    async with _answering_server(_stream(b"data: one\n\n"), _stream(b"data: one\n\n")) as (url, _):
        async with HTTPClient(event_hooks=hooks) as client:
            connect = SSEClient(client).connect(url, method="POST", data=data, retry_delay=20)
            with pytest.raises(SSEConnectionError) as error:
                await asyncio.wait_for(connect, 3)

    assert isinstance(error.value.__cause__, ConnectionRefusedError)
    assert len([port for port in ports if port != 1]) == 1


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_sse_ignores_an_event_id_a_header_can_not_carry() -> None:
    streams = _stream(b"id: a\x01b\ndata: one\n\n"), _stream(b"data: two\n\n")
    async with _answering_server(*streams) as (url, requests):
        events = []
        async with await SSEClient().connect(url, retry_delay=20) as conn:

            async def consume() -> None:
                async for event in conn:
                    events.append((event["id"], event["data"]))
                    if len(events) == 2:
                        break

            await asyncio.wait_for(consume(), 3)

    assert events == [(None, "one"), (None, "two")]
    assert b"Last-Event-ID" not in requests[1]
