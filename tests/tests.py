import datetime
import gc
import io
import logging
import os
import sys
import tempfile
import time
import weakref
from typing import Any, cast
from unittest import mock, skipIf
from unittest.mock import PropertyMock, patch
from uuid import uuid4

import rq
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection
from django.db.backends.signals import connection_created
from django.test import override_settings
from django.urls import reverse
from django.utils.safestring import SafeString
from rq import Queue
from rq.job import Job
from rq.registry import FinishedJobRegistry
from rq.serializers import DefaultSerializer, JSONSerializer
from rq.suspension import is_suspended
from rq.worker import Worker

from django_rq import thread_queue
from django_rq.connection_utils import get_connection
from django_rq.decorators import job
from django_rq.jobs import get_job_class
from django_rq.management.commands import rqworker
from django_rq.queues import DjangoRQ, get_queue, get_queue_by_connection, get_queues
from django_rq.templatetags.django_rq import force_escape, job_status, timestamp_tooltip, to_localtime
from django_rq.utils import get_displayable_connection_kwargs, get_scheduler_pid, print_sql_queries
from django_rq.workers import get_worker, get_worker_class
from tests.base import DjangoRQTestCase
from tests.fixtures import DummyJob, DummyQueue, DummyWorker, access_self, run_sql_query, run_sql_query_in_thread, say_hello
from tests.redis_config import REDIS_CONFIG_1

try:
    from rq_scheduler import Scheduler

    from django_rq.queues import get_scheduler
    from tests.fixtures import DummyScheduler

    RQ_SCHEDULER_INSTALLED = True
except ImportError:
    RQ_SCHEDULER_INSTALLED = False

QUEUES = settings.RQ_QUEUES


def divide(a, b):
    return a / b


def long_running_job(timeout=10):
    time.sleep(timeout)
    return 'Done sleeping...'


class RqStatsTest(DjangoRQTestCase):
    @override_settings(
        RQ_QUEUES={
            'default': {
                'DB': REDIS_CONFIG_1.db,
                'HOST': REDIS_CONFIG_1.host,
                'PORT': REDIS_CONFIG_1.port,
            }
        }
    )
    def test_get_connection_default(self):
        """
        Test that rqstats returns the right statistics
        """
        # Only to make sure it doesn't crash
        call_command('rqstats')
        call_command('rqstats', '-j')
        call_command('rqstats', '-y')


class DisplayableConnectionKwargsTest(DjangoRQTestCase):
    def test_returns_tcp_address_without_credentials(self):
        queue = get_queue('url')
        self.assertEqual(queue.connection.connection_pool.connection_kwargs.get('password'), 'password')
        self.assertEqual(
            get_displayable_connection_kwargs(queue),
            {'host': 'host', 'port': 1234, 'db': 4},
        )

    def test_returns_sentinel_address(self):
        queue = get_queue('sentinel')
        config = settings.RQ_QUEUES['sentinel']
        self.assertEqual(
            get_displayable_connection_kwargs(queue),
            {
                'db': config['DB'],
                'service_name': config['MASTER_NAME'],
                'sentinels': sorted(config['SENTINELS']),
            },
        )



