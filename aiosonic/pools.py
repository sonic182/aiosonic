"""Pools module."""

from __future__ import annotations
import time
from abc import ABC, abstractmethod
from collections import deque
from asyncio import Queue, Semaphore, wait_for
from dataclasses import dataclass, field
from typing import Optional, Set
from urllib.parse import ParseResult
from weakref import WeakSet

from aiosonic.exceptions import ConnectionPoolAcquireTimeout, TimeoutException
from aiosonic.http2 import Http2Config, Http2Handler
from aiosonic.timeout import Timeouts
from aiosonic.utils import connection_key


@dataclass(frozen=True, eq=True)
class PoolConfig:
    """Configuration options for database connection pools.

    Controls how connections are created, maintained, and recycled.

    This class is immutable and hashable, allowing it to be used as a dictionary key.
    """

    size: int = field(
        default=30,
        metadata={"description": "Maximum number of connections to keep in the pool"},
    )
    max_conn_requests: Optional[int] = field(
        default=1000,
        metadata={"description": "Maximum requests per connection before recycling (None = no limit)"},
    )
    max_conn_idle_ms: int = field(
        default=60000,  # 1min
        metadata={"description": "Max idle time in ms before closing connection (None = no limit)"},
    )

    def __hash__(self):
        """Make PoolConfig hashable for use as dictionary keys.

        Returns:
            int: Hash value based on the configuration values
        """
        return hash((self.size, self.max_conn_requests, self.max_conn_idle_ms))


class BasePool(ABC):
    """Abstract base class for connection pools."""

    def __init__(
        self,
        conf: PoolConfig,
        connection_cls,
        timeouts: Optional[Timeouts] = None,
        http2_config: Optional[Http2Config] = None,
    ):
        """Initialize pool with common attributes."""
        self.conf = conf
        self.timeouts = timeouts or Timeouts()
        self.http2_config = http2_config or Http2Config()
        self._connections = WeakSet()
        self._close_on_release = set()
        self.detached_handlers: Set[Http2Handler] = set()
        self._init_pool(connection_cls)

    def _new_connection(self, connection_cls):
        conn = connection_cls(self)
        self._connections.add(conn)
        return conn

    def _close_detached_handlers(self) -> None:
        for handler in list(self.detached_handlers):
            handler.close()

    def _close_connections(self, idle) -> None:
        self._close_detached_handlers()
        for conn in list(self._connections):
            if conn in idle:
                conn.close()
            else:
                self._close_on_release.add(conn)

    def _close_if_marked(self, conn) -> None:
        if conn in self._close_on_release:
            self._close_on_release.discard(conn)
            conn.close()

    @abstractmethod
    def _init_pool(self, connection_cls):
        """Initialize the pool structure."""
        pass

    @abstractmethod
    async def acquire(self, urlparsed: Optional[ParseResult] = None):
        """Acquire a connection from the pool."""
        pass

    @abstractmethod
    def release(self, conn) -> None:
        """Release a connection back to the pool."""
        pass

    @abstractmethod
    def free_conns(self) -> int:
        """Return number of free connections."""
        pass

    @abstractmethod
    def is_all_free(self) -> bool:
        """Indicate if all connections in the pool are free."""
        pass

    @abstractmethod
    async def cleanup(self) -> None:
        """Close the connections of the pool."""
        pass

    @property
    def pool_size(self):
        return self.conf.size

    def _is_connection_idle(self, conn) -> bool:
        """Check if a connection has been idle too long.

        Returns:
            bool: True if the connection is idle and should be closed
        """
        if self.conf.max_conn_idle_ms is not None and conn.last_released_time is not None:
            idle_time_ms = (time.monotonic() - conn.last_released_time) * 1000
            if idle_time_ms > self.conf.max_conn_idle_ms:
                return True
        return False


class CyclicQueuePool(BasePool):
    """Cyclic queue pool of connections."""

    def _init_pool(self, connection_cls):
        self.pool = Queue(self.pool_size)
        for _ in range(self.pool_size):
            self.pool.put_nowait(self._new_connection(connection_cls))

    async def acquire(self, urlparsed: Optional[ParseResult] = None):
        """Acquire connection."""
        # Get connection from the pool
        if not self.timeouts.pool_acquire:
            conn = await self.pool.get()
        else:
            try:
                conn = await wait_for(self.pool.get(), self.timeouts.pool_acquire)
            except TimeoutException:
                raise ConnectionPoolAcquireTimeout()

        if self._is_connection_idle(conn):
            # Close idle connection, this will allow re-opening when using it.
            conn.close()

        return conn

    def release(self, conn):
        """Release connection."""
        if self._close_on_release:
            self._close_if_marked(conn)
        return self.pool.put_nowait(conn)

    def is_all_free(self):
        """Indicates if all pool is free."""
        return self.pool_size == self.pool.qsize()

    def free_conns(self) -> int:
        return self.pool.qsize()

    async def cleanup(self):
        """Close the idle connections now and the ones in use when they are released, without waiting for them."""
        idle = []
        while not self.pool.empty():
            idle.append(self.pool.get_nowait())
        for conn in idle:
            self.pool.put_nowait(conn)
        self._close_connections(set(idle))


