import warnings
from collections.abc import Callable
from functools import partial
from typing import Any, cast

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction
from redis import Redis
from rq.job import Job
from rq.queue import Queue
from rq.utils import import_attribute

from . import thread_queue
from .connection_utils import get_connection, get_connection_group, get_connection_identity
from .jobs import get_job_class

VALID_COMMIT_MODES = ('auto', 'request_finished', 'on_db_commit')


def get_commit_mode() -> str:
    """
    Returns the configured commit mode.

    COMMIT_MODE is preferred and supports:
    - "on_db_commit" (default): enqueue when the database transaction commits
    - "auto": enqueue immediately
    - "request_finished": enqueue when the request finishes (legacy behavior)

    If COMMIT_MODE isn't set, fall back to AUTOCOMMIT for backwards
    compatibility (True -> "auto", False -> "request_finished").
    """
    RQ = getattr(settings, 'RQ', {})
    commit_mode = RQ.get('COMMIT_MODE')

    if not commit_mode:
        if 'AUTOCOMMIT' in RQ:
            warnings.warn('"AUTOCOMMIT" is deprecated; use "COMMIT_MODE" instead.', DeprecationWarning)
            return 'auto' if RQ.get('AUTOCOMMIT') else 'request_finished'
        return 'on_db_commit'

    if commit_mode in VALID_COMMIT_MODES:
        return commit_mode
    else:
        raise ImproperlyConfigured(f'"COMMIT_MODE" must be one of {VALID_COMMIT_MODES}.')


def get_queue_class(
    config: dict[str, Any] | None = None,
    queue_class: str | type[Queue] | None = None,
) -> type[Queue]:
    """
    Return queue class from config or from RQ settings, otherwise return DjangoRQ.
    If ``queue_class`` is provided, it takes priority.

    The full priority list for queue class sources:
    1. ``queue_class`` argument
    2. ``QUEUE_CLASS`` in ``config`` argument
    3. ``QUEUE_CLASS`` in base settings (``RQ``)
    """
    RQ = getattr(settings, 'RQ', {})
    if queue_class is None:
        queue_class = RQ.get('QUEUE_CLASS', DjangoRQ)
        if config:
            queue_class = config.get('QUEUE_CLASS', queue_class)

    if isinstance(queue_class, str):
        queue_class = cast(type[Queue], import_attribute(queue_class))
    return queue_class


