import logging
from collections.abc import Callable, Collection, Sequence
from datetime import datetime, timezone
from functools import cached_property
from typing import Any, cast

from redis import Redis
from rq.cron import CronJob, CronScheduler
from rq.defaults import DEFAULT_RESULT_TTL
from rq.utils import as_text

from .connection_utils import get_connection, get_connection_group, get_connection_groups, get_connection_identity
from .queues import get_result_ttl

# `CronJob.get_job_ids()` and the job history sorted set backing it were added in RQ 2.11
CRON_JOB_HISTORY_SUPPORTED = hasattr(CronJob, 'get_job_ids')


def get_cron_job_history(
    cron_job: CronJob, connection: Redis, start: int = 0, end: int = -1
) -> list[tuple[str, datetime]]:
    """
    Returns (job_id, enqueued_at) pairs for jobs spawned by `cron_job`, newest first.

    RQ records spawned jobs in a sorted set scored by the job's enqueue time. The history
    outlives the jobs themselves (entries are kept for a year, while a successful job's data
    is deleted once its `result_ttl` expires), so the score is the only way to tell when an
    already deleted job ran.

    `start` and `end` are zero based inclusive indexes into the newest first ordering,
    following `zrange` semantics (`end=-1` means the oldest entry).

    Returns an empty list on RQ < 2.11, which doesn't keep a job history.
    """
    if not CRON_JOB_HISTORY_SUPPORTED:
        return []

    entries = connection.zrange(cron_job.job_history_key, start, end, desc=True, withscores=True)
    return [(as_text(job_id), datetime.fromtimestamp(score, tz=timezone.utc)) for job_id, score in entries]


def get_cron_job_data(cron_job: CronJob, queue_names: Collection[str]) -> dict[str, Any]:
    """
    Returns a dict describing `cron_job` for display purposes.

    `queue_names` are the queues configured on the cron scheduler's connection.
    `queue_configured` is False when the cron job's queue is not among them, in which case the
    dashboard can't link to that queue's views.
    """

    if cron_job.cron:
        schedule = f"Cron: {cron_job.cron}"
    elif cron_job.interval is not None:
        schedule = f"Every {cron_job.interval} seconds"
    else:
        schedule = "-"

    job_options = cron_job.job_options
    options: list[str] = []
    for key in ('job_timeout', 'result_ttl', 'ttl', 'failure_ttl'):
        value = job_options.get(key)
        if value is not None:
            options.append(f"{key}={value}")

    return {
        # `name` identifies the job history and defaults to func_name on RQ >= 2.11.
        # Older versions don't have it at all.
        "name": getattr(cron_job, 'name', None) or cron_job.func_name,
        "func_name": cron_job.func_name,
        "queue_name": cron_job.queue_name,
        "queue_configured": cron_job.queue_name in queue_names,
        "schedule": schedule,
        "latest_enqueue_time": cron_job.latest_enqueue_time,
        "next_enqueue_time": cron_job.next_enqueue_time,
        "args": cron_job.args,
        "kwargs": cron_job.kwargs,
        "meta": job_options.get('meta'),
        # Job options are exposed both individually, for pages that lay them out as fields, and
        # pre-formatted as `options`, for the cron scheduler table's single column
        "job_timeout": job_options.get('job_timeout'),
        "result_ttl": job_options.get('result_ttl'),
        "ttl": job_options.get('ttl'),
        "failure_ttl": job_options.get('failure_ttl'),
        "options": options,
        "webhooks": job_options.get('webhooks') or [],
    }


def get_cron_job_history_count(cron_job: CronJob, connection: Redis) -> int:
    """Returns the number of jobs recorded in `cron_job`'s history (0 on RQ < 2.11)."""
    if not CRON_JOB_HISTORY_SUPPORTED:
        return 0

    return connection.zcard(cron_job.job_history_key)


