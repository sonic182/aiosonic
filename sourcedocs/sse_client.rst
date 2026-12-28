.. _sse_client:

SSE Client
==========

The Server-Sent Events (SSE) client allows consuming a stream of events over a single HTTP connection.

This module exposes the high-level :class:`aiosonic.SSEClient` API as well as low-level connection objects
used internally. The client is designed to be used with async context managers and async iteration:

Key features
------------

- Connect to standard SSE endpoints that return ``text/event-stream``.
- Automatic reconnection support with configurable retry delay and Last-Event-ID handling.
- Event parsing compatible with the SSE specification (``data``, ``event``, ``id``, ``retry`` fields).
- Deduplication of events by ``id`` and by last yielded ``data`` to reduce duplicate deliveries after reconnects.

Usage overview
--------------

Typical usage follows one of two patterns:

- Await the connect awaitable to obtain an ``SSEConnection`` and iterate over events:

.. code-block:: python

    from aiosonic import SSEClient
    import asyncio

    async def main():
        client = SSEClient()
        sse_conn = await client.connect("https://example.com/stream")
        async for event in sse_conn:
            print(event["event"], event["data"])  # event is a dict with keys: data, event, id, retry

        await sse_conn.close()

    asyncio.run(main())

- Use the connection's async context manager (recommended) for stream cleanup.
  ``SSEClient`` itself is not an async context manager; when supplying an ``HTTPClient``,
  close that client explicitly when finished:

.. code-block:: python

    client = SSEClient()
    async with client.connect("https://example.com/stream") as sse_conn:
        async for event in sse_conn:
            print(event["data"])  # handle events

Parameters and configuration
----------------------------

The :meth:`aiosonic.SSEClient.connect` method accepts the same general parameters as the HTTP client, with
additional SSE-specific options:

- ``reconnect`` (bool): automatically open a new connection when the stream ends or is cut. Default: ``True``.
  Only idempotent methods are sent again, see :ref:`sse_reconnection`.
- ``retry_delay`` (int): milliseconds to wait between reconnect attempts. Default: ``3000`` (3 seconds).
- ``keep_connection`` (bool): if ``True`` the underlying TCP connection will be kept open even after the
  SSE stream ends. This is experimental and may be unsafe with some servers.

Event parsing and semantics
---------------------------

Each yielded event is a mapping with the following keys:

- ``data`` (str): the combined ``data`` lines for the event (newlines preserved).
- ``event`` (Optional[str]): the event type if provided by the server.
- ``id`` (Optional[str]): the event id. Used for deduplication and Last-Event-ID when reconnecting.
- ``retry`` (Optional[int]): the parsed server-suggested retry interval in milliseconds.
  It is reported to the caller; reconnection currently uses the configured ``retry_delay``.

The implementation follows the SSE spec for line parsing. Malformed lines or invalid ``retry`` values will
raise :class:`aiosonic.exceptions.SSEParsingError`.

.. _sse_reconnection:

Error handling and reconnection
-------------------------------

- An invalid initial HTTP status or content type raises :class:`aiosonic.exceptions.SSEConnectionError`
  immediately.
- With ``reconnect=True``, a request is only sent again by itself if its method is idempotent (``GET``, ``HEAD``,
  ``OPTIONS``, ``TRACE``, ``PUT``, ``DELETE``), as sending another one twice may repeat what it does.
- With an idempotent method, other failures of the first connection are retried, and while iterating a stream that
  ends or is cut, and a failed attempt to connect again, are followed after ``retry_delay`` by a new connection, for
  as long as the server is down. An unfinished event is discarded. ``close()`` ends the iteration, also while it
  waits. A body that can not be sent again (an iterator, or a multipart file not given by path) is not repeated once
  it may have been read: :class:`aiosonic.exceptions.SSEConnectionError` is raised.
- With any other method, such as ``POST``, a stream that ends just ends the iteration and nothing is sent again, and
  a cut one raises :class:`aiosonic.exceptions.SSEConnectionError`, chained to its cause.
- The first connection of any method is retried while it could not be made (refused, DNS failure, connect timeout),
  as nothing was sent, unless ``follow=True`` or the body is a ``MultipartForm``.
- A custom client passed to ``SSEClient`` must not let connection errors of its own other requests escape from
  ``request()``, as they can be taken for a failure of this one, which would then be sent again.
- A reconnection answered with anything but a ``200`` ``text/event-stream`` response raises
  :class:`aiosonic.exceptions.SSEConnectionError`.
- With reconnection disabled, errors while iterating raise :class:`aiosonic.exceptions.SSEConnectionError`.
  Parse errors always raise :class:`aiosonic.exceptions.SSEParsingError`.
- When reconnecting, the client will include the last seen event id in the ``Last-Event-ID`` header, and
  deduplicate events by id and by the last yielded ``data`` to minimize duplicate deliveries.

Examples
--------

OpenAI-style streaming with a POST and JSON body::

    client = SSEClient()
    async with client.connect(
        "https://api.openai.com/v1/chat/completions",
        method="POST",
        json={"model": "<model>", "messages": [...], "stream": True},
        headers={"Authorization": "Bearer <token>"},
    ) as sse_conn:
        async for event in sse_conn:
            print(event["data"])

Notes and tips
--------------

- If you need precise control over reconnection or want to implement custom retry backoff, set
  ``reconnect=False`` and handle reconnection logic in your application.
- For idempotent processing across restarts, persist the last-seen event id reported in ``event['id']``.

.. automodule:: aiosonic.sse_client
    :members:
    :undoc-members:
    :show-inheritance:
