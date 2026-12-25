import warnings
from dataclasses import dataclass
from enum import Enum
from typing import Any, NamedTuple

import redis
from redis import Redis
from redis.connection import Connection, SSLConnection, UnixDomainSocketConnection
from redis.sentinel import Sentinel, SentinelConnectionPool


class ConnectionType(Enum):
    TCP = 'tcp'
    UNIX = 'unix'
    SENTINEL = 'sentinel'
    UNKNOWN = 'unknown'
    FAILED_QUEUE = 'failed_queue'


class TCPAddress(NamedTuple):
    host: str
    port: int


class SentinelAddress(NamedTuple):
    endpoints: tuple[TCPAddress, ...]
    service_name: str


ConnectionAddress = TCPAddress | SentinelAddress | str | int


@dataclass(frozen=True)
class ConnectionIdentity:
    connection_type: ConnectionType
    address: ConnectionAddress
    db: int | None


@dataclass
class ConnectionGroup:
    identity: ConnectionIdentity
    names: list[str]
    _connection: Redis | Exception

    @property
    def connection(self) -> Redis:
        """Return the Redis client or raise its original initialization error."""
        if isinstance(self._connection, Exception):
            raise self._connection
        return self._connection


def get_redis_connection(config: dict[str, Any], use_strict_redis: bool = False) -> Redis:
    """
    Returns a redis connection from a connection config
    """
    redis_cls = redis.StrictRedis if use_strict_redis else redis.Redis

    client_kwargs: dict[str, Any] = config.get('REDIS_CLIENT_KWARGS', {})

    if 'URL' in config:
        url_kwargs: dict[str, Any] = {'db': config.get('DB')}
        if config.get('SSL') or config['URL'].startswith('rediss://'):
            url_kwargs['ssl_cert_reqs'] = config.get('SSL_CERT_REQS', 'required')
        return redis_cls.from_url(config['URL'], **{**url_kwargs, **client_kwargs})

    if 'USE_REDIS_CACHE' in config.keys():
        from django.core.cache import caches
        from django.core.cache.backends.redis import RedisCache

        cache = caches[config['USE_REDIS_CACHE']]
        # Check for Django's native backend first, django-redis raises NotImplementedError for it
        if isinstance(cache, RedisCache):
            # RQ writes to Redis, so ask for the primary when the cache also has replicas
            return cache._cache.get_client(write=True)

        try:
            # Assume that we're using django-redis
            from django_redis import get_redis_connection as get_redis

            return get_redis(config['USE_REDIS_CACHE'])
        except ImportError:
            pass

        # We're using django-redis-cache
        try:
            return cache._client  # type: ignore[attr-defined]
        except AttributeError:
            # For django-redis-cache > 0.13.1
            return cache.get_master_client()  # type: ignore[attr-defined]

    if 'UNIX_SOCKET_PATH' in config:
        return redis_cls(**{'unix_socket_path': config['UNIX_SOCKET_PATH'], 'db': config['DB'], **client_kwargs})

    if 'SENTINELS' in config:
        connection_kwargs: dict[str, Any] = {
            'db': config.get('DB'),
            'password': config.get('PASSWORD'),
            'username': config.get('USERNAME'),
            'socket_timeout': config.get('SOCKET_TIMEOUT'),
        }
        connection_kwargs.update(config.get('CONNECTION_KWARGS', {}))
        sentinel_kwargs = config.get('SENTINEL_KWARGS', {})
        sentinel = Sentinel(config['SENTINELS'], sentinel_kwargs=sentinel_kwargs, **connection_kwargs)
        return sentinel.master_for(
            service_name=config['MASTER_NAME'],
            redis_class=redis_cls,
        )

    tcp_kwargs: dict[str, Any] = {
        'host': config['HOST'],
        'port': config['PORT'],
        'db': config.get('DB', 0),
        'username': config.get('USERNAME', None),
        'password': config.get('PASSWORD'),
        'ssl': config.get('SSL', False),
        'ssl_cert_reqs': config.get('SSL_CERT_REQS', 'required'),
    }
    # REDIS_CLIENT_KWARGS may override the keys above (e.g. ``ssl_cert_reqs``)
    return redis_cls(**{**tcp_kwargs, **client_kwargs})


def get_connection(
    name: str = 'default',
    use_strict_redis: bool = False,
) -> Redis:
    """
    Returns a Redis connection to use based on parameters in settings.RQ_QUEUES
    """
    from .settings import QUEUES

    return get_redis_connection(QUEUES[name], use_strict_redis)


