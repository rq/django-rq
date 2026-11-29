"""Tests for the standalone RQ Dashboard CLI."""

import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from redis import Redis
from rq import Queue

from tests.redis_config import REDIS_CONFIG_1

VALID_CONFIG_BODY = """
SECRET_KEY = 'test-secret-key'
RQ_QUEUES = {
    'default': {
        'HOST': 'localhost',
        'PORT': 6379,
        'DB': 0,
    }
}
"""


class TestLoadConfig(unittest.TestCase):
    """Finding and reading the config file."""

    def test_load_valid_config(self):
        from django_rq.dashboard.cli import load_config

        with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False) as f:
            f.write(VALID_CONFIG_BODY)
            f.flush()
            config_path = f.name

        try:
            config, loaded_from = load_config(config_path)
            self.assertEqual(loaded_from, Path(config_path).resolve())
            self.assertIn('RQ_QUEUES', config)
            self.assertEqual(config['RQ_QUEUES']['default']['HOST'], 'localhost')
            self.assertEqual(config['SECRET_KEY'], 'test-secret-key')
        finally:
            os.unlink(config_path)

    def test_load_config_with_optional_settings(self):
        from django_rq.dashboard.cli import load_config

        with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False) as f:
            f.write(VALID_CONFIG_BODY)
            f.write("RQ = {'COMMIT_MODE': 'auto'}\n")
            f.write("DEBUG = False\n")
            f.write("ALLOWED_HOSTS = ['example.com']\n")
            f.flush()
            config_path = f.name

        try:
            config, _ = load_config(config_path)
            self.assertEqual(config['RQ']['COMMIT_MODE'], 'auto')
            self.assertFalse(config['DEBUG'])
            self.assertEqual(config['ALLOWED_HOSTS'], ['example.com'])
        finally:
            os.unlink(config_path)

    def test_load_config_missing_file(self):
        from django_rq.dashboard.cli import load_config

        with self.assertRaises(SystemExit):
            load_config('/nonexistent/path/config.py')

    def test_settings_are_all_optional(self):
        """Nothing in the config file is required: the dashboard has its own defaults."""
        from django_rq.dashboard.cli import load_config

        with tempfile.TemporaryDirectory() as tmpdir:
            empty = Path(tmpdir) / 'empty.py'
            empty.write_text("# nothing configured\n")
            self.assertEqual(load_config(str(empty)), ({}, empty.resolve()))

    def test_discovers_config_in_cwd(self):
        """With no --config, the file in the working directory is used if there is one."""
        from django_rq.dashboard.cli import load_config

        with tempfile.TemporaryDirectory() as tmpdir:
            original = Path.cwd()
            os.chdir(tmpdir)
            try:
                self.assertEqual(load_config(None), ({}, None))

                discovered = Path(tmpdir) / 'django_rq_config.py'
                discovered.write_text(VALID_CONFIG_BODY)
                config, loaded_from = load_config(None)
                self.assertEqual(loaded_from, discovered.resolve())
                self.assertEqual(config['SECRET_KEY'], 'test-secret-key')
            finally:
                os.chdir(original)


class TestParseArgs(unittest.TestCase):
    """Tests for the argument parser."""

    def test_no_subcommand(self):
        from django_rq.dashboard.cli import parse_args

        args = parse_args([])
        self.assertIsNone(args.command)

    def test_init_subcommand(self):
        from django_rq.dashboard.cli import parse_args

        args = parse_args(['init'])
        self.assertEqual(args.command, 'init')

    def test_run_with_all_options(self):
        from django_rq.dashboard.cli import parse_args

        args = parse_args(
            ['run', '--config', 'test.py', '--host', 'localhost', '--port', '9000', '--redis-url', 'redis://h:6379/2']
        )

        self.assertEqual(args.command, 'run')
        self.assertEqual(args.config, 'test.py')
        self.assertEqual(args.host, 'localhost')
        self.assertEqual(args.port, 9000)
        self.assertEqual(args.redis_url, 'redis://h:6379/2')

    def test_bare_config_rejected(self):
        """`django-rq --config x.py` (no `run` subcommand) is a parser error."""
        from django_rq.dashboard.cli import parse_args

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parse_args(['--config', 'x.py'])

    def test_main_with_no_args_prints_help_and_exits_zero(self):
        from django_rq.dashboard import cli

        stdout = io.StringIO()
        with patch.object(sys, 'argv', ['django-rq']):
            with contextlib.redirect_stdout(stdout):
                with self.assertRaises(SystemExit) as exc:
                    cli.main()

        self.assertEqual(exc.exception.code, 0)
        output = stdout.getvalue()
        self.assertIn('init', output)
        self.assertIn('run', output)
        self.assertIn('createsuperuser', output)
        self.assertIn('changepassword', output)

    def test_createsuperuser(self):
        from django_rq.dashboard.cli import parse_args

        args = parse_args(['createsuperuser'])
        self.assertEqual(args.command, 'createsuperuser')
        self.assertIsNone(args.config)

        args = parse_args(['createsuperuser', '--config', 'x.py'])
        self.assertEqual(args.config, 'x.py')

    def test_changepassword_requires_username(self):
        from django_rq.dashboard.cli import parse_args

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parse_args(['changepassword'])


