# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- A pooled connection that reaches `PoolConfig.max_conn_requests` (1000 by default) is replaced by a new one that is reused in turn. Before, the request count was not reset, so from then on every request on it opened a new TCP connection, and a new TLS session with https. A connection that serves one request at a time is now replaced after exactly that many requests, not one more ([#671](https://github.com/sonic182/aiosonic/issues/671)).
- HTTP/2 responses that are read late or never no longer use up the connection's flow-control window, after which (about 4 MiB in total by default) every request on the connection hung with no timeout. The connection window is now the largest the protocol allows and is credited as data arrives, the stream window is credited as it is read, and a response dropped or closed before its end is cancelled with `RST_STREAM`, so memory is bounded by the window of each stream times the streams in flight, not by the connection window. A connection whose server leaves more than 1 MiB of replies (like `PING` or `SETTINGS` acknowledgements) unread is closed.
- An HTTP/2 response from a Node server whose body filled the flow-control window exactly, like 4 MiB read late with the defaults, could not be read to its end (the read waited forever), as Node then resets the stream without ending it. The advertised window now has an odd size, so common sizes no longer fill it exactly. Without `Content-Length`, a body that does fill it exactly can still raise `ConnectionDisconnected`.
- An unsolicited HTTP/2 `PING` acknowledgement from the server is ignored. Before, it raised `MissingEvent` in the task that reads the connection, which stopped there and failed the requests on it.
- HTTP/2 requests over the server's `MAX_CONCURRENT_STREAMS`, also after it lowers it, now wait for a free stream instead of hanging until their timeout. Requests already sent before its `SETTINGS` arrive are not held back. The server value no longer replaces `Http2Config.max_streams`, which limits the requests and unread responses in flight even when the server allows more.
- When an HTTP/2 connection drops, the requests waiting for a free stream on it now fail, or are retried, at once and without closing the new connection, instead of waiting until their timeout.
- An error while sending an HTTP/2 request, like one raised by an iterator body, is raised at once. Before, it was ignored and the request waited for a response until its timeout. A request that HTTP/2 does not allow, like one with a `TE: gzip` header, raises `HttpParsingError`.
- An HTTP/2 upload waiting for the flow-control window ends when the server resets its stream: the response is returned if it arrived (like a `413`), and `ConnectionDisconnected` is raised otherwise. It also goes on when the server raises the initial window size. Before, it waited until its timeout.
- An HTTP/2 response header that is not UTF-8 is decoded with replacement characters instead of raising `UnicodeDecodeError`, and a response that can not be built releases its stream, which could keep a replaced connection open for ever.
- Unread HTTP/2 response bodies sent in many small frames no longer use many times their size in memory.
- An HTTP/2 connection that reaches `max_conn_requests` with requests or bodies still in flight is now closed only when they end, while new requests use a new one. Before, it was closed at once, so they failed with `ConnectionDisconnected`, or idempotent requests were silently sent again. For a while there can be more than one socket open per pooled connection.
- With `follow=True`, a redirect without a `Location` or with an empty one returns its response and body. Previously the client repeated the original request, including POST, until it raised `MaxRedirects`.
- An empty request iterator over HTTP/2 ends the upload, so a server waiting for the complete body can send its response.
- Reading the body of an HTTP/2 stream reset after its headers now raises `ConnectionDisconnected` after any bytes already received, unless the reset carries no error and all the bytes of its `Content-Length` arrived, which ends the body. Previously the reader could wait forever. Reading again an HTTP/2 body whose read was abandoned before the end, by a timeout or a `break`, raises it too; before, it could wait forever or return only the rest of the body.
- When a multipart upload stops early, aiosonic closes the files it opened, after any read in progress; an interrupted read leaves caller-supplied files open. A `MultipartFile` given a path whose read was interrupted is read from the start when sent again, but a form with `add_file()` files has to be built again to be sent again.
- A followed `307`/`308` (or other redirect that keeps the method) now sends a `multipart` dict body again in full, instead of the original headers with no body; the file objects given in it are rewound, and closed when the request ends, also if it fails or is cancelled while one that was already sent in full is sent again. When the body can not be sent again (an iterator, or a file object that is not seekable), `StreamConsumed` is raised instead of sending an empty body. Note that such a redirect also sends the multipart body, files included, to another origin, as `json` and bytes bodies already were, and one from https to http sends it unencrypted.
- A `MultipartFile` given a path can be sent again after a successful upload, used in several fields and shared by concurrent requests, and its `Content-Length` follows the current size of the file, instead of failing with `read of closed file` or sending a stale size.
- An empty item of an iterator request body is skipped over HTTP/1.1. Before, it was written as the last chunk, so the body was truncated and the rest of it corrupted the next request on the keep-alive connection.
- With `reconnect=True` and an idempotent method, `SSEClient` opens a new connection after a cut stream or a failed attempt, waiting `retry_delay` each time and discarding the unfinished event. Before, it kept reading the dead response forever. A reconnection answered with a non-200 or non event stream response now raises `SSEConnectionError`, and `close()` ends the wait. A request whose body can not be sent again (an iterator, or a multipart file not given by path) is not repeated once it may have been read: `SSEConnectionError` is raised, instead of sending an empty body or retrying forever. The first connection is still tried again while it could not be made, unless `follow=True` or the body is a `MultipartForm`.
- An SSE event `id` with a control character that a header can not carry is ignored. Before, every reconnection failed without a word.

### Changed
- With `reconnect=True` (the default), `SSEClient` only sends again requests with an idempotent method. With any other, like `POST`, a stream that ends just ends the iteration and nothing is sent again, a cut one raises `SSEConnectionError`, and the first connection is retried only while it could not be made. Before, a `POST` was sent again after its stream ended.

## [1.5.0] 2026-12-11