def get_connection_identity(connection: Redis) -> ConnectionIdentity:
    """Identify a configured Redis database or fall back to the client pool's identity."""
    pool = connection.connection_pool
    kwargs = pool.connection_kwargs
    connection_class = getattr(pool, 'connection_class', None)
    fallback = ConnectionIdentity(ConnectionType.UNKNOWN, id(pool), None)
    try:
        db = int(kwargs.get('db') or 0)
        if isinstance(pool, SentinelConnectionPool):
            endpoints = set()
            for sentinel in pool.sentinel_manager.sentinels:
                options = sentinel.connection_pool.connection_kwargs
                endpoints.add(TCPAddress(options['host'], int(options['port'])))
            if endpoints:
                address = SentinelAddress(tuple(sorted(endpoints)), pool.service_name)
                return ConnectionIdentity(ConnectionType.SENTINEL, address, db)
        elif connection_class is UnixDomainSocketConnection and kwargs.get('path'):
            return ConnectionIdentity(ConnectionType.UNIX, kwargs['path'], db)
        elif connection_class in (Connection, SSLConnection):
            host = kwargs.get('host')
            if host is None:
                host = 'localhost'
            port = int(kwargs.get('port', 6379))
            return ConnectionIdentity(ConnectionType.TCP, TCPAddress(host, port), db)
    except (KeyError, TypeError, ValueError):
        # Incomplete metadata can identify the wrong target, especially for Sentinel.
        return fallback
    return fallback


def get_connection_groups() -> list[ConnectionGroup]:
    """Group queue names by Redis database, ordered by each group's first queue name."""
    from .settings import get_queues_list

    group_by_identity: dict[ConnectionIdentity, ConnectionGroup] = {}
    for config in get_queues_list():
        name = config['name']
        try:
            connection = get_redis_connection(config['connection_config'])
        except Exception as error:
            # Keep the index reserved when a client cannot be constructed.
            identity = ConnectionIdentity(ConnectionType.FAILED_QUEUE, name, None)
            group_by_identity[identity] = ConnectionGroup(identity, [name], error)
            continue
        identity = get_connection_identity(connection)
        group = group_by_identity.setdefault(identity, ConnectionGroup(identity, [], connection))
        group.names.append(name)
    return list(group_by_identity.values())


def get_connection_label(identity: ConnectionIdentity) -> str:
    address = identity.address
    if isinstance(address, TCPAddress):
        return f'{address.host}:{address.port}/{identity.db}'
    if isinstance(address, SentinelAddress):
        hosts = ', '.join(f'{host}:{port}' for host, port in address.endpoints)
        return f'{address.service_name}/{identity.db} ({hosts})'
    if identity.connection_type is ConnectionType.UNIX:
        return f'{address}/{identity.db}'
    return '—'


def filter_connection_params(queue_params: dict[str, Any]) -> dict[str, Any]:
    """
    Filters the queue params to keep only the connection related params.
    """
    CONNECTION_PARAMS = (
        'URL',
        'DB',
        'USE_REDIS_CACHE',
        'UNIX_SOCKET_PATH',
        'HOST',
        'PORT',
        'PASSWORD',
        'SENTINELS',
        'MASTER_NAME',
        'SOCKET_TIMEOUT',
        'SSL',
        'CONNECTION_KWARGS',
        'SSL_CERT_REQS',
    )

    # return {p:v for p,v in queue_params.items() if p in CONNECTION_PARAMS}
    # Dict comprehension compatible with python 2.6
    return dict((p, v) for (p, v) in queue_params.items() if p in CONNECTION_PARAMS)


def get_unique_connection_configs(config: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Return distinct connection configurations, ordered by queue name.

    Deprecated. Cron indexes follow the order returned by get_connection_groups().
    """
    warnings.warn(
        'get_unique_connection_configs() is deprecated. Use get_connection_groups() for cron connection indexes.',
        DeprecationWarning,
        stacklevel=2,
    )
    if config is None:
        from .settings import QUEUES

        config = QUEUES

    connection_configs = []
    # Sort queue names to ensure deterministic ordering
    for key in sorted(config.keys()):
        value = filter_connection_params(config[key])
        if value not in connection_configs:
            connection_configs.append(value)
    return connection_configs


def get_connection_group(index: int) -> ConnectionGroup:
    """Return the group at `index` in `get_connection_groups()`.

    Raises:
        IndexError: if there is no group at `index`. Negative indexes are rejected rather than
            counted from the end, since the index comes from dashboard URLs.
    """
    groups = get_connection_groups()
    if not 0 <= index < len(groups):
        raise IndexError(f'No connection at index {index}')
    return groups[index]
