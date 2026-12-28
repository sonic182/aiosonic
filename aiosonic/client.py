"""Main module."""

from __future__ import annotations
import asyncio
import logging
import os
import re
import sys
from asyncio import wait_for
from codecs import getincrementaldecoder, lookup
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from email.utils import parsedate_to_datetime
from functools import lru_cache, partial
from http import HTTPStatus, cookies
from inspect import isasyncgen, isawaitable
from io import IOBase
from json import dumps as json_dumps
from json import loads
from os.path import basename
from secrets import token_hex
from ssl import SSLContext
from time import perf_counter, time
from typing import AsyncIterator, Awaitable, Callable, Dict, FrozenSet, Iterator, List, Optional, Tuple, Union
from urllib.parse import ParseResult, urlencode, urljoin

from charset_normalizer import detect

from aiosonic import http_parser
from aiosonic.auth import AuthType, normalize_auths, resolve_auth
from aiosonic.compression import DEFAULT_MAX_DECOMPRESSED_SIZE, decompress_body, get_decompressor
from aiosonic.connection import Connection, get_default_ssl_context
from aiosonic.connectors import TCPConnector
from aiosonic.exceptions import (
    ConnectionDisconnected,
    ConnectTimeout,
    HTTPStatusError,
    HttpParsingError,
    MaxRedirects,
    MissingWriterException,
    ReadTimeout,
    RequestTimeout,
    StreamConsumed,
    TimeoutException,
)
from aiosonic.http2 import Http2Config
from aiosonic.multipart import MultipartFile, MultipartForm, _file_chunks, _HeldFile, _hold_files
from aiosonic.proxy import Proxy, proxy_from_environment
from aiosonic.resolver import get_loop
from aiosonic.timeout import Timeouts

# TYPES
from aiosonic.types import BodyType, DataType, ParamsType, ParsedBodyType
from aiosonic.structures import CaseInsensitiveDict
from aiosonic.utils import get_debug_logger, parse_link_header, url_without_userinfo
from aiosonic.version import VERSION

# VARIABLES
_HTTP_RESPONSE_STATUS_LINE = re.compile(r"HTTP/(?P<version>\d(?:\.\d)?) (?P<code>\d+)(?: (?P<reason>.*))?")
_CHARSET_RGX = re.compile(r"charset=(?P<charset>[\w-]*);?")
_CHUNK_SIZE = 1024 * 4  # 4kilobytes
_STREAM_CHUNK_SIZE = 1024 * 64
_YIELD_EVERY = 1024 * 1024
_YIELD_EVERY_LINES = 1024 * 64
CRLF = "\r\n"
dlogger = get_debug_logger()

REPLACEABLE_HEADERS = {"host", "user-agent"}
_EVENT_HOOKS = ("request", "response")
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE", "PUT", "DELETE"})
_MAX_ATTEMPTS = 3


# Classes


class HttpHeaders(CaseInsensitiveDict):
    """Http headers dict."""

    @staticmethod
    def _clear_line(line: bytes):
        """Clear readed line."""
        decoded = line.rstrip().decode()
        name, _, value = decoded.partition(":")
        return [name, value.strip(" \t")]


#: Headers
HeadersType = Union[Dict[str, str], List[Tuple[str, str]], HttpHeaders]