class TestInit(unittest.TestCase):
    """Tests for the `init` subcommand."""

    def _run_init_in(self, tmpdir):
        from django_rq.dashboard.cli import write_sample_config

        original = Path.cwd()
        os.chdir(tmpdir)
        try:
            write_sample_config()
        finally:
            os.chdir(original)

    def test_init_writes_config_with_unique_secret_key(self):
        from django_rq.dashboard.cli import SAMPLE_CONFIG_FILENAME

        with tempfile.TemporaryDirectory() as tmpdir:
            dir_a = Path(tmpdir) / 'a'
            dir_b = Path(tmpdir) / 'b'
            dir_a.mkdir()
            dir_b.mkdir()

            with contextlib.redirect_stdout(io.StringIO()):
                self._run_init_in(dir_a)
                self._run_init_in(dir_b)

            written = dir_a / SAMPLE_CONFIG_FILENAME
            self.assertTrue(written.exists())
            body_a = written.read_text()
            self.assertIn('RQ_QUEUES', body_a)
            self.assertIn('SECRET_KEY', body_a)
            self.assertNotIn('__SECRET_KEY__', body_a)

            # Each init generates a fresh random SECRET_KEY
            body_b = (dir_b / SAMPLE_CONFIG_FILENAME).read_text()
            self.assertNotEqual(body_a, body_b)

    def test_init_refuses_to_overwrite(self):
        from django_rq.dashboard.cli import SAMPLE_CONFIG_FILENAME

        with tempfile.TemporaryDirectory() as tmpdir:
            existing = Path(tmpdir) / SAMPLE_CONFIG_FILENAME
            existing.write_text("# pre-existing user file\n")

            with self.assertRaises(SystemExit) as cm:
                self._run_init_in(tmpdir)

            self.assertIn("already exists", str(cm.exception))
            self.assertEqual(existing.read_text(), "# pre-existing user file\n")


class TestPassthroughDispatch(unittest.TestCase):
    """`createsuperuser` / `changepassword` dispatch via call_command."""

    def _run_main(self, argv):
        from django_rq.dashboard import cli

        with (
            patch.object(sys, 'argv', argv),
            patch.object(
                cli,
                'load_config',
                return_value=({'RQ_QUEUES': {}, 'SECRET_KEY': 'x'}, Path('/fake/django_rq_config.py')),
            ) as load,
            patch.object(cli, 'configure_django'),
            patch.object(cli, 'call_command') as call_cmd,
        ):
            cli.main()
        return call_cmd, load

    def test_createsuperuser_invokes_call_command(self):
        call_cmd, load = self._run_main(['django-rq', 'createsuperuser'])
        # First call is migrate; second is createsuperuser.
        self.assertEqual(call_cmd.call_args_list[0].args, ('migrate',))
        self.assertEqual(call_cmd.call_args_list[1].args, ('createsuperuser',))
        load.assert_called_once_with(None)

    def test_changepassword_passes_username(self):
        call_cmd, load = self._run_main(['django-rq', 'changepassword', 'alice', '--config', 'x.py'])
        self.assertEqual(call_cmd.call_args_list[0].args, ('migrate',))
        self.assertEqual(call_cmd.call_args_list[1].args, ('changepassword', 'alice'))
        load.assert_called_once_with('x.py')


class TestRequireSuperuser(TestCase):
    def test_exits_with_hint_unless_a_superuser_exists(self):
        from django_rq.dashboard.cli import require_superuser

        with self.assertRaises(SystemExit) as cm:
            require_superuser()
        self.assertIn('django-rq createsuperuser', str(cm.exception.code))

        get_user_model().objects.create_superuser('admin', 'admin@example.com', 'password')
        require_superuser()


class TestURLConfiguration(unittest.TestCase):
    """Tests for the dashboard URL configuration."""

    def test_url_namespace_registration(self):
        """Test that django_rq URLs are registered under the django_rq namespace in dashboard URLs."""
        from django.test import override_settings
        from django.urls import clear_url_caches, reverse

        with override_settings(ROOT_URLCONF='django_rq.dashboard.urls'):
            clear_url_caches()

            url = reverse('django_rq:home')
            self.assertEqual(url, '/')

            url = reverse('django_rq:jobs', kwargs={'queue_index': 0})
            self.assertEqual(url, '/queues/0/')

            url = reverse('django_rq:failed_jobs', kwargs={'queue_index': 0})
            self.assertEqual(url, '/queues/0/failed/')

            url = reverse('admin:index')
            self.assertEqual(url, '/admin/')


