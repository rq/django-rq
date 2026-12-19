"""
Tests for Django-RQ admin integration.

These tests verify that Django-RQ views are automatically accessible via Django admin
URLs without requiring manual URL configuration in urls.py.
"""

from django.contrib.auth.models import User
from django.test import override_settings
from django.test.client import Client
from django.urls import reverse

from django_rq import get_queue

from .base import DjangoRQTestCase
from .fixtures import say_hello
from .redis_config import REDIS_CONFIG_1
from .utils import get_connection_index


@override_settings(
    RQ={'AUTOCOMMIT': True},
        RQ_QUEUES={
            'default': {
            'HOST': REDIS_CONFIG_1.host,
            'PORT': REDIS_CONFIG_1.port,
            'DB': REDIS_CONFIG_1.db,
            'DEFAULT_TIMEOUT': 500,
        }
    },
)
class AuthenticatedAdminURLTest(DjangoRQTestCase):
    """Test Django-RQ views accessible via Django admin URLs with authenticated user"""

    def setUp(self):
        super().setUp()
        self.client = Client()
        # Create superuser for admin access
        self.admin_user = User.objects.create_superuser(
            username='admin', email='admin@example.com', password='admin123'
        )
        self.client.login(username='admin', password='admin123')

    def test_dashboard_url(self):
        """Verify dashboard accessible via admin URLs"""
        # Use admin changelist URL which proxies to stats view
        response = self.client.get(reverse('admin:django_rq_dashboard_changelist'))
        self.assertEqual(response.status_code, 200)
        # Should render the stats template
        self.assertTemplateUsed(response, 'django_rq/stats.html')

    def test_stats_json_url(self):
        """Verify stats JSON endpoint accessible via admin URLs"""
        response = self.client.get(reverse('admin:django_rq_home_json'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_queue_jobs_url(self):
        """Verify queue jobs view accessible via admin URLs"""
        connection_index = get_connection_index('default')
        response = self.client.get(reverse('admin:django_rq_jobs', args=[connection_index, 'default']))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'django_rq/jobs.html')

    def test_workers_url(self):
        """Verify workers view accessible via admin URLs"""
        connection_index = get_connection_index('default')
        response = self.client.get(reverse('admin:django_rq_workers', args=[connection_index, 'default']))
        self.assertEqual(response.status_code, 200)

    def test_job_detail_url(self):
        """Verify job detail view accessible via admin URLs"""
        queue = get_queue('default')
        job = queue.enqueue(say_hello)
        connection_index = get_connection_index('default')

        response = self.client.get(reverse('admin:django_rq_job_detail', args=[connection_index, 'default', job.id]))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'django_rq/job_detail.html')

    def test_failed_jobs_url(self):
        """Verify failed jobs registry accessible via admin URLs"""
        connection_index = get_connection_index('default')
        response = self.client.get(reverse('admin:django_rq_failed_jobs', args=[connection_index, 'default']))
        self.assertEqual(response.status_code, 200)

    def test_finished_jobs_url(self):
        """Verify finished jobs registry accessible via admin URLs"""
        connection_index = get_connection_index('default')
        response = self.client.get(reverse('admin:django_rq_finished_jobs', args=[connection_index, 'default']))
        self.assertEqual(response.status_code, 200)

    def test_scheduled_jobs_url(self):
        """Verify scheduled jobs registry accessible via admin URLs"""
        connection_index = get_connection_index('default')
        response = self.client.get(reverse('admin:django_rq_scheduled_jobs', args=[connection_index, 'default']))
        self.assertEqual(response.status_code, 200)

    @override_settings(ROOT_URLCONF='tests.default_with_custom_mount_urls')
    def test_url_names_still_work(self):
        """Verify reverse() with URL names still resolves correctly"""
        # Test that the admin integration names can be resolved
        url = reverse('admin:django_rq_home')
        self.assertTrue(url.startswith('/admin'))

        # Test that a custom mount can be resolved
        url = reverse('django_rq:home')
        self.assertEqual(url, '/django-rq')


@override_settings(
    RQ={'AUTOCOMMIT': True},
        RQ_QUEUES={
            'default': {
            'HOST': REDIS_CONFIG_1.host,
            'PORT': REDIS_CONFIG_1.port,
            'DB': REDIS_CONFIG_1.db,
            'DEFAULT_TIMEOUT': 500,
        }
    },
)
class UnauthenticatedAdminURLTest(DjangoRQTestCase):
    """Test Django-RQ views accessible via Django admin URLs without authentication"""

    def setUp(self):
        super().setUp()
        self.client = Client()

    def test_requires_staff_authentication(self):
        """Verify admin views require staff user authentication"""
        url = reverse('admin:django_rq_dashboard_changelist')

        # Test 1: Unauthenticated access should redirect to login
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response.url)

        # Test 2: Non-staff user should be denied access
        regular_user = User.objects.create_user(username='regular', password='pass')
        regular_user.is_active = True
        regular_user.save()

        self.client.login(username='regular', password='pass')
        response = self.client.get(url)
        # Should redirect to login page or show permission error
        self.assertIn(response.status_code, [302, 403])

    @override_settings(RQ_API_TOKEN='12345abcde')
    def test_api_token_authentication(self):
        """Verify API token authentication works through admin URLs"""
        token = '12345abcde'
        # Test 1: Valid token should succeed
        response = self.client.get(reverse('admin:django_rq_home_json'), HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/json')
        data = response.json()
        self.assertIn('queues', data)

        # Test 2: Missing token should fail
        response = self.client.get(reverse('admin:django_rq_home_json'))
        self.assertEqual(response.status_code, 401)

        # Test 3: Invalid token should fail
        response = self.client.get(reverse('admin:django_rq_home_json'), HTTP_AUTHORIZATION='Bearer wrong_token')
        self.assertEqual(response.status_code, 401)

    def test_non_ascii_url_token_without_api_token(self):
        """A non-ASCII URL token is rejected when RQ_API_TOKEN is not configured"""
        response = self.client.get(reverse('admin:django_rq_home_json', args=['é']))
        self.assertEqual(response.status_code, 401)

    @override_settings(RQ_API_TOKEN='12345abcde')
    def test_non_ascii_url_token(self):
        """A wrong non-ASCII URL token is rejected"""
        response = self.client.get(reverse('admin:django_rq_home_json', args=['é']))
        self.assertEqual(response.status_code, 401)

    @override_settings(RQ_API_TOKEN='12345abcde')
    def test_non_ascii_bearer_token(self):
        """A wrong non-ASCII bearer token is rejected"""
        response = self.client.get(reverse('admin:django_rq_home_json'), HTTP_AUTHORIZATION='Bearer é')
        self.assertEqual(response.status_code, 401)

    @override_settings(RQ_API_TOKEN='tokén')
    def test_non_ascii_api_token(self):
        """A non-ASCII RQ_API_TOKEN accepts the matching URL token and rejects others"""
        response = self.client.get(reverse('admin:django_rq_home_json', args=['tokén']))
        self.assertEqual(response.status_code, 200)

        response = self.client.get(reverse('admin:django_rq_home_json', args=['token']))
        self.assertEqual(response.status_code, 401)
