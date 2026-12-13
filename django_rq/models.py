from django.core.signals import got_request_exception, request_finished
from django.db import models

from . import thread_queue
from .queues import get_commit_mode

# Wire up request finished/exception signal only for the request_finished mode
if get_commit_mode() == 'request_finished':
    request_finished.connect(thread_queue.commit)
    got_request_exception.connect(thread_queue.clear)


class DashboardManager(models.Manager):
    """
    Return empty querysets: the Dashboard model has no database table.

    Code that goes through every model, such as ``manage.py dumpdata``, would
    otherwise query the missing ``django_rq_dashboard`` table and fail.
    """

    def get_queryset(self):
        return super().get_queryset().none()


class Dashboard(models.Model):
    """
    Admin-only model for Django-RQ dashboard integration.
    """

    objects = DashboardManager()

    class Meta:
        managed = False  # No database table - admin integration only
        base_manager_name = 'objects'  # Also used by `dumpdata --all`
        default_permissions = ()
        permissions = (
            ('admin', 'Access admin page'),
        )
        verbose_name = 'Django-RQ'
        verbose_name_plural = 'Django-RQ'
