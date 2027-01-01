import re
import uuid
from datetime import datetime
from unittest import mock

from django.contrib.auth.models import User
from django.test import override_settings
from django.test.client import Client
from django.urls import reverse
from django.utils.html import escape
from rq.job import Job, JobStatus
from rq.registry import (
    DeferredJobRegistry,
    FailedJobRegistry,
    FinishedJobRegistry,
    ScheduledJobRegistry,
)

from django_rq import get_queue
from django_rq.connection_utils import get_connection_groups
from django_rq.workers import get_worker

from .base import DjangoRQTestCase
from .fixtures import DummyJob, access_self, failing_job, say_hello
from .redis_config import REDIS_CONFIG_1
from .utils import get_connection_index


@override_settings(RQ={'AUTOCOMMIT': True})
class ViewTest(DjangoRQTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user('foo', password='pass')
        self.user.is_staff = True
        self.user.is_active = True
        self.user.save()
        self.client = Client()
        self.client.login(username=self.user.username, password='pass')
        get_queue('django_rq_test').connection.flushdb()

    def test_jobs(self):
        """Jobs in queue are displayed properly"""
        queue = get_queue('default')
        job = queue.enqueue(access_self)
        connection_index = get_connection_index('default')
        response = self.client.get(reverse('admin:django_rq_jobs', args=[connection_index, 'default']))
        self.assertEqual(response.context['jobs'], [job])

    def test_queue_details(self):
        """Queue detail page renders queue summary with safe connection kwargs."""
        queue = get_queue('default')
        queue.enqueue(access_self)
        connection_index = get_connection_index('default')

        response = self.client.get(reverse('admin:django_rq_queue_details', args=[connection_index, 'default']))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['queue'], queue)
        self.assertEqual(response.context['connection_index'], connection_index)
        self.assertEqual(response.context['num_jobs'], 1)
        self.assertIn('host', response.context['connection_kwargs'])
        self.assertNotIn('password', response.context['connection_kwargs'])

    def test_queue_views_404_for_unknown_queue(self):
        """Queue views 404 for a bad connection index or a queue not configured on that connection."""
        # `test` is configured, but on REDIS_CONFIG_2 rather than `default`'s REDIS_CONFIG_1.
        default_connection = get_connection_index('default')
        self.assertNotEqual(get_connection_index('test'), default_connection)
        # Every queue view resolves its queue through the same helper, so one view covers them.
        for args in (
            [default_connection, 'test'],
            [default_connection, 'not-configured'],
            [len(get_connection_groups()), 'default'],
        ):
            response = self.client.get(reverse('admin:django_rq_queue_details', args=args))
            self.assertEqual(response.status_code, 404, args)

    @override_settings(
        RQ_QUEUES={
            name: {'HOST': REDIS_CONFIG_1.host, 'PORT': REDIS_CONFIG_1.port, 'DB': REDIS_CONFIG_1.db}
            for name in ('billing/eu', '50%off')
        }
    )
    def test_queue_names_with_url_reserved_characters(self):
        """The dashboard links to queues whose names contain `/` or `%`, and the links open them."""
        response = self.client.get(reverse('admin:django_rq_home'))
        for name in ('billing/eu', '50%off'):
            url = reverse('admin:django_rq_jobs', args=[get_connection_index(name), name])
            self.assertContains(response, url)
            self.assertEqual(self.client.get(url).context['queue'].name, name)

    def test_job_details(self):
        """Job data is displayed properly"""
        queue = get_queue('default')
        job = queue.enqueue(access_self)
        connection_index = get_connection_index('default')

        url = reverse('admin:django_rq_job_detail', args=[connection_index, 'default', job.id])
        response = self.client.get(url)
        self.assertEqual(response.context['job'], job)

        # This page shouldn't fail when job.data is corrupt
        queue.connection.hset(job.key, 'data', 'unpickleable data')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'DeserializationError')

    @override_settings(RQ={'AUTOCOMMIT': True, 'JOB_CLASS': 'tests.fixtures.DummyJob'})
    def test_job_details_use_configured_job_class(self):
        queue = get_queue('default')
        parent = queue.enqueue(say_hello)
        job = queue.enqueue(say_hello, depends_on=parent)
        queue.enqueue(say_hello, depends_on=job)

        url = reverse('admin:django_rq_job_detail', args=[get_connection_index('default'), queue.name, job.id])
        response = self.client.get(url)

        self.assertIsInstance(response.context['job'], DummyJob)
        self.assertIsInstance(response.context['dependencies'][0][1], DummyJob)
        self.assertIsInstance(response.context['dependents'][0][1], DummyJob)

    @override_settings(RQ={'AUTOCOMMIT': True, 'JOB_CLASS': 'tests.fixtures.DummyJob'})
    def test_finished_jobs_use_configured_job_class(self):
        queue = get_queue('default')
        job = queue.enqueue(access_self)
        FinishedJobRegistry(queue.name, queue.connection).add(job, 60)

        url = reverse('admin:django_rq_finished_jobs', args=[get_connection_index('default'), queue.name])
        response = self.client.get(url)

        self.assertIsInstance(response.context['jobs'][0], DummyJob)
        
    @override_settings(RQ={'AUTOCOMMIT': True, 'JOB_CLASS': 'tests.fixtures.DummyJob'})
    def test_delete_failed_jobs_uses_configured_job_class(self):
        queue = get_queue('default')
        job = queue.enqueue(say_hello)
        FailedJobRegistry(queue.name, queue.connection).add(job, 60)

        url = reverse('admin:django_rq_delete_failed_jobs', args=[get_connection_index('default'), queue.name])
        deleted = []
        with mock.patch.object(DummyJob, 'delete', autospec=True, side_effect=lambda job, *a, **kw: deleted.append(job.id)):
            self.client.post(url, {'queue_name': queue.name})

        self.assertEqual(deleted, [job.id])
        
    def test_job_details_with_webhooks(self):
        """Job webhooks are displayed on the job detail page (and hidden when absent)"""
        from rq.webhook import Webhook

        queue = get_queue('default')
        connection_index = get_connection_index('default')

        webhook = Webhook('https://example.com/hook', 'finished', method='POST', timeout=30)
        job = queue.enqueue(access_self, webhooks=[webhook])
        response = self.client.get(reverse('admin:django_rq_job_detail', args=[connection_index, 'default', job.id]))
        self.assertContains(response, 'Webhooks')
        self.assertContains(response, 'https://example.com/hook')
        self.assertContains(response, 'finished')
        self.assertContains(response, 'POST')

        # A job without webhooks doesn't render the panel
        plain_job = queue.enqueue(access_self)
        response = self.client.get(
            reverse('admin:django_rq_job_detail', args=[connection_index, 'default', plain_job.id])
        )
        self.assertNotContains(response, 'Webhooks')

    @override_settings(RQ={'COMMIT_MODE': 'auto'})
    def test_job_details_with_rate_limit(self):
        """A job's rate limit is displayed on the job detail page (and hidden when absent)"""
        from rq.rate_limit import RateLimit

        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        job = queue.enqueue(access_self, rate_limit=RateLimit('reports', 2))
        response = self.client.get(
            reverse('admin:django_rq_job_detail', args=[connection_index, 'django_rq_test', job.id])
        )
        self.assertContains(response, 'Rate limit')
        self.assertContains(response, 'reports')
        self.assertContains(response, 'Configured concurrency')

        # A job without a rate limit doesn't render the rows
        plain_job = queue.enqueue(access_self)
        response = self.client.get(
            reverse('admin:django_rq_job_detail', args=[connection_index, 'django_rq_test', plain_job.id])
        )
        self.assertNotContains(response, 'Rate limit')

    def _enqueue_rate_limited(self, concurrency, count, key='reports'):
        """Enqueue `count` jobs sharing one rate limit key. Returns its page URL, registry and jobs."""
        from rq.rate_limit import RateLimit, RateLimitRegistry

        queue = get_queue('django_rq_test')
        rate_limit = RateLimit(key, concurrency)
        jobs = [queue.enqueue(access_self, rate_limit=rate_limit) for _ in range(count)]
        url = reverse('admin:django_rq_rate_limit_detail', args=[get_connection_index('django_rq_test'), key])
        return url, RateLimitRegistry(key, queue.connection), jobs

    @override_settings(
        RQ={'COMMIT_MODE': 'auto'},
        # Two queues on one Redis: a key must be listed once, not once per queue.
        RQ_QUEUES={
            name: {'HOST': REDIS_CONFIG_1.host, 'PORT': REDIS_CONFIG_1.port, 'DB': REDIS_CONFIG_1.db}
            for name in ('a_queue', 'b_queue')
        },
    )
    def test_stats_lists_rate_limits(self):
        """The dashboard lists registered rate limits, each linking to its detail page."""
        from rq.rate_limit import RateLimit

        queue = get_queue('a_queue')
        queue.connection.flushdb()
        url = reverse('admin:django_rq_home')

        # With nothing registered the section still renders, with its empty state.
        response = self.client.get(url)
        self.assertContains(response, 'Rate limits')
        self.assertContains(response, 'No rate limits.')

        # concurrency=2, so two jobs hold a slot and the third waits for one.
        for _ in range(3):
            queue.enqueue(access_self, rate_limit=RateLimit('reports', 2))
        response = self.client.get(url)

        (rate_limit,) = response.context['rate_limits']
        self.assertEqual(response.context['rate_limit_total'], 1)
        self.assertEqual(
            (rate_limit['concurrency'], rate_limit['slot_holder_count'], rate_limit['waiting_count']),
            (2, 2, 1),
        )
        self.assertContains(response, '2 of 2')

        content = response.content.decode()
        detail_url = reverse('admin:django_rq_rate_limit_detail', args=[rate_limit['connection_index'], 'reports'])
        self.assertEqual(rate_limit['url'], detail_url)
        # Exactly once: queues sharing a connection must not each contribute a row.
        self.assertEqual(content.count(f'href="{detail_url}"'), 1)
        # The waiting count opens the detail page on the tab listing the jobs it counts.
        self.assertIn(f'href="{detail_url}?tab=waiting"', content)
        self.assertEqual(self.client.get(detail_url, {'tab': 'waiting'}).status_code, 200)

        # A key that cannot go in a URL path is listed, but as plain text.
        queue.enqueue(access_self, rate_limit=RateLimit('two\nlines', 1))
        response = self.client.get(url)
        unusable = [row for row in response.context['rate_limits'] if row['key'] == 'two\nlines']
        self.assertEqual([row['url'] for row in unusable], [None])

    @override_settings(
        RQ={'COMMIT_MODE': 'auto'},
        RQ_QUEUES={'a_queue': {'HOST': REDIS_CONFIG_1.host, 'PORT': REDIS_CONFIG_1.port, 'DB': REDIS_CONFIG_1.db}},
    )
    def test_stats_does_not_link_rate_limits_its_own_maintenance_removes(self):
        """The dashboard runs RQ maintenance, which deletes drained registries, before listing."""
        from rq.rate_limit import RateLimitRegistry

        queue = get_queue('a_queue')
        queue.connection.flushdb()
        RateLimitRegistry('idle-key', queue.connection).register(7, queue.connection)

        response = self.client.get(reverse('admin:django_rq_home'))
        self.assertEqual(response.context['rate_limits'], [])
        self.assertFalse(queue.connection.sismember(RateLimitRegistry.rl_keys_key, 'idle-key'))

    @override_settings(
        RQ={'COMMIT_MODE': 'auto'},
        RQ_QUEUES={'a_queue': {'HOST': REDIS_CONFIG_1.host, 'PORT': REDIS_CONFIG_1.port, 'DB': REDIS_CONFIG_1.db}},
    )
    def test_stats_rate_limit_list_is_capped(self):
        """Over the cap the dashboard shows a preview and says how many keys exist."""
        from rq.rate_limit import RateLimit, RateLimitRegistry

        queue = get_queue('a_queue')
        queue.connection.flushdb()
        # Zero padded so alphabetical order is also numerical order.
        for index in range(21):
            queue.enqueue(access_self, rate_limit=RateLimit(f'key-{index:02d}', 1))

        response = self.client.get(reverse('admin:django_rq_home'))
        keys = [row['key'] for row in response.context['rate_limits']]
        self.assertEqual((len(keys), keys[0], keys[-1]), (20, 'key-00', 'key-19'))
        self.assertContains(response, 'Showing the first 20 of 21 rate limits, by key')

        # Within the cap there is nothing to say.
        queue.connection.srem(RateLimitRegistry.rl_keys_key, 'key-20')
        self.assertNotContains(self.client.get(reverse('admin:django_rq_home')), 'Showing')

    @override_settings(RQ={'COMMIT_MODE': 'auto'})
    def test_rate_limit_detail(self):
        """Each tab lists its own jobs, and anything but `waiting` falls back to holding"""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        # concurrency=1: the first job takes the only slot, the second waits for it.
        url, _, (slot_holder, waiting_job) = self._enqueue_rate_limited(concurrency=1, count=2)

        response = self.client.get(url)
        self.assertEqual(response.context['tab'], 'holding')
        self.assertEqual(response.context['concurrency_limit'], 1)
        self.assertEqual([job['id'] for job in response.context['jobs']], [slot_holder.id])
        # Both counts render on either tab, so the tabs and the summary box always agree
        self.assertEqual(response.context['slot_holder_count'], 1)
        self.assertEqual(response.context['waiting_count'], 1)
        # Jobs link through their own queue
        self.assertContains(
            response, reverse('admin:django_rq_job_detail', args=[connection_index, 'django_rq_test', slot_holder.id])
        )
        self.assertContains(response, 'tests.fixtures.access_self')

        response = self.client.get(url, {'tab': 'waiting'})
        self.assertEqual(response.context['tab'], 'waiting')
        self.assertEqual([job['id'] for job in response.context['jobs']], [waiting_job.id])

        # The tab is normalized in the view, so an unusable value never reaches the page
        for tab in ('holding', 'bogus', '', 'Waiting', '"><script>alert(1)</script>'):
            response = self.client.get(url, {'tab': tab})
            self.assertEqual(response.context['tab'], 'holding', tab)
        self.assertNotContains(response, '<script>alert(1)</script>')

        # Every row fills the whole header, on both tabs
        for tab in ('holding', 'waiting'):
            body = self.client.get(url, {'tab': tab}).content.decode()
            table = body.split('<table class="rq-table">')[1].split('</table>')[0]
            self.assertEqual(len(re.findall(r'<th[ >]', table)), 5, tab)
            for row in table.split('<tr>')[2:]:
                self.assertEqual(len(re.findall(r'<td[ >]', row)), 5, tab)

        # A tab with nothing in it says so, and shows no paginator
        quiet_url, _, _ = self._enqueue_rate_limited(concurrency=5, count=1, key='quiet')
        response = self.client.get(quiet_url, {'tab': 'waiting'})
        self.assertContains(response, 'No jobs are waiting for a slot.')
        self.assertNotContains(response, 'No jobs are holding a slot.')
        self.assertNotContains(response, 'class="paginator"')

        # Unreadable fields cost the value, not the page: a payload this queue's serializer cannot
        # read, and a timestamp in no format RQ knows.
        queue.connection.hset(waiting_job.key, 'data', b'not a payload')
        queue.connection.hset(slot_holder.key, 'enqueued_at', 'garbage')
        self.assertIsNone(self.client.get(url, {'tab': 'waiting'}).context['jobs'][0]['callable'])
        self.assertIsNone(self.client.get(url).context['jobs'][0]['enqueued_at'])

    @override_settings(RQ={'COMMIT_MODE': 'auto'})
    def test_rate_limit_detail_pagination(self):
        """Each page reads its own slice of the registry, and every link keeps the tab"""
        # 101 of the 103 jobs are admitted, so the holding tab spans two pages.
        url, registry, _ = self._enqueue_rate_limited(concurrency=101, count=103)
        admitted = registry.get_allowed_job_ids()

        response = self.client.get(url)
        self.assertEqual([job['id'] for job in response.context['jobs']], admitted[:100])
        self.assertEqual(response.context['waiting_count'], 2)
        self.assertContains(response, '101 jobs')
        self.assertContains(response, 'href="?tab=holding&amp;page=2"')

        response = self.client.get(url, {'page': 2})
        self.assertEqual([job['id'] for job in response.context['jobs']], admitted[100:])

        # The tab links page 2 offers carry no page of their own, so following one starts over
        for tab in ('holding', 'waiting'):
            self.assertContains(response, f'href="?tab={tab}"')
            self.assertEqual(self.client.get(f'{url}?tab={tab}').context['page'], 1, tab)

        # An unusable page lands on a valid one rather than a negative or oversized Redis offset
        for page in ('0', '-1', 'abc', ''):
            self.assertEqual(self.client.get(url, {'page': page}).context['page'], 1, page)
        for page in ('3', '999', '9' * 30):
            self.assertEqual(self.client.get(url, {'page': page}).context['page'], 2, page)

    @override_settings(RQ={'COMMIT_MODE': 'auto'})
    def test_rate_limit_detail_skips_expired_jobs(self):
        """A registry entry whose job is gone drops out of the rows but still counts"""
        # One job holds the only slot; 101 wait, so one of them is alone on page 2. Read which from
        # the registry, since jobs enqueued in the same instant are ordered by id, not by enqueue.
        url, registry, jobs = self._enqueue_rate_limited(concurrency=1, count=102)
        (page_two_id,) = registry.connection.zrange(registry.rate_limited_key, 100, 100)
        registry.connection.delete(jobs[0].key, Job.key_for(page_two_id.decode()))

        # The page it was alone on renders empty, but the count still includes it, so the tab,
        # the paginator and the link back to page 1 all survive.
        response = self.client.get(url, {'tab': 'waiting', 'page': 2})
        self.assertEqual(response.context['jobs'], [])
        self.assertEqual(response.context['tab_count'], 101)
        self.assertContains(response, 'href="?tab=waiting&amp;page=1"')
        self.assertNotContains(response, 'No jobs are waiting for a slot.')

        # Same for the slot the vanished job still holds: counted, not listed, and not "empty"
        response = self.client.get(url)
        self.assertEqual(response.context['jobs'], [])
        self.assertEqual(response.context['slot_holder_count'], 1)
        self.assertNotContains(response, 'No jobs are holding a slot.')

    @override_settings(RQ={'COMMIT_MODE': 'auto'})
    def test_rate_limit_detail_404s_for_unusable_keys(self):
        """Missing, unregistered and type-clashing keys 404 rather than rendering an empty page"""
        from rq.rate_limit import RateLimit

        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        queue.enqueue(access_self, rate_limit=RateLimit('reports', 1))

        unknown = reverse('admin:django_rq_rate_limit_detail', args=[connection_index, 'nope'])
        self.assertEqual(self.client.get(unknown).status_code, 404)
        # `rq:rl:reports:allowed` is an existing sorted set, so reading it as this key's config
        # hash would raise WRONGTYPE if membership weren't checked first.
        clashing = reverse('admin:django_rq_rate_limit_detail', args=[connection_index, 'reports:allowed'])
        self.assertEqual(self.client.get(clashing).status_code, 404)

        missing_connection = reverse(
            'admin:django_rq_rate_limit_detail', args=[len(get_connection_groups()), 'reports']
        )
        self.assertEqual(self.client.get(missing_connection).status_code, 404)

    @override_settings(RQ={'COMMIT_MODE': 'auto'})
    def test_rate_limit_detail_links_origin_only_on_same_connection(self):
        """A job links to its origin queue only when that queue is configured on the job's connection"""
        url, _, (local_job, foreign_job) = self._enqueue_rate_limited(concurrency=2, count=2)
        # `test` is configured, but on another Redis database than the one this job lives on.
        get_queue('django_rq_test').connection.hset(foreign_job.key, 'origin', 'test')

        response = self.client.get(url)
        origin_by_id = {job['id']: job['origin_configured'] for job in response.context['jobs']}
        self.assertEqual(origin_by_id, {local_job.id: True, foreign_job.id: False})

    @override_settings(RQ={'COMMIT_MODE': 'auto'})
    def test_rate_limit_key_is_only_linked_while_its_registry_exists(self):
        """The job detail page keeps showing a key whose registry has gone, without a link"""
        from rq.rate_limit import RateLimit, RateLimitRegistry

        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        job = queue.enqueue(access_self, rate_limit=RateLimit('reports', 1))

        url = reverse('admin:django_rq_job_detail', args=[connection_index, 'django_rq_test', job.id])
        rate_limit_url = reverse('admin:django_rq_rate_limit_detail', args=[connection_index, 'reports'])
        self.assertContains(self.client.get(url), rate_limit_url)

        queue.connection.srem(RateLimitRegistry.rl_keys_key, 'reports')
        response = self.client.get(url)
        self.assertContains(response, 'reports')
        self.assertNotContains(response, rate_limit_url)

    @override_settings(RQ={'COMMIT_MODE': 'auto'})
    def test_rate_limit_keys_with_awkward_characters(self):
        """A key with a slash resolves; one a URL path can't carry leaves the page link-free"""
        from rq.rate_limit import RateLimit

        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        queue.enqueue(access_self, rate_limit=RateLimit('tenant/42', 1))
        url = reverse('admin:django_rq_rate_limit_detail', args=[connection_index, 'tenant/42'])
        self.assertEqual(self.client.get(url).context['rate_limit_key'], 'tenant/42')

        # A newline can't be reversed into a path, so job detail still renders, just without
        # the link, rather than raising NoReverseMatch.
        job = queue.enqueue(access_self, rate_limit=RateLimit('two\nlines', 1))
        response = self.client.get(
            reverse('admin:django_rq_job_detail', args=[connection_index, 'django_rq_test', job.id])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['rate_limit_url'])

    def test_job_details_with_results(self):
        """Job with results is displayed properly"""
        queue = get_queue('default')
        job = queue.enqueue(access_self)
        connection_index = get_connection_index('default')
        worker = get_worker('default')
        worker.work(burst=True)
        result = job.results()[0]
        url = reverse('admin:django_rq_job_detail', args=[connection_index, 'default', job.id])
        response = self.client.get(url)
        assert result.id
        self.assertContains(response, 'Result')
        self.assertContains(response, 'Type')
        self.assertContains(response, 'Started')
        self.assertContains(
            response, reverse('admin:django_rq_result_detail', args=[connection_index, 'default', job.id, result.id])
        )
        self.assertContains(response, result.id)
        self.assertContains(response, result.type.name)

    def test_result_details(self):
        """Result detail page shows successful and failed results and 404s"""
        queue = get_queue('default')
        connection_index = get_connection_index('default')
        worker = get_worker('default')

        job = queue.enqueue(access_self)
        worker.work(burst=True)
        result = job.results()[0]

        url = reverse('admin:django_rq_result_detail', args=[connection_index, 'default', job.id, result.id])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'django_rq/result_detail.html')
        self.assertContains(response, result.id)

        failed_job_instance = queue.enqueue(failing_job)
        worker.work(burst=True)
        failed_result = failed_job_instance.results()[0]

        url = reverse(
            'admin:django_rq_result_detail',
            args=[connection_index, 'default', failed_job_instance.id, failed_result.id],
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, failed_result.id)
        self.assertContains(response, failed_result.type.name)
        self.assertContains(response, failed_result.worker_name)
        self.assertContains(response, escape(failed_result.exc_string), html=True)

        url = reverse('admin:django_rq_result_detail', args=[connection_index, 'default', job.id, 'missing-result-id'])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

        url = reverse(
            'admin:django_rq_result_detail', args=[connection_index, 'default', 'missing-job-id', 'missing-result-id']
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    def test_job_details_on_deleted_dependency(self):
        """Page doesn't crash even if job.dependency has been deleted"""
        queue = get_queue('default')
        connection_index = get_connection_index('default')

        job = queue.enqueue(access_self)
        second_job = queue.enqueue(access_self, depends_on=job)
        job.delete()
        url = reverse('admin:django_rq_job_detail', args=[connection_index, 'default', second_job.id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, second_job._dependency_id)

    def test_job_details_with_dependents(self):
        """Dependencies and dependents link through their own queue; deleted ones show as Deleted"""
        queue = get_queue('default')
        connection_index = get_connection_index('default')

        job = queue.enqueue(say_hello)
        # Same Redis database as `default`, so dependencies can cross between the two queues
        second_job = get_queue('django_rq_test').enqueue(say_hello, depends_on=job)
        third_job = queue.enqueue(say_hello, depends_on=job)

        url = reverse('admin:django_rq_job_detail', args=[connection_index, 'default', job.id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, reverse('admin:django_rq_job_detail', args=[connection_index, 'django_rq_test', second_job.id])
        )
        self.assertContains(response, third_job.id)
        response = self.client.get(
            reverse('admin:django_rq_job_detail', args=[connection_index, 'django_rq_test', second_job.id])
        )
        self.assertContains(response, url)

        # Delete third_job and verify it shows as Deleted
        third_job_id = third_job.id
        third_job.delete()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, second_job.id)
        self.assertContains(response, third_job_id)
        self.assertContains(response, 'Deleted')
        self.assertNotContains(
            response, reverse('admin:django_rq_job_detail', args=[connection_index, 'default', third_job_id])
        )

    def test_requeue_job(self):
        """
        Ensure that a failed job gets requeued when rq_requeue_job is called
        """
        queue = get_queue('default')
        connection_index = get_connection_index('default')
        job = queue.enqueue(failing_job)
        worker = get_worker('default')
        worker.work(burst=True)
        job.refresh()
        self.assertTrue(job.is_failed)
        self.client.post(
            reverse('admin:django_rq_requeue_job', args=[connection_index, 'default', job.id]), {'requeue': 'Requeue'}
        )
        self.assertIn(job, queue.jobs)
        job.delete()

    def test_requeue_all(self):
        """
        Ensure that requeuing all failed job work properly
        """
        queue = get_queue('default')
        connection_index = get_connection_index('default')
        queue.enqueue(failing_job)
        queue.enqueue(failing_job)
        worker = get_worker('default')
        worker.work(burst=True)

        response = self.client.get(reverse('admin:django_rq_requeue_all', args=[connection_index, 'default']))
        self.assertEqual(response.context['total_jobs'], 2)
        # After requeue_all is called, jobs are enqueued
        response = self.client.post(reverse('admin:django_rq_requeue_all', args=[connection_index, 'default']))
        self.assertEqual(len(queue), 2)

    def test_requeue_all_if_deleted_job(self):
        """
        Ensure that requeuing all failed job work properly
        """
        queue = get_queue('default')
        connection_index = get_connection_index('default')
        job = queue.enqueue(failing_job)
        queue.enqueue(failing_job)
        worker = get_worker('default')
        worker.work(burst=True)

        response = self.client.get(reverse('admin:django_rq_requeue_all', args=[connection_index, 'default']))
        self.assertEqual(response.context['total_jobs'], 2)
        job.delete()

        # After requeue_all is called, jobs are enqueued
        response = self.client.post(reverse('admin:django_rq_requeue_all', args=[connection_index, 'default']))
        self.assertEqual(len(queue), 1)

    def test_delete_job(self):
        """
        In addition to deleting job from Redis, the job id also needs to be
        deleted from Queue.
        """
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        job = queue.enqueue(access_self)
        self.client.post(
            reverse('admin:django_rq_delete_job', args=[connection_index, 'django_rq_test', job.id]), {'post': 'yes'}
        )
        self.assertFalse(Job.exists(job.id, connection=queue.connection))
        self.assertNotIn(job.id, queue.job_ids)

    def test_delete_job_redirects_to_job_list(self):
        """Deleting a job returns to the list of jobs it was in, not always to the queued jobs"""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        args = [connection_index, 'django_rq_test']

        failed_job = queue.enqueue(failing_job)
        finished_job = queue.enqueue(access_self)
        get_worker('django_rq_test').work(burst=True)
        queued_job = queue.enqueue(access_self)
        deferred_job = queue.enqueue(access_self, depends_on=queued_job)
        scheduled_job = queue.enqueue_at(datetime.now(), access_self)

        for job, list_view in [
            (failed_job, 'failed_jobs'),
            (finished_job, 'finished_jobs'),
            (deferred_job, 'deferred_jobs'),
            (scheduled_job, 'scheduled_jobs'),
            (queued_job, 'jobs'),
        ]:
            with self.subTest(list_view=list_view):
                response = self.client.post(reverse('admin:django_rq_delete_job', args=[*args, job.id]))
                self.assertRedirects(
                    response, reverse(f'admin:django_rq_{list_view}', args=args), fetch_redirect_response=False
                )

    def test_action_delete_jobs(self):
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        # enqueue some jobs
        job_ids = []
        for _ in range(0, 3):
            job = queue.enqueue(access_self)
            job_ids.append(job.id)

        # remove those jobs using view
        self.client.post(
            reverse('admin:django_rq_actions', args=[connection_index, 'django_rq_test']),
            {'action': 'delete', 'job_ids': job_ids},
        )

        # check if jobs are removed
        for job_id in job_ids:
            self.assertFalse(Job.exists(job_id, connection=queue.connection))
            self.assertNotIn(job_id, queue.job_ids)

    def test_confirm_action_filters_missing_jobs(self):
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        job = queue.enqueue(access_self)
        missing_job_id = str(uuid.uuid4())

        response = self.client.post(
            reverse('admin:django_rq_confirm_action', args=[connection_index, 'django_rq_test']),
            {'action': 'delete', '_selected_action': [job.id, missing_job_id]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['job_ids'], [job.id])
        self.assertEqual(len(response.context['jobs']), 2)
        self.assertEqual(response.context['jobs'][1], {'id': missing_job_id, 'missing': True})
        self.assertContains(response, '(no longer available)')

    def test_enqueue_jobs(self):
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        # enqueue some jobs that depends on other
        previous_job = None
        for _ in range(0, 3):
            job = queue.enqueue(access_self, depends_on=previous_job)
            previous_job = job

        # This job is deferred
        last_job = job
        self.assertEqual(last_job.get_status(), JobStatus.DEFERRED)
        self.assertIsNone(last_job.enqueued_at)

        # We want to force-enqueue this job
        response = self.client.post(
            reverse('admin:django_rq_enqueue_job', args=[connection_index, 'django_rq_test', last_job.id])
        )

        # Check that job is updated correctly
        last_job = queue.fetch_job(last_job.id)
        assert last_job
        self.assertEqual(last_job.get_status(), JobStatus.QUEUED)
        self.assertIsNotNone(last_job.enqueued_at)

    def test_action_requeue_jobs(self):
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        # enqueue some jobs that will fail
        jobs = []
        job_ids = []
        for _ in range(0, 3):
            job = queue.enqueue(failing_job)
            jobs.append(job)
            job_ids.append(job.id)

        # do those jobs = fail them
        worker = get_worker('django_rq_test')
        worker.work(burst=True)

        # check if all jobs are really failed
        for job in jobs:
            self.assertTrue(job.is_failed)

        # also enqueue a job that will succeed and land in the FinishedJobRegistry
        finished_job = queue.enqueue(access_self, result_ttl=500)
        worker.work(burst=True)
        self.assertEqual(finished_job.get_status(), JobStatus.FINISHED)
        job_ids.append(finished_job.id)

        # renqueue failed and finished jobs via the bulk action
        self.client.post(
            reverse('admin:django_rq_actions', args=[connection_index, 'django_rq_test']),
            {'action': 'requeue', 'job_ids': job_ids},
        )

        # check if we requeue all failed jobs
        for job in jobs:
            self.assertFalse(job.is_failed)

        # finished job should be back on the queue and removed from the FinishedJobRegistry
        finished_job.refresh()
        self.assertEqual(finished_job.get_status(), JobStatus.QUEUED)
        self.assertNotIn(finished_job.id, FinishedJobRegistry(queue.name, queue.connection).get_job_ids())

    def test_clear_queue(self):
        """Empty Queue shows what will be deleted and only clears on the typed queue name."""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        job = queue.enqueue(access_self)
        url = reverse('admin:django_rq_clear', args=[connection_index, 'django_rq_test'])

        # The confirmation page names the queue, its connection and the number of jobs at stake.
        response = self.client.get(url)
        self.assertEqual(response.context['num_jobs'], 1)
        self.assertContains(response, response.context['connection_kwargs']['host'])
        self.assertContains(response, 'name="queue_name"')
        self.assertIsNone(response.context['confirm_error'])

        # A wrong name leaves the queue alone and re-renders the page with an error.
        response = self.client.post(url, {'queue_name': 'not-the-queue-name'})
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context['confirm_error'])
        self.assertIn(job.id, queue.job_ids)

        self.client.post(url, {'queue_name': queue.name})
        self.assertFalse(Job.exists(job.id, connection=queue.connection))
        self.assertNotIn(job.id, queue.job_ids)

    def test_delete_failed_jobs(self):
        """Delete All shows the failed job count and only deletes on the typed queue name."""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        job = queue.enqueue(access_self)
        FailedJobRegistry(queue.name, queue.connection).add(job, 2)
        url = reverse('admin:django_rq_delete_failed_jobs', args=[connection_index, 'django_rq_test'])

        response = self.client.get(url)
        self.assertEqual(response.context['total_jobs'], 1)
        self.assertContains(response, response.context['connection_kwargs']['host'])
        self.assertContains(response, 'name="queue_name"')

        response = self.client.post(url, {'queue_name': 'not-the-queue-name'})
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context['confirm_error'])
        self.assertTrue(Job.exists(job.id, connection=queue.connection))

        self.client.post(url, {'queue_name': queue.name})
        self.assertFalse(Job.exists(job.id, connection=queue.connection))

    def test_finished_jobs(self):
        """Ensure that finished jobs page works properly."""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        job = queue.enqueue(access_self)
        registry = FinishedJobRegistry(queue.name, queue.connection)
        registry.add(job, 2)
        response = self.client.get(reverse('admin:django_rq_finished_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.context['jobs'], [job])

    def test_failed_jobs(self):
        """Ensure that failed jobs page works properly."""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        # Test that page doesn't fail when FailedJobRegistry is empty
        response = self.client.get(reverse('admin:django_rq_failed_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.status_code, 200)

        job = queue.enqueue(access_self)
        registry = FailedJobRegistry(queue.name, queue.connection)
        registry.add(job, 2)
        response = self.client.get(reverse('admin:django_rq_failed_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.context['jobs'], [job])

    def test_scheduled_jobs(self):
        """Ensure that scheduled jobs page works properly."""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        # Test that page doesn't fail when ScheduledJobRegistry is empty
        response = self.client.get(reverse('admin:django_rq_scheduled_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.status_code, 200)

        job = queue.enqueue_at(datetime.now(), access_self)
        response = self.client.get(reverse('admin:django_rq_scheduled_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.context['jobs'], [job])

        # Test that page doesn't crash when job_id contains allowed non-alphanumeric characters.
        queue.enqueue_at(datetime.now(), access_self, job_id="job-with_allowed-chars_123")
        response = self.client.get(reverse('admin:django_rq_scheduled_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.status_code, 200)

    def test_scheduled_jobs_registry_removal(self):
        """Ensure that non existing job is being deleted from registry by view"""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        registry = ScheduledJobRegistry(queue.name, queue.connection)
        job = queue.enqueue_at(datetime.now(), access_self)
        self.assertEqual(len(registry), 1)

        queue.connection.delete(job.key)
        response = self.client.get(reverse('admin:django_rq_scheduled_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.context['jobs'], [])

        self.assertEqual(len(registry), 0)

    def test_started_jobs(self):
        """Ensure that active jobs page works properly."""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        worker = get_worker('django_rq_test')

        job = queue.enqueue(access_self)
        worker.prepare_execution(job)
        response = self.client.get(reverse('admin:django_rq_started_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.context['jobs'], [job])

    def test_deferred_jobs(self):
        """Ensure that active jobs page works properly."""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')

        job = queue.enqueue(access_self)
        registry = DeferredJobRegistry(queue.name, queue.connection)
        registry.add(job, 2)
        response = self.client.get(reverse('admin:django_rq_deferred_jobs', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.context['jobs'], [job])

    def test_workers(self):
        """Worker index page should show workers for a specific queue"""
        connection_index = get_connection_index('django_rq_test')

        worker1 = get_worker('django_rq_test', name=uuid.uuid4().hex)
        worker1.register_birth()

        worker2 = get_worker('test3')
        worker2.register_birth()

        response = self.client.get(reverse('admin:django_rq_workers', args=[connection_index, 'django_rq_test']))
        self.assertEqual(response.context['workers'], [worker1])

    def test_worker_details(self):
        """Worker index page should show workers for a specific queue"""
        connection_index = get_connection_index('django_rq_test')

        worker = get_worker('django_rq_test', 'default', name=uuid.uuid4().hex)
        worker.register_birth()
        # The worker is listed under `django_rq_test` while working on a job from `default`
        job = get_queue('default').enqueue(say_hello)

        with mock.patch('rq.worker.Worker.get_current_job', return_value=job):
            response = self.client.get(
                reverse('admin:django_rq_worker_details', args=[connection_index, 'django_rq_test', worker.key])
            )
        self.assertEqual(response.context['worker'], worker)
        self.assertContains(response, reverse('admin:django_rq_job_detail', args=[connection_index, 'default', job.id]))
        # The view looks workers up by key, so a link built from the bare name would be broken
        self.assertNotContains(
            response, reverse('admin:django_rq_worker_details', args=[connection_index, 'django_rq_test', worker.name])
        )

    @override_settings(
        RQ_QUEUES={
            'default': {
                'DB': REDIS_CONFIG_1.db,
                'HOST': REDIS_CONFIG_1.host,
                'PORT': REDIS_CONFIG_1.port,
            }
        }
    )
    def test_statistics_json_view(self):
        """
        Django-RQ's statistic as JSON only viewable by staff or with API_TOKEN
        """
        response = self.client.get(reverse('admin:django_rq_home'))
        self.assertEqual(response.status_code, 200)

        response = self.client.get(reverse('admin:django_rq_home_json'))
        self.assertEqual(response.status_code, 200)

        # Not staff, only token
        self.user.is_staff = False
        self.user.save()

        response = self.client.get(reverse('admin:django_rq_home'))
        self.assertEqual(response.status_code, 302)

        response = self.client.get(reverse('admin:django_rq_home_json'))
        self.assertEqual(response.status_code, 401)

        # With token,
        token = '12345abcde'
        with self.settings(RQ_API_TOKEN=token):
            response = self.client.get(reverse('admin:django_rq_home_json', args=[token]))
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertIn("queues", data)
            self.assertGreaterEqual(len(data["queues"]), 1)
            self.assertFalse(data.get("error"))

            # Wrong token
            response = self.client.get(reverse('admin:django_rq_home_json', args=["wrong_token"]))
            self.assertEqual(response.status_code, 401)

    def test_action_stop_jobs(self):
        """Stopping jobs sends RQ's stop-job command for each selected job."""
        queue = get_queue('django_rq_test')
        connection_index = get_connection_index('django_rq_test')
        job_ids = [queue.enqueue(access_self).id for _ in range(3)]

        with mock.patch('django_rq.utils.send_stop_job_command') as send_stop_job_command:
            self.client.post(
                reverse('admin:django_rq_actions', args=[connection_index, 'django_rq_test']),
                {'action': 'stop', 'job_ids': job_ids},
            )
        self.assertEqual([call.args[1] for call in send_stop_job_command.call_args_list], job_ids)

    # def test_scheduler_jobs(self):
    #     # Override testing RQ_QUEUES
    #     queues = [
    #         {
    #             "connection_config": {
    #                 "DB": 0,
    #                 "HOST": "localhost",
    #                 "PORT": 6379,
    #             },
    #             "name": "default",
    #         }
    #     ]
    #     with patch(
    #         "django_rq.utils.QUEUES_LIST",
    #         new_callable=PropertyMock(return_value=queues),
    #     ):
    #         scheduler = get_scheduler("default")
    #         scheduler_index = get_queue_index("default")

    #         # Enqueue some jobs
    #         cron_job = scheduler.cron("10 9 * * *", func=access_self, id="cron-job")
    #         forever_job = scheduler.schedule(
    #             scheduled_time=datetime.now() + timedelta(minutes=10),
    #             interval=600,
    #             func=access_self,
    #             id="forever-repeat",
    #         )
    #         repeat_job = scheduler.schedule(
    #             scheduled_time=datetime.now() + timedelta(minutes=30),
    #             repeat=30,
    #             func=access_self,
    #             interval=600,
    #             id="thirty-repeat",
    #         )

    #         response = self.client.get(
    #             reverse("admin:django_rq_scheduler_jobs", args=[scheduler_index])
    #         )
    #         self.assertEqual(response.context["num_jobs"], 3)
    #         context_jobs = {job.id: job for job in response.context["jobs"]}
    #         self.assertEqual(context_jobs["cron-job"].schedule, "cron: '10 9 * * *'")
    #         self.assertEqual(context_jobs["forever-repeat"].schedule, "interval: 600")
    #         self.assertEqual(
    #             context_jobs["thirty-repeat"].schedule, "interval: 600 repeat: 30"
    #         )

    #         index_response = self.client.get(reverse("admin:django_rq_home"))
    #         self.assertEqual(
    #             index_response.context["schedulers"],
    #             {"localhost:6379/1": {"count": 3, "index": 0}},
    #         )
