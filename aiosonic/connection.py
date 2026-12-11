"""Connection stuffs."""

from __future__ import annotations
import asyncio
import socket
import ssl
import time
from asyncio import StreamReader, StreamWriter, open_connection
from ssl import SSLContext
from typing import Dict, NoReturn, Optional, Tuple
from urllib.parse import ParseResult

import aiohappyeyeballs
import h2.config
import h2.connection
import h2.events

from aiosonic.exceptions import (
    ConnectionDisconnected,
    HttpParsingError,
    MissingReaderException,
    MissingWriterException,
)
from aiosonic.http2 import Http2Handler
from aiosonic.pools import BasePool
from aiosonic.tcp_helpers import keepalive_flags
from aiosonic.types import ParsedBodyType
from aiosonic.utils import connection_key, default_port


class Connection:
    """Connection class.

    This class represents a connection to a remote server, managing the communication
    through a socket. It is designed to handle both HTTP/1.1 and HTTP/2 protocols.

    Attributes:
        pool (BasePool): The connection pool that manages this connection.
            Can be a SmartPool (prioritizes connection reuse by hostname/port),
            CyclicQueuePool (simple FIFO queue of connections), or
            WsPool (for WebSocket connections).
        reader (Optional[StreamReader]): A StreamReader for reading data from the socket.
        writer (Optional[StreamWriter]): A StreamWriter for efficiently writing data
            to the socket.
        keep (bool): A flag indicating whether the connection should be kept alive.
        key (Optional[str]): A key identifying the connection based on the scheme, hostname and effective port.
        blocked (bool): A flag indicating whether the connection is currently blocked,
            meaning it is in use and should not be reinserted into the pool until all
            data has been read.
        temp_key (Optional[str]): A temporary key used during the connection setup process.
        requests_count (int): The count of requests made over the connection.
        reused (bool): Whether the last acquisition reused an open socket instead of opening a new one.
        h2conn (Optional[h2.connection.H2Connection]): An instance of the H2Connection
            class representing the HTTP/2 connection.
        h2handler (Optional[Http2Handler]): An instance of the Http2Handler class
            responsible for handling HTTP/2 requests.
    """

    def __init__(self, pool: BasePool) -> None:
        """Initialize a Connection instance.

        Args:
            pool (BasePool): The connection pool that manages this connection.
                Can be a SmartPool (prioritizes connection reuse by hostname/port),
                CyclicQueuePool (simple FIFO queue of connections), or
                WsPool (for WebSocket connections).
        """
        self.pool = pool
        self.reader: Optional[StreamReader] = None
        self.writer: Optional[StreamWriter] = None

        self.keep = False  # keep alive flag
        self.key = None
        self.blocked = False
        self.temp_key: Optional[str] = None
        self.requests_count = 0
        self.reused = False
        self.background_tasks = set()
        self._connect_lock = asyncio.Lock()

        self.h2conn: Optional[h2.connection.H2Connection] = None
        self.h2handler: Optional[Http2Handler] = None

        self._verify = True
        self.proxy_connected = False
        self.proxy_target: Optional[Tuple[str, str, int]] = None
        self.last_released_time = None

    @property
    def is_connected(self):
        return self.writer is not None

    def reuse(self, urlparsed: ParseResult, verify: bool) -> bool:
        """Reuse an open connection to the same destination within its request limit."""
        conn_key = self.key or self.temp_key
        if (
            conn_key
            and conn_key == connection_key(urlparsed)
            and self.writer is not None
            and not self.writer.is_closing()
            and self.__max_cons_made()
        ):
            self._verify = verify
            return True
        return False

    async def connect(
        self,
        urlparsed: ParseResult,
        dns_info: dict,
        verify: bool,
        ssl_context: SSLContext,
        http2: bool = False,
    ) -> None:
        """Connect to a remote server with timeout.

        Args:
            urlparsed (ParseResult): The parsed URL containing hostname, port, and scheme.
            dns_info (dict): DNS information for the connection.
            verify (bool): Whether to verify SSL certificates.
            ssl_context (SSLContext): The SSL context to use for secure connections.
            http2 (bool, optional): Whether to use HTTP/2 protocol. Defaults to False.
        """
        async with self._connect_lock:
            self._verify = verify
            await self._connect(urlparsed, verify, ssl_context, dns_info, http2)

    def write(self, data: bytes):
        """Write data to the socket.

        Args:
            data (bytes): The data to write to the socket.

        Raises:
            MissingWriterException: If the writer is not set.
        """
        if not self.writer:
            raise MissingWriterException("writer not set.")
        try:
            self.writer.write(data)
        except OSError as exc:
            self._raise_connection_disconnected(exc)

    def _raise_connection_disconnected(self, exc: BaseException) -> NoReturn:
        self.keep = False
        self.close()
        raise ConnectionDisconnected() from exc

    async def readline(self):
        """Read data from the socket until a line break is encountered.

        Returns:
            bytes: The data read from the socket.

        Raises:
            MissingReaderException: If the reader is not set.
        """
        if not self.reader:
            raise MissingReaderException("reader not set.")
        try:
            return await self.reader.readline()
        except (BrokenPipeError, ConnectionResetError) as exc:
            self._raise_connection_disconnected(exc)

    async def readexactly(self, size: int):
        """Read exactly the specified number of bytes from the socket.

        Args:
            size (int): The number of bytes to read.

        Returns:
            bytes: The data read from the socket.

        Raises:
            MissingReaderException: If the reader is not set.
        """
        if not self.reader:
            raise MissingReaderException("reader not set.")
        try:
            return await self.reader.readexactly(size)
        except (BrokenPipeError, ConnectionResetError) as exc:
            self._raise_connection_disconnected(exc)

    async def read(self, size: int = -1):
        """Read up to the specified number of bytes from the socket.

        Args:
            size (int, optional): The maximum number of bytes to read. If -1, read until EOF.
                Defaults to -1.

        Returns:
            bytes: The data read from the socket.

        Raises:
            MissingReaderException: If the reader is not set.
        """
        if not self.reader:
            raise MissingReaderException("reader not set.")
        try:
            return await self.reader.read(size)
        except (BrokenPipeError, ConnectionResetError) as exc:
            self._raise_connection_disconnected(exc)

    async def readuntil(self, separator: bytes = b"\n"):
        """Read data from the socket until the specified separator is encountered.

        Args:
            separator (bytes, optional): The separator to read until. Defaults to b"\\n".

        Returns:
            bytes: The data read from the socket.

        Raises:
            MissingReaderException: If the reader is not set.
        """
        if not self.reader:
            raise MissingReaderException("reader not set.")
        try:
            return await self.reader.readuntil(separator)
        except (BrokenPipeError, ConnectionResetError) as exc:
            self._raise_connection_disconnected(exc)

    async def _connect(
        self,
        urlparsed: ParseResult,
        verify: bool,
        ssl_context: SSLContext,
        dns_info,
        http2: bool,
    ) -> None:
        """Establish a connection and get reader and writer.

        Args:
            urlparsed (ParseResult): The parsed URL containing hostname, port, and scheme.
            verify (bool): Whether to verify SSL certificates.
            ssl_context (SSLContext): The SSL context to use for secure connections.
            dns_info: DNS information for the connection.
            http2 (bool): Whether to use HTTP/2 protocol.

        Raises:
            HttpParsingError: If the hostname is missing.
        """
        if not urlparsed.hostname:
            raise HttpParsingError("missing hostname")

        key = connection_key(urlparsed)

        dns_info_copy = dns_info.copy()
        addresses = dns_info_copy.pop("addresses", None)
        uds = dns_info_copy.pop("uds", None)
        dns_info_copy["server_hostname"] = dns_info_copy.pop("hostname")
        dns_info_copy["flags"] = dns_info_copy["flags"] | keepalive_flags()

        self.reused = self.reuse(urlparsed, verify)
        if not self.reused:
            self.close()

            if urlparsed.scheme in ("https", "wss"):
                ssl_context = ssl_context or get_default_ssl_context(verify, http2)
                if http2 and ssl_context:
                    try:
                        ssl_context.set_alpn_protocols(["h2", "http/1.1"])
                    except Exception:
                        pass
            else:
                del dns_info_copy["server_hostname"]
            if uds:
                self.reader, self.writer = await asyncio.open_unix_connection(
                    uds, ssl=ssl_context, server_hostname=dns_info_copy.get("server_hostname")
                )
            elif addresses:
                port = default_port(urlparsed)
                addr_infos = [_tcp_addr_info(record, port) for record in addresses]
                addr_infos.sort(key=lambda info: info[0] != socket.AF_INET6)
                sock = await aiohappyeyeballs.start_connection(addr_infos, happy_eyeballs_delay=0.25, interleave=1)
                try:
                    self.reader, self.writer = await open_connection(
                        sock=sock, ssl=ssl_context, server_hostname=dns_info_copy.get("server_hostname")
                    )
                except BaseException:
                    sock.close()
                    raise
            else:
                dns_info_copy["port"] = default_port(urlparsed)
                self.reader, self.writer = await open_connection(**dns_info_copy, ssl=ssl_context)

            self.temp_key = key
            await self._connection_made()

    async def _connection_made(self) -> None:
        tls_conn = self.writer.get_extra_info("ssl_object")
        if not tls_conn:
            return

        # Always prefer the result from ALPN to that from NPN.
        negotiated_protocol = tls_conn.selected_alpn_protocol()
        if negotiated_protocol is None:
            negotiated_protocol = tls_conn.selected_npn_protocol()

        if negotiated_protocol == "h2":  # pragma: no cover
            config = h2.config.H2Configuration()
            self.h2conn = h2.connection.H2Connection(config=config)
            self.h2handler = Http2Handler(self, self.pool.http2_config)

    def keep_alive(self) -> None:
        """Check if keep alive."""
        self.keep = True

    def block_until_read_chunks(self):
        """Check if keep alive."""
        self.blocked = True

    def release(self) -> None:
        """Release connection."""
        self.requests_count += 1
        # ensure unblock conn object after read
        self.blocked = False
        if not self.keep:
            self.close()
        self.last_released_time = time.monotonic()  # Track timestamp
        self.pool.release(self)

    def ensure_released(self, response_read=True):
        """Ensure the connection is released."""
        if self.blocked:
            self.release()

        # ensure no incomplete response, so closing socket if not read
        # the response to force a new connection.
        if not response_read:
            self.close()

    def close(self) -> None:
        """Close connection if opened."""
        if self.reader:
            try:
                self.writer._transport.abort()
            except Exception:
                pass

            self.reader, self.writer = None, None
        if self.h2handler:
            self.h2handler.cleanup()
            self.h2handler = None
        self.h2conn = None
        self.proxy_connected = False
        self.proxy_target = None

    async def upgrade(self, ssl_context: SSLContext = None, server_hostname: Optional[str] = None):
        """Upgrade the connection to use TLS.

        Args:
            ssl_context (SSLContext, optional): The SSL context to use for the upgrade.
                                              If None, a default context will be created. Defaults to None.
            server_hostname (Optional[str]): Hostname used for TLS SNI and certificate verification.

        Raises:
            MissingWriterException: If the writer is not set.
        """
        ssl_context = ssl_context or get_default_ssl_context(self._verify)
        if not self.writer:
            raise MissingWriterException()
        await self.writer.start_tls(ssl_context, server_hostname=server_hostname)

    async def http2_request(self, headers: Dict[str, str], body: Optional[ParsedBodyType]):
        """Send an HTTP/2 request.

        Args:
            headers (Dict[str, str]): The HTTP headers for the request.
            body (Optional[ParsedBodyType]): The request body, if any.

        Returns:
            The response from the HTTP/2 handler, if available.
        """
        if self.h2handler:  # pragma: no cover
            return await self.h2handler.request(headers, body)

    def __max_cons_made(self):
        if self.pool.conf.max_conn_requests is None:
            return True
        return self.requests_count <= self.pool.conf.max_conn_requests

    async def __aenter__(self):
        """Get connection from pool."""
        return self

    async def __aexit__(self, exc_type: None, exc: None, tb: None) -> None:
        """Release connection."""
        if exc_type is not None:
            self.keep = False
        if self.keep:
            self.key = self.temp_key
        else:
            self.key = None
            self.h2conn = None
            if self.h2handler:  # pragma: no cover
                self.h2handler.cleanup()
            self.h2handler = None

        if not self.blocked:
            self.release()