@override_settings(RQ={'AUTOCOMMIT': True})
class QueuesTest(DjangoRQTestCase):
    @override_settings(
        RQ_QUEUES={
            'z-default': QUEUES['default'],
            'a-custom': {**QUEUES['test1'], 'ASYNC': False, 'USERNAME': 'first'},
            # Same database as `a-custom`, so the same group, but its own credentials.
            'b-second': {**QUEUES['test1'], 'USERNAME': 'second'},
        }
    )
    def test_get_queue_by_connection(self):
        """Resolves a name on its own connection only, keeping the queue's configuration."""
        # Groups are ordered by first queue name, so `a-custom`'s database comes first.
        queue = get_queue_by_connection(0, 'a-custom')
        self.assertIsInstance(queue, DummyQueue)
        self.assertFalse(queue.is_async)
        self.assertEqual(queue._default_timeout, 400)

        queue = get_queue_by_connection(0, 'b-second')
        self.assertEqual(queue.connection.connection_pool.connection_kwargs['username'], 'second')

        with self.assertRaises(KeyError):
            get_queue_by_connection(0, 'z-default')

    def test_get_queue_default(self):
        """
        Test that get_queue use the right parameters for `default`
        connection.
        """
        config = QUEUES['default']
        queue = get_queue('default')
        self.assertEqual(queue.name, 'default')
        self.assert_connection_kwargs(queue.connection, config)

    def test_get_queue_url(self):
        """
        Test that get_queue use the right parameters for queues using URL for
        connection.
        """
        queue = get_queue('url')
        self.assertEqual(queue.name, 'url')
        self.assert_connection_kwargs(queue.connection, {
            'host': 'host',
            'port': 1234,
            'db': 4,
            'password': 'password'
        })

    def test_get_queue_url_with_db(self):
        """
        Test that get_queue use the right parameters for queues using URL for
        connection, where URL contains the db number (either as querystring
        or path segment).
        """
        queue = get_queue('url_with_db')
        self.assertEqual(queue.name, 'url_with_db')
        self.assert_connection_kwargs(queue.connection, {
            'host': 'host',
            'port': 1234,
            'db': 5,
            'password': 'password'
        })

    def test_get_queue_url_with_db_default(self):
        """
        Test that get_queue use the right parameters for queues using URL for
        connection, where no DB given and URL does not contain the db number
        (redis-py defaults to 0, should not break).
        """
        queue = get_queue('url_default_db')
        self.assertEqual(queue.name, 'url_default_db')
        self.assert_connection_kwargs(queue.connection, {
            'host': 'host',
            'port': 1234,
            'db': None,
            'password': 'password'
        })

    def test_get_queue_test(self):
        """
        Test that get_queue use the right parameters for `test`
        connection.
        """
        config = QUEUES['test']
        queue = get_queue('test')
        self.assertEqual(queue.name, 'test')
        self.assert_connection_kwargs(queue.connection, config)

    def test_get_queues_same_connection(self):
        """
        Checks that getting queues with the same redis connection is ok.
        """
        self.assertEqual(get_queues('test', 'test2'), [get_queue('test'), get_queue('test2')])

    def test_get_queues_different_connections(self):
        """
        Checks that getting queues with different redis connections raise
        an exception.
        """
        self.assertRaises(ValueError, get_queues, 'default', 'test')

    def test_get_queues_different_classes(self):
        """
        Checks that getting queues with different classes (defined in configuration)
        raises an exception.
        """
        self.assertRaises(ValueError, get_queues, 'test', 'test1')

    def test_pass_queue_via_commandline_args(self):
        """
        Checks that passing queues via commandline arguments works
        """
        queue_names = ['django_rq_test', 'django_rq_test2']
        jobs: list[Any] = []
        for queue_name in queue_names:
            queue = get_queue(queue_name)
            jobs.append(
                {
                    'job': queue.enqueue(divide, 42, 1),
                    'finished_job_registry': FinishedJobRegistry(queue.name, queue.connection),
                }
            )

        call_command('rqworker', *queue_names, burst=True)

        for job in jobs:
            self.assertTrue(job['job'].is_finished)
            self.assertIn(job['job'].id, job['finished_job_registry'].get_job_ids())

        # Test with rqworker-pool command
        jobs: list[Any] = []
        for queue_name in queue_names:
            queue = get_queue(queue_name)
            jobs.append(
                {
                    'job': queue.enqueue(divide, 42, 1),
                    'finished_job_registry': FinishedJobRegistry(queue.name, queue.connection),
                }
            )

        call_command('rqworker-pool', *queue_names, burst=True)

        for job in jobs:
            self.assertTrue(job['job'].is_finished)
            self.assertIn(job['job'].id, job['finished_job_registry'].get_job_ids())

    # @mock.patch('django_rq.management.commands.rqworker.Connection')
    # def test_connection_error(self, mocked):
    #     """Check that redis ConnectionErrors are handled correctly."""
    #     mocked.side_effect = ConnectionError("Unable to connect")
    #     queue_names = ['django_rq_test']
    #     with self.assertRaises(SystemExit):
    #         call_command('rqworker', *queue_names)

    def test_async(self):
        """
        Checks whether asynchronous settings work
        """
        # Make sure is_async is not set by default
        default_queue = get_queue('default')
        self.assertTrue(default_queue._is_async)

        # Make sure is_async override works
        default_queue_is_async = get_queue('default', is_async=False)
        self.assertFalse(default_queue_is_async._is_async)

        # Make sure old keyword argument 'async' works for backwards
        # compatibility with code expecting older versions of rq or django-rq.
        # Note 'async' is a reserved keyword in Python >= 3.7.
        default_queue_async = get_queue('default', **cast(dict[str, Any], {'async': False}))
        self.assertFalse(default_queue_async._is_async)

        # Make sure is_async setting works
        async_queue = get_queue('async')
        self.assertFalse(async_queue._is_async)

    @override_settings(RQ={'AUTOCOMMIT': False})
    def test_autocommit(self):
        """
        Checks whether autocommit is set properly.
        """
        with self.assertWarns(DeprecationWarning):
            queue = get_queue(autocommit=True)
        self.assertEqual(queue._commit_mode, 'auto')
        with self.assertWarns(DeprecationWarning):
            queue = get_queue(autocommit=False)
        self.assertEqual(queue._commit_mode, 'request_finished')
        # Falls back to default AUTOCOMMIT mode
        queue = get_queue()
        self.assertEqual(queue._commit_mode, 'request_finished')

        queue = get_queue(commit_mode='auto')
        self.assertEqual(queue._commit_mode, 'auto')
        queue = get_queue(commit_mode='request_finished')
        self.assertEqual(queue._commit_mode, 'request_finished')
        queue = get_queue(commit_mode='on_db_commit')
        self.assertEqual(queue._commit_mode, 'on_db_commit')
        with self.assertRaises(ImproperlyConfigured):
            get_queue(commit_mode='later')

        with self.assertWarns(DeprecationWarning):
            queues = get_queues(autocommit=True)
        self.assertEqual(queues[0]._commit_mode, 'auto')
        with self.assertWarns(DeprecationWarning):
            queues = get_queues(autocommit=False)
        self.assertEqual(queues[0]._commit_mode, 'request_finished')
        queues = get_queues()
        self.assertEqual(queues[0]._commit_mode, 'request_finished')

    def test_default_timeout(self):
        """Ensure DEFAULT_TIMEOUT are properly parsed."""
        queue = get_queue()
        self.assertEqual(queue._default_timeout, 500)
        queue = get_queue('test1')
        self.assertEqual(queue._default_timeout, 400)

    def test_get_queue_serializer(self):
        """
        Test that the correct serializer is set on the queue.
        """
        queue = get_queue('test_serializer')
        self.assertEqual(queue.name, 'test_serializer')
        self.assertEqual(queue.serializer, rq.serializers.JSONSerializer)

    @override_settings(RQ={'COMMIT_MODE': 'auto', 'DEFAULT_RESULT_TTL': 30})
    def test_default_result_ttl(self):
        """Every enqueue method applies DEFAULT_RESULT_TTL from RQ_QUEUES, then from RQ."""
        queue, delay = get_queue('test3'), datetime.timedelta(minutes=1)
        self.assertEqual(queue.enqueue(say_hello).result_ttl, 800)
        self.assertEqual(queue.enqueue_in(delay, say_hello).result_ttl, 800)
        self.assertEqual(queue.enqueue_many([Queue.prepare_data(say_hello)])[0].result_ttl, 800)
        self.assertEqual(queue.enqueue(say_hello, result_ttl=5).result_ttl, 5)
        self.assertEqual(queue.create_job(say_hello, None, None, None, 5).result_ttl, 5)
        self.assertEqual(get_queue('test').enqueue(say_hello).result_ttl, 30)
        queue = DjangoRQ('not_in_settings', connection=get_connection())
        self.assertEqual(queue.enqueue_in(delay, say_hello).result_ttl, 30)