class HttpResponse:
    """Custom HttpResponse class for handling responses.

    Properties:
      * **status_code** (int): response status code
      * **headers** (:class:`aiosonic.HttpHeaders`): headers in case insensitive dict
      * **cookies** (:class:`http.cookies.SimpleCookie`): instance of SimpleCookies
        if cookies present in respone.
      * **raw_headers** (List[Tuple[bytes, bytes]]): headers as raw format
      * **url** (str): url of the request that produced this response
      * **method** (str): http method of the request that produced this response
      * **reason** (str): reason phrase of the status line
      * **history** (List[:class:`HttpResponse`]): the redirect responses followed to get this one, oldest
        first. They are already closed, so with ``stream=True`` their bodies are not available.
      * **elapsed** (:class:`datetime.timedelta`): time from sending the request until the response was
        received. It includes the body only when it was read before returning the response, which is not the
        case with ``stream=True``, HTTP/2 or chunked HTTP/1.1 responses.
      * **links** (Dict[str, Dict[str, str]]): the parsed ``Link`` headers, by their ``rel`` (or their url
        when they have none), each one with its ``url`` and parameters.
    """

    def __init__(self):
        self.headers = HttpHeaders()
        self.history: List[HttpResponse] = []
        self._elapsed = 0.0
        self.cookies = None
        self.raw_headers = []
        self.body = b""
        self.response_initial = {}
        self._connection = None
        self._owns_connection = False
        self.chunked = False
        self.compressed = b""
        self.chunks_readed = False
        self.request_meta = {}
        self._urlparsed: Optional[ParseResult] = None
        self.method = ""
        self._remaining: Optional[int] = None
        self.max_decompressed_size = DEFAULT_MAX_DECOMPRESSED_SIZE
        self._h2_body_started = False
        self._h2_chunk_queue = None
        self._h2_sem_release = None
        self._h2_flow_cb = None

    def _set_response_initial(self, data: bytes):
        """Parse first bytes from http response."""
        res = _HTTP_RESPONSE_STATUS_LINE.match(data.decode().rstrip(CRLF))
        if not res:
            raise HttpParsingError(f"unparseable status line: {data[:80]!r}")
        self.response_initial = res.groupdict()

    def _set_header(self, key: str, val: str):
        """Set header to response."""
        self.headers[key] = val
        self.raw_headers.append((key, val))

    def _header_tokens(self, name: str) -> List[str]:
        """Get the lowercased comma-separated tokens of every occurrence of a header."""
        name = name.lower()
        return [
            token.strip(" \t").lower()
            for key, val in self.raw_headers
            if key.lower() == name
            for token in val.split(",")
            if token.strip(" \t")
        ]

    async def _set_response_headers(self, connection: Connection):
        while True:
            header_data = await connection.readline()
            if b":" not in header_data:
                break
            header_tuple = HttpHeaders._clear_line(header_data)
            self._set_header(*header_tuple)

            # set cookies in response
            if header_tuple[0].lower() == "set-cookie":
                self._update_cookies(header_tuple)

        if dlogger.level == logging.DEBUG:

            def logparse(data):
                return CRLF.join([f"{key}={value}" for key, value in data])

            info = {**self.response_initial, **self.request_meta}.items()
            to_log_info = [[key, val] for key, val in info]
            meta_log = logparse(to_log_info)
            headers_log = logparse(self.raw_headers)
            dlogger.debug(meta_log + CRLF + "Headers:" + CRLF * 2 + headers_log + "---")  # noqa

    def _update_cookies(self, header_tuple):
        """Update jar of cookies, ignoring a header that can not be parsed."""
        self.cookies = self.cookies or cookies.SimpleCookie()
        try:
            self.cookies.load(header_tuple[1])
        except cookies.CookieError:
            dlogger.debug("ignoring malformed Set-Cookie header")

    def _set_connection(self, connection: Connection):
        """Set header to response."""
        self._connection = connection
        self._owns_connection = connection.blocked

    def _set_h2_queue(self, queue, sem_release, flow_cb):
        """Attach an HTTP/2 per-stream chunk queue to this response."""
        self._h2_chunk_queue = queue
        self._h2_sem_release = sem_release
        self._h2_flow_cb = flow_cb
        self.chunked = True

    @property
    def status_code(self) -> int:
        """Get status code."""
        return int(self.response_initial["code"])

    @property
    def http_version(self) -> str:
        """Get the negotiated HTTP version string (e.g. '2', '1.1', '1.0')."""
        return self.response_initial.get("version", "")

    @property
    def url(self) -> str:
        """Get the url of the request that produced this response, without credentials."""
        return url_without_userinfo(self._urlparsed) if self._urlparsed else ""

    @property
    def elapsed(self) -> timedelta:
        return timedelta(seconds=self._elapsed)

    @property
    def links(self) -> Dict[str, Dict[str, str]]:
        value = ", ".join(val for key, val in self.raw_headers if key.lower() == "link")
        return {link.get("rel") or link["url"]: link for link in parse_link_header(value)}

    @property
    def ok(self) -> bool:
        """Returns True if :attr:`status_code` is 2xx range, False if not."""
        return 200 <= self.status_code <= 299

    @property
    def reason(self) -> str:
        """Get the reason phrase, using the standard one when the server sent none."""
        reason = self.response_initial.get("reason")
        if reason:
            return reason
        try:
            return HTTPStatus(self.status_code).phrase
        except ValueError:
            return ""

    def raise_for_status(self) -> HttpResponse:
        """Raise :class:`aiosonic.exceptions.HTTPStatusError` for 4xx and 5xx responses.

        Returns:
            HttpResponse: This response, so the call can be chained.
        """
        if self.status_code >= 400:
            raise HTTPStatusError(f"{self.status_code} {self.reason} for url: {self.url}", self)
        return self

    def _set_body(self, data):
        """Set body."""
        self.body += decompress_body(data, self.compressed, self.max_decompressed_size)

    def _get_encoding(self) -> str:
        ctype = self.headers.get("content-type", "").lower()
        res = re.findall(_CHARSET_RGX, ctype)
        encoding = ""

        if res:
            encoding = res[0]

        if encoding:
            try:
                lookup(encoding)
            except LookupError:
                encoding = ""

        if not encoding:
            if "application" in ctype and "json" in ctype:
                # RFC 7159 states that the default encoding is UTF-8.
                encoding = "utf-8"
            else:
                encoding = detect(self.body)["encoding"]
        if not encoding:
            encoding = "utf-8"

        return encoding.lower()

    def _has_pending_body(self) -> bool:
        return self.chunked or self._remaining is not None

    async def content(self) -> bytes:
        """Read response body."""
        if self._has_pending_body() and not self.body:
            res = b""
            async for chunk in self.read_chunks():
                res += chunk
            self._set_body(res)
        return self.body

    async def text(self) -> str:
        """Read response body."""
        body = await self.content()
        encoding = self._get_encoding()
        return (body).decode(encoding)

    async def json(self, json_decoder=loads) -> dict:
        """Read response body."""
        body = await self.content()
        return json_decoder(body)

    async def read_chunks(self) -> AsyncIterator[bytes]:
        """Read the body in chunks, as they come from the server (compressed bodies are not decompressed).

        Raises:
            ConnectionDisconnected: If an HTTP/2 stream is reset, or its body is read again after a read that did
                not reach its end.
        """
        if self._h2_body_started and not self.chunks_readed:
            raise ConnectionDisconnected("HTTP/2 body read was interrupted")
        queue = self._h2_chunk_queue
        if queue is not None:
            self._h2_body_started = True
            try:
                while not self.chunks_readed:
                    chunk = await queue.get()
                    if chunk is None:
                        break
                    if isinstance(chunk, BaseException):
                        raise chunk
                    if self._h2_flow_cb:
                        self._h2_flow_cb(len(chunk))
                    yield chunk
                self.chunks_readed = True
            finally:
                chunk = None
                if self._h2_sem_release:
                    self._h2_sem_release()
                    self._h2_sem_release = None
            return

        connection = self._connection
        if not connection:
            raise ConnectionError("missing connection, possible already read response.")
        try:
            if self._remaining is not None:
                while self._remaining and not self.chunks_readed:
                    data = await connection.read(min(self._remaining, _STREAM_CHUNK_SIZE))
                    if not data:
                        connection.keep = False
                        connection.close()
                        raise ConnectionDisconnected()
                    self._remaining -= len(data)
                    yield data
            else:
                while True and not self.chunks_readed:
                    chunk_size = int((await connection.readline()).rstrip(), 16)
                    if not chunk_size:
                        await connection.readline()
                        break
                    chunk = await connection.readexactly(chunk_size + 2)
                    yield chunk[:-2]
            self.chunks_readed = True
        finally:
            if self._connection is connection and self._owns_connection:
                self._connection = None
                self._owns_connection = False
                connection.ensure_released(response_read=self.chunks_readed)

    async def iter_bytes(self) -> AsyncIterator[bytes]:
        """Iterate over the body, decompressing gzip and deflate bodies as they arrive.

        The body is given in pieces of at most 64 KiB, and other tasks get to run at least once per MiB given,
        whatever the size of what was received or of what it decompresses to.
        """
        size_since_sleep = 0
        if self.body or not self._has_pending_body():
            for data in _split_chunk(self.body):
                yield data
                size_since_sleep += len(data)
                if size_since_sleep >= _YIELD_EVERY:
                    size_since_sleep = 0
                    # Let other tasks run: iter_lines() never awaits, so a big body would block the event loop.
                    await asyncio.sleep(0)
            return
        decompressor = get_decompressor(self.compressed, self.max_decompressed_size)
        async with aclosing(self.read_chunks()) as chunks:
            async for chunk in chunks:
                pieces = decompressor.feed_pieces(chunk, _STREAM_CHUNK_SIZE) if decompressor else _split_chunk(chunk)
                for data in pieces:
                    yield data
                    size_since_sleep += len(data)
                    if size_since_sleep >= _YIELD_EVERY:
                        size_since_sleep = 0
                        # One small chunk can decompress to many pieces: let other tasks run every MiB given.
                        await asyncio.sleep(0)
        if decompressor:
            tail = decompressor.flush()
            if tail:
                yield tail

    async def iter_lines(self) -> AsyncIterator[str]:
        """Iterate over the decoded body line by line, without the line terminators."""
        decoder = getincrementaldecoder(self._get_encoding())(errors="replace")
        pending: List[str] = []
        lines_since_sleep = 0
        async with aclosing(self.iter_bytes()) as chunks:
            async for data in chunks:
                text = decoder.decode(data)
                pending.append(text)
                if "\n" in text:
                    lines = "".join(pending).split("\n")
                    pending = [lines.pop()]
                    for line in lines:
                        yield line.removesuffix("\r")
                    lines_since_sleep += len(lines)
                    if lines_since_sleep >= _YIELD_EVERY_LINES:
                        lines_since_sleep = 0
                        # A MiB of short lines is too many to give without letting other tasks run.
                        await asyncio.sleep(0)
        pending.append(decoder.decode(b"", final=True))
        tail = "".join(pending)
        if tail:
            yield tail.removesuffix("\r")

    def _discard_h2_queue(self):
        queue = self._h2_chunk_queue
        self._h2_chunk_queue = None
        while not queue.empty():
            queue.get_nowait()
        if self._h2_sem_release:
            self._h2_sem_release()
            self._h2_sem_release = None

    async def aclose(self):
        """Release the connection of a response whose body was not fully read.

        It is safe to call it more than once and after the body was read.
        """
        if self._h2_chunk_queue is not None:
            self._discard_h2_queue()
            return
        connection = self._connection
        owns_connection = self._owns_connection
        self._connection = None
        self._owns_connection = False
        if connection is not None and owns_connection:
            connection.ensure_released(response_read=False)

    def __del__(self):
        if self._h2_chunk_queue is not None:
            self._discard_h2_queue()
            return
        if self._connection and self._owns_connection:
            self._owns_connection = False
            self._connection.ensure_released(response_read=False)

    def _set_request_meta(self, urlparsed: ParseResult, method: str = ""):
        self.request_meta = {"from_path": urlparsed.path or "/"}
        self._urlparsed = urlparsed
        self.method = method


