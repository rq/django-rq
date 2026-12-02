"""
Standalone RQ Dashboard CLI.

Usage:
    django-rq init                       # generate ./django_rq_config.py
    django-rq run                        # uses ./django_rq_config.py if present
    django-rq run --redis-url redis://localhost:6379/0
    django-rq run --config my_config.py --host 127.0.0.1 --port 8080
    django-rq run --auth django          # sign in with Django users instead of a sign-in link
    django-rq createsuperuser            # add a superuser (for --auth django)
    django-rq changepassword <username>  # reset a password (for --auth django)
"""

import argparse
import importlib.util
import logging
import os
import secrets
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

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


def build_config(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> tuple[dict[str, Any], Path | None]:
    """Return the dashboard settings and state directory, which `--auth link` doesn't have.

    Queues come from --redis-url, else the config file's RQ_QUEUES; only `run` needs them.
    """
    env = os.environ if env is None else env
    config, config_path = load_config(args.config)

    redis_url = getattr(args, 'redis_url', None)
    if redis_url:
        config['RQ_QUEUES'] = discover_queues(redis_url)
    elif not config.get('RQ_QUEUES'):
        if args.command == 'run':
            sys.exit("Error: no queues configured, pass --redis-url or set RQ_QUEUES (see `django-rq init`)")
        config['RQ_QUEUES'] = {}

    # createsuperuser and changepassword have no --auth: they only make sense with the database.
    config['AUTH'] = getattr(args, 'auth', 'django')
    env_secret_key = env.get('DJANGO_RQ_SECRET_KEY')

    if config['AUTH'] == 'link':
        # Nothing is written to disk. Sessions are signed cookies, so a key made on each start
        # only means signing in again after a restart.
        config['TOKEN'] = env.get('DJANGO_RQ_TOKEN') or secrets.token_urlsafe(32)
        config['SECRET_KEY'] = env_secret_key or config.get('SECRET_KEY') or get_random_secret_key()
        return config, None

    state_dir = resolve_state_dir(config_path, env)
    config['SECRET_KEY'] = env_secret_key or resolve_secret_key(config, state_dir)
    return config, state_dir


def write_sample_config() -> None:
    """Write a starter django_rq_config.py into the current directory."""
    path = Path.cwd() / SAMPLE_CONFIG_FILENAME
    if path.exists():
        sys.exit(f"Error: {path} already exists")

    body = SAMPLE_CONFIG_TEMPLATE.replace("__SECRET_KEY__", get_random_secret_key())
    path.write_text(body)
    print(f"Wrote {path}; set RQ_QUEUES in it, then run `django-rq run`")


def build_settings(config: dict[str, Any], state_dir: Path | None) -> dict[str, Any]:
    """Return the Django settings for the dashboard."""
    link_auth = config['AUTH'] == 'link'

    middleware = [
        'django.middleware.security.SecurityMiddleware',
        'django.contrib.sessions.middleware.SessionMiddleware',
        'django.middleware.common.CommonMiddleware',
        'django.middleware.csrf.CsrfViewMiddleware',
        'django.contrib.auth.middleware.AuthenticationMiddleware',
        'django.contrib.messages.middleware.MessageMiddleware',
    ]

    if link_auth:
        middleware.insert(
            middleware.index('django.contrib.auth.middleware.AuthenticationMiddleware') + 1,
            'django_rq.dashboard.middleware.DashboardAuthMiddleware',
        )
        mode_settings: dict[str, Any] = {
            'ROOT_URLCONF': 'django_rq.dashboard.link_urls',
            # The dummy backend: any query raises, since `--auth link` has no tables.
            'DATABASES': {},
            'SESSION_ENGINE': 'django.contrib.sessions.backends.signed_cookies',
            'MESSAGE_STORAGE': 'django.contrib.messages.storage.cookie.CookieStorage',
            'DJANGO_RQ_TOKEN': config['TOKEN'],
        }
    else:
        if state_dir is None:
            raise ValueError('django mode keeps its database in a state directory')
        mode_settings = {
            'ROOT_URLCONF': 'django_rq.dashboard.urls',
            'DATABASES': {
                'default': {
                    'ENGINE': 'django.db.backends.sqlite3',
                    'NAME': str(state_dir / 'django_rq.sqlite3'),
                }
            },
            'LOGIN_URL': '/admin/login/',
            'LOGIN_REDIRECT_URL': '/',
        }

    return dict(
        # Off by default: the debug error page shows RQ_QUEUES, including passwords in Redis URLs.
        DEBUG=config.get('DEBUG', False),
        ALLOWED_HOSTS=config.get('ALLOWED_HOSTS', ['127.0.0.1', 'localhost']),
        SECRET_KEY=config['SECRET_KEY'],
        # Keeps a token in the address bar from reaching other sites in the Referer header.
        SECURE_REFERRER_POLICY='no-referrer',
        MIDDLEWARE=middleware,
        INSTALLED_APPS=[
            'django.contrib.contenttypes',
            'django.contrib.admin',
            'django.contrib.auth',
            'django.contrib.messages',
            'django.contrib.sessions',
            'django.contrib.staticfiles',
            'django_rq',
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
        RQ_QUEUES=config['RQ_QUEUES'],
        RQ=config.get('RQ', {}),
        DEFAULT_AUTO_FIELD='django.db.models.BigAutoField',
        **mode_settings,
    )


def configure_django(config: dict[str, Any], state_dir: Path | None) -> None:
    """Configure Django settings programmatically."""
    if state_dir is not None:
        state_dir.mkdir(parents=True, exist_ok=True)

    settings.configure(**build_settings(config, state_dir))
    django.setup()

    if config['AUTH'] == 'link':
        # Imported after setup: the middleware module imports auth models.
        from django_rq.dashboard.middleware import RedactTokenFilter

        # runserver logs every request line, query string included, through this logger.
        logging.getLogger('django.server').addFilter(RedactTokenFilter())


def dashboard_url(host: str, port: int, token: str) -> str:
    """Return the sign-in link printed by `django-rq run --auth link`."""
    # A wildcard bind address isn't one a browser can open.
    if host in ('0.0.0.0', '::'):
        host = '127.0.0.1'
    if ':' in host:
        host = f'[{host}]'
    return f'http://{host}:{port}/?{urlencode({"token": token})}'


def require_superuser() -> None:
    """Exit when no superuser exists, since nobody could log in."""
    from django.contrib.auth import get_user_model

    if not get_user_model().objects.filter(is_superuser=True).exists():
        sys.exit("Error: no superuser exists, run `django-rq createsuperuser` (with the same --config, if you use one)")


def run_server(host: str, port: int) -> None:
    """Run the Django development server."""
    # runserver prints the URL and how to quit.
    print("WARNING: do not expose this dashboard directly to the public internet.")

    # --insecure makes runserver serve static files when DEBUG is off. They come straight from the
    # app directories through the staticfiles finders, so collectstatic isn't needed.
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
    run_parser.add_argument(
        '--auth',
        choices=['link', 'django'],
        default='link',
        help=(
            'link (default): sign in with the link printed at startup, no database or user needed. '
            'django: sign in with a Django superuser (see createsuperuser).'
        ),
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
    if config['AUTH'] == 'django':
        call_command('migrate', verbosity=0)

    if args.command == 'createsuperuser':
        call_command('createsuperuser')
        return

    if args.command == 'changepassword':
        call_command('changepassword', args.username)
        return

    # args.command == 'run'
    if config['AUTH'] == 'django':
        require_superuser()
    else:
        print(f"Sign-in link: {dashboard_url(args.host, args.port, config['TOKEN'])}")
    run_server(args.host, args.port)


if __name__ == '__main__':
    main()
