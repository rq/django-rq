"""
Standalone RQ Dashboard CLI.

Usage:
    django-rq init                       # generate ./django_rq_config.py
    django-rq run                        # uses ./django_rq_config.py if present
    django-rq run --redis-url redis://localhost:6379/0
    django-rq run --config my_config.py --host 127.0.0.1 --port 8080
    django-rq createsuperuser            # add a superuser
    django-rq changepassword <username>  # reset a password
"""

import argparse
import importlib.util
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import django
from django.conf import settings
from django.core.management import call_command
from django.core.management.utils import get_random_secret_key
from redis.exceptions import RedisError
from rq import Queue

from django_rq.connection_utils import get_redis_connection

SAMPLE_CONFIG_FILENAME = 'django_rq_config.py'

SAMPLE_CONFIG_TEMPLATE = '''\
"""Configuration for django-rq.

SECRET_KEY signs login sessions: treat it like a password and don't commit this file.
"""

SECRET_KEY = "__SECRET_KEY__"

RQ_QUEUES = {
    "default": {
        "URL": "redis://localhost:6379/0",
    },
    # Each queue takes a URL or HOST/PORT/DB fields.
    # "high": {
    #     "URL": "redis://:password@redis.example.com:6380/0",
    #     "SSL": True,
    # },
    # "low": {
    #     "HOST": "localhost",
    #     "PORT": 6379,
    #     "DB": 1,
    #     # "PASSWORD": "...",
    # },
}

ALLOWED_HOSTS = ["127.0.0.1", "localhost"]  # add your hostname for remote access

# Optional settings — uncomment to use:
# DEBUG = True
'''


CONFIG_SETTINGS = ('RQ_QUEUES', 'SECRET_KEY', 'RQ', 'DEBUG', 'ALLOWED_HOSTS')


def load_config(explicit: str | None) -> tuple[dict[str, Any], Path | None]:
    """Return the settings in the config file and its path, or ({}, None) without one.

    Without an explicit path, ./django_rq_config.py is used if it exists.
    """
    if explicit:
        config_path = Path(explicit).resolve()
        if not config_path.exists():
            sys.exit(f"Error: Config file not found: {config_path}")
    else:
        config_path = (Path.cwd() / SAMPLE_CONFIG_FILENAME).resolve()
        if not config_path.exists():
            return {}, None

    spec = importlib.util.spec_from_file_location("rq_config", config_path)
    if spec is None or spec.loader is None:
        sys.exit(f"Error: Could not load config file: {config_path}")

    config_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config_module)

    config = {name: getattr(config_module, name) for name in CONFIG_SETTINGS if hasattr(config_module, name)}
    return config, config_path


def resolve_state_dir(config_path: Path | None, env: Mapping[str, str] | None = None) -> Path:
    """Where the database, secret key and static files live: beside the config file, else ~/.django-rq."""
    if config_path is not None:
        return config_path.parent

    env = os.environ if env is None else env
    home = env.get('HOME')
    return (Path(home) if home else Path.home()) / '.django-rq'


def resolve_secret_key(config: dict[str, Any], state_dir: Path) -> str:
    """Return the configured SECRET_KEY, or one stored in state_dir/secret_key.

    The key is persisted because a new one on each start would log everyone out.
    """
    configured = config.get('SECRET_KEY')
    if configured:
        return str(configured)

    key_file = state_dir / 'secret_key'
    if key_file.exists():
        return key_file.read_text().strip()

    state_dir.mkdir(parents=True, exist_ok=True)
    key = get_random_secret_key()

    # mkstemp creates the file 0600; os.link publishes it without overwriting, so a
    # launch that loses a race adopts the winner's key.
    fd, tmp_path = tempfile.mkstemp(dir=state_dir, prefix='secret_key.')
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(key)
        try:
            os.link(tmp_path, key_file)
        except FileExistsError:
            return key_file.read_text().strip()
    finally:
        os.unlink(tmp_path)

    return key


def discover_queues(redis_url: str) -> dict[str, dict[str, str]]:
    """Return an RQ_QUEUES entry for each queue registered on this Redis."""
    try:
        with get_redis_connection({'URL': redis_url}) as connection:
            names = [queue.name for queue in Queue.all(connection=connection)]
    except (RedisError, ValueError) as e:
        sys.exit(f"Error: can't read queues from --redis-url: {e}")
    # RQ registers a queue on its first enqueue, so a fresh Redis has none yet.
    return {name: {'URL': redis_url} for name in names or ['default']}


