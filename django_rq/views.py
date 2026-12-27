import zlib
from datetime import datetime
from typing import Any, cast

from django.contrib import admin, messages
from django.contrib.admin.views.decorators import staff_member_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from rq import Queue, requeue_job
from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus
from rq.rate_limit import RateLimitRegistry
from rq.registry import (
    DeferredJobRegistry,
    FailedJobRegistry,
    FinishedJobRegistry,
    ScheduledJobRegistry,
    StartedJobRegistry,
)
from rq.serializers import resolve_serializer
from rq.utils import as_text, utcparse
from rq.worker import Worker
from rq.worker_registration import clean_worker_registry

from . import settings as django_rq_settings
from .connection_utils import ConnectionGroup, get_connection_group
from .queues import get_queue, get_queue_by_connection, get_scheduler
from .utils import (
    DEFAULT_ITEMS_PER_PAGE,
    REQUEUEABLE_STATUSES,
    get_displayable_connection_kwargs,
    get_executions,
    get_jobs,
    get_scheduler_pid,
    paginate,
    stop_jobs,
)
from .utils import (
    requeue_job as _requeue_job,
)

# Failed jobs are requeueable but get their own Requeue button, so the Enqueue button covers
# the rest: the jobs waiting in a registry with nothing running them yet.
_ENQUEUEABLE_STATUSES = REQUEUEABLE_STATUSES - {JobStatus.FAILED}

# The job list a job with this status is shown in. Deleting a job returns to it, or to the queue's jobs.
_JOB_LIST_BY_STATUS = {
    JobStatus.STARTED: 'started_jobs',
    JobStatus.FINISHED: 'finished_jobs',
    JobStatus.FAILED: 'failed_jobs',
    JobStatus.STOPPED: 'failed_jobs',  # rq keeps stopped jobs in the FailedJobRegistry
    JobStatus.SCHEDULED: 'scheduled_jobs',
    JobStatus.DEFERRED: 'deferred_jobs',
}


def rq_viewname(request: HttpRequest, viewname: str) -> str:
    current_app = getattr(request, "current_app", None)
    if current_app:
        return f"{current_app}:django_rq_{viewname}"
    return f"django_rq:{viewname}"


def each_context(request: HttpRequest) -> dict[str, Any]:
    return {
        **admin.site.each_context(request),
    }


def _get_connection_group(connection_index: int) -> ConnectionGroup:
    try:
        return get_connection_group(connection_index)
    except IndexError:
        raise Http404(f"Couldn't find connection with this index: {connection_index}")


def _get_queue(connection_index: int, queue_name: str) -> Queue:
    try:
        return get_queue_by_connection(connection_index, queue_name)
    except (IndexError, KeyError):
        raise Http404(f"Couldn't find queue {queue_name!r} on connection {connection_index}")


@never_cache
@staff_member_required
def jobs(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)

    num_jobs = queue.count
    page, page_range, offset = paginate(request, num_jobs)

    if num_jobs > 0:
        jobs = queue.get_jobs(offset, DEFAULT_ITEMS_PER_PAGE)
    else:
        jobs = []

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'jobs': jobs,
        'num_jobs': num_jobs,
        'page': page,
        'page_range': page_range,
        'job_status': 'Queued',
    }
    return render(request, 'django_rq/jobs.html', context_data)


@never_cache
@staff_member_required
def queue_details(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    connection = queue.connection
    queue_config = django_rq_settings.QUEUES[queue.name]

    oldest_job_id = connection.lindex(queue.key, 0)
    newest_job_id = connection.lindex(queue.key, -1)
    oldest_queued_job = queue.fetch_job(oldest_job_id.decode('utf-8')) if oldest_job_id else None
    newest_queued_job = queue.fetch_job(newest_job_id.decode('utf-8')) if newest_job_id else None

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'connection_kwargs': get_displayable_connection_kwargs(queue),
        'queue_config': queue_config,
        'num_jobs': queue.count,
        'num_workers': Worker.count(queue=queue),
        'num_started': len(StartedJobRegistry(queue.name, connection)),
        'num_finished': len(FinishedJobRegistry(queue.name, connection)),
        'num_failed': len(FailedJobRegistry(queue.name, connection)),
        'num_deferred': len(DeferredJobRegistry(queue.name, connection)),
        'num_scheduled': len(ScheduledJobRegistry(queue.name, connection)),
        'scheduler_pid': get_scheduler_pid(queue),
        'oldest_queued_job': oldest_queued_job,
        'newest_queued_job': newest_queued_job,
    }
    return render(request, 'django_rq/queue_detail.html', context_data)


