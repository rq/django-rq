from django.db import models

from .queues import get_commit_mode

# Validate the global mode at startup even if individual queues override it.
get_commit_mode()


class Dashboard(models.Model):
    """
    Admin-only model for Django-RQ dashboard integration.
    """

    class Meta:
        managed = False  # No database table - admin integration only
        default_permissions = ()
        permissions = (
            ('admin', 'Access admin page'),
        )
        verbose_name = 'Django-RQ'
        verbose_name_plural = 'Django-RQ'