class DjangoRQ(Queue):
    """
    A subclass of RQ's QUEUE that allows jobs to be stored temporarily to be
    enqueued later at the end of Django's request/response cycle.
    """

    def __init__(self, *args, **kwargs):
        autocommit = kwargs.pop('autocommit', None)
        commit_mode = kwargs.pop('commit_mode', None)

        if commit_mode:
            if commit_mode not in VALID_COMMIT_MODES:
                raise ImproperlyConfigured(f'commit_mode must be one of {VALID_COMMIT_MODES}.')
        elif autocommit is not None:
            warnings.warn('The "autocommit" argument is deprecated; use "commit_mode" instead.', DeprecationWarning)
            commit_mode = 'auto' if autocommit else 'request_finished'
        else:
            commit_mode = get_commit_mode()

        self._commit_mode = commit_mode

        super().__init__(*args, **kwargs)

    def enqueue_now(self, django_rq_method: str, *args: Any, **kwargs: Any) -> Job:
        """
        Run RQ's own ``enqueue_job`` or ``enqueue_at`` right away, bypassing the
        commit mode. Used to flush deferred calls (see ``thread_queue``).
        """
        return getattr(super(), django_rq_method)(*args, **kwargs)

    def _enqueue_or_defer(self, django_rq_method: str, *args: Any, **kwargs: Any) -> Job | None:
        """
        Run the named RQ method now, or defer it according to this queue's commit mode.

        A caller-supplied ``pipeline`` is never deferred: the caller decides when
        it executes, and commands appended from a commit hook would land after
        ``pipeline.execute()`` has already run.
        """
        if self._commit_mode == 'auto' or kwargs.get('pipeline') is not None:
            return self.enqueue_now(django_rq_method, *args, **kwargs)
        if self._commit_mode == 'on_db_commit':
            if connection.in_atomic_block:
                transaction.on_commit(partial(self.enqueue_now, django_rq_method, *args, **kwargs))
                return None
            return self.enqueue_now(django_rq_method, *args, **kwargs)
        thread_queue.add(self, django_rq_method, args, kwargs)
        return None

    def create_job(
        self,
        func,
        args=None,
        kwargs=None,
        timeout=None,
        result_ttl=None,
        ttl=None,
        failure_ttl=None,
        *extra_args,
        **options,
    ):
        # RQ passes failure_ttl=None when the caller gives none.
        # The parameters mirror RQ's order, so failure_ttl may also arrive positionally.
        if failure_ttl is None:
            failure_ttl = get_failure_ttl(self.name)
        return super().create_job(func, args, kwargs, timeout, result_ttl, ttl, failure_ttl, *extra_args, **options)

    def enqueue_call(self, *args, **kwargs):
        # Only inject the DEFAULT_RESULT_TTL default here. RQ's enqueue_call
        # creates the job and hands it to enqueue_job, where deferral happens.
        queue_name = kwargs.get('queue_name') or self.name
        kwargs['result_ttl'] = kwargs.get('result_ttl', get_result_ttl(queue_name))
        return super().enqueue_call(*args, **kwargs)

    def enqueue_job(self, job, pipeline=None, at_front=False, unique=False, **kwargs):
        # Mirror RQ's signature so every argument may arrive positionally, then forward
        # them all by keyword: _enqueue_or_defer only recognises a pipeline passed as a keyword.
        return self._enqueue_or_defer('enqueue_job', job, pipeline=pipeline, at_front=at_front, unique=unique, **kwargs)

    def enqueue_at(self, *args, **kwargs):
        # Also covers enqueue_in(): RQ implements it as self.enqueue_at(now() + delta, ...), so the
        # target time is resolved here, at call time, and the deferred entry is recorded as 'enqueue_at'.
        # Positional args after the function are job arguments; pipeline can only be a keyword.
        return self._enqueue_or_defer('enqueue_at', *args, **kwargs)


def get_queue(
    name: str = 'default',
    default_timeout: int | None = None,
    is_async: bool | None = None,
    autocommit: bool | None = None,
    commit_mode: str | None = None,
    connection: Redis | None = None,
    queue_class: str | type[Queue] | None = None,
    job_class: str | type[Job] | None = None,
    serializer: Any = None,
    **kwargs: Any,
) -> Queue:
    """
    Returns an rq Queue using parameters defined in ``RQ_QUEUES``
    """
    from .settings import QUEUES

    if kwargs.get('async') is not None:
        is_async = kwargs['async']
        warnings.warn('The `async` keyword is deprecated. Use `is_async` instead', DeprecationWarning)

    # If is_async is provided, use it, otherwise, get it from the configuration
    if is_async is None:
        is_async = QUEUES[name].get('ASYNC', True)
    # same for job_class
    job_class = get_job_class(job_class)

    if default_timeout is None:
        default_timeout = QUEUES[name].get('DEFAULT_TIMEOUT')
    if connection is None:
        connection = get_connection(name)
    if serializer is None:
        serializer = QUEUES[name].get('SERIALIZER')
    queue_class = get_queue_class(QUEUES[name], queue_class)
    return queue_class(
        name,
        default_timeout=default_timeout,
        connection=connection,
        is_async=is_async,
        job_class=job_class,
        autocommit=autocommit,
        commit_mode=commit_mode,
        serializer=serializer,
        **kwargs,
    )


def get_queue_by_connection(connection_index: int, queue_name: str) -> Queue:
    """Return the queue named `queue_name` on the Redis database at `connection_index`.

    `connection_index` is a position in `get_connection_groups()`. Queue names are only unique
    within one database, so the name must be configured on that connection.

    Raises:
        IndexError: if there is no connection at `connection_index`.
        KeyError: if no queue named `queue_name` is configured on that connection.
    """
    if queue_name not in get_connection_group(connection_index).names:
        raise KeyError(f'Queue {queue_name!r} is not configured on connection {connection_index}')
    # Use the queue's own client: queues sharing a database can differ in credentials and client options.
    return get_queue(queue_name)