@never_cache
@staff_member_required
def finished_jobs(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)

    registry = FinishedJobRegistry(queue.name, queue.connection)

    num_jobs = len(registry)
    page, page_range, offset = paginate(request, num_jobs)

    if request.GET.get('desc', '1') == '1':
        sort_direction = 'descending'
    else:
        sort_direction = 'ascending'

    jobs = []

    if num_jobs > 0:
        job_ids = registry.get_job_ids(offset, offset + DEFAULT_ITEMS_PER_PAGE - 1, desc=sort_direction == 'descending')
        jobs = get_jobs(queue, job_ids, registry)

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'jobs': jobs,
        'num_jobs': num_jobs,
        'page': page,
        'page_range': page_range,
        'sort_direction': sort_direction,
        'job_status': 'Finished',
    }
    return render(request, 'django_rq/finished_jobs.html', context_data)


@never_cache
@staff_member_required
def failed_jobs(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)

    registry = FailedJobRegistry(queue.name, queue.connection)

    num_jobs = len(registry)
    page, page_range, offset = paginate(request, num_jobs)

    if request.GET.get('desc', '1') == '1':
        sort_direction = 'descending'
    else:
        sort_direction = 'ascending'

    jobs = []

    if num_jobs > 0:
        job_ids = registry.get_job_ids(offset, offset + DEFAULT_ITEMS_PER_PAGE - 1, desc=sort_direction == 'descending')
        jobs = get_jobs(queue, job_ids, registry)

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'jobs': jobs,
        'num_jobs': num_jobs,
        'page': page,
        'page_range': page_range,
        'sort_direction': sort_direction,
        'job_status': 'Failed',
    }
    return render(request, 'django_rq/failed_jobs.html', context_data)


@never_cache
@staff_member_required
def scheduled_jobs(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)

    registry = ScheduledJobRegistry(queue.name, queue.connection)

    num_jobs = len(registry)
    page, page_range, offset = paginate(request, num_jobs)
    jobs = []

    if request.GET.get('desc', '1') == '1':
        sort_direction = 'descending'
    else:
        sort_direction = 'ascending'

    if num_jobs > 0:
        job_ids = registry.get_job_ids(offset, offset + DEFAULT_ITEMS_PER_PAGE - 1, desc=sort_direction == 'descending')
        jobs = get_jobs(queue, job_ids, registry)
        for job in jobs:
            job.scheduled_at = registry.get_scheduled_time(job)  # type: ignore[attr-defined]

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'jobs': jobs,
        'num_jobs': num_jobs,
        'page': page,
        'page_range': page_range,
        'sort_direction': sort_direction,
        'job_status': 'Scheduled',
    }
    return render(request, 'django_rq/scheduled_jobs.html', context_data)


@never_cache
@staff_member_required
def started_jobs(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)

    registry = StartedJobRegistry(queue.name, queue.connection)

    num_jobs = len(registry)
    page, page_range, offset = paginate(request, num_jobs)
    jobs = []
    executions = []

    if num_jobs > 0:
        try:
            composite_keys = registry.get_job_and_execution_ids(offset, offset + DEFAULT_ITEMS_PER_PAGE - 1)
        except AttributeError:
            composite_keys = [
                cast(tuple[str, str], key.split(':'))
                for key in registry.get_job_ids(offset, offset + DEFAULT_ITEMS_PER_PAGE - 1)
            ]

        jobs = get_jobs(queue, [i[0] for i in composite_keys], registry)
        executions = get_executions(queue, composite_keys)

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'jobs': jobs,
        'num_jobs': num_jobs,
        'page': page,
        'page_range': page_range,
        'job_status': 'Started',
        'executions': executions,
    }
    return render(request, 'django_rq/started_job_registry.html', context_data)