### Security
- Headers that an `Auth` subclass adds or changes under a name other than `Authorization` (`X-Api-Key`, a signature header...) are no longer sent to another host, nor from https to http, when following a redirect. Before, only `Authorization`, `Cookie` and `Proxy-Authorization` were dropped, so such credentials reached the redirect target with `auths`, `auth=` and `AsyncClient(auth=...)`. Headers given in `headers=` are still sent, unless the auth changed them.
- The `method` of a request is validated as an http token before anything is sent, and `ValueError` is raised otherwise. Before, `HTTPClient.request()` and `stream()`, `AsyncClient.request()` and `stream()` and `SSEClient.connect()` wrote it to the HTTP/1.1 request line as given, so a method with spaces and CR LF could replace the request target while keeping the application's headers, or add whole requests to a pooled connection. Added `http_parser.validate_method()`.
- A `Content-Length` or `Transfer-Encoding` header passed to a request is no longer sent when it contradicts the body aiosonic writes: both are removed and set again from the body. Before, a GET or a request without data kept the header and sent no body, and sized and iterator bodies could go out with both headers, which could desynchronise a pooled HTTP/1.1 connection (request smuggling) when an application relays headers from an untrusted client.
- A url whose host has a control character or whitespace is refused with `ValueError` before any connection is made, for requests, redirect targets and WebSocket urls. Before, with `trust_env=True` a redirect to a host like `10.0.0.1<NUL>.localhost` matched a `NO_PROXY` entry (`localhost`) while the resolver cut the name at the NUL, so the client connected directly around the proxy.

### Fixed
- `HttpResponse.iter_bytes()` gives the body in pieces of at most 64 KiB and lets other tasks run at least once per MiB, and `iter_lines()` and `aiter_lines()` once per 65536 lines. Before, a piece was everything one read decompressed to (up to `max_decompressed_size`), so `iter_lines()`, and `aiter_text()`/`aiter_lines()` of the httpx-compatible `Response`, could use over 1 GiB of memory and block the event loop for seconds on 100 kB of gzip.
- `iter_lines()` and `aiter_lines()` no longer copy the unfinished line again with each piece of the body, which took quadratic time for a very long line.
- A `HEAD` request redirected with a `303` is followed with a `HEAD`, not a `GET`, so `head()` with `follow=True` no longer reads the whole body of the target.
- `auth=None` on an `AsyncClient` request sends no credentials, as documented. Before, the credentials of the url and of the `auths` of a shared `http_client` were still sent.
- `MultipartFile` built from a file object without a `filename` sends the basename of its name, not the whole local path.
- A `Set-Cookie` `expires` date too large to convert no longer raises `OverflowError`, and response cookies are saved inside the block that releases the response on failure, so such an error can not keep a connection out of the pool.
- `Set-Cookie` headers of HTTP/2 responses are parsed and kept as over HTTP/1.1. Before, they were dropped while stored cookies were still sent, so a cookie set over plain http could take the name of a `Secure` cookie of the https origin. An unparseable `Set-Cookie` is ignored instead of failing the request.
- A `bytearray`, `memoryview` or other buffer request body is copied when the request is built, so reusing the buffer after the request returns no longer changes what is still being sent, and its `Content-Length` counts bytes.
- A response that needed a retry after a dropped keep-alive connection is freed as soon as it is dropped, instead of at the next garbage collection.

### Changed
- A `Content-Length` given for a request without a body is sent as `0`, and not at all for GET. A `Transfer-Encoding` given by the caller is not sent: iterator bodies are sent chunked, as before, and every other body with its `Content-Length`.

## [1.4.2] 2026-12-09

### Fixed
- A request that is cancelled or times out (`asyncio.timeout`, task cancellation, `Timeouts(request_timeout=...)`) closes its connection instead of returning it to the pool. Before, a keep-alive connection reused from an earlier request went back to the pool with the response still pending, so the next request on it could receive the previous request's response, or time out when the server never answered.

## [1.4.1] 2026-11-04