@override_settings(RQ={'AUTOCOMMIT': True})
class DecoratorTest(DjangoRQTestCase):
    def test_job_decorator(self):
        # Ensure that decorator passes in the right queue from settings.py
        queue_name = 'test3'

        @job(queue_name)
        def test():
            pass

        result = test.delay()
        self.assertEqual(result.origin, queue_name)
        result.delete()

    def test_job_decorator_default(self):
        # Ensure that decorator passes in the right queue from settings.py
        @job
        def test():
            pass

        result = test.delay()
        self.assertEqual(result.origin, 'default')
        result.delete()

    @override_settings(RQ={'AUTOCOMMIT': True, 'DEFAULT_RESULT_TTL': 60})
    def test_job_decorator_with_result_ttl(self):
        # Ensure that decorator result_ttl override the queue DEFAULT_RESULT_TTL and
        # RQ DEFAULT_RESULT_TTL when available
        queue_name = 'test3'
        config = QUEUES[queue_name]

        @job(queue_name, result_ttl=674)
        def test():
            pass

        result = test.delay()
        self.assertEqual(result.result_ttl, 674)
        self.assertNotEqual(config['DEFAULT_RESULT_TTL'], 674)
        result.delete()

    @override_settings(RQ={'AUTOCOMMIT': True, 'DEFAULT_RESULT_TTL': 60})
    def test_job_decorator_queue_result_ttl(self):
        # Ensure the queue DEFAULT_RESULT_TTL is used when the result_ttl is not passed
        queue_name = 'test3'
        config = QUEUES[queue_name]

        @job(queue_name)
        def test():
            pass

        result = test.delay()
        self.assertEqual(result.result_ttl, config['DEFAULT_RESULT_TTL'])
        self.assertNotEqual(config['DEFAULT_RESULT_TTL'], 60)
        result.delete()

    @override_settings(RQ={'AUTOCOMMIT': True, 'DEFAULT_RESULT_TTL': 60})
    def test_job_decorator_queue_without_result_ttl(self):
        # Ensure the RQ DEFAULT_RESULT_TTL is used when the result_ttl is not passed and
        # the queue does not have it either
        queue_name = 'django_rq_test'
        config = QUEUES[queue_name]

        @job(queue_name)
        def test():
            pass

        result = test.delay()
        self.assertIsNone(config.get('DEFAULT_RESULT_TTL'))
        self.assertEqual(result.result_ttl, 60)
        result.delete()

    @override_settings(RQ={'AUTOCOMMIT': True, 'DEFAULT_RESULT_TTL': 60})
    def test_job_decorator_queue_object_result_ttl(self):
        # Ensure the queue's DEFAULT_RESULT_TTL is used when a Queue object is
        # passed to the decorator (not 'default' queue's TTL)
        queue_name = 'test3'
        config = QUEUES[queue_name]
        queue = get_queue(queue_name)

        @job(queue)
        def test():
            pass

        result = test.delay()
        self.assertEqual(result.origin, queue_name)
        self.assertEqual(result.result_ttl, config['DEFAULT_RESULT_TTL'])
        # make sure this test can actually catch the bug
        self.assertNotEqual(config['DEFAULT_RESULT_TTL'], QUEUES['default']['DEFAULT_RESULT_TTL'])
        result.delete()

        # A Queue object not in RQ_QUEUES must not raise and falls back to the default queue's TTL
        queue = Queue('hello_world', connection=get_connection())

        @job(queue)
        def test():
            pass

        result = test.delay()
        self.assertEqual(result.result_ttl, QUEUES['default']['DEFAULT_RESULT_TTL'])
        result.delete()

    def test_job_decorator_default_queue_result_ttl(self):
        # Ensure the default queue DEFAULT_RESULT_TTL is used when queue name is not passed

        @job
        def test():
            pass

        result = test.delay()
        self.assertEqual(result.result_ttl, QUEUES['default']['DEFAULT_RESULT_TTL'])
        result.delete()