def _split_chunk(chunk: bytes) -> Iterator[bytes]:
    """Split a chunk of a body in pieces of at most ``_STREAM_CHUNK_SIZE`` bytes."""
    return (chunk[start : start + _STREAM_CHUNK_SIZE] for start in range(0, len(chunk), _STREAM_CHUNK_SIZE))


def _get_hostname(hostname_arg, port):
    hostname = hostname_arg.encode("idna").decode()

    if port not in [80, 443]:
        hostname += ":" + str(port)
    return hostname


def _get_path(url: ParseResult, proxy: Optional[Proxy] = None):
    if proxy is None:
        return url.path or "/"
    else:
        return f"{url.scheme}://{url.netloc}{url.path}"


@lru_cache(maxsize=512)
def _prepare_default_request(url: ParseResult, method: str, path: str) -> bytes:
    port = url.port or (443 if url.scheme == "https" else 80)
    hostname = _get_hostname(url.hostname, port)
    http_parser.validate_header("HOST", hostname)
    return (
        f"{method} {path} HTTP/1.1{CRLF}"
        f"HOST: {hostname}{CRLF}"
        f"Connection: keep-alive{CRLF}"
        f"User-Agent: aiosonic/{VERSION}{CRLF}{CRLF}"
    ).encode()


def _prepare_request_headers(
    url: ParseResult,
    connection: Connection,
    method: str,
    headers: Optional[HeadersType] = None,
    params: Optional[ParamsType] = None,
    multipart: Optional[bool] = None,
    boundary: Optional[str] = None,
    proxy: Optional[Proxy] = None,
) -> Union[bytes, HeadersType]:
    """Prepare get data."""
    path = _get_path(url, proxy)
    if url.query:
        path += "?" + url.query
    http2conn = connection.h2conn

    if params:
        query = urlencode(params)
        path += f"&{query}" if "?" in path else f"?{query}"
    uppercase_method = method.upper()
    if not http2conn and not headers and not multipart and not (proxy and proxy.auth and url.scheme == "http"):
        request = _prepare_default_request(url, uppercase_method, path)
        if dlogger.level == logging.DEBUG:
            dlogger.debug(request.decode() + "---")
        return request
    get_base = f"{uppercase_method} {path} HTTP/1.1{CRLF}"

    port = url.port or (443 if url.scheme == "https" else 80)
    hostname = _get_hostname(url.hostname, port)

    headers_base = []
    if http2conn:
        http_parser.add_headers(
            headers_base,
            {
                ":method": method,
                ":authority": hostname.split(":")[0],
                ":scheme": "https",
                ":path": path,
                "user-agent": f"aiosonic/{VERSION}",
            },
        )
    else:
        http_parser.add_headers(
            headers_base,
            {
                "HOST": hostname,
                "Connection": "keep-alive",
                "User-Agent": f"aiosonic/{VERSION}",
            },
        )

    if proxy and proxy.auth and url.scheme == "http":
        http_parser.add_headers(
            headers_base,
            {
                "Proxy-Connection": "keep-alive",
                "Proxy-Authorization": f"Basic {proxy.auth.decode()}",
            },
        )

    if multipart:
        http_parser.add_header(
            headers_base,
            "Content-Type",
            f'multipart/form-data; boundary="{boundary}"',
        )

    if headers:
        http_parser.add_headers(headers_base, headers)

    if http2conn:
        return headers_base

    for key, data in http_parser.headers_iterator(headers_base):
        get_base += f"{key}: {data}{CRLF}"

    # log request headers
    if dlogger.level == logging.DEBUG:
        dlogger.debug(get_base + "---")
    return (get_base + CRLF).encode()


def _handle_chunk(chunk: bytes, connection: Connection):
    """Handle chunk sending in transfer-encoding chunked."""
    if chunk == b"":
        return
    chunk_size = hex(len(chunk)).replace("0x", "") + CRLF

    if not connection.writer:
        raise MissingWriterException("missing writer in connection")

    connection.write(chunk_size.encode() + chunk + CRLF.encode())


async def _send_chunks(connection: Connection, body: BodyType):
    """Send chunks."""
    if isinstance(body, AsyncIterator):
        async for chunk in body:
            _handle_chunk(chunk, connection)
    elif isinstance(body, Iterator):
        for chunk in body:
            _handle_chunk(chunk, connection)
    else:
        raise ValueError("wrong body param.")

    if not connection.writer:
        raise MissingWriterException("missing writer in connection")
    connection.write(("0" + CRLF * 2).encode())