@never_cache
@staff_member_required
def workers(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    clean_worker_registry(queue)
    all_workers = Worker.all(queue.connection)
    workers = [worker for worker in all_workers if queue.name in worker.queue_names()]

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'workers': workers,
    }
    return render(request, 'django_rq/workers.html', context_data)


def _callable_name(raw_data: bytes | None, serializer: Any) -> str | None:
    """A job's `func_name`, or None when its payload cannot be read.

    The name only exists inside the serialized payload, which may not decode with this serializer.
    """
    if not raw_data:
        return None
    try:
        payload = zlib.decompress(raw_data)
    except zlib.error:
        # RQ compresses `data` on write but still accepts an uncompressed value on read.
        payload = raw_data
    try:
        return serializer.loads(payload)[0]
    except Exception:
        return None


def _parse_timestamp(value: str | None) -> datetime | None:
    """A job timestamp, or None when the field is missing or unreadable."""
    if not value:
        return None
    try:
        return utcparse(value)
    except ValueError:
        return None


def _get_job_summaries(group: ConnectionGroup, job_ids: list[str]) -> list[dict[str, Any]]:
    """Read a few fields per job straight from Redis, skipping jobs that no longer exist.

    Not `Job.fetch_many()`, because `Job.restore()` raises on any hash it cannot parse and a rate
    limit registry collects stale entries. Payloads decode with their origin queue's serializer
    when that queue is configured on this connection, and with RQ's default otherwise.
    """
    # No MULTI: a read-only batch only needs the saved round trips.
    with group.connection.pipeline(transaction=False) as pipeline:
        for job_id in job_ids:
            pipeline.hmget(Job.key_for(job_id), ('origin', 'status', 'created_at', 'enqueued_at', 'data'))
        rows = pipeline.execute()

    serializer_by_origin: dict[str, Any] = {}
    summaries = []
    for job_id, row in zip(job_ids, rows):
        origin, status, created_at, enqueued_at = (as_text(value) if value else None for value in row[:4])
        if origin is None:
            # Expired or deleted. Releasing the slot it may still hold is the worker's job.
            continue
        # Only queues configured on this connection have dashboard pages to link to.
        origin_configured = origin in group.names
        if origin not in serializer_by_origin:
            serializer_by_origin[origin] = (
                # origin is in group.names, so plain get_queue() returns the right queue.
                get_queue(origin).serializer if origin_configured else resolve_serializer(None)
            )
        summaries.append(
            {
                'id': job_id,
                'origin': origin,
                'origin_configured': origin_configured,
                'callable': _callable_name(row[4], serializer_by_origin[origin]),
                'status': status,
                'created_at': _parse_timestamp(created_at),
                'enqueued_at': _parse_timestamp(enqueued_at),
            }
        )
    return summaries