@override_settings(RQ={'AUTOCOMMIT': True})
class WorkersTest(DjangoRQTestCase):
    def test_get_worker_default(self):
        """
        By default, ``get_worker`` should return worker for ``default`` queue.
        """
        worker = get_worker()
        queue = worker.queues[0]
        self.assertEqual(queue.name, 'default')

    def test_get_worker_specified(self):
        """
        Checks if a worker with specified queues is created when queue
        names are given.
        """
        w = get_worker('test3')
        self.assertEqual(len(w.queues), 1)
        queue = w.queues[0]
        self.assertEqual(queue.name, 'test3')

    def test_get_worker_custom_classes(self):
        w = get_worker(
            job_class='tests.fixtures.DummyJob',
            queue_class='tests.fixtures.DummyQueue',
            worker_class='tests.fixtures.DummyWorker',
        )
        self.assertIs(w.job_class, DummyJob)
        self.assertIsInstance(w.queues[0], DummyQueue)
        self.assertIsInstance(w, DummyWorker)

    def test_get_worker_custom_serializer(self):
        w = get_worker(
            serializer='rq.serializers.JSONSerializer',
        )
        self.assertEqual(w.serializer, JSONSerializer)

    def test_get_worker_default_serializer(self):
        w = get_worker()
        self.assertEqual(w.serializer, DefaultSerializer)

    def test_get_current_job(self):
        """
        Ensure that functions using RQ's ``get_current_job`` doesn't fail
        when run from rqworker (the job id is not in the failed queue).
        """
        queue = get_queue()
        job = queue.enqueue(access_self)
        call_command('rqworker', '--burst')
        failed_queue = Queue(name='failed', connection=queue.connection)
        self.assertFalse(job.id in failed_queue.job_ids)
        job.delete()

    @patch('django_rq.management.commands.rqworker.setup_loghandlers')
    def test_commandline_verbosity_affects_logging_level(self, setup_loghandlers_mock):
        expected_level = {
            0: 'WARNING',
            1: 'INFO',
            2: 'DEBUG',
            3: 'DEBUG',
        }
        for verbosity in [0, 1, 2, 3]:
            setup_loghandlers_mock.reset_mock()
            call_command('rqworker', verbosity=verbosity, burst=True)
            setup_loghandlers_mock.assert_called_once_with(expected_level[verbosity])

    def run_rqworker_and_capture_stderr(self, **options):
        # Work horses write to the file descriptor they inherit, so use a real file
        with tempfile.TemporaryFile('w+') as stderr:
            call_command('rqworker', burst=True, stderr=stderr, **options)
            stderr.seek(0)
            return stderr.read()

    def test_print_sql(self):
        for worker_class in ['rq.worker.Worker', 'rq.worker.SimpleWorker']:
            with self.subTest(worker_class=worker_class):
                job = get_queue().enqueue(run_sql_query)
                output = self.run_rqworker_and_capture_stderr(worker_class=worker_class, print_sql=True)
                self.assertTrue(job.is_finished)
                self.assertEqual(output.count("SELECT 'printed by --print-sql'"), 1)

    def test_print_sql_in_job_thread(self):
        job = get_queue().enqueue(run_sql_query_in_thread)
        output = self.run_rqworker_and_capture_stderr(print_sql=True)
        self.assertTrue(job.is_finished)
        self.assertEqual(output.count("SELECT 'printed by --print-sql'"), 1)

    def test_print_sql_does_not_keep_connections_of_threads(self):
        connections = []

        def add_connection(connection, **kwargs):
            connections.append(weakref.ref(connection))

        connection_created.connect(add_connection)
        self.addCleanup(connection_created.disconnect, add_connection)
        with print_sql_queries(io.StringIO()):
            run_sql_query_in_thread()
            gc.collect()
            self.assertEqual([ref() for ref in connections], [None])

    def test_print_sql_with_disabled_logger(self):
        logger = logging.getLogger('django.db.backends')
        get_queue().enqueue(run_sql_query)
        with patch.object(logger, 'disabled', True):
            output = self.run_rqworker_and_capture_stderr(print_sql=True)
            self.assertTrue(logger.disabled)
        self.assertEqual(output.count("SELECT 'printed by --print-sql'"), 1)

    def test_print_sql_is_off_by_default(self):
        job = get_queue().enqueue(run_sql_query)
        output = self.run_rqworker_and_capture_stderr()
        self.assertTrue(job.is_finished)
        self.assertNotIn("SELECT 'printed by --print-sql'", output)

    def test_print_sql_restores_logging(self):
        logger = logging.getLogger('django.db.backends')
        before = (logger.level, list(logger.handlers), connection.force_debug_cursor)
        self.run_rqworker_and_capture_stderr(print_sql=True)
        self.assertEqual((logger.level, logger.handlers, connection.force_debug_cursor), before)