class SmartPool(BasePool):
    """Pool which priorizes the reusage of connections."""

    def _init_pool(self, connection_cls):
        self.pool = {None: deque(self._new_connection(connection_cls) for _ in range(self.pool_size))}
        self._free_count = self.pool_size
        self.sem = Semaphore(self.pool_size)

    async def acquire(self, urlparsed: Optional[ParseResult] = None):
        """Acquire connection."""
        if not self.timeouts.pool_acquire:
            await self.sem.acquire()
        else:
            try:
                await wait_for(self.sem.acquire(), self.timeouts.pool_acquire)
            except TimeoutException:
                raise ConnectionPoolAcquireTimeout()

        key = connection_key(urlparsed) if urlparsed else None
        bucket = self.pool.get(key)
        if not bucket:
            key = None
            bucket = self.pool.get(key)
        if bucket:
            conn = bucket.pop()
            if not bucket:
                del self.pool[key]
        elif self.pool:
            key, bucket = self.pool.popitem()
            conn = bucket.pop()
            if bucket:
                self.pool[key] = bucket
        else:
            return None
        self._free_count -= 1

        if conn is not None and self._is_connection_idle(conn):
            conn.close()
            conn = self._new_connection(conn.__class__)

        return conn

    def release(self, conn) -> None:
        """Release connection."""
        if self._close_on_release:
            self._close_if_marked(conn)
        bucket = self.pool.get(conn.key)
        if bucket is None:
            bucket = self.pool[conn.key] = deque()
        bucket.append(conn)
        self._free_count += 1
        self.sem.release()

    def free_conns(self) -> int:
        return self._free_count

    def is_all_free(self):
        """Indicates if all pool is free."""
        return self.pool_size == self.sem._value

    async def cleanup(self) -> None:
        """Close the idle connections now and the ones in use when they are released, without waiting for them."""
        self._close_connections({conn for bucket in self.pool.values() for conn in bucket})


class WsPool(BasePool):
    """WebSocket connection factory masquerading as a pool.

    This is not a real connection pool - it simply creates new WebSocket connections
    on demand without any pooling functionality. This design choice exists because
    WebSocket connections are long-lived and typically managed by the application
    logic rather than a connection pool.

    The pool interface methods are implemented as no-ops or with dummy values:
    - acquire(): Creates and returns a new WebSocket connection
    - release(): Does nothing since connections aren't pooled
    - free_conns(): Always returns 100 (dummy value)
    - is_all_free(): Always returns True
    - cleanup(): Does nothing

    Note:
        Users are responsible for managing the lifecycle (including cleanup) of
        WebSocket connections obtained from this factory.
    """

    def _init_pool(self, connection_cls):
        self.conn_cls = connection_cls

    async def acquire(self, urlparsed: Optional[ParseResult] = None):
        """Acquire connection."""
        return self.conn_cls(self)

    def release(self, conn) -> None:
        """Release connection."""
        pass

    def free_conns(self) -> int:
        return 100

    def is_all_free(self):
        """Indicates if all pool is free."""
        return True

    async def cleanup(self) -> None:
        """Get all conn and close them, this method let this pool unusable."""
        pass


class Http2MultiplexPool(BasePool):
    """Host-aware shared connection factory for HTTP/2 multiplexing.

    Keeps one shared connection per target host and returns that same
    connection for concurrent acquire calls. This allows HTTP/2 multiplexing
    while remaining safe for workloads that target multiple hosts.
    """

    def _init_pool(self, connection_cls):
        self.conn_cls = connection_cls
        self.connections = {}

    def _host_key(self, urlparsed: Optional[ParseResult]) -> str:
        if not urlparsed or not urlparsed.hostname:
            return ":default"
        return connection_key(urlparsed)

    async def acquire(self, urlparsed: Optional[ParseResult] = None):
        """Acquire a shared connection for the target host."""
        key = self._host_key(urlparsed)
        conn = self.connections.get(key)
        if conn is None:
            conn = self.conn_cls(self)
            self.connections[key] = conn
        return conn

    def release(self, conn) -> None:
        """Release shared connection."""
        return None

    def free_conns(self) -> int:
        return len(self.connections)

    def is_all_free(self):
        """Indicates if all pool is free."""
        return True

    async def cleanup(self) -> None:
        """Close all shared host connections."""
        self._close_detached_handlers()
        for conn in self.connections.values():
            conn.close()
        self.connections.clear()
