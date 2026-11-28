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

SAMPLE_CONFIG_FILENAME = 'django_rq_config.py'

SAMPLE_CONFIG_TEMPLATE = '''\
"""Configuration for django-rq. Edit the values below to match your setup.

NOTE: this file contains a SECRET_KEY used to sign sessions and admin cookies.
Treat it like a password — do NOT commit it to version control.
"""

SECRET_KEY = "__SECRET_KEY__"

RQ_QUEUES = {
    "default": {
        "URL": "redis://localhost:6379/0",
    },
    # Add as many queues as you want. Each entry can use a URL (recommended,
    # works with most hosted Redis providers) or explicit HOST/PORT/DB fields.
    #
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
    """Load dashboard settings from a Python file, and report which file they came from.

    Without an explicit path, ./django_rq_config.py is used when it exists. Every setting
    is optional; build_config() supplies the ones the dashboard cannot start without. The
    path is returned because resolve_state_dir() keeps the database beside the file.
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
    """Where the dashboard keeps its database, secret key and collected static files.

    Next to the config file when there is one, otherwise ~/.django-rq, so that running
    from different working directories reuses the same database and superuser.
    """
    if config_path is not None:
        return config_path.parent

    env = os.environ if env is None else env
    home = env.get('HOME')
    return (Path(home) if home else Path.home()) / '.django-rq'


def resolve_secret_key(config: dict[str, Any], state_dir: Path) -> str:
    """Return the configured SECRET_KEY, or generate one and store it in state_dir/secret_key.

    The key is written to disk rather than kept in memory because sessions live in the
    SQLite database: a fresh key on each start would log everyone out on restart.
    """
    configured = config.get('SECRET_KEY')
    if configured:
        return str(configured)

    key_file = state_dir / 'secret_key'
    if key_file.exists():
        return key_file.read_text().strip()

    state_dir.mkdir(parents=True, exist_ok=True)
    key = get_random_secret_key()

    # mkstemp creates the file 0600 whatever the umask, and os.link publishes it in one
    # step without overwriting: the key is never readable by other users, and of two
    # launches racing to generate one, the loser adopts the key the winner published.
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


def build_config(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> tuple[dict[str, Any], Path]:
    """Collect the settings the dashboard runs on, plus the directory it stores state in.

    Queues come from --redis-url when given, else from the config file's RQ_QUEUES. There
    is no default Redis instance, so `run` needs one of the two; createsuperuser and
    changepassword only touch the local database and run without either.
    """
    config, config_path = load_config(args.config)
    state_dir = resolve_state_dir(config_path, env)

    redis_url = getattr(args, 'redis_url', None)
    if redis_url:
        config['RQ_QUEUES'] = {'default': {'URL': redis_url}}
    elif not config.get('RQ_QUEUES'):
        if args.command == 'run':
            sys.exit(
                'Error: no Redis instance to monitor.\n'
                'Pass --redis-url redis://localhost:6379/0, or run `django-rq init` to '
                f'generate a {SAMPLE_CONFIG_FILENAME} and set RQ_QUEUES in it.'
            )
        config['RQ_QUEUES'] = {}

    config['SECRET_KEY'] = resolve_secret_key(config, state_dir)
    return config, state_dir


def write_sample_config() -> None:
    """Write a starter django_rq_config.py into the current directory."""
    path = Path.cwd() / SAMPLE_CONFIG_FILENAME
    if path.exists():
        sys.exit(f"{path} already exists. Refusing to overwrite.")

    body = SAMPLE_CONFIG_TEMPLATE.replace("__SECRET_KEY__", get_random_secret_key())
    path.write_text(body)
    print(f"Wrote {path}")
    print("Edit it to point at your Redis instance(s), then run `django-rq run`.")


def configure_django(config: dict[str, Any], state_dir: Path) -> None:
    """Configure Django settings programmatically."""
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / 'django_rq.sqlite3'

    debug = config.get('DEBUG', True)

    # Default to localhost only for security. Users can override in config
    # if they need to access the dashboard from other hosts.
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


def check_or_create_superuser() -> None:
    """Check if superuser exists, prompt to create one if not."""
    from django.contrib.auth import get_user_model
    from django.core.management.base import CommandError

    User = get_user_model()

    if User.objects.filter(is_superuser=True).exists():
        return

    print("=" * 70)
    print("No superuser found. You need to create one to access the dashboard.")
    print("=" * 70)
    print()

    try:
        call_command('createsuperuser', interactive=True)
        print()
        print("✓ Superuser created successfully!")
        print()
    except KeyboardInterrupt:
        print("\n\nSuperuser creation cancelled.")
        print("You need a superuser account to access the dashboard.")
        sys.exit(1)
    except CommandError as e:
        print(f"\n✗ Error creating superuser: {e}")
        print("\nPlease run the command again to retry.")
        sys.exit(1)
    except Exception as e:
        print(f"\n✗ Unexpected error: {e}")
        print("\nPlease run the command again to retry.")
        sys.exit(1)


def collect_static_files() -> None:
    """Collect static files if not in DEBUG mode."""
    if not settings.DEBUG:
        call_command('collectstatic', '--no-input', verbosity=0)


def run_server(host: str, port: int) -> None:
    """Run the Django development server."""
    print(f"Starting RQ Dashboard at http://{host}:{port}/")
    print("WARNING: do not expose this dashboard directly to the public internet.")
    print("Press Ctrl+C to stop.")
    print()

    # Use --insecure flag to serve static files even when DEBUG=False.
    # This is acceptable for a standalone dashboard tool.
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

    subparsers.add_parser(
        'init',
        help=f'Generate a starter {SAMPLE_CONFIG_FILENAME} in the current directory.',
    )

    run_parser = subparsers.add_parser(
        'run',
        help='Start the dashboard development server.',
        description=(
            "Start the dashboard development server. "
            "For public access, put a production web server in front of it."
        ),
    )
    run_parser.add_argument(
        '--config',
        '-c',
        help=(
            f'Path to a Python config file. Defaults to ./{SAMPLE_CONFIG_FILENAME} if present in the current directory.'
        ),
    )
    run_parser.add_argument(
        '--redis-url',
        help=(
            'Monitor a single queue named "default" on this Redis instance, e.g. '
            'redis://localhost:6379/0. Replaces RQ_QUEUES from the config file; required '
            'when there is no config file.'
        ),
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

    config_help = (
        f'Path to a Python config file. Defaults to ./{SAMPLE_CONFIG_FILENAME} if present in the current directory.'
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
    check_or_create_superuser()
    run_server(args.host, args.port)


if __name__ == '__main__':
    main()
