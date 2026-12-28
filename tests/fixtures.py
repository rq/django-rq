from threading import Thread

from django.db import connection
from rq import get_current_job
from rq.job import Job
from rq.worker import Worker

from django_rq.queues import DjangoRQ


class DummyJob(Job):
    pass


class DummyQueue(DjangoRQ):
    """Just Fake class for the following test"""


class DummyWorker(Worker):
    pass


try:
    from rq_scheduler import Scheduler

    class DummyScheduler(Scheduler):
        pass

except ImportError:
    pass


def access_self():
    job = get_current_job()
    assert job
    return job.id


def failing_job():
    raise ValueError


def say_hello(name='World'):
    """Simple test function for cron job testing."""
    return f"Hello, {name}!"


def run_sql_query():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 'printed by --print-sql'")


def run_sql_query_in_thread():
    def run():
        try:
            run_sql_query()
        finally:
            connection.close()

    thread = Thread(target=run)
    thread.start()
    thread.join()