class DjangoCronScheduler(CronScheduler):
    """
    A Django-RQ bridge for RQ's CronScheduler that integrates with django_rq's
    queue configuration system.

    Key differences from RQ's CronScheduler:
    - Can be initialized with or without a connection parameter
    - If no connection provided, connection is set dynamically when the first job is registered
    - Validates that all registered jobs use queues with the same Redis connection
    - Integrates with RQ_QUEUES configuration from Django settings
    """

    def __init__(
        self,
        connection: Redis | None = None,
        logging_level: int = logging.INFO,
        name: str = '',
    ):
        super().__init__(connection=cast(Redis, connection), logging_level=logging_level, name=name)

    def register(
        self,
        func: Callable[..., Any],
        queue_name: str,
        args: tuple[Any, ...] | None = None,
        kwargs: dict[str, Any] | None = None,
        interval: int | None = None,
        cron: str | None = None,
        job_timeout: int | None = None,
        result_ttl: int | None = None,
        ttl: int | None = None,
        failure_ttl: int | None = None,
        meta: dict[str, Any] | None = None,
        webhooks: Sequence[Any] | None = None,
        name: str = '',
    ):
        """
        Register a function to be run at regular intervals.

        On first call, this sets the Redis connection for the scheduler.
        Subsequent calls validate that the queue uses the same Redis connection.

        Args:
            func: Function to be scheduled
            queue_name: Name of the django_rq queue (must exist in RQ_QUEUES)
            args: Arguments to pass to the function
            kwargs: Keyword arguments to pass to the function
            interval: Interval in seconds (mutually exclusive with cron)
            cron: Cron expression (mutually exclusive with interval)
            job_timeout: Job timeout in seconds
            result_ttl: How long to keep job results. Defaults to the queue's DEFAULT_RESULT_TTL, or to RQ's 500
            ttl: Job time-to-live
            failure_ttl: How long to keep failed job info
            meta: Additional job metadata
            webhooks: Webhooks to attach to the job (requires rq >= 2.10)
            name: Optional name identifying this cron job (requires rq >= 2.11). Defaults to
                the function's import path. Cron jobs sharing a name share a job history.

        Returns:
            CronJob instance

        Raises:
            ValueError: If queue not found or uses different Redis connection
        """
        connection = get_connection(queue_name)
        # The parent types connection as required, but Django RQ can defer it until registration.
        current_connection = cast(Redis | None, self.connection)
        if current_connection is None:
            self.connection = connection
        elif get_connection_identity(connection) != get_connection_identity(current_connection):
            raise ValueError(
                f"Queue '{queue_name}' uses a different Redis connection than previously "
                'registered queues. All jobs in a DjangoCronScheduler instance must use '
                'queues with the same Redis connection.'
            )

        # RQ's CronJob enqueues on a plain RQ Queue, which does not apply DEFAULT_RESULT_TTL.
        if result_ttl is None:
            result_ttl = get_result_ttl(queue_name)
        if result_ttl is None:
            result_ttl = DEFAULT_RESULT_TTL

        # Now call parent register method. `webhooks` and `name` are only passed along when
        # set, since CronScheduler.register() only accepts them on rq >= 2.10 and >= 2.11
        extra_kwargs: dict[str, Any] = {}
        if webhooks is not None:
            extra_kwargs['webhooks'] = webhooks
        if name:
            extra_kwargs['name'] = name
        return super().register(
            func=func,
            queue_name=queue_name,
            args=args,
            kwargs=kwargs,
            interval=interval,
            cron=cron,
            job_timeout=job_timeout,
            result_ttl=result_ttl,
            ttl=ttl,
            failure_ttl=failure_ttl,
            meta=meta,
            **extra_kwargs,
        )

    @cached_property
    def connection_index(self) -> int:
        """Return the index of this scheduler's Redis database in the configured groups."""
        connection = cast(Redis | None, self.connection)
        if connection is None:
            raise ValueError('No connection has been set for this scheduler yet.')
        identity = get_connection_identity(connection)
        for index, group in enumerate(get_connection_groups()):
            if group.identity == identity:
                return index
        raise ValueError("No queue in RQ_QUEUES uses this scheduler's Redis connection.")

    @cached_property
    def queue_names(self) -> list[str]:
        """Return the names of the RQ_QUEUES queues on this scheduler's Redis database."""
        try:
            return get_connection_group(self.connection_index).names
        except ValueError:
            # The scheduler has no connection yet, or no configured queue uses it.
            return []

    def get_jobs_data(self) -> list[dict[str, Any]]:
        """Returns a list of dicts describing each registered cron job for display purposes."""
        return [get_cron_job_data(job, self.queue_names) for job in self.get_jobs()]

    @classmethod
    def all(cls, connection: Redis, cleanup: bool = True) -> list['DjangoCronScheduler']:  # type: ignore[override]
        """
        Returns all DjangoCronScheduler instances from the registry.

        Args:
            connection: Redis connection to use
            cleanup: If True, removes stale entries from registry before fetching schedulers

        Returns:
            List of DjangoCronScheduler instances
        """
        return super().all(connection, cleanup)  # type: ignore[return-value]
