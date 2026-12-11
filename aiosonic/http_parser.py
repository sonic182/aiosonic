"""Pure python HTTP parser."""

from __future__ import annotations
import re
import warnings
from functools import lru_cache
from typing import TYPE_CHECKING, AsyncIterator, Iterator
from urllib.parse import ParseResult, urlencode, urlparse

from aiosonic.connection import Connection
from aiosonic.types import BodyType, DataType, ParsedBodyType

if TYPE_CHECKING:
    from aiosonic import HeadersType

REPLACEABLE_HEADERS = {"host", "user-agent"}
_LRU_CACHE_SIZE = 512

_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_BAD_VALUE_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_BAD_HOST_RE = re.compile(r"[\x00-\x1f\x7f\s]")


def validate_header(key: str, value: str) -> None:
    """Reject header names/values that could enable CRLF injection or request splitting."""
    if not (key.startswith(":") or _TOKEN_RE.match(key)):
        raise ValueError(f"invalid header name: {key!r}")
    if _BAD_VALUE_RE.search(str(value)):
        raise ValueError(f"invalid header value for {key!r}: contains a disallowed control character")


def validate_method(method: str) -> None:
    """Reject http methods that are not a token, as they could alter the request line or split the request."""
    if not _TOKEN_RE.fullmatch(method):
        raise ValueError(f"invalid http method: {method!r}")


# Functions with cache
@lru_cache(maxsize=_LRU_CACHE_SIZE)
def get_url_parsed(url: str) -> ParseResult:
    """Get url parsed.

    With lru_cache for the sake of speed.

    Raises:
        ValueError: When the host of the url has a control character or whitespace.
    """
    urlparsed = urlparse(url)
    if urlparsed.hostname and _BAD_HOST_RE.search(urlparsed.hostname):
        raise ValueError(f"invalid url host {urlparsed.hostname!r}: contains a control character or whitespace")
    return urlparsed


def parse_headers_iterator(connection: Connection) -> AsyncIterator[bytes]:
    """Iterate over the raw header lines of a response read from the connection.

    Deprecated: aiosonic no longer uses it, and it will be removed in the next major release.
    """
    warnings.warn(
        "aiosonic.http_parser.parse_headers_iterator is deprecated and will be removed in the next major release",
        DeprecationWarning,
        stacklevel=2,
    )
    return _iter_header_lines(connection)


async def _iter_header_lines(connection: Connection) -> AsyncIterator[bytes]:
    while True:
        res_data = await connection.readline()
        if b":" not in res_data:
            break
        yield res_data


def headers_iterator(headers: HeadersType):
    iterator = headers if isinstance(headers, list) else headers.items()
    for key, data in iterator:
        yield key, data


def add_header(headers: HeadersType, key: str, value: str, replace=False):
    """Safe add header method."""
    validate_header(key, value)
    if isinstance(headers, list):
        if replace:
            included = [item for item in headers if item[0].lower() == key.lower()]
            if included:
                headers.remove(included[0])
        headers.append((key, value))
    else:
        headers[key] = value


def add_headers(headers: HeadersType, headers_to_add: HeadersType):
    """Safe add multiple headers."""
    for key, data in headers_iterator(headers_to_add):
        replace = key.lower() in REPLACEABLE_HEADERS
        add_header(headers, key, data, replace)


def setup_body_request(data: DataType, headers: HeadersType) -> ParsedBodyType:
    """Get body to be sent.

    A bytes-like body that is not ``bytes`` (``bytearray``, ``memoryview``) is copied, because the transport may
    keep a view of the data until it is sent, after the caller has reused the buffer.
    """

    if isinstance(data, (AsyncIterator, Iterator)):
        add_header(headers, "Transfer-Encoding", "chunked")
        return data
    else:
        body: BodyType = b""
        content_type = None

        if isinstance(data, (dict, tuple)):
            body = urlencode(data)
            content_type = "application/x-www-form-urlencoded"
        else:
            body = data
            content_type = "text/plain"

        if "content-type" not in headers:
            add_header(headers, "Content-Type", content_type)

        body = body.encode() if isinstance(body, str) else body
        if not isinstance(body, bytes):
            body = memoryview(body).tobytes()
        add_header(headers, "Content-Length", str(len(body)))
        return body