@skipIf(RQ_SCHEDULER_INSTALLED is False, 'RQ Scheduler not installed')
class SchedulerTest(DjangoRQTestCase):
    def test_get_scheduler(self):
        """
        Ensure get_scheduler creates a scheduler instance with the right
        connection params for `test` queue.
        """
        config = QUEUES['test']
        scheduler = get_scheduler('test')
        self.assertEqual(scheduler.queue_name, 'test')
        self.assert_connection_kwargs(scheduler.connection, config)

    def test_get_scheduler_custom_connection(self):
        """
        Ensure get_scheduler respects the `connection` argument.
        """

        with get_connection('test') as connection:
            scheduler = get_scheduler('test', connection=connection)

            self.assertIs(scheduler.connection, connection)

    @patch('django_rq.management.commands.rqscheduler.get_scheduler')
    @patch('django_rq.management.commands.rqscheduler.setup_loghandlers')
    def test_commandline_verbosity_affects_logging_level(self, setup_loghandlers_mock, get_scheduler_mock):
        get_scheduler_mock.run.return_value = None
        expected_level = {
            0: 'WARNING',
            1: 'INFO',
            2: 'DEBUG',
            3: 'DEBUG',
        }
        for verbosity in [0, 1, 2, 3]:
            setup_loghandlers_mock.reset_mock()
            call_command('rqscheduler', verbosity=verbosity)
            setup_loghandlers_mock.assert_called_once_with(expected_level[verbosity])

    @override_settings(RQ={'SCHEDULER_CLASS': 'tests.fixtures.DummyScheduler'})
    def test_scheduler_default(self):
        """
        Scheduler class customization.
        """
        scheduler = get_scheduler('default')
        self.assertIsInstance(scheduler, DummyScheduler)

    @override_settings(RQ={'AUTOCOMMIT': True})
    def test_scheduler_default_timeout(self):
        """
        Ensure scheduler respects DEFAULT_RESULT_TTL value for `result_ttl` param.
        """
        scheduler = get_scheduler('test_scheduler')
        job = scheduler.enqueue_at(datetime.datetime.now() + datetime.timedelta(days=1), divide, 1, 1)
        self.assertTrue(job in scheduler.get_jobs())
        self.assertEqual(job.timeout, 400)
        job.delete()

    @override_settings(RQ={'AUTOCOMMIT': True, 'DEFAULT_RESULT_TTL': 5432})
    def test_scheduler_default_result_ttl(self):
        """
        Ensure scheduler respects DEFAULT_RESULT_TTL value for `result_ttl` param.
        """
        scheduler = get_scheduler('test_scheduler')
        job = scheduler.enqueue_at(datetime.datetime.now() + datetime.timedelta(days=1), divide, 1, 1)
        self.assertTrue(job in scheduler.get_jobs())
        self.assertEqual(job.result_ttl, 5432)
        job.delete()