class TestEntryPoint(unittest.TestCase):
    """The console script has to start outside a Django project, where settings don't exist."""

    def test_help_works_without_django_settings_module(self):
        repo_root = Path(__file__).resolve().parent.parent
        # CI runs the suite from a source checkout without installing the package, so
        # point PYTHONPATH at the repo rather than relying on an installed distribution.
        env = {key: value for key, value in os.environ.items() if key != 'DJANGO_SETTINGS_MODULE'}
        env['PYTHONPATH'] = str(repo_root)

        # Mirrors what the console script wrapper does, so this covers the callable
        # registered in pyproject.toml.
        result = subprocess.run(
            [sys.executable, '-c', 'from django_rq.dashboard import main; raise SystemExit(main())', '--help'],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('usage: django-rq', result.stdout)


class TestBuildConfig(unittest.TestCase):
    """Where `django-rq run` gets its queues, secret key and state directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / 'home'
        self.work = Path(tmp.name) / 'work'
        self.home.mkdir()
        self.work.mkdir()
        self.env = {'HOME': str(self.home)}
        self.redis_url = f'redis://{REDIS_CONFIG_1.host}:{REDIS_CONFIG_1.port}/{REDIS_CONFIG_1.db}'

        # The secret key's permissions must not depend on the umask it is written under.
        self.addCleanup(os.umask, os.umask(0o000))

        # Run from an empty directory so a stray ./django_rq_config.py is never picked up.
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.work)

    def _args(self, **kwargs):
        kwargs.setdefault('command', 'run')
        kwargs.setdefault('config', None)
        kwargs.setdefault('redis_url', None)
        return argparse.Namespace(**kwargs)

    def _config_file(self, body=VALID_CONFIG_BODY):
        path = self.home / 'django_rq_config.py'
        path.write_text(body)
        return str(path)

    def test_queue_source_precedence(self):
        from django_rq.dashboard.cli import build_config

        flag = {'default': {'URL': self.redis_url}}
        config_file = self._config_file()

        config, _ = build_config(self._args(redis_url=self.redis_url), env=self.env)
        self.assertEqual(config['RQ_QUEUES'], flag)

        config, _ = build_config(self._args(config=config_file), env=self.env)
        self.assertEqual(config['RQ_QUEUES']['default']['HOST'], 'localhost')

        config, _ = build_config(self._args(config=config_file, redis_url=self.redis_url), env=self.env)
        self.assertEqual(config['RQ_QUEUES'], flag)

    def test_redis_url_queues_are_discovered(self):
        from django_rq.dashboard.cli import build_config

        connection = Redis.from_url(self.redis_url)
        self.addCleanup(connection.flushdb)
        for name in ('high', 'low'):
            Queue(name, connection=connection).enqueue('os.getcwd')

        config, _ = build_config(self._args(redis_url=self.redis_url), env=self.env)
        self.assertEqual(config['RQ_QUEUES'], {'high': {'URL': self.redis_url}, 'low': {'URL': self.redis_url}})

        with self.assertRaises(SystemExit) as caught:
            build_config(self._args(redis_url='redis://localhost:1/0'), env=self.env)
        self.assertIn("can't read queues", str(caught.exception))

    def test_queue_source_is_required_to_run(self):
        from django_rq.dashboard.cli import build_config

        with self.assertRaises(SystemExit) as caught:
            build_config(self._args(), env=self.env)
        self.assertIn('--redis-url', str(caught.exception))

        # The user-management commands only touch the local database.
        config, _ = build_config(self._args(command='createsuperuser'), env=self.env)
        self.assertEqual(config['RQ_QUEUES'], {})

    def test_state_dir_location(self):
        from django_rq.dashboard.cli import build_config

        _, state_dir = build_config(self._args(redis_url=self.redis_url), env=self.env)
        self.assertEqual(state_dir, self.home / '.django-rq')

        # With a config file the state sits beside it, so each project keeps its own database.
        _, state_dir = build_config(self._args(config=self._config_file()), env=self.env)
        self.assertEqual(state_dir, self.home.resolve())

    def test_secret_key_from_config_file_wins(self):
        from django_rq.dashboard.cli import build_config

        config, _ = build_config(self._args(config=self._config_file()), env=self.env)

        self.assertEqual(config['SECRET_KEY'], 'test-secret-key')
        self.assertFalse((self.home / 'secret_key').exists())

    def test_generated_secret_key_is_stored_and_reused(self):
        from django_rq.dashboard.cli import build_config

        config, state_dir = build_config(self._args(redis_url=self.redis_url), env=self.env)
        key_file = state_dir / 'secret_key'

        self.assertTrue(config['SECRET_KEY'])
        self.assertEqual(key_file.read_text(), config['SECRET_KEY'])
        self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)

        # Sessions live in SQLite, so a restart has to reuse the same key.
        again, _ = build_config(self._args(redis_url=self.redis_url), env=self.env)
        self.assertEqual(again['SECRET_KEY'], config['SECRET_KEY'])

    def test_racing_launch_adopts_the_published_key(self):
        from django_rq.dashboard import cli

        def publish_rival_key(source, target):
            Path(target).write_text('rival-key')
            raise FileExistsError(target)

        with patch.object(cli.os, 'link', side_effect=publish_rival_key):
            config, state_dir = cli.build_config(self._args(redis_url=self.redis_url), env=self.env)

        self.assertEqual(config['SECRET_KEY'], 'rival-key')
        self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ['secret_key'])
