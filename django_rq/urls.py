from collections.abc import Callable
from urllib.parse import quote, unquote

from django.urls import URLPattern, path, re_path, register_converter

from . import cron_views, stats_views, views
from .contrib.prometheus import RQCollector


class QueueNameConverter:
    """Matches a queue name in one path segment, even when the name contains `/`.

    `to_url` encodes `/` as `%2F`, and `reverse()` then escapes the `%`, giving `%252F`. The
    double encoding matters: WSGI servers decode a URL once before routing, so a single `%2F`
    would arrive as `/` and not match.
    """

    regex = '[^/]+'

    def to_python(self, value: str) -> str:
        return unquote(value)

    def to_url(self, value: str) -> str:
        return quote(value, safe='')


register_converter(QueueNameConverter, 'rq_queue')


def get_api_urlpatterns(name_prefix: str = '') -> list[URLPattern]:
    """
    Get URL patterns for views that have their own authentication (API tokens).

    These views should NOT be wrapped with admin_view because they support
    API token authentication that must work without Django session auth.

    Returns:
        List of URL patterns for API-authenticated views.
    """
    # Conditional metrics view (only if prometheus_client is installed)
    metrics_view = (
        [
            re_path(r'^metrics/?$', stats_views.prometheus_metrics, name=f'{name_prefix}metrics'),
        ]
        if RQCollector is not None
        else []
    )

    return [
        # Stats JSON (supports API token authentication)
        re_path(r'^stats.json/?$', stats_views.stats_json, name=f'{name_prefix}home_json'),
        re_path(r'^stats.json/(?P<token>[\w]+)?/?$', stats_views.stats_json, name=f'{name_prefix}home_json'),
        # Prometheus metrics (supports API token authentication)
        *metrics_view,
    ]


def get_admin_urlpatterns(name_prefix: str = '', view_wrapper: Callable | None = None) -> list[URLPattern]:
    """
    Get URL patterns for views that should be wrapped with admin authentication.

    Args:
        view_wrapper: Optional function to wrap each view (e.g., admin_site.admin_view).

    Returns:
        List of URL patterns for admin-authenticated views.
    """

    def maybe_wrap(view: Callable) -> Callable:
        """Apply wrapper if provided, otherwise return view as-is"""
        return view_wrapper(view) if view_wrapper else view

    return [
        # Dashboard
        path('', maybe_wrap(stats_views.stats), name=f'{name_prefix}home'),
        # Queue views. A queue name is only unique within one Redis database, so queues are
        # addressed by the database's index in get_connection_groups() plus the name.
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/',
            maybe_wrap(views.jobs),
            name=f'{name_prefix}jobs',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/details/',
            maybe_wrap(views.queue_details),
            name=f'{name_prefix}queue_details',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/finished/',
            maybe_wrap(views.finished_jobs),
            name=f'{name_prefix}finished_jobs',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/failed/',
            maybe_wrap(views.failed_jobs),
            name=f'{name_prefix}failed_jobs',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/failed/clear/',
            maybe_wrap(views.delete_failed_jobs),
            name=f'{name_prefix}delete_failed_jobs',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/scheduled/',
            maybe_wrap(views.scheduled_jobs),
            name=f'{name_prefix}scheduled_jobs',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/started/',
            maybe_wrap(views.started_jobs),
            name=f'{name_prefix}started_jobs',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/deferred/',
            maybe_wrap(views.deferred_jobs),
            name=f'{name_prefix}deferred_jobs',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/empty/',
            maybe_wrap(views.clear_queue),
            name=f'{name_prefix}clear',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/requeue-all/',
            maybe_wrap(views.requeue_all),
            name=f'{name_prefix}requeue_all',
        ),
        # Bulk actions
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/confirm-action/',
            maybe_wrap(views.confirm_action),
            name=f'{name_prefix}confirm_action',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/actions/',
            maybe_wrap(views.actions),
            name=f'{name_prefix}actions',
        ),
        # Job detail and actions. Listed after the queue routes above, which win for a job whose
        # id equals one of their suffixes, e.g. `details`.
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/<str:job_id>/',
            maybe_wrap(views.job_detail),
            name=f'{name_prefix}job_detail',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/<str:job_id>/results/<str:result_id>/',
            maybe_wrap(views.result_detail),
            name=f'{name_prefix}result_detail',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/<str:job_id>/delete/',
            maybe_wrap(views.delete_job),
            name=f'{name_prefix}delete_job',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/<str:job_id>/requeue/',
            maybe_wrap(views.requeue_job_view),
            name=f'{name_prefix}requeue_job',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/<str:job_id>/enqueue/',
            maybe_wrap(views.enqueue_job),
            name=f'{name_prefix}enqueue_job',
        ),
        path(
            'connections/<int:connection_index>/queues/<rq_queue:queue_name>/<str:job_id>/stop/',
            maybe_wrap(views.stop_job),
            name=f'{name_prefix}stop_job',
        ),
        # Rate limits and workers sit outside the queue prefix, where `.../queues/default/rate-limits/delete/`
        # would match the delete route for a job with id `rate-limits`.
        # `path` rather than `str` because a rate limit key is user supplied and may contain slashes.
        path(
            'connections/<int:connection_index>/rate-limits/<path:rate_limit_key>/',
            maybe_wrap(views.rate_limit_detail),
            name=f'{name_prefix}rate_limit_detail',
        ),
        # Workers are listed per queue, since the view filters a database's workers by queue name.
        path(
            'connections/<int:connection_index>/workers/<rq_queue:queue_name>/',
            maybe_wrap(views.workers),
            name=f'{name_prefix}workers',
        ),
        path(
            'connections/<int:connection_index>/workers/<rq_queue:queue_name>/<str:key>/',
            maybe_wrap(views.worker_details),
            name=f'{name_prefix}worker_details',
        ),
        # Schedulers. rq-scheduler keeps one schedule per Redis database.
        path(
            'connections/<int:connection_index>/scheduler/',
            maybe_wrap(views.scheduler_jobs),
            name=f'{name_prefix}scheduler_jobs',
        ),
        path(
            'connections/<int:connection_index>/cron-schedulers/<str:scheduler_name>/',
            maybe_wrap(cron_views.cron_scheduler_detail),
            name=f'{name_prefix}cron_scheduler_detail',
        ),
        # `path` rather than `str` because a cron job's name is user supplied and may contain slashes
        path(
            'connections/<int:connection_index>/cron-schedulers/<str:scheduler_name>/jobs/<path:cron_job_name>/',
            maybe_wrap(cron_views.cron_job_detail),
            name=f'{name_prefix}cron_job_detail',
        ),
    ]


# Standalone URL patterns (for use with include('django_rq.urls'))
# Combines both API and admin patterns without wrapping
app_name = "django_rq"
urlpatterns = get_api_urlpatterns() + get_admin_urlpatterns()