class JobClassTest(DjangoRQTestCase):
    def test_default_job_class(self):
        job_class = get_job_class()
        self.assertIs(job_class, Job)

    @override_settings(RQ={'JOB_CLASS': 'tests.fixtures.DummyJob'})
    def test_custom_class(self):
        job_class = get_job_class()
        self.assertIs(job_class, DummyJob)

    def test_local_override(self):
        self.assertIs(get_job_class('tests.fixtures.DummyJob'), DummyJob)


class SuspendResumeTest(DjangoRQTestCase):
    def test_suspend_and_resume_commands(self):
        connection = get_connection()
        self.assertEqual(is_suspended(connection), 0)
        call_command('rqsuspend')
        self.assertEqual(is_suspended(connection), 1)
        call_command('rqresume')
        self.assertEqual(is_suspended(connection), 0)


class QueueClassTest(DjangoRQTestCase):
    def test_default_queue_class(self):
        queue = get_queue('test')
        self.assertIsInstance(queue, DjangoRQ)

    def test_for_queue(self):
        queue = get_queue('test1')
        self.assertIsInstance(queue, DummyQueue)

    def test_in_kwargs(self):
        queue = get_queue('test', queue_class=DummyQueue)
        self.assertIsInstance(queue, DummyQueue)


class WorkerClassTest(DjangoRQTestCase):
    def test_default_worker_class(self):
        worker = get_worker()
        self.assertIsInstance(worker, Worker)

    @override_settings(RQ={'WORKER_CLASS': 'tests.fixtures.DummyWorker'})
    def test_custom_class(self):
        worker = get_worker()
        self.assertIsInstance(worker, DummyWorker)

    def test_local_override(self):
        self.assertIs(get_worker_class('tests.fixtures.DummyWorker'), DummyWorker)