async def _send_multipart(
    data: Dict[str, Union[str, IOBase, MultipartFile]],
    boundary: str,
    headers: HeadersType,
    chunk_size: int = _CHUNK_SIZE,
    held: Optional[Dict[int, _HeldFile]] = None,
) -> AsyncIterator[bytes]:
    """Asynchronous iterator that streams multipart content.

    This function precalculates the total size, sets the Content-Length
    header and returns an async iterator (async generator) that yields the
    multipart body in chunks without building it entirely in memory.
    """
    total_size = 0
    for key, val in data.items():
        total_size += len((f"--{boundary}{CRLF}").encode())

        if isinstance(val, MultipartFile):
            filename = val.filename
            content_type = val.content_type
            file_size = val._size_to_send()
        elif isinstance(val, IOBase):
            file_obj = val
            filename = basename(val.name) if hasattr(val, "name") else "file"
            content_type = None
            try:
                file_size = os.path.getsize(file_obj.name)
            except (OSError, AttributeError):
                current_pos = file_obj.tell()
                file_obj.seek(0, 2)
                file_size = file_obj.tell()
                file_obj.seek(current_pos)
        else:
            disp = f'Content-Disposition: form-data; name="{key}"{CRLF}{CRLF}'
            total_size += len(disp.encode()) + len(val.encode()) + len(CRLF.encode())
            continue

        to_write = f'Content-Disposition: form-data; name="{key}"; filename="{filename}"{CRLF}'
        if content_type:
            to_write += f"Content-Type: {content_type}{CRLF}"
        to_write += CRLF
        total_size += len(to_write.encode())

        total_size += file_size + len(CRLF.encode())

    # final boundary
    total_size += len((f"--{boundary}--").encode())

    # Add Content-Length header
    http_parser.add_header(headers, "Content-Length", str(total_size))

    async def _gen():
        for key, val in data.items():
            yield (f"--{boundary}{CRLF}").encode()

            if isinstance(val, IOBase):
                filename = basename(getattr(val, "name", "file"))
                content_type = None
            elif isinstance(val, MultipartFile):
                filename = val.filename
                content_type = val.content_type
            else:
                yield (f'Content-Disposition: form-data; name="{key}"{CRLF}{CRLF}').encode()
                yield val.encode() + CRLF.encode()
                continue

            to_write = f'Content-Disposition: form-data; name="{key}"; filename="{filename}"{CRLF}'
            if content_type:
                to_write += f"Content-Type: {content_type}{CRLF}"
            to_write += CRLF
            async with aclosing(_file_chunks(val, chunk_size, header=to_write, held=held)) as chunks:
                async for chunk in chunks:
                    yield chunk
            yield CRLF.encode()

        # final boundary
        yield (f"--{boundary}--").encode()

    return _gen()


@dataclass(slots=True)
class _RequestSpec:
    """What to send for one request of a redirect chain.

    Instances are not changed in place: a retry sends the same instance again, and each redirect makes a new
    one with ``dataclasses.replace``.

    Attributes:
        url (ParseResult): The url of the request.
        method (str): The http method.
        headers (HttpHeaders): The headers given to the request, with the body and auth ones added. The same
            object is shared by the whole redirect chain and updated in place by ``_handle_redirect``.
        params (Optional[ParamsType]): Query params appended to the url.
        multipart (bool): Whether the body is ``multipart/form-data`` built from a dict.
        boundary (Optional[str]): The multipart boundary, when ``multipart``.
        body (ParsedBodyType): The body to send.
        transfer_chunked (bool): Whether an iterator body is sent with chunked transfer encoding.
        verify (bool): Whether to verify the ssl certificate.
        ssl (Optional[SSLContext]): A custom ssl context.
        timeouts (Optional[Timeouts]): Timeouts of the request, the connector ones when None.
        http2 (bool): Whether to try HTTP/2.
        max_decompressed_size (int): Maximum size of the decompressed body.
        stream (bool): Whether to give the response before reading its body.
        auth_headers (FrozenSet[str]): Lowercase names of the headers the auth of the request added or changed,
            which ``_handle_redirect`` drops together with the other credentials.
    """

    url: ParseResult
    method: str
    headers: HttpHeaders
    params: Optional[ParamsType]
    multipart: bool
    boundary: Optional[str]
    body: ParsedBodyType
    transfer_chunked: bool
    verify: bool
    ssl: Optional[SSLContext]
    timeouts: Optional[Timeouts]
    http2: bool
    max_decompressed_size: int
    stream: bool
    auth_headers: FrozenSet[str] = frozenset()


async def _build_body(
    method: str, data: Optional[DataType], multipart: bool, headers: HttpHeaders, held: Dict[int, _HeldFile]
) -> Tuple[ParsedBodyType, Optional[str], bool]:
    """Encode the data of a request, adding its content headers.

    A ``Content-Length`` or ``Transfer-Encoding`` header given by the caller is removed first, so the ones sent
    always describe the body that is written. A ``Content-Length`` given for a request without a body is sent
    as ``0``, and not at all for GET.

    Returns:
        Tuple[ParsedBodyType, Optional[str], bool]: The body, the multipart boundary if any, and whether an
        iterator body is sent with chunked transfer encoding.
    """
    declared_length = headers.pop("Content-Length", None)
    headers.pop("Transfer-Encoding", None)
    if method.upper() == "GET":
        return b"", None, True
    if isinstance(data, MultipartForm):
        body, size = await data.get_body_size()
        http_parser.add_headers(headers, data.get_headers(size))
        return body, None, True
    if multipart:
        if not isinstance(data, dict):
            raise ValueError("data should be dict")
        boundary = f"boundary-{token_hex(16)}"
        return await _send_multipart(data, boundary, headers, held=held), boundary, False
    if data:
        return http_parser.setup_body_request(data, headers), None, True
    if declared_length is not None:
        http_parser.add_header(headers, "Content-Length", "0")
    return b"", None, True


async def _rebuild_body(
    spec: _RequestSpec, data: Optional[DataType], held: Dict[int, _HeldFile]
) -> AsyncIterator[bytes]:
    """Build again a body that was consumed, for a redirect that keeps it.

    Raises:
        StreamConsumed: If it can not be read again: an iterator, or a multipart file object that is not seekable.
    """
    if not spec.multipart:
        raise StreamConsumed("the request body is an iterator, it can not be sent again to follow the redirect")
    for file in held.values():
        file.rewind()
    return await _send_multipart(data, spec.boundary, spec.headers, held=held)


def _connect_target(
    urlparsed: ParseResult, proxy: Optional[Proxy], ssl: Optional[SSLContext]
) -> Tuple[ParseResult, Optional[SSLContext], Optional[Tuple[str, str, int]]]:
    """Give the url to connect to, its ssl context and the target of the proxy tunnel, if any."""
    if not proxy:
        return urlparsed, ssl, None
    proxy_target = None
    if urlparsed.scheme == "https":
        proxy_target = (urlparsed.scheme, urlparsed.hostname, urlparsed.port or 443)
    return http_parser.get_url_parsed(proxy.host), None, proxy_target


class _Lease:
    """A connection used by one request, left alone if it no longer holds the HTTP/2 socket the request used."""

    def __init__(self, connection: Connection):
        self.connection = connection
        self._handler = connection.h2handler

    @property
    def stale(self) -> bool:
        return self._handler is not None and (
            self._handler.detached or self.connection.h2handler not in (None, self._handler)
        )

    async def __aenter__(self) -> _Lease:
        await self.connection.__aenter__()
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self.stale:
            self.connection.pool.release(self.connection)
        else:
            await self.connection.__aexit__(*exc_info)


def _unmark_before_send(exc: Exception) -> None:
    """Drop the mark of another request, made by application code, from an error raised after connecting."""
    if getattr(exc, "before_send", False):
        setattr(exc, "before_send", False)