@never_cache
@staff_member_required
def rate_limit_detail(request: HttpRequest, connection_index: int, rate_limit_key: str) -> HttpResponse:
    """Show a rate limit key: its concurrency, the jobs holding a slot and those waiting.

    A rate limit key is scoped to a connection rather than to a queue, so the jobs listed here
    may come from several queues and each row links through its own `origin`.
    """
    group = _get_connection_group(connection_index)
    connection = group.connection
    # Check membership first: a key like "reports:allowed" would otherwise read another key's
    # sorted set as its config hash and raise WRONGTYPE.
    if not connection.sismember(RateLimitRegistry.rl_keys_key, rate_limit_key):
        raise Http404(f"Couldn't find rate limit key: {rate_limit_key}")

    registry = RateLimitRegistry(rate_limit_key, connection)
    tab = 'waiting' if request.GET.get('tab') == 'waiting' else 'holding'

    # Both counts in one round trip: read separately, a promotion landing between them would
    # render a pair that doesn't add up.
    with connection.pipeline(transaction=False) as pipeline:
        pipeline.zcard(registry.allowed_key)
        pipeline.zcard(registry.rate_limited_key)
        slot_holder_count, waiting_count = pipeline.execute()

    # `tab_count` counts the selected tab's registry entries, so it includes any whose job has
    # expired and therefore has no row to show.
    if tab == 'waiting':
        entries_key, tab_count = registry.rate_limited_key, waiting_count
    else:
        entries_key, tab_count = registry.allowed_key, slot_holder_count

    page, page_range, offset = paginate(request, tab_count, DEFAULT_ITEMS_PER_PAGE)
    jobs: list[dict[str, Any]] = []
    if tab_count > 0:
        # Only the current page is read, and a raw ZRANGE returns bytes, which `Job.key_for`
        # cannot concatenate.
        raw_ids = connection.zrange(entries_key, offset, offset + DEFAULT_ITEMS_PER_PAGE - 1)
        jobs = _get_job_summaries(group, [as_text(job_id) for job_id in raw_ids])

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'rate_limit_key': rate_limit_key,
        # Live, so it can differ from a job's saved `rate_limit_concurrency`.
        'concurrency_limit': registry.concurrency,
        'tab': tab,
        'jobs': jobs,
        'slot_holder_count': slot_holder_count,
        'waiting_count': waiting_count,
        'tab_count': tab_count,
        'page': page,
        'page_range': page_range,
    }
    return render(request, 'django_rq/rate_limit_detail.html', context_data)


@never_cache
@staff_member_required
def worker_details(request: HttpRequest, connection_index: int, queue_name: str, key: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    worker = Worker.find_by_key(key, connection=queue.connection)
    assert worker
    # Convert microseconds to milliseconds
    worker.total_working_time = worker.total_working_time / 1000

    queue_names = ', '.join(worker.queue_names())

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'worker': worker,
        'queue_names': queue_names,
        'job': worker.get_current_job(),
        # A worker can serve several queues, so its job may come from another one than `queue`.
        'configured_queue_names': get_connection_group(connection_index).names,
        'total_working_time': worker.total_working_time * 1000,
    }
    return render(request, 'django_rq/worker_details.html', context_data)


@never_cache
@staff_member_required
def deferred_jobs(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)

    registry = DeferredJobRegistry(queue.name, queue.connection)

    num_jobs = len(registry)
    page, page_range, offset = paginate(request, num_jobs)
    jobs = []

    if request.GET.get('desc', '1') == '1':
        sort_direction = 'descending'
    else:
        sort_direction = 'ascending'

    if num_jobs > 0:
        job_ids = registry.get_job_ids(offset, offset + DEFAULT_ITEMS_PER_PAGE - 1, desc=sort_direction == 'descending')
        for job_id in job_ids:
            try:
                jobs.append(queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer))
            except NoSuchJobError:
                pass

    context_data = {
        **each_context(request),
        'queue': queue,
        'connection_index': connection_index,
        'jobs': jobs,
        'num_jobs': num_jobs,
        'page': page,
        'page_range': page_range,
        'job_status': 'Deferred',
        'sort_direction': sort_direction,
    }
    return render(request, 'django_rq/deferred_jobs.html', context_data)


def rate_limit_url(request: HttpRequest, connection_index: int, rate_limit_key: str) -> str | None:
    """URL of a rate limit's detail page, or None for a key `reverse()` refuses.

    Only a key containing a newline: it is matched raw against the `path` converter's `.+`
    before being encoded, and `.` does not match a newline, while slashes, spaces and other
    control characters encode fine. An unhandled NoReverseMatch would take a whole page down
    over a cosmetic link.
    """
    try:
        return reverse(rq_viewname(request, 'rate_limit_detail'), args=[connection_index, rate_limit_key])
    except NoReverseMatch:
        return None


def _job_rate_limit_url(request: HttpRequest, queue: Queue, connection_index: int, job: Job) -> str | None:
    """URL of the job's rate limit page, or None when there is nothing to link to.

    None covers a job with no rate limit, and one whose registry has drained or does not exist
    yet, since the page 404s for an unregistered key.
    """
    if not job.rate_limit_key:
        return None
    if not queue.connection.sismember(RateLimitRegistry.rl_keys_key, job.rate_limit_key):
        return None
    return rate_limit_url(request, connection_index, job.rate_limit_key)


