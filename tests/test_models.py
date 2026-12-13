import json
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from django_rq.models import Dashboard


class DashboardModelTest(TestCase):
    """The Dashboard model only exists for the admin and has no database table."""

    def test_querysets_do_not_query_the_database(self):
        with self.assertNumQueries(0):
            self.assertEqual(list(Dashboard.objects.all()), [])
            self.assertEqual(list(Dashboard._base_manager.all()), [])

    def test_dumpdata(self):
        for args in [('django_rq',), ('django_rq', '--all')]:
            with self.subTest(args=args):
                out = StringIO()
                call_command('dumpdata', *args, stdout=out)
                self.assertEqual(json.loads(out.getvalue()), [])

        # Dumping every app (with the default or the base managers) must not fail either.
        for args in [(), ('--all',)]:
            with self.subTest(args=args):
                call_command('dumpdata', *args, stdout=StringIO())
