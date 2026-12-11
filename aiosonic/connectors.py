"""Connector stuffs."""

from __future__ import annotations
from asyncio import sleep as asyncio_sleep
from asyncio import wait_for
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple, Union
from urllib.parse import ParseResult

from onecache import ExpirableCache

from aiosonic.exceptions import ConnectTimeout, HttpParsingError, TimeoutException
from aiosonic.http2 import Http2Config
from aiosonic.pools import BasePool, Http2MultiplexPool, PoolConfig, SmartPool
from aiosonic.resolver import DefaultResolver
from aiosonic.timeout import Timeouts

if TYPE_CHECKING:
    from aiosonic.connection import Connection


class TCPConnector:
    """TCPConnector.

    Holds the main logic for making connections to destination hosts.

    Parameters:
        pool_configs (Optional[Dict[str, PoolConfig]]):
            Map of host domains to pool configurations. Keys are host domains
            (e.g., "https://example.com" or "example.com") and values are PoolConfig
            instances. A special key ":default" is used for hosts without a specific configuration.
        timeouts (Optional[Timeouts]):
            Global timeouts for connections. Defaults to a Timeouts instance with default args.
        connection_cls:
            Connection class to be used. Defaults to Connection.
        pool_cls:
            Pool class to be used. Defaults to SmartPool, or Http2MultiplexPool when http2=True.
        resolver:
            DNS resolver to be used. Defaults to DefaultResolver.
        ttl_dns_cache (int):
            TTL in milliseconds for DNS cache. Defaults to 10000 (10 seconds).
        use_dns_cache (bool):
            Flag to indicate usage of DNS cache. Defaults to True.
        http2 (bool):
            When True and pool_cls is not explicitly provided, defaults pool_cls to
            Http2MultiplexPool. Defaults to False.
        http2_config (Optional[Http2Config]):
            HTTP/2 protocol tuning (flow-control window, max concurrent streams),
            shared by every pool this connector manages. Defaults to Http2Config().
        uds (Optional[str]):
            Path of a Unix domain socket to connect to instead of the host and port of each url, which are
            still used for the ``Host`` header. Not available on Windows and not combinable with proxies.
    """

    def __init__(
        self,
        pool_configs: Optional[Dict[str, Union[PoolConfig, Dict[str, Any]]]] = None,
        timeouts: Optional[Timeouts] = None,
        connection_cls=None,
        pool_cls=None,
        resolver=None,
        ttl_dns_cache=10000,
        use_dns_cache=True,
        http2: bool = False,
        http2_config: Optional[Http2Config] = None,
        uds: Optional[str] = None,
    ):
        from aiosonic.connection import Connection  # avoid circular dependency

        self.uds = uds
        self.connection_cls = connection_cls or Connection
        self.pool_cls = pool_cls or (Http2MultiplexPool if http2 else SmartPool)
        self.timeouts = timeouts or Timeouts()
        self.http2_config = http2_config or Http2Config()

        if pool_configs is None:
            pool_configs = {}

        if ":default" not in pool_configs:
            pool_configs[":default"] = PoolConfig()

        self.pool_configs = _check_pool_configs(pool_configs)

        # Pre-create pools based on provided pool_configs keys.
        # Keys are expected to be in the form "<scheme>://<host>" or ":default".
        self.pools: Dict[str, BasePool] = {}
        for key, config in self.pool_configs.items():
            self.pools[key] = self.pool_cls(config, self.connection_cls, self.timeouts, self.http2_config)

        self.resolver = resolver or DefaultResolver()
        self.use_dns_cache = use_dns_cache
        self.cache: Optional[ExpirableCache] = ExpirableCache(512, ttl_dns_cache) if use_dns_cache else None

    async def acquire(
        self,
        urlparsed: ParseResult,
        verify,
        ssl,
        timeouts,
        http2,
        proxy_target: Optional[Tuple[str, str, int]] = None,
    ) -> Connection:
        """Acquire a connection from the appropriate pool."""
        if not urlparsed.hostname:
            raise HttpParsingError("missing hostname")

        host_key = f"{urlparsed.scheme}://{urlparsed.hostname}"

        # Use host-specific pool if available; otherwise, fall back to the default pool.
        if host_key in self.pools:
            pool = self.pools[host_key]
        else:
            pool = self.pools[":default"]

        conn = await pool.acquire(urlparsed)
        if conn.proxy_connected and conn.proxy_target != proxy_target:
            conn.close()
        return await self.after_acquire(urlparsed, conn, verify, ssl, timeouts, http2)

    async def after_acquire(self, urlparsed, conn, verify, ssl, timeouts, http2):
        """Process connection after acquisition."""
        try:
            if (timeouts.sock_connect is None or timeouts.sock_connect > 0) and conn.reuse(urlparsed, verify):
                conn.reused = True
                return conn
            if self.uds:
                dns_info = {"hostname": urlparsed.hostname, "uds": self.uds, "flags": 0}
            else:
                dns_info = await self.__resolve_dns(urlparsed.hostname, urlparsed.port)
            await wait_for(
                conn.connect(urlparsed, dns_info, verify, ssl, http2),
                timeout=timeouts.sock_connect,
            )
        except TimeoutException:
            self.release(conn)
            raise ConnectTimeout()
        except BaseException as ex:
            self.release(conn)
            raise ex
        return conn

    def release(self, conn):
        """Release connection back to its pool."""
        conn.release()

    async def wait_free_pool(self):
        """Wait until all pools are free."""
        while True:
            if all(pool.is_all_free() for pool in self.pools.values()):
                return True
            await asyncio_sleep(0.02)  # pragma: no cover

    async def cleanup(self):
        """Cleanup connector connections."""
        for pool in self.pools.values():
            await pool.cleanup()

        if self.resolver is not None:
            await self.resolver.close()

    async def __resolve_dns(self, host: str, port: int):
        key = f"{host}-{port}"
        dns_data = self.cache.get(key) if self.cache is not None else None
        if not dns_data:
            dns_data = await self.resolver.resolve(host, port)
            if self.cache is not None:
                self.cache.set(key, dns_data)
        assert isinstance(dns_data, list)
        if not dns_data:
            raise OSError("DNS lookup returned no addresses")
        if len(dns_data) == 1:
            return dns_data[0]
        return {**dns_data[0], "addresses": dns_data}


def _check_pool_configs(configs) -> Dict[str, PoolConfig]:
    result = {}  # temporary variable to store results
    for key, val in configs.items():
        if isinstance(val, PoolConfig):
            result[key] = val
        else:
            result[key] = PoolConfig(**val)
    return result