async def _do_request(spec: _RequestSpec, connector: TCPConnector, proxy: Optional[Proxy]) -> HttpResponse:
    """Acquire a connection and exchange the request over it.

    A dropped connection is closed, and the raised :class:`ConnectionDisconnected` tells whether it was reused.
    """
    timeouts = spec.timeouts or connector.timeouts
    url_connect, connect_ssl, proxy_target = _connect_target(spec.url, proxy, spec.ssl)
    args = url_connect, spec.verify, connect_ssl, timeouts, spec.http2
    try:
        acquired = await connector.acquire(*args, proxy_target=proxy_target)
    except Exception as exc:
        setattr(exc, "before_send", True)
        raise
    async with _Lease(acquired) as lease:
        connection = lease.connection
        reused = connection.reused
        try:
            return await _exchange(connection, spec, proxy, timeouts)
        except ConnectionDisconnected as exc:
            if not lease.stale:
                connection.close()
            raise ConnectionDisconnected(*exc.args, reused_connection=reused) from exc
        except Exception as exc:
            _unmark_before_send(exc)
            raise
        finally:
            if spec.boundary and isasyncgen(spec.body):
                await spec.body.aclose()


async def _exchange(
    connection: Connection, spec: _RequestSpec, proxy: Optional[Proxy], timeouts: Timeouts
) -> HttpResponse:
    """Send a request over an acquired connection and read its response."""
    urlparsed, method, body = spec.url, spec.method, spec.body
    if proxy and urlparsed.scheme == "https" and not connection.proxy_connected:
        await _proxy_connect(connection, proxy, urlparsed, spec.ssl or get_default_ssl_context())

    to_send = _prepare_request_headers(
        url=urlparsed,
        connection=connection,
        method=method,
        headers=spec.headers,
        params=spec.params,
        multipart=spec.multipart,
        boundary=spec.boundary,
        proxy=proxy,
    )

    if connection.h2conn:
        response = await connection.http2_request(to_send, body)
        response._set_request_meta(urlparsed, method)
        connection.keep_alive()
        return response

    if not connection.writer or not connection.reader:
        raise ConnectionError("Not connection writer or reader")

    connection.write(to_send)

    if body:
        if isinstance(body, (AsyncIterator, Iterator)):
            if spec.transfer_chunked:
                await _send_chunks(connection, body)
            else:
                async for chunk in body:
                    connection.write(chunk)
        else:
            connection.write(body)

    response = HttpResponse()
    response._set_request_meta(urlparsed, method)
    response.max_decompressed_size = spec.max_decompressed_size

    # get response code and version
    try:
        line = await wait_for(connection.readuntil(), timeouts.sock_read)
        if not line:
            raise HttpParsingError(f"response line parsing error: {line}")
        response._set_response_initial(line)
    except asyncio.IncompleteReadError:
        connection.keep = False
        raise ConnectionDisconnected()
        # raise HttpParsingError(f"response line parsing error: {exc.partial}")
    except HttpParsingError:
        connection.keep = False
        raise
    except TimeoutException:
        raise ReadTimeout()

    # reading headers
    await response._set_response_headers(connection)

    status = response.status_code
    no_body = method.upper() == "HEAD" or status in {204, 304} or 100 <= status < 200
    transfer_codings = response._header_tokens("transfer-encoding")
    chunked = not no_body and bool(transfer_codings) and transfer_codings[-1] == "chunked"
    size = None if no_body or chunked else response.headers.get("content-length")
    keepalive = "close" not in response._header_tokens("connection")
    response.compressed = response.headers.get("content-encoding", "")

    if size and spec.stream and int(size) > 0:
        response._remaining = int(size)
        connection.block_until_read_chunks()
    elif size:
        response._set_body(await connection.readexactly(int(size)))

    if chunked:
        connection.block_until_read_chunks()
        response.chunked = True

    if keepalive:
        connection.keep_alive()
    else:
        connection.keep = False
    response._set_connection(connection)

    return response


