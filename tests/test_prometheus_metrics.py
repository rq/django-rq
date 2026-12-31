from unittest import skipIf
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import override_settings
from django.test.client import Client
from django.urls import NoReverseMatch, reverse

from django_rq import get_queue, thread_queue
from django_rq.workers import get_worker

from .base import DjangoRQTestCase
from .fixtures import access_self, failing_job
from .redis_config import REDIS_CONFIG_1

try:
    import prometheus_client
except ImportError:
    prometheus_client = None

RQ_QUEUES = {
    'default': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
    },
}


@skipIf(prometheus_client is None, 'prometheus_client is required')
@override_settings(
    ROOT_URLCONF='tests.default_with_custom_mount_urls',
    RQ={'AUTOCOMMIT': True}
)
class PrometheusTest(DjangoRQTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user('foo', password='pass')
        self.user.is_staff = True
        self.user.is_active = True
        self.user.save()
        self.client = Client()
        self.client.force_login(self.user)
        get_queue('default').connection.flushdb()
        # Clear thread_queue to prevent test pollution from tests with AUTOCOMMIT=False
        thread_queue.clear()

    def assertMetricsContain(self, lines):
        for prefix in ('admin:django_rq_', 'django_rq:'):
            response = self.client.get(reverse(f'{prefix}metrics'))
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(lines, set(response.content.decode('utf-8').splitlines()))

    @override_settings(
        RQ_QUEUES={
            **RQ_QUEUES,
            'url': {'URL': f'redis://{REDIS_CONFIG_1.host}:{REDIS_CONFIG_1.port}/{REDIS_CONFIG_1.db}'},
        }
    )
    def test_metrics_count_workers_once_per_database(self):
        worker = get_worker('default', name='grouped')
        worker.register_birth()
        self.addCleanup(worker.register_death)

        response = self.client.get(reverse('django_rq:metrics'))
        self.assertEqual(response.status_code, 200)
        lines = response.content.decode('utf-8').splitlines()
        self.assertEqual(lines.count('rq_workers{name="grouped",queues="default",state="?"} 1.0'), 1)
        for queue_name in ('default', 'url'):
            self.assertIn(f'rq_jobs{{queue="{queue_name}",status="queued"}} 0.0', lines)

    @patch('django_rq.settings.QUEUES', RQ_QUEUES)
    @patch('django_rq.stats_views.registry', None)
    def test_metric_name_filter_is_request_local(self):
        worker = get_worker('default', name='filtered')
        worker.register_birth()
        self.addCleanup(worker.register_death)

        url = reverse('django_rq:metrics')
        jobs = self.client.get(url, {'name[]': 'rq_jobs'})
        self.assertContains(jobs, '# HELP rq_jobs ')
        self.assertNotContains(jobs, '# HELP rq_workers ')

        full = self.client.get(url)
        self.assertContains(full, '# HELP rq_workers ')
        workers = self.client.get(url, {'name[]': 'rq_workers'})
        self.assertContains(workers, '# HELP rq_workers ')
        self.assertNotContains(workers, '# HELP rq_jobs ')

    @patch('django_rq.settings.QUEUES', RQ_QUEUES)
    def test_metrics_default(self):
        self.assertMetricsContain(
            {
                '# HELP rq_jobs RQ jobs by status',
                'rq_jobs{queue="default",status="queued"} 0.0',
                'rq_jobs{queue="default",status="started"} 0.0',
                'rq_jobs{queue="default",status="finished"} 0.0',
                'rq_jobs{queue="default",status="failed"} 0.0',
                'rq_jobs{queue="default",status="deferred"} 0.0',
                'rq_jobs{queue="default",status="scheduled"} 0.0',
            }
        )

    @patch('django_rq.settings.QUEUES', RQ_QUEUES)
    def test_metrics_with_jobs(self):
        queue = get_queue('default')
        queue.enqueue(failing_job)

        for _ in range(10):
            queue.enqueue(access_self)

        worker = get_worker('default', name='test_worker')
        worker.register_birth()

        # override worker registration to effectively simulate non burst mode
        register_death = worker.register_death
        worker.register_birth = worker.register_death = lambda: None  # type: ignore[method-assign]

        try:
            self.assertMetricsContain(
                {
                    # job information
                    '# HELP rq_jobs RQ jobs by status',
                    'rq_jobs{queue="default",status="queued"} 11.0',
                    'rq_jobs{queue="default",status="started"} 0.0',
                    'rq_jobs{queue="default",status="finished"} 0.0',
                    'rq_jobs{queue="default",status="failed"} 0.0',
                    'rq_jobs{queue="default",status="deferred"} 0.0',
                    'rq_jobs{queue="default",status="scheduled"} 0.0',
                    # worker information
                    '# HELP rq_workers RQ workers',
                    'rq_workers{name="test_worker",queues="default",state="?"} 1.0',
                    '# HELP rq_job_successful_total RQ successful job count',
                    'rq_job_successful_total{name="test_worker",queues="default"} 0.0',
                    '# HELP rq_job_failed_total RQ failed job count',
                    'rq_job_failed_total{name="test_worker",queues="default"} 0.0',
                    '# HELP rq_working_seconds_total RQ total working time',
                    'rq_working_seconds_total{name="test_worker",queues="default"} 0.0',
                }
            )

            worker.work(burst=True, max_jobs=4)
            self.assertMetricsContain(
                {
                    # job information
                    'rq_jobs{queue="default",status="queued"} 7.0',
                    'rq_jobs{queue="default",status="finished"} 3.0',
                    'rq_jobs{queue="default",status="failed"} 1.0',
                    # worker information
                    'rq_workers{name="test_worker",queues="default",state="idle"} 1.0',
                    'rq_job_successful_total{name="test_worker",queues="default"} 3.0',
                    'rq_job_failed_total{name="test_worker",queues="default"} 1.0',
                }
            )

            worker.work(burst=True)
            self.assertMetricsContain(
                {
                    # job information
                    'rq_jobs{queue="default",status="queued"} 0.0',
                    'rq_jobs{queue="default",status="finished"} 10.0',
                    'rq_jobs{queue="default",status="failed"} 1.0',
                    # worker information
                    'rq_workers{name="test_worker",queues="default",state="idle"} 1.0',
                    'rq_job_successful_total{name="test_worker",queues="default"} 10.0',
                    'rq_job_failed_total{name="test_worker",queues="default"} 1.0',
                }
            )
        finally:
            register_death()


@skipIf(prometheus_client is not None, 'prometheus_client is installed')
@override_settings(ROOT_URLCONF='tests.default_with_custom_mount_urls')
class NoPrometheusTest(DjangoRQTestCase):
    def test_no_metrics_without_prometheus_client(self):
        with self.assertRaises(NoReverseMatch):
            reverse('admin:django_rq_metrics')

        with self.assertRaises(NoReverseMatch):
            reverse('django_rq:metrics')