@override_settings(RQ={'AUTOCOMMIT': True})
class TemplateTagTest(DjangoRQTestCase):
    def test_job_status(self):
        queue = get_queue()
        job = queue.enqueue(say_hello)

        self.assertEqual(job_status(job), 'queued')

        queue.connection.hdel(job.key, 'status')
        self.assertEqual(job_status(job), 'unknown')

        queue.connection.delete(job.key)
        self.assertEqual(job_status(job), 'unknown')

    def test_to_localtime(self):
        with self.settings(TIME_ZONE='Asia/Jakarta'):
            queue = get_queue()
            job = queue.enqueue(access_self)
            time = to_localtime(job.created_at)

            self.assertIsNotNone(time.tzinfo)
            self.assertEqual(time.strftime("%z"), '+0700')

    def test_timestamp_tooltip(self):
        """Renders local time visibly with UTC in title; handles aware
        datetimes correctly; falsy input renders an em-dash."""
        import datetime as _dt

        # Naive UTC datetime → local time visible, UTC in tooltip.
        with self.settings(TIME_ZONE='Asia/Jakarta'):
            naive = _dt.datetime(2026, 4, 26, 17, 10, 24)
            html = timestamp_tooltip(naive)
            self.assertIn('<time', html)
            self.assertIn('datetime="2026-04-26T17:10:24+00:00"', html)
            self.assertIn('title="UTC: 2026-04-26 17:10:24"', html)
            # Asia/Jakarta is UTC+7 → visible value is 00:10:24 the next day.
            self.assertIn('>2026-04-27 00:10:24</time>', html)

        # Aware datetime is converted (not reinterpreted) on its way to UTC.
        with self.settings(TIME_ZONE='UTC'):
            tz = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
            aware = _dt.datetime(2026, 4, 26, 22, 40, 24, tzinfo=tz)  # 17:10:24 UTC
            html = timestamp_tooltip(aware)
            # The right UTC instant is 17:10:24, NOT 22:40:24 (the local clock).
            self.assertIn('title="UTC: 2026-04-26 17:10:24"', html)
            self.assertIn('>2026-04-26 17:10:24</time>', html)

        # Falsy input renders an em-dash placeholder.
        self.assertEqual(timestamp_tooltip(None), '—')
        self.assertEqual(timestamp_tooltip(''), '—')

    def test_force_escape_safe_string(self):
        html = "<h1>hello world</h1>"
        safe_string = SafeString(html)

        escaped_string = force_escape(safe_string)
        expected = "&lt;h1&gt;hello world&lt;/h1&gt;"

        self.assertEqual(escaped_string, expected)

    def test_force_escape_regular_string(self):
        html = "hello world"
        safe_string = SafeString(html)

        escaped_string = force_escape(safe_string)
        expected = "hello world"

        self.assertEqual(escaped_string, expected)


