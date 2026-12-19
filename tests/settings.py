import os

from tests.redis_config import REDIS_CONFIG_1, REDIS_CONFIG_2

SECRET_KEY = 'a'

# Detect whether either django-redis or django-redis-cache is installed. This
# is only really used to conditionally configure options for the unit tests.
# In actually usage, no such check is necessary.
try:
    from django_redis import get_redis_connection

    REDIS_CACHE_TYPE = 'django-redis'
except ImportError:
    try:
        import redis_cache

        REDIS_CACHE_TYPE = 'django-redis-cache'
    except ImportError:
        REDIS_CACHE_TYPE = 'none'

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.messages',
    'django.contrib.sessions',
    'django_rq',
]


DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
    },
}

if REDIS_CACHE_TYPE == 'django-redis':
    CACHES = {
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': f"redis://{REDIS_CONFIG_1.host}:{REDIS_CONFIG_1.port}/{REDIS_CONFIG_1.db}",
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
            },
        },
    }
elif REDIS_CACHE_TYPE == 'django-redis-cache':
    CACHES = {
        'default': {
            'BACKEND': 'redis_cache.cache.RedisCache',
            'LOCATION': f'{REDIS_CONFIG_1.host}:{REDIS_CONFIG_1.port}',
            'KEY_PREFIX': 'django-rq-tests',
            'OPTIONS': {
                'DB': REDIS_CONFIG_2.db,
                'MAX_ENTRIES': 5000,
            },
        },
    }

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "rq_console": {
            "format": "%(asctime)s %(message)s",
            "datefmt": "%H:%M:%S",
        },
    },
    "handlers": {
        "rq_console": {
            "level": "DEBUG",
            # "class": "logging.StreamHandler",
            "class": "rq.logutils.ColorizingStreamHandler",
            "formatter": "rq_console",
            "exclude": ["%(asctime)s"],
        },
        'null': {
            'level': 'DEBUG',
            'class': 'logging.NullHandler',
        },
    },
    'loggers': {
        "rq.worker": {"handlers": ['null'], "level": "ERROR"},
    },
}


RQ_QUEUES = {
    'default': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
        'DEFAULT_TIMEOUT': 500,
        'DEFAULT_RESULT_TTL': 500,
    },
    'test': {
        'HOST': REDIS_CONFIG_2.host,
        'PORT': REDIS_CONFIG_2.port,
        'DB': REDIS_CONFIG_2.db,
    },
    'sentinel': {
        'SENTINELS': [(REDIS_CONFIG_1.host, 26736), (REDIS_CONFIG_1.host, 26737)],
        'MASTER_NAME': 'testmaster',
        'DB': REDIS_CONFIG_2.db,
        'USERNAME': 'redis-user',
        'PASSWORD': 'secret',
        'SOCKET_TIMEOUT': 10,
        'SENTINEL_KWARGS': {},
    },
    'test1': {
        'HOST': REDIS_CONFIG_2.host,
        'PORT': REDIS_CONFIG_2.port,
        'DB': REDIS_CONFIG_2.db,
        'DEFAULT_TIMEOUT': 400,
        'QUEUE_CLASS': 'tests.fixtures.DummyQueue',
    },
    'test2': {
        'HOST': REDIS_CONFIG_2.host,
        'PORT': REDIS_CONFIG_2.port,
        'DB': REDIS_CONFIG_2.db,
    },
    'test3': {
        'HOST': REDIS_CONFIG_2.host,
        'PORT': REDIS_CONFIG_2.port,
        'DB': REDIS_CONFIG_2.db,
        'DEFAULT_RESULT_TTL': 800,
        'DEFAULT_FAILURE_TTL': 900,
    },
    'async': {
        'HOST': REDIS_CONFIG_2.host,
        'PORT': REDIS_CONFIG_2.port,
        'DB': REDIS_CONFIG_2.db,
        'ASYNC': False,
    },
    'url': {
        'URL': 'redis://username:password@host:1234/',
        'DB': 4,
    },
    'url_with_db': {
        'URL': 'redis://username:password@host:1234/5',
    },
    'url_default_db': {
        'URL': 'redis://username:password@host:1234',
    },
    'django_rq_test': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
    },
    'scheduler_scheduler_active_test': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
        'ASYNC': False,
    },
    'scheduler_scheduler_inactive_test': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
        'ASYNC': False,
    },
    'worker_scheduler_active_test': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
        'ASYNC': False,
    },
    'worker_scheduler_inactive_test': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
        'ASYNC': False,
    },
    'django-redis': {
        'USE_REDIS_CACHE': 'default',
    },
    'django_rq_test2': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
    },
    'test_scheduler': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
        'DEFAULT_TIMEOUT': 400,
    },
    'test_serializer': {
        'HOST': REDIS_CONFIG_1.host,
        'PORT': REDIS_CONFIG_1.port,
        'DB': REDIS_CONFIG_1.db,
        'SERIALIZER': 'rq.serializers.JSONSerializer',
    },
}
RQ = {
    'AUTOCOMMIT': False,
}

if REDIS_CACHE_TYPE == 'django-redis-cache':
    RQ_QUEUES['django-redis-cache'] = {'USE_REDIS_CACHE': 'django-redis-cache'}

ROOT_URLCONF = 'tests.urls'

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, "templates")],
        'APP_DIRS': False,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
            'loaders': [
                'django.template.loaders.filesystem.Loader',
                'django.template.loaders.app_directories.Loader',
            ],
        },
    },
]


MIDDLEWARE = (
    'django.middleware.common.CommonMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
)

MIDDLEWARE_CLASSES = MIDDLEWARE

AUTHENTICATION_BACKENDS = ('django.contrib.auth.backends.ModelBackend',)
