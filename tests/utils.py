from rq.exceptions import NoSuchJobError
from rq.job import Job

from django_rq.connection_utils import get_connection_groups


def get_connection_index(name='default'):
    """Returns the position in get_connection_groups() of the Redis database the named queue uses."""
    for index, group in enumerate(get_connection_groups()):
        if name in group.names:
            return index
    raise ValueError(f'Queue {name!r} is not configured')


def flush_registry(registry):
    """Helper function to flush a registry and delete all jobs in it."""
    connection = registry.connection
    for job_id in registry.get_job_ids():
        connection.zrem(registry.key, job_id)
        try:
            job = Job.fetch(job_id, connection=connection)
            job.delete()
        except NoSuchJobError:
            pass