def build_config(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> tuple[dict[str, Any], Path]:
    """Return the dashboard settings and state directory.

    Queues come from --redis-url, else the config file's RQ_QUEUES; only `run` needs them.
    """
    config, config_path = load_config(args.config)
    state_dir = resolve_state_dir(config_path, env)

    redis_url = getattr(args, 'redis_url', None)
    if redis_url:
        config['RQ_QUEUES'] = discover_queues(redis_url)
    elif not config.get('RQ_QUEUES'):
        if args.command == 'run':
            sys.exit("Error: no queues configured, pass --redis-url or set RQ_QUEUES (see `django-rq init`)")
        config['RQ_QUEUES'] = {}

    config['SECRET_KEY'] = resolve_secret_key(config, state_dir)
    return config, state_dir


def write_sample_config() -> None:
    """Write a starter django_rq_config.py into the current directory."""
    path = Path.cwd() / SAMPLE_CONFIG_FILENAME
    if path.exists():
        sys.exit(f"Error: {path} already exists")

    body = SAMPLE_CONFIG_TEMPLATE.replace("__SECRET_KEY__", get_random_secret_key())
    path.write_text(body)
    print(f"Wrote {path}; set RQ_QUEUES in it, then run `django-rq run`")


def configure_django(config: dict[str, Any], state_dir: Path) -> None:
    """Configure Django settings programmatically."""
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / 'django_rq.sqlite3'

    # Off by default: the debug error page shows RQ_QUEUES, including passwords in Redis URLs.
    debug = config.get('DEBUG', False)
    allowed_hosts = config.get('ALLOWED_HOSTS', ['127.0.0.1', 'localhost'])

    settings.configure(
        DEBUG=debug,
        ALLOWED_HOSTS=allowed_hosts,
        SECRET_KEY=config['SECRET_KEY'],
        ROOT_URLCONF='django_rq.dashboard.urls',
        INSTALLED_APPS=[
            'django.contrib.contenttypes',
            'django.contrib.admin',
            'django.contrib.auth',
            'django.contrib.messages',
            'django.contrib.sessions',
            'django.contrib.staticfiles',
            'django_rq',
        ],
        DATABASES={
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': str(db_path),
            }
        },
        MIDDLEWARE=[
            'django.middleware.security.SecurityMiddleware',
            'django.contrib.sessions.middleware.SessionMiddleware',
            'django.middleware.common.CommonMiddleware',
            'django.middleware.csrf.CsrfViewMiddleware',
            'django.contrib.auth.middleware.AuthenticationMiddleware',
            'django.contrib.messages.middleware.MessageMiddleware',
        ],
        TEMPLATES=[
            {
                'BACKEND': 'django.template.backends.django.DjangoTemplates',
                'DIRS': [],
                'APP_DIRS': True,
                'OPTIONS': {
                    'context_processors': [
                        'django.template.context_processors.debug',
                        'django.template.context_processors.request',
                        'django.contrib.auth.context_processors.auth',
                        'django.contrib.messages.context_processors.messages',
                    ],
                },
            },
        ],
        STATIC_URL='/static/',
        STATIC_ROOT=str(state_dir / 'django_rq_static'),
        RQ_QUEUES=config['RQ_QUEUES'],
        RQ=config.get('RQ', {}),
        DEFAULT_AUTO_FIELD='django.db.models.BigAutoField',
        LOGIN_URL='/admin/login/',
        LOGIN_REDIRECT_URL='/',
    )

    django.setup()


def require_superuser() -> None:
    """Exit when no superuser exists, since nobody could log in."""
    from django.contrib.auth import get_user_model

    if not get_user_model().objects.filter(is_superuser=True).exists():
        sys.exit("Error: no superuser exists, run `django-rq createsuperuser` (with the same --config, if you use one)")


def collect_static_files() -> None:
    """Collect static files if not in DEBUG mode."""
    if not settings.DEBUG:
        call_command('collectstatic', '--no-input', verbosity=0)


def run_server(host: str, port: int) -> None:
    """Run the Django development server."""
    # runserver prints the URL and how to quit.
    print("WARNING: do not expose this dashboard directly to the public internet.")

    # --insecure makes runserver serve static files when DEBUG is off.
    if settings.DEBUG:
        call_command('runserver', f'{host}:{port}', use_reloader=False)
    else:
        call_command('runserver', f'{host}:{port}', '--insecure', use_reloader=False)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='django-rq',
        description='Run a standalone RQ Dashboard.',
    )
    subparsers = parser.add_subparsers(dest='command', metavar='<command>')
    config_help = f'Config file (default: ./{SAMPLE_CONFIG_FILENAME} if present).'

    subparsers.add_parser(
        'init',
        help=f'Generate a starter {SAMPLE_CONFIG_FILENAME} in the current directory.',
    )

    run_parser = subparsers.add_parser(
        'run',
        help='Start the dashboard development server.',
        description='Start the dashboard development server. For public access, put a web server in front of it.',
    )
    run_parser.add_argument('--config', '-c', help=config_help)
    run_parser.add_argument(
        '--redis-url',
        help='Redis to monitor, e.g. redis://localhost:6379/0. Its queues are found at startup. Overrides RQ_QUEUES.',
    )
    run_parser.add_argument(
        '--host',
        default='127.0.0.1',
        help='Host to bind the server to (default: 127.0.0.1)',
    )
    run_parser.add_argument(
        '--port',
        '-p',
        type=int,
        default=8000,
        help='Port to bind the server to (default: 8000)',
    )

    create_parser = subparsers.add_parser(
        'createsuperuser',
        help='Create a new superuser (interactive).',
    )
    create_parser.add_argument('--config', '-c', help=config_help)

    password_parser = subparsers.add_parser(
        'changepassword',
        help="Change a user's password (interactive).",
    )
    password_parser.add_argument('username', help='Username whose password should be changed.')
    password_parser.add_argument('--config', '-c', help=config_help)

    return parser


def parse_args(args: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments."""
    return build_parser().parse_args(args)


def main() -> None:
    """Main entry point for the django-rq CLI."""
    args = parse_args()

    if args.command is None:
        build_parser().print_help()
        sys.exit(0)

    if args.command == 'init':
        write_sample_config()
        return

    config, state_dir = build_config(args)
    configure_django(config, state_dir)
    call_command('migrate', verbosity=0)

    if args.command == 'createsuperuser':
        call_command('createsuperuser')
        return

    if args.command == 'changepassword':
        call_command('changepassword', args.username)
        return

    # args.command == 'run'
    collect_static_files()
    require_superuser()
    run_server(args.host, args.port)


if __name__ == '__main__':
    main()