class SchedulerPIDTest(DjangoRQTestCase):
    @skipIf(RQ_SCHEDULER_INSTALLED is False, 'RQ Scheduler not installed')
    @override_settings(
        RQ_QUEUES={
            'scheduler_scheduler_active_test': {
                'DB': REDIS_CONFIG_1.db,
                'HOST': REDIS_CONFIG_1.host,
                'PORT': REDIS_CONFIG_1.port,
            }
        }
    )
    def test_scheduler_scheduler_pid_active(self):
        test_queue = 'scheduler_scheduler_active_test'
        scheduler = get_scheduler(test_queue)
        scheduler.register_birth()
        self.assertIs(get_scheduler_pid(get_queue(scheduler.queue_name)), False)
        scheduler.register_death()

    @skipIf(RQ_SCHEDULER_INSTALLED is False, 'RQ Scheduler not installed')
    @override_settings(
        RQ_QUEUES={
            'scheduler_scheduler_inactive_test': {
                'DB': REDIS_CONFIG_1.db,
                'HOST': REDIS_CONFIG_1.host,
                'PORT': REDIS_CONFIG_1.port,
            }
        }
    )
    def test_scheduler_scheduler_pid_inactive(self):
        test_queue = 'scheduler_scheduler_inactive_test'
        connection = get_connection(test_queue)
        connection.flushdb()  # flush is needed to isolate from other tests
        scheduler = get_scheduler(test_queue)
        scheduler.remove_lock()
        scheduler.register_death()  # will mark the scheduler as death so get_scheduler_pid will return None
        self.assertIs(get_scheduler_pid(get_queue(scheduler.queue_name)), False)

    @skipIf(RQ_SCHEDULER_INSTALLED is True, 'RQ Scheduler installed (no worker--with-scheduler)')
    @override_settings(
        RQ_QUEUES={
            'worker_scheduler_active_test': {
                'DB': REDIS_CONFIG_1.db,
                'HOST': REDIS_CONFIG_1.host,
                'PORT': REDIS_CONFIG_1.port,
            }
        }
    )
    def test_worker_scheduler_pid_active(self):
        '''get_scheduler_pid returns the PID of a running built-in RQ scheduler'''
        from rq.scheduler import RQScheduler

        test_queue = 'worker_scheduler_active_test'
        queue = get_queue(test_queue)
        scheduler = RQScheduler([queue.name], connection=queue.connection)
        scheduler.acquire_locks()
        scheduler.register_birth()
        try:
            self.assertEqual(get_scheduler_pid(queue), os.getpid())
        finally:
            scheduler.release_locks()
            scheduler.register_death()

    @skipIf(RQ_SCHEDULER_INSTALLED is True, 'RQ Scheduler installed (no worker--with-scheduler)')
    @override_settings(
        RQ_QUEUES={
            'worker_scheduler_inactive_test': {
                'DB': REDIS_CONFIG_1.db,
                'HOST': REDIS_CONFIG_1.host,
                'PORT': REDIS_CONFIG_1.port,
            }
        }
    )
    def test_worker_scheduler_pid_inactive(self):
        '''The worker works as scheduler too if RQ Scheduler not installed, and the pid scheduler_pid is correct'''
        test_queue = 'worker_scheduler_inactive_test'
        worker = get_worker(test_queue, name=uuid4().hex)
        worker.work(
            with_scheduler=False, burst=True
        )  # worker will not acquire lock, scheduler_pid should return None
        self.assertIsNone(get_scheduler_pid(worker.queues[0]))