@never_cache
@staff_member_required
def job_detail(request: HttpRequest, connection_index: int, queue_name: str, job_id: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)

    try:
        job = queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    except NoSuchJobError:
        raise Http404(f"Couldn't find job with this ID: {job_id}")

    try:
        job.func_name
        data_is_valid = True
    except:
        data_is_valid = False

    # Backward compatibility support for RQ < 1.12.0
    rv = job.connection.hget(job.key, 'result')
    if rv is not None:
        # cache the result
        job.legacy_result = job.serializer.loads(rv)  # type: ignore[attr-defined]
    try:
        exc_info = job._exc_info
    except AttributeError:
        exc_info = None

    dependencies = []
    # if job._dependency_ids:
    # Fetch dependencies if they exist
    # dependencies = Job.fetch_many(
    #     job._dependency_ids, connection=queue.connection, serializer=queue.serializer
    # )
    for dependency_id in job._dependency_ids:
        try:
            dependency = queue.job_class.fetch(dependency_id, connection=queue.connection, serializer=queue.serializer)
        except NoSuchJobError:
            dependency = None
        dependencies.append((dependency_id, dependency))

    dependents = []
    for dependent_id in job.dependent_ids:
        try:
            dependent = queue.job_class.fetch(dependent_id, connection=queue.connection, serializer=queue.serializer)
        except NoSuchJobError:
            dependent = None
        dependents.append((dependent_id, dependent))

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'job': job,
        'queue': queue,
        'data_is_valid': data_is_valid,
        'exc_info': exc_info,
        'dependencies': dependencies,
        'dependents': dependents,
        # Dependencies can cross queues, so each one links through its own origin.
        'configured_queue_names': get_connection_group(connection_index).names,
        'can_enqueue': job.get_status() in _ENQUEUEABLE_STATUSES,
        'rate_limit_url': _job_rate_limit_url(request, queue, connection_index, job),
    }
    return render(request, 'django_rq/job_detail.html', context_data)


@never_cache
@staff_member_required
def result_detail(
    request: HttpRequest, connection_index: int, queue_name: str, job_id: str, result_id: str
) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)

    try:
        job = queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    except NoSuchJobError:
        raise Http404(f"Couldn't find job with this ID: {job_id}")

    result = next((result for result in job.results() if result.id == result_id), None)
    if not result:
        raise Http404(f"Couldn't find result with this ID: {result_id}")

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'job': job,
        'queue': queue,
        'result': result,
    }
    return render(request, 'django_rq/result_detail.html', context_data)


@never_cache
@staff_member_required
def delete_job(request: HttpRequest, connection_index: int, queue_name: str, job_id: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    job = queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer)

    if request.method == 'POST':
        job_list = _JOB_LIST_BY_STATUS.get(job.get_status(), 'jobs')
        # Remove job id from queue and delete the actual job
        queue.connection.lrem(queue.key, 0, job.id)
        job.delete()
        messages.info(request, f'You have successfully deleted {job.id}')
        return redirect(rq_viewname(request, job_list), connection_index, queue_name)

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'job': job,
        'queue': queue,
    }
    return render(request, 'django_rq/delete_job.html', context_data)


@never_cache
@staff_member_required
def requeue_job_view(request: HttpRequest, connection_index: int, queue_name: str, job_id: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    job = queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer)

    if request.method == 'POST':
        requeue_job(job_id, connection=queue.connection, serializer=queue.serializer)
        messages.info(request, f'You have successfully requeued {job.id}')
        return redirect(rq_viewname(request, "job_detail"), connection_index, queue_name, job_id)

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'job': job,
        'queue': queue,
    }
    return render(request, 'django_rq/delete_job.html', context_data)