### Fixed
- `WebSocketConnection` answers a ping from the server with a pong carrying the same payload, and answers a Close frame from the server with the same status code and keeps it in `close_code` (1005 when it has none), as RFC 6455 requires. Before, servers that ping to check that the client is alive could drop the connection.
- A message the server splits in several frames is joined until the final frame, and text is decoded only once the message is complete. Before, everything after the first frame was lost, and a split inside a multi-byte character raised `UnicodeDecodeError` and dropped the connection. `max_msg_size` applies to the whole message ([#632](https://github.com/sonic182/aiosonic/issues/632)).
- Frames that break the fragmentation rules (a new message before the last one ended, a continuation with no message, a fragmented control frame) close the connection with code 1002, and a text message that is not valid UTF-8 closes it with 1007; receiving then raises `ConnectionDisconnected`. Before, the unfinished message was dropped without an error, and invalid UTF-8 left the socket open without a Close frame.
- Leaving `async with` on a `WebSocketConnection` closes the socket also after the server closed the connection.
- A Close from the server wakes pending `receive_*()` calls before it is answered, and the answer (like the pong to a server ping) is sent with a 1 second limit. Before, a send stuck on backpressure could leave a `receive_*()` without a timeout waiting forever. The server's close reason is now the message of `ConnectionDisconnected`, and a close code a peer must never send (below 1000, 1005, 1006, 1015) is answered with 1002 instead of being echoed.
- Frames with a reserved opcode close the connection with code 1002 instead of being skipped, and a continuation frame that would take the message over `max_msg_size` is refused from its header, before its payload is read.

### Changed
- After a Close from the server, `close_code` holds the server's code (1005 when it has none), and a later `close(code=...)` no longer changes it. Before, it stayed `None` until `close()` set it to the user's code.

## [1.4.0] 2026-10-30

### Fixed
- The WebSocket keep-alive closes the connection with code 1011 when the pong to its ping does not arrive in time. Before, a connection to a dead peer stayed `connected`, and a `receive_*()` call without a timeout waited forever. Pending and later receives now raise `ConnectionDisconnected` ([#633](https://github.com/sonic182/aiosonic/issues/633)).

### Changed
- Keep-alive is on by default (`start_keepalive=True`, a ping every 30 s), so a server that doesn't answer pings, or answers later than `keepalive_timeout` (new argument of `WebSocketClient.connect()` and `timeout` of `start_keep_alive()`, 30 s by default), is now disconnected. `keepalive_timeout=None` still sends pings but never closes the connection, and `start_keepalive=False` sends no pings, as before. Unread messages that fill the receive queue (`queue_maxsize`) delay the close until they are read. Sending one message, or receiving one frame, that takes longer than the timeout also closes the connection. Pongs to keep-alive pings are no longer returned by `receive_pong()`.
- `WebSocketClient.connect()` and `WebSocketConnection.start_keep_alive()` raise `ValueError` for a keep-alive interval or timeout that is not greater than 0.

## [1.3.3] 2026-10-19

### Fixed
- Requests to loopback addresses and locally resolved hosts work when only the loopback interface is configured, including network-isolated containers and build sandboxes. `ThreadedResolver` retries resolution without `AI_ADDRCONFIG` when it returns `EAI_NONAME` ([#644](https://github.com/sonic182/aiosonic/issues/644)).
- Chunked HTTP/1.1 responses are read when the `Transfer-Encoding` value has extra whitespace or another case (`Transfer-Encoding:  chunked`, `Chunked`), or lists other codings before `chunked`. Before, the body was left unread on the pooled connection, the response came back empty, and the next request on that connection failed with `HttpParsingError: unparseable status line` ([#651](https://github.com/sonic182/aiosonic/issues/651)).
- Response header values no longer keep the whitespace around them, and a header with no space after the colon keeps any colons inside its value.
- A chunked response that also sends `Content-Length` is read as chunked, as RFC 9112 requires. Before, the client tried to read `Content-Length` bytes first and could hang or mis-frame the body.
- A `Connection: close` response header is honoured when the header is repeated or lists other tokens, and the connection is closed instead of being returned to the pool for reuse.

## [1.3.2] 2026-10-12

### Changed
- Requires onecache 0.10 (before, 0.8). It has a compiled cache core with prebuilt wheels and a pure Python fallback (used on PyPy), and O(1) expiration checks for the DNS cache. aiosonic does not use the onecache APIs that changed in 0.9 and 0.10. Applications that also use onecache directly must move to 0.10, whose decorator builds cache keys from the arguments instead of their `str()`.

### Fixed
- `TCPConnector(use_dns_cache=False)` resolves DNS for every new connection. Before, opening a connection raised `AttributeError: 'TCPConnector' object has no attribute 'cache'` ([#642](https://github.com/sonic182/aiosonic/issues/642)).

## [1.3.1] 2026-10-12

### Security
- With `handle_cookies=True`, cookies set with the `Secure` attribute are only sent over https. Before, they were also sent over plain http, including on the request that follows an https to http redirect, where the `Cookie` header was stripped but the stored cookies were added back. A response received over plain http can no longer set a `Secure` cookie, nor change or remove a stored one.
- WebSocket messages bigger than `max_msg_size` are no longer read into memory: the connection is closed with code 1009, and receiving raises the new `WebSocketMessageTooBig` (a `ConnectionDisconnected`). Before, a server could make the client hold a message of any size and exhaust its memory. `WebSocketClient.connect(max_msg_size=...)` is 4 MiB by default, and `None` disables the limit. The limit applies to each frame; up to `queue_maxsize` received messages are kept until they are read.
- A WebSocket server can no longer make the client buffer unsolicited pongs without limit: at most `queue_maxsize` are kept and the rest are dropped. A control frame (ping, pong or close) bigger than 125 bytes closes the connection with code 1009, like a message over `max_msg_size`.
- `WebSocketClient.connect()` raises `ConnectionError` when the server closes the connection in the middle of the upgrade response. Before, it spun forever and froze the event loop.

### Changed
- A WebSocket connection that receives a frame bigger than 4 MiB is now closed with code 1009. Pass `max_msg_size=None` to `WebSocketClient.connect()` to keep the old unlimited behavior.
- The `Secure` cookie rule above also applies to `AsyncClient`, which handles cookies by default. Unlike `http.cookiejar`, a cookie set by a response over plain http can not replace or remove a `Secure` cookie of the same name, even without the `Secure` attribute.

### Fixed
- When a WebSocket connection closes (by the server, by `close()`, or because the stream ended), `receive_*()` calls that are waiting and later ones raise `ConnectionDisconnected` right away, instead of waiting for the timeout (or forever without one), and `async for msg in conn` ends. Sending on it raises `ConnectionDisconnected` too, instead of `MissingWriterException` or writing to the closed socket. `close()` sends at most one Close frame: after the server closed, it answers the server's Close and ignores a failure to send it; after `close()` or a message over `max_msg_size`, it sends nothing and keeps `close_code` (1009 in the latter case). `close()` closes the socket even if sending the Close frame fails.

## [1.3.0] 2026-10-12

### Changed
- A request whose connection drops before the response is sent again only when it went over a reused keep-alive connection, its method is idempotent (`GET`, `HEAD`, `OPTIONS`, `TRACE`, `PUT`, `DELETE`) and its body is not an iterator; otherwise `ConnectionDisconnected` is raised right away. Before, any request was sent up to 3 times, so a `POST` the server had already processed could be sent again. `ConnectionDisconnected` has a `reused_connection` attribute.
- The 3 attempts are counted for each request of a redirect chain, instead of being shared by the whole chain. When they run out, the `ConnectionDisconnected` has `reused_connection=True` and is chained from the last drop.
- Lower client CPU time per HTTP/1.1 request (about 25% in local benchmarks). `aiosonic.http_parser.get_url_parsed` is cached with `functools.lru_cache`, and responses no longer read their headers through `aiosonic.http_parser.parse_headers_iterator`.

### Deprecated
- `aiosonic.http_parser.parse_headers_iterator` emits a `DeprecationWarning` and is scheduled for removal in the next major release. aiosonic no longer uses it.
- The `aiosonic_utils` package emits a `DeprecationWarning` on import and is scheduled for removal in the next major release. `CaseInsensitiveDict` moved to `aiosonic.structures`; `aiosonic_utils.structures` re-exports it until then.

### Fixed
- A connection that dropped is closed instead of going back to the pool still open, where the next request (or the retry of the same one) could get the same dead socket again.
- After an HTTP/2 stream is reset, the next request on the client no longer fails with `RuntimeError: readuntil() called while another coroutine is already waiting for incoming data`.

## [1.2.0] 2026-10-10

### Added
- `HTTPClient(trust_env=True)` and `AsyncClient(trust_env=True)` use the proxies of the environment (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY`) chosen by the url of each request; a proxy given to the client takes precedence. It is `False` by default.
- `HttpResponse.history` (the followed redirect responses), `elapsed` and `links` (parsed `Link` headers), also available in the `AsyncClient` response.
- `Proxy.from_url()` builds a proxy from a url with optional `user:password@` credentials, and `aiosonic.proxy.proxy_from_environment()` gives the proxy that the environment sets for a url.
- `TCPConnector(uds=path)` connects through a Unix domain socket.

### Changed
- `async with HTTPClient()` closes the connections of the connector that the client created when the block ends; a connector given to the client is left open.
- `HTTPClient.aclose()` and `TCPConnector.cleanup()` no longer wait for responses that are still being read: idle connections are closed right away and the ones in use when their response is read or closed, and the client stays usable afterwards (unless its resolver can not be reused once closed, like `AsyncResolver`). HTTP/2 connections are closed right away, so the body of an HTTP/2 response must be read before closing the client.

### Fixed
- `aclose()` no longer hangs with `SmartPool` or raises `QueueEmpty` with `CyclicQueuePool` while a streamed response has not been read or closed.
- Reading an HTTP/2 response body after its connection was closed raises `ConnectionDisconnected` instead of waiting forever, and a body cut by a disconnection raises instead of ending silently.
- `handle_cookies=True` sends every stored cookie of the host in a single `Cookie` header as `name=value` pairs (before, only the last cookie was sent, together with its attributes such as `Path`), and keeps cookies from earlier responses when a later response sets new ones instead of replacing them.
- With `handle_cookies=True`, redirects send the cookies set by the redirect response, merged with the cookies of the request on the same host, and a redirect to another host sends that host's cookies instead of none. Cookies expired by a response (`Max-Age=0` or a past `Expires`) are removed from the jar.

## [1.1.1] 2026-10-08

### Added
- Sphinx docs use the Shibuya theme with a built-in Copy page dropdown, Markdown viewing, and ChatGPT/Claude links, including generated API reference content.
- `scripts/profile_http_clients.py` compares fully consumed, validated responses with equal pool limits and alternating client order, and optionally collects cProfile statistics.

### Changed
- `SmartPool` uses destination-indexed LIFO queues, preferring spare connections before replacing another destination's connection.
- Healthy keep-alive connections skip DNS resolution and connection-timeout setup while preserving connection lifecycle limits.
- Default HTTP/1.1 request bytes use a bounded 512-entry LRU cache.
- Refresh benchmark dependencies and document controlled, machine-dependent performance comparisons.

### Fixed
- Combining an existing URL query with `params=` now inserts the required `&` separator. Wire-level regression tests cover default requests, custom headers, and authenticated HTTP proxies.

## [1.1.0] 2026-10-08

### Added
- `HTTPClient` accepts `follow` (default for the `follow` argument of requests) and `event_hooks`.
- Authentication: `auth=` on every request method and `HTTPClient(auths={host: auth})`, a map of credentials by host (`"api.example.com"`, or `"api.example.com:8443"` to match a port) so that hosts which are not in the map never receive them. An auth is a `(user, password)` tuple, `BasicAuth`, `BearerAuth` or a custom `Auth` subclass; credentials in the url (`user:pass@host`) are used as Basic auth. The auth of the request wins over the url credentials, which win over `auths`.
- `BaseClient.default_params`, the query params sent in every request of the wrapper, next to `base_url` and `default_headers`.
- `event_hooks` with `"request"` (`hook(method, url, headers)`) and `"response"` (`hook(response)`) hooks, sync or async, run on every send, including redirects and retries.
- `HttpResponse.raise_for_status()`, the `HTTPStatusError` exception and the `AiosonicError` base class of every aiosonic exception.
- `HttpResponse.url` (read-only, without the url credentials), `HttpResponse.method` and `HttpResponse.reason`.
- `HTTPClient.stream()` and `request(stream=True)` keep the body of `Content-Length` responses unread, with `HttpResponse.iter_bytes()` (decompresses gzip and deflate), `iter_lines()` and `aclose()` to consume and release them.
- `HTTPClient.head()`, `HTTPClient.options()` and `HTTPClient.aclose()`.
- `BaseClient.head()` and `BaseClient.options()`.
- `aiosonic.httpx_client.AsyncClient`, a `BaseClient` with the API of `httpx.AsyncClient` (`content`, `data`, `files`, `json`, `timeout`, `follow_redirects`, `verify`, `auth`, `event_hooks`, `stream()`...), to switch from httpx with few changes. Its `Response` has httpx's sync `content`, `text` and `json()`, `raise_for_status()` for any non-2xx status, and `aread()` and `aiter_raw/bytes/text/lines()` for streamed responses. Its `timeout` (5s by default) also limits waiting for a free pool connection, and `proxy` accepts a url with credentials (`http://user:pass@proxy:8080`). See the "httpx compatible client" docs page.
- `ResponseNotRead` and `StreamConsumed` exceptions, raised by the httpx compatible `Response`.
- Docs render Google style docstrings (`sphinx.ext.napoleon`).

### Changed
- Less overhead per request (about 5% faster `GET` requests than 1.0.8 in a quick benchmark).

### Fixed
- Cookie handling with `handle_cookies=True` failed when the request headers were an `HttpHeaders` instance.
- Responses to `HEAD` requests, and `1xx`, `204` and `304` responses, no longer wait for a body announced by `Content-Length` or `Transfer-Encoding: chunked`.

## [1.0.8] 2026-10-05

### Fixed
- Pooled connections are keyed by scheme, host and effective port, so a request to `https://host` no longer reuses a connection opened for `http://host`, and `host` and `host:80` share one. This fixes `follow=True` looping until `MaxRedirects` on an `http`→`https` redirect to the same host.
- A plain-http request through a proxy no longer reuses a pooled connection that was tunneled with `CONNECT` for an `https` target; the tunnel is closed and a fresh connection to the proxy is opened. (#612)

## [1.0.7] 2026-09-26

### Fixed
- Emit the required CRLF before multipart boundaries after file parts, preventing strict servers from dropping subsequent fields or rejecting the request. (#593)

## [1.0.6] 2026-09-06

### Fixed
- Accept HTTP response status lines with no reason phrase (e.g. `HTTP/1.1 200`), which previously failed with a bare `AssertionError`. An unparseable status line now raises a typed `HttpParsingError` that includes the offending bytes, and the connection is marked non-reusable to avoid poisoning a pooled keep-alive connection.

## [1.0.5] 2026-08-11

### Security
- Updated h2 to 4.4.1 to reject duplicate Host headers in HTTP/2 request header blocks.

## [1.0.4] 2026-08-04

### Security
- Use cryptographically secure 128-bit boundaries for both multipart upload paths to prevent practical boundary-guessing part injection.
- Strip sensitive credentials when following an HTTPS-to-HTTP redirect, preventing their transmission over plaintext.
- Reconnect HTTPS proxy tunnels when the destination origin changes and bind the tunneled TLS handshake to the destination hostname.

## [1.0.3] 2026-07-22

### Security
- Fixed Cookie and Proxy-Authorization headers being forwarded unchanged to a cross-host redirect target when `follow=True` (only `Authorization` was previously stripped). (GHSA-wgrq-f894-59q5)
- Fixed missing CR/LF validation on outbound header names/values, which allowed HTTP header injection and request splitting via attacker-influenced header values. Added `http_parser.validate_header()`, enforced in both the HTTP/1.1 client and the WebSocket handshake. (GHSA-86v3-rrw9-q5mg)
- Fixed unbounded gzip/deflate response decompression, which allowed a malicious server to exhaust client memory with a small high-ratio compressed payload. Decompression is now streamed through `zlib.decompressobj()` with a configurable size limit (`HTTPClient(max_decompressed_size=...)`, 100MB default), raising the new `DecompressionError` on overflow. (GHSA-5x59-6wvc-88hg)

## [1.0.2] 2026-07-15

### Fixed
- Default initial window for http2 64kb -> 4MiB
- new Http2Config dataclass for configuring max streams and initial window size in http2

## [1.0.1] 2026-07-07

### Fixed
- Corrected TLS WebSocket default port selection so secure `wss` connections use port `443` (thanks to @deathaxe).
- Added regression coverage for TLS scheme/port selection in connection setup and HTTP/2 pool host keys.

## [1.0.0] 2026-06-28

### Added
- HTTP/2 usage examples in README (client-level and per-request flags, HTTPS requirement note).
- HTTP/2 known limitations section in README (no server push, no cleartext h2c).
- Integration tests for HTTP/2 multiplexing, concurrent-stream pool reuse, and large-body flow control.
- Expanded test coverage for WebSocket, SSE, connection pooling, DNS resolver, TCP helpers, and `BaseClient`.

### Changed
- HTTP/2 promoted from BETA to stable.
- Dropped PyPy 3.10 from CI (pyo3 ≥ 0.28 requires PyPy ≥ 3.11); CI and Makefile now test PyPy 3.11 only.
- Skip HTTP/2 concurrent-stream and large-body tests on Windows (`WindowsSelectorEventLoopPolicy` incompatibility).

### Removed
- `AioSonicBaseClient` deprecated alias (introduced in 0.30.1, scheduled for removal in 1.x).

## [0.31.1] 2026-02-20

### Fixed
- Updated `onecache` dependency to `^0.8.1` so dependency resolution works with unrestricted project Python range.

## [0.31.0] 2026-02-18

### Added
- Automatic `Http2MultiplexPool` selection when `http2=True`, including connector/client integration improvements for HTTP/2 usage.
- New HTTP benchmarking utilities: `scripts/http_benchmark_server.mjs` and `scripts/performance_http11_vs_http2.py`.

### Changed
- Standardized linting/formatting on Ruff (replacing Black/pytest-black) and updated project/test configuration accordingly.
- Refined HTTP/2 client internals for stream management, multiplexing behavior, keep-alive handling, and file download streaming.
- Expanded HTTP/2 test coverage and updated CI lint scope.

### Fixed
- Ensured custom SSL contexts advertise ALPN `h2` when HTTP/2 is enabled.
- Corrected HTTP/2 flow-control send behavior to wait for available window capacity instead of sending on zero window.
- Improved HTTP/2 disconnect lifecycle so pending/new streams fail cleanly during shutdown paths.
- Fixed empty HTTP/2 response bodies on Python 3.10 when response/data/end events arrive in the same batch.
- Corrected package classifier metadata in `pyproject.toml`.

## [0.30.1] 2025-11-24

### Added
- Restored backward-compatible alias `AioSonicBaseClient` for `BaseClient`, emitting a
  `DeprecationWarning` and scheduled for removal in the first 1.x release.

## [0.30.0] 2025-11-18

### Changed
- Dropped support for Python 3.8 and 3.9; minimum is now Python 3.10 (or PyPy 3.11+)
- Updated CI matrix and Makefile test targets for new CPython/PyPy versions
- Bumped development and test dependencies (aiodns, anyio, black, certifi, etc.) to newer releases

## [0.29.0] 2025-11-12

### Changed
- Renamed AioSonicBaseClient to BaseClient and updated docs/tests to match
- BaseClient no longer auto-parses JSON; override `process_response()` to customize payload handling

## [0.28.0] 2025-10-21

### Changed
- HTTP/2: consolidated test files (`test_http2.py` and `test_http2_additional.py`) into single test file for improved maintainability
- Multipart form data: changed `_send_multipart` to return AsyncIterator for streaming multipart content instead of building in memory (improves memory efficiency for large file uploads)
- HTTP/2: added `keep_alive()` call after HTTP/2 requests to properly manage connection state

## [0.27.0] 2025-10-09

### Added
- SSE support: SSEClient/SSEConnection with parsing, reconnection and tests.

### Changed
- HTTP/2: fixed duplicate WindowUpdated handling, improved testability (injectable reader/writer/h2conn) and added tests for error handling, flow-control fallback and concurrent streams.

## [0.26.0] 2025-09-26

### Added
- MultipartFile class for specifying content type and filename in multipart uploads (now accepts both file paths and file objects with lazy file opening to avoid memory preloading)
- MultipartForm.add_field() now supports MultipartFile instances for more control over file uploads

### Changed
- `response.json()` no longer enforces content-type to be application/json, allowing parsing of valid JSON responses regardless of content-type header

## [0.25.0] 2025-08-28

### Added
- Better handling of follow redirects with more 3XX codes coverage

### Changed
- Renamed `AioSonicBaseClient` to `BaseClient`

## [0.24.0] 2025-03-11

### Added

- Multiple pools configurations in client connector per target host.
  - conn idle timeout closing for more robust conns.
- AioSonicBaseClient for easily wrap apis with a class

## [0.23.1] 2025-02-16

### Added
- Protocol Handler class for websockets

## [0.23.0] 2025-02-16

### Added
- WebSocket support
  - Text, binary and JSON messages
  - Automatic ping/pong keep-alive

## [0.22.3] 2025-02-10

### Fixed
- Ensure read data or force close connection


## [0.22.2] 2025-02-10

### Removed
- django server in tests
  - using a nodejs equivalent
- Python 3.7 compatibility

## [0.22.1] 2025-02-01

### Added
- Python 3.13 compatibility

## [0.22.0] 2024-10-16

### Added
- MultipartForm class for easier multipart form data creation (https://github.com/sonic182/aiosonic/pull/513)


## [0.21.0] 2024-08-14

### Fixed
- Safer closing transport with abort, less RuntimeErrors https://github.com/sonic182/aiosonic/pull/483 (Thanks to @geraldog)

## [0.20.1] 2024-08-05

### Changed
* version range for charset-normalizer

## [0.20.0] 2024-08-01

### Changed
* json argument added in `HTTPClient.request` method
* parameters usage inside HTTPClient class

## [0.19.0] 2024-07-31

### Fixed
- Runtime error in certain conditions https://github.com/sonic182/aiosonic/issues/473 (Thanks to @geraldog)

## [0.18.1] 2024-07-30
### Changed
- Dependency management with poetry

### Fixed
- Proxy usage for https targets


## [0.18.0] 2024-02-06
### Fixed
- Pool drain issues (https://github.com/sonic182/aiosonic/pull/456, https://github.com/sonic182/aiosonic/pull/457) Thanks to @geraldog
- Exception when querying dns (https://github.com/sonic182/aiosonic/pull/457) Thanks to @geraldog

## [0.17.1] 2024-01-17
### Added
- Tests compatibility for python 3.12, tox and nodejs update (thanks to @jamim)

### Fixed
- Bug when pool is empty (thanks to @geraldog)

## [0.17.0] 2023-09-08
### Added
- ok property to HTTPClient (thanks to @pysergio)

## [0.16.2] 2023-08-11
### Fixed
- onecache dependency update

## [0.16.1] 2023-03-27
### Fixed
- onecache dependency works with pypy

## [0.16.0] 2023-03-26
### Changed
- conn_max_requests parameter to allow a maximum number of requests per keep-alived connection.
- using charset-normalizer for encoding detection

## [0.15.1] 2022-07-07
### Changed
- Removed some Python 3.6 code remaining

## [0.15.0] 2022-07-07
### Deprecated
- Python 3.6 support dropped

## [0.14.1] 2022-05-14
### Changed
- Lazy get loop on dns resolver

## [0.14.0] 2021-11-29
### Added
- Basic Proxy support, with basic auth

## [0.13.1] 2021-07-14
### Fixed
- Fix case sensitive header usage, for "Content-Type" header (thanks to @skyoo2003) in #302

## [0.13.0] 2021-07-14
### Added
- onecache package instead of utils cache class.

### Fixed
- setup.py requirements reading

## [0.12.0] 2021-07-14
### Added
- http2 POST method, tested just that method for now, it is alpha/beta, just need more tests and other methods.

### Fixed
- Not overwrite headers bug [#270](https://github.com/sonic182/aiosonic/issues/270) fixed in [#272](https://github.com/sonic182/aiosonic/pull/272)

## [0.11.3] 2021-07-10
### Fixed
- Check server not alive because reading wrong response, retrying call

## [0.11.2] 2021-07-09
### Added
- More debug logging, http2 module

### Fixed
- Some fixes when sizing windows in http2
- Refactor a lot of files with black

## [0.11.1] 2021-06-30
### Added
- dummy debug log for some debugging

## [0.11.0] 2021-06-28
### Fixed
- Parsing url with idna encoding (Internationalizing Domain Names in Applications), for non ascii urls

## [0.10.1] 2021-05-29
### Fixed
- Cache should not return value after expired [#258](https://github.com/sonic182/aiosonic/pull/258) (thanks to @difeid)

## [0.10.0] 2021-04-29
### Added
- dns resolvers

## [0.9.7] 2021-03-22
### Fixed
- json argument when false like value (empty lists) not being sent

## [0.9.6] 2021-03-20
### Changed
- Better requirements.txt

## [0.9.5] 2021-01-28
### Fixed
- Keep alive close when server say so

## [0.9.4] 2021-01-26
### Added
- PyPy tests in travis

## [0.9.3] 2021-01-26
### Added
- Re-insert connection in pool if HttpResponse object is collected by gc and connection hasn't been released

## [0.9.2] 2021-01-14
### Fixes
- Adding query params in request, when url has the query

## [0.9.1] 2021-01-14
### Fixes
- Parsing empty header

## [0.9.0] 2020-12-11
### Changed
- Response headers are `str` instead of `bytes`

## [0.8.1] 2020-12-08
### Added
- verify_ssl flag in HTTPClient class

## [0.8.0] 2020-12-07
### Added
- Some more documentation in reference
- Cookie handling with `handle_cookies` flag in client

### Improved
- benchmarch improved after `headers_base` variable was changed to a list (faster to add and iterate items in a list vs dict)

## [0.7.2] 2020-11-23
### Added
- Safe/gracefully shutdown of client
- Concurrent requests example in docs

### Fixed
- Non closed warnings in tests, fixed with gracefully shutdown.

## [0.7.1] 2020-11-22
### Fixed
- Parsing response headers
- Some code refactor for string interpolation. (Thanks to [machinexa2](https://github.com/machinexa2))  

### Updated
- Dependabot

## [0.7.0] 2020-09-23
### Added
- HTTPClient class
- Download image test and example

### Fixed
- Reading response bytes

## [0.6.0] 2020-05-08
### Added
- Compatibility with python 3.8 now is fully supported

## [0.5.3] 2020-01-12
### Fixed
- Method upcase in header all the time

## [0.5.2] 2019-12-08
### Added
- Nodejs app.js for a testing http2 server
- Tests using this app.js node http1.1/2 server

### Changed
- Updated dependencies
- Updated performance.py test for httpx 0.8.X

### Fixed
- Regex in setup.py

## [0.5.1] 2019-10-22
### Added
- http2 flag to allow it (maybe will be removed in future when http2 fully supported)

## [0.5.0] 2019-10-22
### Added
- Http2 support
  * Get requests (POST, PUT, ... requests with data sending missing)

### Fixed
- HTTP parsing error when reason-phrase empty [#30](https://github.com/sonic182/aiosonic/pull/30) (Thanks to [Dibel](https://github.com/Dibel))  

## [0.4.1] 2019-09-10
### Added
- raw_headers to HttpResponse objects

### Changed
- skip timeout usage for pool_acquire when not specified

## [0.4.0] 2019-08-24
### Added
- Json parsing with HttpResponse method
- More Timeouts options
- Timeouts overwritable by requests call

## [0.3.1] 2019-08-23
### Fixed
- Fix windows compatibility

## [0.3.0] 2019-08-23
### Added
- Smart decoding for HttpResponse.text coroutine method thanks to chardet package (first dependency added)
- Index page in docs

## [0.2.1] 2019-08-19
### Fixed
- Missing import

## [0.2.0] 2019-08-19
### Added
- Follow Redirects

## [0.1.0] 2019-08-07
### Added
- Minimal docs
- Smart and Cyclic Pool of connections
- Cache decorator
- Transmission chunked requests
- 100% coverage

## [0.0.4] 2019-08-04
### Added
- Automatic decompress (gzip, deflate)

## [0.0.3] 2019-08-04
### Fixed
- Fix transfer encoding responses handling
- Port usage openning connection

## [0.0.2] 2019-08-04
### Added
- Keepalive and pool of connections

### Removed
- Python 3.5 compatibility

## [0.0.1] 2019-08-02
### Added
- Keepalive and pool of connections
- Multipart File Uploads
- Connection Timeouts
- https


[Unreleased]: https://github.com/sonic182/aiosonic/compare/1.5.0..HEAD
[1.5.0]: https://github.com/sonic182/aiosonic/compare/1.4.2..1.5.0
[1.4.2]: https://github.com/sonic182/aiosonic/compare/1.4.1..1.4.2
[1.4.1]: https://github.com/sonic182/aiosonic/compare/1.4.0..1.4.1
[1.4.0]: https://github.com/sonic182/aiosonic/compare/1.3.3..1.4.0
[1.3.3]: https://github.com/sonic182/aiosonic/compare/1.3.2..1.3.3
[1.3.2]: https://github.com/sonic182/aiosonic/compare/1.3.1..1.3.2
[1.3.1]: https://github.com/sonic182/aiosonic/compare/1.3.0..1.3.1
[1.3.0]: https://github.com/sonic182/aiosonic/compare/1.2.0..1.3.0
[1.2.0]: https://github.com/sonic182/aiosonic/compare/1.1.1..1.2.0
[1.1.1]: https://github.com/sonic182/aiosonic/compare/1.1.0..1.1.1
[1.1.0]: https://github.com/sonic182/aiosonic/compare/1.0.8..1.1.0
[1.0.8]: https://github.com/sonic182/aiosonic/compare/1.0.7..1.0.8
[1.0.7]: https://github.com/sonic182/aiosonic/compare/1.0.6..1.0.7
[1.0.6]: https://github.com/sonic182/aiosonic/compare/1.0.5..1.0.6
[1.0.5]: https://github.com/sonic182/aiosonic/compare/1.0.4..1.0.5
[1.0.4]: https://github.com/sonic182/aiosonic/compare/1.0.3..1.0.4
[1.0.3]: https://github.com/sonic182/aiosonic/compare/1.0.2..1.0.3
[1.0.2]: https://github.com/sonic182/aiosonic/compare/1.0.1..1.0.2
[1.0.1]: https://github.com/sonic182/aiosonic/compare/1.0.0..1.0.1
[1.0.0]: https://github.com/sonic182/aiosonic/compare/0.31.1..1.0.0
[0.31.1]: https://github.com/sonic182/aiosonic/compare/0.31.0..0.31.1
[0.31.0]: https://github.com/sonic182/aiosonic/compare/0.30.1..0.31.0
[0.30.1]: https://github.com/sonic182/aiosonic/compare/0.30.0..0.30.1
[0.30.0]: https://github.com/sonic182/aiosonic/compare/0.29.0..0.30.0
[0.29.0]: https://github.com/sonic182/aiosonic/compare/0.28.0..0.29.0
[0.28.0]: https://github.com/sonic182/aiosonic/compare/0.27.0..0.28.0
[0.27.0]: https://github.com/sonic182/aiosonic/compare/0.26.0..0.27.0
[0.26.0]: https://github.com/sonic182/aiosonic/compare/0.25.0..0.26.0
[0.25.0]: https://github.com/sonic182/aiosonic/compare/0.24.0..0.25.0
[0.24.0]: https://github.com/sonic182/aiosonic/compare/0.23.1..0.24.0
[0.23.1]: https://github.com/sonic182/aiosonic/compare/0.23.0..0.23.1
[0.23.0]: https://github.com/sonic182/aiosonic/compare/0.22.3..0.23.0
[0.22.3]: https://github.com/sonic182/aiosonic/compare/0.22.2..0.22.3
[0.22.2]: https://github.com/sonic182/aiosonic/compare/0.22.1..0.22.2
[0.22.1]: https://github.com/sonic182/aiosonic/compare/0.22.0..0.22.1
[0.22.0]: https://github.com/sonic182/aiosonic/compare/0.21.0..0.22.0
[0.21.0]: https://github.com/sonic182/aiosonic/compare/0.20.1..0.21.0
[0.20.1]: https://github.com/sonic182/aiosonic/compare/0.20.0..0.20.1
[0.20.0]: https://github.com/sonic182/aiosonic/compare/0.19.0..0.20.0
[0.19.0]: https://github.com/sonic182/aiosonic/compare/0.18.1..0.19.0
[0.18.1]: https://github.com/sonic182/aiosonic/compare/0.18.0..0.18.1
[0.18.0]: https://github.com/sonic182/aiosonic/compare/0.17.1..0.18.0
[0.17.1]: https://github.com/sonic182/aiosonic/compare/0.17.0..0.17.1
[0.17.0]: https://github.com/sonic182/aiosonic/compare/0.16.2..0.17.0
[0.16.2]: https://github.com/sonic182/aiosonic/compare/0.16.1..0.16.2
[0.16.1]: https://github.com/sonic182/aiosonic/compare/0.16.0..0.16.1
[0.16.0]: https://github.com/sonic182/aiosonic/compare/0.15.1..0.16.0
[0.15.1]: https://github.com/sonic182/aiosonic/compare/0.15.0..0.15.1
[0.15.0]: https://github.com/sonic182/aiosonic/compare/0.14.1..0.15.0
[0.14.1]: https://github.com/sonic182/aiosonic/compare/0.14.0..0.14.1
[0.14.0]: https://github.com/sonic182/aiosonic/compare/0.13.1..0.14.0
[0.13.1]: https://github.com/sonic182/aiosonic/compare/0.13.0..0.13.1
[0.13.0]: https://github.com/sonic182/aiosonic/compare/0.12.0..0.13.0
[0.12.0]: https://github.com/sonic182/aiosonic/compare/0.11.3..0.12.0
[0.11.3]: https://github.com/sonic182/aiosonic/compare/0.11.2..0.11.3
[0.11.2]: https://github.com/sonic182/aiosonic/compare/0.11.1..0.11.2
[0.11.1]: https://github.com/sonic182/aiosonic/compare/0.11.0..0.11.1
[0.11.0]: https://github.com/sonic182/aiosonic/compare/0.10.1..0.11.0
[0.10.1]: https://github.com/sonic182/aiosonic/compare/0.10.0..0.10.1
[0.10.0]: https://github.com/sonic182/aiosonic/compare/0.9.7..0.10.0
[0.9.7]: https://github.com/sonic182/aiosonic/compare/0.9.6..0.9.7
[0.9.6]: https://github.com/sonic182/aiosonic/compare/0.9.5..0.9.6
[0.9.5]: https://github.com/sonic182/aiosonic/compare/0.9.4..0.9.5
[0.9.4]: https://github.com/sonic182/aiosonic/compare/0.9.3..0.9.4
[0.9.3]: https://github.com/sonic182/aiosonic/compare/0.9.2..0.9.3
[0.9.2]: https://github.com/sonic182/aiosonic/compare/0.9.1..0.9.2
[0.9.1]: https://github.com/sonic182/aiosonic/compare/0.9.0..0.9.1
[0.9.0]: https://github.com/sonic182/aiosonic/compare/0.8.1..0.9.0
[0.8.1]: https://github.com/sonic182/aiosonic/compare/0.8.0..0.8.1
[0.8.0]: https://github.com/sonic182/aiosonic/compare/0.7.2..0.8.0
[0.7.2]: https://github.com/sonic182/aiosonic/compare/0.7.1..0.7.2
[0.7.1]: https://github.com/sonic182/aiosonic/compare/0.7.0..0.7.1
[0.7.0]: https://github.com/sonic182/aiosonic/compare/0.6.0..0.7.0
[0.6.0]: https://github.com/sonic182/aiosonic/compare/0.5.3..0.6.0
[0.5.3]: https://github.com/sonic182/aiosonic/compare/0.5.2..0.5.3
[0.5.2]: https://github.com/sonic182/aiosonic/compare/0.5.1..0.5.2
[0.5.1]: https://github.com/sonic182/aiosonic/compare/0.5.0..0.5.1
[0.5.0]: https://github.com/sonic182/aiosonic/compare/0.4.1..0.5.0
[0.4.1]: https://github.com/sonic182/aiosonic/compare/0.4.0..0.4.1
[0.4.0]: https://github.com/sonic182/aiosonic/compare/0.3.1..0.4.0
[0.3.1]: https://github.com/sonic182/aiosonic/compare/0.3.0..0.3.1
[0.3.0]: https://github.com/sonic182/aiosonic/compare/0.2.1..0.3.0
[0.2.1]: https://github.com/sonic182/aiosonic/compare/0.1.0..0.2.1
[0.2.0]: https://github.com/sonic182/aiosonic/compare/0.1.0..0.2.0
[0.1.0]: https://github.com/sonic182/aiosonic/compare/0.0.4..0.1.0
[0.0.4]: https://github.com/sonic182/aiosonic/compare/0.0.3..0.0.4
[0.0.3]: https://github.com/sonic182/aiosonic/compare/0.0.2..0.0.3
[0.0.2]: https://github.com/sonic182/aiosonic/compare/0.0.1..0.0.2
[0.0.1]: https://github.com/sonic182/aiosonic/compare/4da47a5f131756fd87f63248f130a659bad163de..0.0.1