def _tcp_addr_info(record: dict, port: int) -> aiohappyeyeballs.AddrInfoType:
    family, host = record["family"], record["host"]
    if family == socket.AF_INET6:
        address, _, zone = host.partition("%")
        scope = int(zone) if zone.isdigit() else socket.if_nametoindex(zone) if zone else 0
        sockaddr = (address, port, 0, scope)
    else:
        sockaddr = (host, port)
    return family, socket.SOCK_STREAM, record["proto"], "", sockaddr


def get_default_ssl_context(verify=True, http2=False):
    """Get a default SSL context for HTTP connections.

    Args:
        verify (bool, optional): Whether to verify SSL certificates. Defaults to True.
        http2 (bool, optional): Whether to configure the context for HTTP/2. Defaults to False.

    Returns:
        SSLContext: The configured SSL context.
    """
    if http2:  # pragma: no cover
        ssl_context = _get_http2_ssl_context()
    else:
        ssl_context = ssl.create_default_context(
            ssl.Purpose.SERVER_AUTH,
        )

    if not verify:
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
    return ssl_context


def _get_http2_ssl_context():
    """
    This function creates an SSLContext object that is suitably configured for
    HTTP/2. If you're working with Python TLS directly, you'll want to do the
    exact same setup as this function does.
    """
    # Get the basic context from the standard library.
    ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)

    # RFC 7540 Section 9.2: Implementations of HTTP/2 MUST use TLS version 1.2
    # or higher. Disable TLS 1.1 and lower.
    ctx.options |= ssl.OP_NO_SSLv2 | ssl.OP_NO_SSLv3 | ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1

    # RFC 7540 Section 9.2.1: A deployment of HTTP/2 over TLS 1.2 MUST disable
    # compression.
    ctx.options |= ssl.OP_NO_COMPRESSION

    # RFC 7540 Section 9.2.2: "deployments of HTTP/2 that use TLS 1.2 MUST
    # support TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256". In practice, the
    # blocklist defined in this section allows only the AES GCM and ChaCha20
    # cipher suites with ephemeral key negotiation.
    ctx.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20:DHE+AESGCM:DHE+CHACHA20")

    # We want to negotiate using NPN and ALPN. ALPN is mandatory, but NPN may
    # be absent, so allow that. This setup allows for negotiation of HTTP/1.1.
    ctx.set_alpn_protocols(["h2", "http/1.1"])

    try:
        if hasattr(ctx, "_set_npn_protocols"):
            ctx.set_npn_protocols(["h2", "http/1.1"])
    except NotImplementedError:
        pass

    return ctx