@never_cache
@staff_member_required
def clear_queue(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    confirm_error = None

    if request.method == 'POST':
        # The typed queue name is the confirmation. Checked here and not only in the
        # browser, since the deletion is unrecoverable and this URL can be posted to directly.
        if request.POST.get('queue_name', '').strip() == queue.name:
            queue.empty()
            messages.info(request, f'You have successfully cleared the queue {queue.name}')
            return redirect(rq_viewname(request, "jobs"), connection_index, queue_name)
        confirm_error = f'Type "{queue.name}" to confirm.'

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'queue': queue,
        'num_jobs': queue.count,
        'connection_kwargs': get_displayable_connection_kwargs(queue),
        'confirm_error': confirm_error,
    }
    return render(request, 'django_rq/clear_queue.html', context_data)


@never_cache
@staff_member_required
def requeue_all(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    registry = FailedJobRegistry(queue=queue)

    if request.method == 'POST':
        job_ids = registry.get_job_ids()
        count = 0
        # Confirmation received
        for job_id in job_ids:
            try:
                requeue_job(job_id, connection=queue.connection, serializer=queue.serializer)
                count += 1
            except NoSuchJobError:
                pass

        messages.info(request, 'You have successfully requeued %d jobs!' % count)
        return redirect(rq_viewname(request, "jobs"), connection_index, queue_name)

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'queue': queue,
        'total_jobs': len(registry),
    }

    return render(request, 'django_rq/requeue_all.html', context_data)


@never_cache
@staff_member_required
def delete_failed_jobs(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    registry = FailedJobRegistry(queue=queue)
    confirm_error = None

    if request.method == 'POST':
        # See clear_queue: the typed queue name is the confirmation, enforced server side.
        if request.POST.get('queue_name', '').strip() == queue.name:
            job_ids = registry.get_job_ids()
            jobs = queue.job_class.fetch_many(job_ids, connection=queue.connection, serializer=queue.serializer)
            count = 0
            for job in jobs:
                if job:
                    job.delete()
                    count += 1

            messages.info(request, 'You have successfully deleted %d jobs!' % count)
            return redirect(rq_viewname(request, "home"))
        confirm_error = f'Type "{queue.name}" to confirm.'

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'queue': queue,
        'total_jobs': len(registry),
        'connection_kwargs': get_displayable_connection_kwargs(queue),
        'confirm_error': confirm_error,
    }

    return render(request, 'django_rq/clear_failed_queue.html', context_data)


@never_cache
@staff_member_required
def confirm_action(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    next_url = request.META.get('HTTP_REFERER') or reverse(
        rq_viewname(request, "jobs"), args=[connection_index, queue_name]
    )

    if request.method == 'POST' and request.POST.get('action', False):
        # confirm action
        if request.POST.get('_selected_action', False):
            job_ids = request.POST.getlist('_selected_action')
            actionable_job_ids: list[str] = []
            jobs: list[Any] = []
            for job_id in job_ids:
                try:
                    jobs.append(queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer))
                    actionable_job_ids.append(job_id)
                except NoSuchJobError:
                    jobs.append({'id': job_id, 'missing': True})
            context_data = {
                **each_context(request),
                'connection_index': connection_index,
                'action': request.POST['action'],
                'job_ids': actionable_job_ids,
                'jobs': jobs,
                'queue': queue,
                'next_url': next_url,
            }
            return render(request, 'django_rq/confirm_action.html', context_data)

    return redirect(next_url)