class HTTPClient:
    """aiosonic.HTTPClient class.

    This class holds the client creation that will be used for requests.

    Params:
        * **connector**: TCPConnector to be used if provided
        * **handle_cookies**: Flag to indicate if keep response cookies in
            client and send them in next requests. Cookies with the ``Secure``
            attribute are only sent over https, and a response over plain http
            can not set, replace or remove them.
        * **verify_ssl**: Flag to indicate if verify ssl certificates.
        * **http2**: Flag to enable HTTP/2 for all requests made by this client.
            Per-request ``http2=True`` also works and takes precedence.
        * **http2_config**: HTTP/2 protocol tuning (flow-control window, max
            concurrent streams), used only when this client builds its own
            connector (i.e. when ``connector`` is not provided).
        * **max_decompressed_size**: Maximum allowed size, in bytes, of a
            gzip/deflate-decompressed response body. Protects against
            decompression-bomb responses from malicious or compromised
            servers. Defaults to 100MB; raises
            :class:`aiosonic.exceptions.DecompressionError` if exceeded.
        * **auths**: Dict of :class:`aiosonic.auth.Auth` or ``(username, password)`` tuple by host
            (``"api.example.com"``, or ``"api.example.com:8443"`` to match a port). Requests to a host
            that is not in the dict get no credentials. Per-request ``auth`` takes precedence.
        * **follow**: Default for the ``follow`` argument of requests.
        * **trust_env**: Flag to use the proxies of the environment (``HTTP_PROXY``, ``HTTPS_PROXY``,
            ``ALL_PROXY`` and ``NO_PROXY``) for the requests, chosen by the url of each request. A ``proxy``
            given to the client takes precedence. Defaults to False.
        * **event_hooks**: Dict with the ``"request"`` and ``"response"`` keys, each one a list of
            sync or async callables. Request hooks are called as ``hook(method, url, headers)``
            before sending each request (also after redirects), and response hooks as
            ``hook(response)`` after receiving each response.
    """

    def __init__(
        self,
        connector: Optional[TCPConnector] = None,
        handle_cookies: bool = False,
        verify_ssl: bool = True,
        proxy: Optional[Proxy] = None,
        max_redirects: int = 5,
        http2: bool = False,
        http2_config: Optional[Http2Config] = None,
        max_decompressed_size: int = DEFAULT_MAX_DECOMPRESSED_SIZE,
        auths: Optional[Dict[str, AuthType]] = None,
        follow: bool = False,
        event_hooks: Optional[Dict[str, List[Callable]]] = None,
        trust_env: bool = False,
    ):
        """Initialize client options."""
        event_hooks = event_hooks or {}
        unknown_hooks = set(event_hooks) - set(_EVENT_HOOKS)
        if unknown_hooks:
            raise ValueError(f"unknown event hooks: {sorted(unknown_hooks)}, valid ones: {list(_EVENT_HOOKS)}")
        self._owns_connector = connector is None
        self.connector = connector or TCPConnector(http2=http2, http2_config=http2_config)
        self.handle_cookies = handle_cookies
        self.cookies_map: Dict[str, cookies.SimpleCookie] = {}
        self.verify_ssl = verify_ssl
        self.proxy = proxy
        self.trust_env = trust_env
        self.max_redirects = max_redirects
        self.http2 = http2
        self.max_decompressed_size = max_decompressed_size
        self.auths = normalize_auths(auths)
        self.follow = follow
        self.event_hooks: Dict[str, List[Callable]] = {name: list(event_hooks.get(name, [])) for name in _EVENT_HOOKS}

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _tb):  # type: ignore
        if self._owns_connector:
            await self.aclose()
        return False

    async def get(
        self,
        url: str,
        headers: Optional[HeadersType] = None,
        params: Optional[ParamsType] = None,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: Optional[bool] = None,
        http2: bool = False,
        auth: Optional[AuthType] = None,
    ) -> HttpResponse:
        """Do get http request."""
        return await self.request(
            url=url,
            method="GET",
            headers=headers,
            params=params,
            verify=verify,
            ssl=ssl,
            follow=follow,
            timeouts=timeouts,
            http2=http2,
            auth=auth,
        )

    async def post(
        self,
        url: str,
        data: Optional[DataType] = None,
        headers: Optional[HeadersType] = None,
        json: Optional[Union[dict, list]] = None,
        params: Optional[ParamsType] = None,
        json_serializer=json_dumps,
        multipart: bool = False,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: Optional[bool] = None,
        http2: bool = False,
        auth: Optional[AuthType] = None,
    ) -> HttpResponse:
        """Do post http request."""
        return await self.request(
            url=url,
            method="POST",
            headers=headers,
            params=params,
            data=data,
            json=json,
            json_serializer=json_serializer,
            multipart=multipart,
            verify=verify,
            ssl=ssl,
            follow=follow,
            timeouts=timeouts,
            http2=http2,
            auth=auth,
        )

    async def put(
        self,
        url: str,
        data: Optional[DataType] = None,
        headers: Optional[HeadersType] = None,
        json: Optional[Union[dict, list]] = None,
        params: Optional[ParamsType] = None,
        json_serializer=json_dumps,
        multipart: bool = False,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: Optional[bool] = None,
        http2: bool = False,
        auth: Optional[AuthType] = None,
    ) -> HttpResponse:
        """Do put http request."""
        return await self.request(
            url=url,
            method="PUT",
            headers=headers,
            params=params,
            data=data,
            json=json,
            json_serializer=json_serializer,
            multipart=multipart,
            verify=verify,
            ssl=ssl,
            follow=follow,
            timeouts=timeouts,
            http2=http2,
            auth=auth,
        )

    async def patch(
        self,
        url: str,
        data: Optional[DataType] = None,
        headers: Optional[HeadersType] = None,
        json: Optional[Union[dict, list]] = None,
        params: Optional[ParamsType] = None,
        json_serializer=json_dumps,
        multipart: bool = False,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: Optional[bool] = None,
        http2: bool = False,
        auth: Optional[AuthType] = None,
    ) -> HttpResponse:
        """Do patch http request."""
        return await self.request(
            url=url,
            method="PATCH",
            headers=headers,
            params=params,
            data=data,
            json=json,
            json_serializer=json_serializer,
            multipart=multipart,
            verify=verify,
            ssl=ssl,
            follow=follow,
            timeouts=timeouts,
            http2=http2,
            auth=auth,
        )

    async def delete(
        self,
        url: str,
        data: DataType = b"",
        headers: Optional[HeadersType] = None,
        json: Optional[Union[dict, list]] = None,
        params: Optional[ParamsType] = None,
        json_serializer=json_dumps,
        multipart: bool = False,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: Optional[bool] = None,
        http2: bool = False,
        auth: Optional[AuthType] = None,
    ) -> HttpResponse:
        """Do delete http request."""
        return await self.request(
            url=url,
            method="DELETE",
            headers=headers,
            params=params,
            data=data,
            json=json,
            json_serializer=json_serializer,
            multipart=multipart,
            verify=verify,
            ssl=ssl,
            follow=follow,
            timeouts=timeouts,
            http2=http2,
            auth=auth,
        )

    async def head(
        self,
        url: str,
        headers: Optional[HeadersType] = None,
        params: Optional[ParamsType] = None,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: Optional[bool] = None,
        http2: bool = False,
        auth: Optional[AuthType] = None,
    ) -> HttpResponse:
        """Do head http request."""
        return await self.request(
            url=url,
            method="HEAD",
            headers=headers,
            params=params,
            verify=verify,
            ssl=ssl,
            follow=follow,
            timeouts=timeouts,
            http2=http2,
            auth=auth,
        )

    async def options(
        self,
        url: str,
        headers: Optional[HeadersType] = None,
        params: Optional[ParamsType] = None,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: Optional[bool] = None,
        http2: bool = False,
        auth: Optional[AuthType] = None,
    ) -> HttpResponse:
        """Do options http request."""
        return await self.request(
            url=url,
            method="OPTIONS",
            headers=headers,
            params=params,
            verify=verify,
            ssl=ssl,
            follow=follow,
            timeouts=timeouts,
            http2=http2,
            auth=auth,
        )

    async def request(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[HeadersType] = None,
        params: Optional[ParamsType] = None,
        data: Optional[DataType] = None,
        json: Optional[Union[dict, list]] = None,
        json_serializer=json_dumps,
        multipart: bool = False,
        verify: bool = True,
        ssl: Optional[SSLContext] = None,
        timeouts: Optional[Timeouts] = None,
        follow: Optional[bool] = None,
        http2: bool = False,
        max_redirects: Optional[int] = None,
        max_decompressed_size: Optional[int] = None,
        auth: Optional[AuthType] = None,
        stream: bool = False,
    ) -> HttpResponse:
        """Do http request.

        Params:
            * **url**: url of request
            * **method**: Http method of request. ``ValueError`` is raised when it is not an http token,
              like one with spaces or line breaks.
            * **headers**: headers to add in request. ``Content-Length`` and ``Transfer-Encoding`` are
              set from the body that is sent, replacing any given here.
            * **params**: query params to add in request if not manually added
            * **data**: Data to be sent, this param is ignored for get
            * **json**: If provided, encodes json and appends header.
            * **json_serializer**: Use provided json serializer, default: json.dumps
            * **multipart**: Tell aiosonic if request is multipart
            * **verify**: parameter to indicate whether to verify ssl
            * **ssl**: this parameter allows to specify a custom ssl context
            * **timeouts**: parameter to indicate timeouts for request
            * **follow**: parameter to indicate whether to follow redirects
            * **max_decompressed_size**: overrides the client's configured
              gzip/deflate decompressed-size limit for this request
            * **http2**: flag to indicate whether to use http2 (experimental)
            * **auth**: :class:`aiosonic.auth.Auth` or ``(username, password)`` tuple, overrides the
              client's ``auths``. Credentials in the url (``user:password@host``) are used as basic
              authentication when no auth is given.
            * **stream**: if true, the body is not read before returning, so it must be read
              from the response (``read_chunks``, ``iter_bytes``, ``iter_lines``, ``content``...)
              or released with ``aclose``. Prefer :meth:`stream`.

        When a reused keep-alive connection drops before the response, the request is sent again over another
        connection (3 attempts at most) if its method is idempotent and its body is not an iterator. Otherwise
        :class:`aiosonic.exceptions.ConnectionDisconnected` is raised.

        A followed redirect that keeps the method sends the body again, also to another origin: ``json``, bytes and
        ``multipart`` bodies, files included. A ``multipart`` dict is built again, rewinding the file objects given
        in it, which are closed when the request ends.
        :class:`aiosonic.exceptions.StreamConsumed` is raised if the body is an iterator, or if one of those file
        objects is not seekable. A ``307``/``308`` from https to http sends that body, files included, unencrypted.
        """
        http_parser.validate_method(method)
        follow = follow if follow is not None else self.follow
        headers = HttpHeaders(headers)

        if json is not None:
            if data is not None and data != b"":
                raise TypeError("json and data arguments provided, use just one.")
            data = json_serializer(json)
            http_parser.add_header(headers, "Content-Type", "application/json")

        urlparsed = http_parser.get_url_parsed(url)

        if self.handle_cookies:
            self._add_cookies_to_request(str(urlparsed.hostname), headers, https=urlparsed.scheme == "https")

        resolved_auth = resolve_auth(auth, urlparsed, self.auths)
        auth_headers: FrozenSet[str] = frozenset()
        if resolved_auth:
            given = dict(headers.lower_items())
            resolved_auth.apply(headers, method, urlparsed.geturl())
            auth_headers = frozenset(
                name for name, value in headers.lower_items() if name not in given or given[name] != value
            )

        held = _hold_files(data) if follow and multipart and isinstance(data, dict) else {}
        body, boundary, transfer_chunked = await _build_body(method, data, multipart, headers, held)

        max_redirects = max_redirects if max_redirects is not None else self.max_redirects
        max_decompressed_size = (
            max_decompressed_size if max_decompressed_size is not None else self.max_decompressed_size
        )
        spec = _RequestSpec(
            url=urlparsed,
            method=method,
            headers=headers,
            params=params,
            multipart=multipart,
            boundary=boundary,
            body=body,
            transfer_chunked=transfer_chunked,
            verify=verify and self.verify_ssl,
            ssl=ssl,
            timeouts=timeouts,
            http2=http2 or self.http2,
            max_decompressed_size=max_decompressed_size,
            stream=stream,
            auth_headers=auth_headers,
        )
        history: List[HttpResponse] = []
        try:
            while True:
                first_drop: Optional[ConnectionDisconnected] = None
                try:
                    response = await self._send_once(spec)
                except ConnectionDisconnected as exc:
                    first_drop = exc
                if first_drop is not None:
                    try:
                        response = await _retry_after_disconnect(
                            partial(self._send_once, spec), spec.method, spec.body, first_drop
                        )
                        first_drop.__traceback__ = None
                    finally:
                        first_drop = None
                response.history = history

                try:
                    await self._run_hooks("response", response)
                    if self.handle_cookies:
                        self._save_new_cookies(str(spec.url.hostname), response, https=spec.url.scheme == "https")
                except BaseException:
                    await response.aclose()
                    raise

                if not (
                    follow and response.status_code in {301, 302, 303, 307, 308} and response.headers.get("location")
                ):
                    return response

                await response.aclose()
                history = [*history, response]
                (urlparsed, method, body, transfer_chunked, max_redirects) = self._handle_redirect(
                    current_urlparsed=spec.url,
                    headers=spec.headers,
                    response=response,
                    max_redirects=max_redirects,
                    method=spec.method,
                    body=spec.body,
                    transfer_chunked=spec.transfer_chunked,
                    auth_headers=spec.auth_headers,
                )
                if body is spec.body and not _is_replayable(body):
                    body = await _rebuild_body(spec, data, held)
                spec = replace(spec, url=urlparsed, method=method, body=body, transfer_chunked=transfer_chunked)
        finally:
            for file in held.values():
                file.release()

    async def _send_once(self, spec: _RequestSpec) -> HttpResponse:
        """Send one attempt of a request, without retries or redirects, and time it."""
        if self.event_hooks["request"]:
            await self._run_hooks("request", spec.method, url_without_userinfo(spec.url), spec.headers)
        proxy = self.proxy
        if proxy is None and self.trust_env and not getattr(self.connector, "uds", None):
            proxy = proxy_from_environment(spec.url)
        started_at = perf_counter()
        try:
            response = await wait_for(
                _do_request(spec, self.connector, proxy),
                timeout=(spec.timeouts or self.connector.timeouts).request_timeout,
            )
        except ConnectTimeout:
            raise
        except TimeoutException:
            raise RequestTimeout()
        response._elapsed = perf_counter() - started_at
        return response

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs) -> AsyncIterator[HttpResponse]:
        """Do a request and give its response without reading the body.

        The response is released when leaving the block, even if its body was not fully read.

        Params:
            * **method**: Http method of request
            * **url**: url of request
            * **kwargs**: any other argument of :meth:`request`
        """
        response = await self.request(url=url, method=method, stream=True, **kwargs)
        try:
            yield response
        finally:
            await response.aclose()

    async def _run_hooks(self, name: str, *args):
        try:
            for hook in self.event_hooks[name]:
                result = hook(*args)
                if isawaitable(result):
                    await result
        except Exception as exc:
            _unmark_before_send(exc)
            raise

    async def aclose(self):
        """Close the connections of the connector.

        It does not wait for responses that are still being read: their connections are closed, so reading them
        afterwards fails. The client can still be used, as connections are opened again when needed, unless the
        connector's resolver can not be used once closed (like :class:`aiosonic.resolver.AsyncResolver`).
        """
        await self.connector.cleanup()

    def _handle_redirect(
        self,
        current_urlparsed: ParseResult,
        headers: HeadersType,
        response: HttpResponse,
        max_redirects: int,
        method: str,
        body: ParsedBodyType,
        transfer_chunked: bool,
        auth_headers: FrozenSet[str] = frozenset(),
    ):
        # 1) budget
        max_redirects -= 1
        if max_redirects < 0:
            raise MaxRedirects()

        # 2) drain/close previous connection to avoid pool starvation
        try:
            if response.chunked and getattr(response, "_connection", None):
                response._connection.keep = False  # don’t try to reuse
        except Exception:
            if getattr(response, "_connection", None):
                response._connection.keep = False

        # 3) get Location
        location = response.headers["location"]

        # 4) resolve absolute/relative Location correctly
        current_url = current_urlparsed.geturl()
        new_url_str = urljoin(current_url, location)
        new_urlparsed = http_parser.get_url_parsed(new_url_str)

        # 5) switch method/body if required
        status = response.status_code
        original_method = method.upper()

        switch_to_get = (status == 303 and original_method != "HEAD") or (
            status in {301, 302} and original_method == "POST"
        )

        if switch_to_get:
            method = "GET"
            body = b""
            transfer_chunked = False
            # Strip entity headers that no longer apply
            for h in ("Content-Length", "Transfer-Encoding", "Content-Type"):
                try:
                    del headers[h]
                except Exception:
                    pass
        else:
            # 307/308: MUST NOT change method/body.
            # If your body was a one-shot stream, consider exposing a flag
            # to disallow re-sends unless user opts in.
            pass

        try:
            if current_urlparsed.netloc != new_urlparsed.netloc or (
                current_urlparsed.scheme == "https" and new_urlparsed.scheme != "https"
            ):
                credentials = {"authorization", "cookie", "proxy-authorization", *auth_headers}
                for h in list(headers.keys()):
                    if h.lower() in credentials:
                        del headers[h]
        except Exception:
            pass

        if self.handle_cookies:
            self._add_cookies_to_request(
                str(new_urlparsed.hostname), headers, merge=True, https=new_urlparsed.scheme == "https"
            )

        return new_urlparsed, method, body, transfer_chunked, max_redirects

    async def wait_requests(self, timeout: int = 30):
        """Wait until all pending requests are done.

        If timeout, returns false.

        This is useful when doing safe shutdown of a process.
        """
        try:
            return await wait_for(self.connector.wait_free_pool(), timeout)
        except TimeoutException:
            return False

    def _add_cookies_to_request(self, host: str, headers: HeadersType, merge: bool = False, https: bool = False):
        """Add the stored cookies of a host to the request as a single ``Cookie`` header.

        Args:
            host (str): The host whose cookies are sent.
            headers (HeadersType): The headers of the request, modified in place.
            merge (bool): Merge the stored cookies into a ``Cookie`` header already present, overriding the
                cookies with the same name, instead of leaving it as is.
            https (bool): Whether the request goes over https. ``Secure`` cookies are only sent when it does.
        """
        host_cookies = self.cookies_map.get(host)
        if not host_cookies:
            return
        current = next(
            (value for header, value in http_parser.headers_iterator(headers) if header.lower() == "cookie"), None
        )
        if current is not None and not merge:
            return
        pairs = {}
        for pair in (current or "").split(";"):
            name, _, value = pair.strip().partition("=")
            if name:
                pairs[name] = value
        pairs.update(
            (name, morsel.coded_value) for name, morsel in host_cookies.items() if https or not morsel["secure"]
        )
        if not pairs:
            return
        cookie_value = "; ".join(f"{name}={value}" for name, value in pairs.items())
        http_parser.add_header(headers, "Cookie", cookie_value, replace=True)

    def _save_new_cookies(self, host: str, response: HttpResponse, https: bool = False):
        """Merge the cookies set by a response into the stored cookies of a host, dropping the expired ones.

        A response received over plain http can not set a ``Secure`` cookie, nor change or remove a stored one.
        """
        if not response.cookies:
            return
        host_cookies = self.cookies_map.setdefault(host, cookies.SimpleCookie())
        for name, morsel in response.cookies.items():
            if not https and (morsel["secure"] or (name in host_cookies and host_cookies[name]["secure"])):
                continue
            if _cookie_expired(morsel):
                host_cookies.pop(name, None)
            else:
                host_cookies[name] = morsel