def get_queues(*queue_names, **kwargs):
    """
    Return queue instances from specified queue names.
    All instances must use the same Redis connection.
    """
    if len(queue_names) <= 1:
        # Return "default" queue if no queue name is specified
        # or one queue with specified name
        return [get_queue(*queue_names, **kwargs)]

    # will return more than one queue
    # import job class only once for all queues
    kwargs['job_class'] = get_job_class(kwargs.pop('job_class', None))

    queues = [get_queue(queue_names[0], **kwargs)]
    identity = get_connection_identity(queues[0].connection)

    # do consistency checks while building return list
    for name in queue_names[1:]:
        queue = get_queue(name, **kwargs)
        if type(queue) is not type(queues[0]):
            raise ValueError(f'Queues must have the same class."{name}" and "{queue_names[0]}" have different classes')
        if get_connection_identity(queue.connection) != identity:
            raise ValueError(
                f'Queues must have the same redis connection."{name}" and "{queue_names[0]}" have different connections'
            )
        queues.append(queue)

    return queues


def enqueue(func: Callable, *args, **kwargs) -> Job:
    """
    A convenience function to put a job in the default queue. Usage::

    from django_rq import enqueue
    enqueue(func, *args, **kwargs)
    """
    return get_queue().enqueue(func, *args, **kwargs)


def get_result_ttl(name: str = 'default') -> int | None:
    """
    Returns the result ttl from RQ_QUEUES if found, otherwise from RQ
    """
    from .settings import QUEUES

    RQ = getattr(settings, 'RQ', {})
    return QUEUES[name].get('DEFAULT_RESULT_TTL', RQ.get('DEFAULT_RESULT_TTL'))


def get_failure_ttl(name: str = 'default') -> int | None:
    """
    Returns the failure ttl from RQ_QUEUES if found, otherwise from RQ.
    Returns None when neither sets it, so RQ applies its own default.
    """
    from .settings import QUEUES

    RQ = getattr(settings, 'RQ', {})
    return QUEUES.get(name, {}).get('DEFAULT_FAILURE_TTL', RQ.get('DEFAULT_FAILURE_TTL'))


"""
If rq_scheduler is installed, provide a ``get_scheduler`` function that
behaves like ``get_connection``, except that it returns a ``Scheduler``
instance instead of a ``Queue`` instance.
"""
try:
    from rq_scheduler import Scheduler

    RQ_SCHEDULER_INSTALLED = True

    class DjangoScheduler(Scheduler):
        """
        Use settings ``DEFAULT_RESULT_TTL`` from ``RQ``
        and ``DEFAULT_TIMEOUT`` from ``RQ_QUEUES`` if configured.
        """

        def _create_job(self, *args, **kwargs):
            from .settings import QUEUES

            if kwargs.get('timeout') is None:
                queue_name = kwargs.get('queue_name') or self.queue_name
                kwargs['timeout'] = QUEUES[queue_name].get('DEFAULT_TIMEOUT')

            if kwargs.get('result_ttl') is None:
                kwargs['result_ttl'] = getattr(settings, 'RQ', {}).get('DEFAULT_RESULT_TTL')

            return super()._create_job(*args, **kwargs)

    def get_scheduler(
        name: str = 'default',
        queue: Queue | None = None,
        interval: int = 60,
        connection: Redis | None = None,
    ) -> DjangoScheduler:
        """
        Returns an RQ Scheduler instance using parameters defined in
        ``RQ_QUEUES``
        """
        RQ = getattr(settings, 'RQ', {})
        scheduler_class = RQ.get('SCHEDULER_CLASS', DjangoScheduler)

        if isinstance(scheduler_class, str):
            scheduler_class = import_attribute(scheduler_class)

        if connection is None:
            connection = get_connection(name)

        if queue is None:
            queue = get_queue(name, connection=connection)

        return scheduler_class(
            queue_name=name, interval=interval, queue=queue, job_class=queue.job_class, connection=connection
        )

except ImportError:
    RQ_SCHEDULER_INSTALLED = False

    def get_scheduler(*args, **kwargs):  # type: ignore[misc]
        raise ImproperlyConfigured('rq_scheduler not installed')