@never_cache
@staff_member_required
def actions(request: HttpRequest, connection_index: int, queue_name: str) -> HttpResponse:
    queue = _get_queue(connection_index, queue_name)
    next_url = request.POST.get('next_url') or reverse(
        rq_viewname(request, "jobs"), args=[connection_index, queue_name]
    )

    if request.method == 'POST' and request.POST.get('action', False):
        # do confirmed action
        if request.POST.get('job_ids', False):
            job_ids = request.POST.getlist('job_ids')

            if request.POST['action'] == 'delete':
                for job_id in job_ids:
                    job = queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
                    # Remove job id from queue and delete the actual job
                    queue.connection.lrem(queue.key, 0, job.id)
                    job.delete()
                messages.info(request, f'You have successfully deleted {len(job_ids)} jobs!')
            elif request.POST['action'] == 'requeue':
                requeued = 0
                rejected = 0
                for job_id in job_ids:
                    try:
                        job = queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
                    except NoSuchJobError:
                        continue
                    try:
                        _requeue_job(queue, job)
                    except ValueError:
                        # Nothing to requeue for this job. Report it at the end rather than
                        # abandoning the rest of the batch.
                        rejected += 1
                        continue
                    requeued += 1
                messages.info(
                    request,
                    'You have successfully requeued %d job%s!' % (requeued, '' if requeued == 1 else 's'),
                )
                if rejected > 0:
                    suffix = '' if rejected == 1 else 's'
                    messages.error(request, f'{rejected} job{suffix} could not be requeued!')
            elif request.POST['action'] == 'stop':
                stopped, failed_to_stop = stop_jobs(queue, job_ids)
                if len(stopped) > 0:
                    messages.info(request, 'You have successfully stopped %d jobs!' % len(stopped))
                if len(failed_to_stop) > 0:
                    messages.error(request, '%d jobs failed to stop!' % len(failed_to_stop))

    return redirect(next_url)


@never_cache
@staff_member_required
def enqueue_job(request: HttpRequest, connection_index: int, queue_name: str, job_id: str) -> HttpResponse:
    """Enqueue deferred jobs"""
    queue = _get_queue(connection_index, queue_name)
    job = queue.job_class.fetch(job_id, connection=queue.connection, serializer=queue.serializer)

    if request.method == 'POST':
        try:
            _requeue_job(queue, job)
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            messages.info(request, f'You have successfully enqueued {job.id}')
        return redirect(rq_viewname(request, "job_detail"), connection_index, queue_name, job_id)

    context_data = {
        **each_context(request),
        'connection_index': connection_index,
        'job': job,
        'queue': queue,
    }
    return render(request, 'django_rq/delete_job.html', context_data)


@never_cache
@staff_member_required
@require_POST
def stop_job(request: HttpRequest, connection_index: int, queue_name: str, job_id: str) -> HttpResponse:
    """Stop started job"""
    queue = _get_queue(connection_index, queue_name)
    stopped, _ = stop_jobs(queue, job_id)
    if len(stopped) == 1:
        messages.info(request, f'You have successfully stopped {job_id}')
        return redirect(rq_viewname(request, "job_detail"), connection_index, queue_name, job_id)
    else:
        messages.error(request, f'Failed to stop {job_id}')
        return redirect(rq_viewname(request, "job_detail"), connection_index, queue_name, job_id)


@never_cache
@staff_member_required
def scheduler_jobs(request: HttpRequest, connection_index: int) -> HttpResponse:
    group = _get_connection_group(connection_index)
    # rq-scheduler keeps one schedule per database, so any of its queues will do.
    scheduler = get_scheduler(group.names[0], connection=group.connection)

    num_jobs = scheduler.count()
    page, page_range, offset = paginate(request, num_jobs)
    jobs = []

    if num_jobs > 0:
        jobs_times = scheduler.get_jobs(with_times=True, offset=offset, length=DEFAULT_ITEMS_PER_PAGE)
        for job, time in jobs_times:
            job.next_run = time
            # Only queues configured on this connection have dashboard pages to link to.
            job.origin_configured = job.origin in group.names
            if 'cron_string' in job.meta:
                job.schedule = f"cron: '{job.meta['cron_string']}'"
            elif 'interval' in job.meta:
                job.schedule = f"interval: {job.meta['interval']}"
                if 'repeat' in job.meta:
                    job.schedule += f" repeat: {job.meta['repeat']}"
            else:
                job.schedule = 'unknown'
            jobs.append(job)

    context_data = {
        **each_context(request),
        'scheduler': scheduler,
        'connection_index': connection_index,
        'jobs': jobs,
        'num_jobs': num_jobs,
        'page': page,
        'page_range': page_range,
    }
    return render(request, 'django_rq/scheduler.html', context_data)