async def _retry_after_disconnect(
    send: Callable[[], Awaitable[HttpResponse]],
    method: str,
    body: Optional[ParsedBodyType],
    exc: ConnectionDisconnected,
) -> HttpResponse:
    """Send a request again after its first attempt dropped, while :func:`_can_retry` allows it.

    The first attempt runs outside, so a request that does not drop pays for no retry layer. At most
    ``_MAX_ATTEMPTS`` attempts are made in all.

    The drop is unbound on the way out, here and in the caller. Its traceback refers to the frames it went through,
    so a frame that kept it would form a reference cycle with it, and the response and the request would stay alive
    until the next garbage collection.
    """
    try:
        for _ in range(_MAX_ATTEMPTS - 1):
            if not _can_retry(exc, method, body):
                raise exc
            try:
                return await send()
            except ConnectionDisconnected as next_exc:
                exc = next_exc
        if not _can_retry(exc, method, body):
            raise exc
        raise ConnectionDisconnected(f"retried {_MAX_ATTEMPTS} times unsuccessfully", reused_connection=True) from exc
    finally:
        del exc


def _is_replayable(body: Optional[ParsedBodyType]) -> bool:
    """Tell whether a request body can be sent again, which is not the case of an iterator."""
    return not isinstance(body, (AsyncIterator, Iterator))


def _can_retry(exc: ConnectionDisconnected, method: str, body: Optional[ParsedBodyType]) -> bool:
    """Tell whether a request whose connection dropped can be sent again safely.

    Only a request sent over a reused keep-alive connection, which the server may have closed meanwhile, with an
    idempotent method and a body that can be sent again, is retried (RFC 9112, section 9.3.1).
    """
    return exc.reused_connection and method.upper() in _IDEMPOTENT_METHODS and _is_replayable(body)


def _cookie_expired(morsel: cookies.Morsel) -> bool:
    max_age = morsel["max-age"]
    if max_age:
        try:
            return int(max_age) <= 0
        except ValueError:
            return False
    expires = morsel["expires"]
    if expires:
        try:
            return parsedate_to_datetime(expires).timestamp() <= time()
        except (TypeError, ValueError, OverflowError):
            return False
    return False


async def _proxy_connect(connection: Connection, proxy: Proxy, desturl: ParseResult, ssl_context: SSLContext):
    """Send CONNECT and upgrade connection."""

    port = desturl.port or (443 if desturl.scheme == "https" else 80)
    hostname = _get_hostname(desturl.hostname, port)
    to_send = f"CONNECT {hostname}:{port} HTTP/1.1{CRLF}"
    to_send += f"HOST: {hostname}:{port}{CRLF}"
    to_send += f"Proxy-Connection: keep-alive{CRLF}"
    if proxy.auth:
        to_send += f"Proxy-Authorization: Basic {proxy.auth.decode()}{CRLF}"
    to_send += CRLF

    assert connection.writer
    connection.write(to_send.encode())
    await connection.writer.drain()

    connect_response = await connection.read(4096)
    if b"200 Connection established" not in connect_response:
        connection.close()
        raise ConnectionError(f"Failed to establish connection through proxy: {connect_response}")

    if sys.version_info >= (3, 11):
        await connection.upgrade(ssl_context, server_hostname=desturl.hostname)
    else:
        # Manually upgrade the connection to TLS for Python versions < 3.11
        await _update_transport(connection, ssl_context, desturl.hostname)

    connection.proxy_connected = True
    connection.proxy_target = (desturl.scheme, desturl.hostname, port)


async def _update_transport(connection: Connection, ssl_context, server_hostname: Optional[str] = None):
    transport = connection.writer.transport
    protocol = transport.get_protocol()
    new_transport = await get_loop().start_tls(
        transport,
        protocol,
        ssl_context,
        server_side=False,
        server_hostname=server_hostname,
    )

    writer = connection.writer
    reader = connection.reader
    assert writer

    writer._transport = new_transport
    reader._transport = new_transport

    protocol = new_transport.get_protocol()
    protocol._transport = new_transport
    protocol._over_ssl = True

    writer._protocol = protocol
