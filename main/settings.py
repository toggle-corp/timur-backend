"""
Django settings for main project.

For more information on this file, see
https://docs.djangoproject.com/en/4.2/topics/settings/

For the full list of settings and their values, see
https://docs.djangoproject.com/en/4.2/ref/settings/
"""

import sys
import typing
from pathlib import Path

if typing.TYPE_CHECKING:
    from urllib.parse import ParseResult as UrlParseResult

import environ
from corsheaders.defaults import default_headers
from django.core.exceptions import ImproperlyConfigured

from main.logging import log_render_custom_field, skip_health_probe_logs
from main.sentry import SentryConfig
from utils.network import parse_networks

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


env = environ.Env(
    DJANGO_DEBUG=(bool, False),
    DJANGO_SECRET_KEY=str,
    # Database
    DB_NAME=str,
    DB_USER=str,
    DB_PASSWORD=str,
    DB_HOST=str,
    DB_PORT=int,
    DB_SSLMODE=(str, "prefer"),
    # Redis
    CELERY_REDIS_URL=str,
    DJANGO_CACHE_REDIS_URL=str,
    # -- For running test (Optional)
    TEST_DJANGO_CACHE_REDIS_URL=(str, None),
    # Static, Media configs
    DJANGO_STATIC_URL=(str, "/static/"),
    DJANGO_MEDIA_URL=(str, "/media/"),
    # -- File System
    DJANGO_STATIC_ROOT=(str, BASE_DIR / "assets/static"),  # Where to store
    DJANGO_MEDIA_ROOT=(str, BASE_DIR / "assets/media"),  # Where to store
    # -- S3
    AWS_S3_ENABLED=(bool, False),
    AWS_S3_ENDPOINT_URL=(str, None),
    AWS_S3_ACCESS_KEY_ID=str,
    AWS_S3_SECRET_ACCESS_KEY=str,
    AWS_S3_REGION_NAME=str,
    AWS_S3_MEDIA_BUCKET_NAME=str,
    AWS_S3_STATIC_BUCKET_NAME=str,
    # Sentry
    SENTRY_ENABLED=(bool, False),
    SENTRY_MONITOR_CRON_TASKS=(bool, True),
    SENTRY_DEBUG=(str, False),
    SENTRY_DSN=str,
    SENTRY_TRACES_SAMPLE_RATE=(float, 0.2),
    SENTRY_PROFILE_SAMPLE_RATE=(float, 0.2),
    # App Domain
    APP_DOMAIN=str,  # https://api.example.com
    APP_FRONTEND_HOST=str,  # http://frontend.example.com
    ADDITIONAL_ALLOWED_HOST=(list, []),
    ADDITIONAL_TRUSTED_ORIGINS=(list, []),  # https://app1.example.com,https://app2.example.com
    TRUSTED_PROXY_NETWORKS=(list, []),  # 192.0.2.10,198.51.100.0/24
    API_TOKEN_OFFICE_NETWORKS=(list, []),  # 192.0.2.0/25,2001:db8::/48
    SESSION_COOKIE_DOMAIN=str,
    SESSION_COOKIE_AGE=(int, 1209600),  # seconds (Default: 2 weeks)
    CSRF_COOKIE_DOMAIN=str,
    # Health check (/health-check/ — external monitoring, distinct from /healthz probes)
    # Read as strings so an empty value / "none" can disable a check (see below); default active.
    HEALTH_CHECK_DISK_USAGE_MAX=(str, "80"),  # percent; empty/"none" -> disk check skipped
    HEALTH_CHECK_MEMORY_MIN=(str, "100"),  # MB (toggles the memory check on); empty/"none" -> skipped
    HEALTH_CHECK_SKIP_STORAGE=(bool, False),  # true -> drop the storage round-trip check
    # Misc
    TEMP_FILE_DIR=(str, "/tmp/"),
    RELEASE=(str, "develop"),
    APP_ENVIRONMENT=str,  # dev/prod
    DJANGO_APP_TYPE=str,
    APP_LOG_LEVEL=(str, "INFO"),
    DJANGO_TIME_ZONE=(str, "UTC"),
    DOCKER_HOST_IP=(str, None),
    ALLOW_DUMMY_DATA_SCRIPT=(bool, False),  # WARNING
    # Testing
    PYTEST_XDIST_WORKER=(str, None),
    # EMAIL
    EMAIL_FROM=str,
    EMAIL_BACKEND=(str, ""),  # SES|SMTP -> CONSOLE is used by default
    # -- SES Credentials - Role is preferred
    AWS_SES_AWS_ACCESS_KEY_ID=(str, None),
    AWS_SES_AWS_SECRET_ACCESS_KEY=(str, None),
    # -- SMTP
    SMTP_EMAIL_HOST=str,
    SMTP_EMAIL_PORT=int,
    SMTP_EMAIL_USERNAME=str,
    SMTP_EMAIL_PASSWORD=str,
    EMAIL_USE_TLS=(bool, False),  # STARTTLS
    EMAIL_TIMEOUT=(int, 30),  # seconds, for blocking SMTP operations
    # Google SSO
    GOOGLE_SSO_ENABLED=(bool, False),
    GOOGLE_SSO_ALLOWED_DOMAINS=(str, None),
    GOOGLE_SSO_CLIENT_ID=str,
    GOOGLE_SSO_SECRET=str,
    # Google services
    GOOGLE_CREDENTIALS_B64_GZ=(str, None),  # gzip -cn credential.json | base64 -w 0
    GOOGLE_CALENDAR_ID=(str, None),
    GOOGLE_CALENDAR_INCLUDE_DEBUG_IN_EVENT=(bool, False),
    # Slack
    SLACK_BOT_ENABLED=(bool, False),
    SLACK_BOT_NAME=(str, None),
    SLACK_BOT_ICON=(str, None),
    SLACK_BOT_TOKEN=str,
    SLACK_STANDUP_CHANNEL_ID=str,  # Channel ID (C0...), not the name
    SLACK_API_BASE_URL=(str, None),  # Override the Slack Web API URL (e.g. a local mock)
    # Slack availability (#tc-availability -> Journal)
    SLACK_AVAILABILITY_MODE=(str, "off"),  # off|shadow|live
    SLACK_AVAILABILITY_CHANNEL_ID=str,
    SLACK_AVAILABILITY_RETENTION_DAYS=(int, 90),
    SLACK_AVAILABILITY_PARSER=(str, "ollama"),
    SLACK_SIGNING_SECRET=(str, None),
    # -- Ollama
    OLLAMA_BASE_URL=str,
    OLLAMA_MODEL=str,
    OLLAMA_API_KEY=(str, None),
    OLLAMA_TIMEOUT_SECONDS=(int, 60),
    OLLAMA_NUM_CTX=(int, 8192),
    OLLAMA_KEEP_ALIVE=(str, "10m"),
    # Daily Standup
    DAILY_STANDUP_DOCUMENTATION_REF=(str, None),
    DAILY_STANDUP_MEET_LINK=(str, None),
)

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = env("DJANGO_SECRET_KEY")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = env("DJANGO_DEBUG")
ALLOW_DUMMY_DATA_SCRIPT = env("ALLOW_DUMMY_DATA_SCRIPT")

APP_SITE_NAME = "Timur"
APP_DOMAIN = typing.cast("UrlParseResult", env.url("APP_DOMAIN"))
APP_FRONTEND_HOST = typing.cast("UrlParseResult", env.url("APP_FRONTEND_HOST"))

APP_ENVIRONMENT = typing.cast("str", env("APP_ENVIRONMENT")).upper()
DJANGO_APP_TYPE = typing.cast("str", env("DJANGO_APP_TYPE"))

ALLOWED_HOSTS: list[str] = [
    *env.list("ADDITIONAL_ALLOWED_HOST"),  # type: ignore[assignment]
    typing.cast("str", APP_DOMAIN.hostname),
]

# Application definition

INSTALLED_APPS = [
    "apps.common",  # Common (NOTE: Moved to first to override some of existing commands like clearsessions)
    "banjo_utils",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.gis",
    # External apps
    "reversion",
    "admin_auto_filters",
    "django_premailer",
    "storages",
    "corsheaders",
    "rangefilter",  # Django admin date range filter
    "djangoql",
    "rest_framework",
    # -- Allauth
    "allauth",
    "allauth.account",
    "allauth.headless",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    # - Health-check: outward-facing /health-check/ endpoint for the external monitor
    #   (distinct from the pod-internal /healthz probes). Each plugin is a Django app; only the
    #   ones whose dependency this project actually has are enabled. health_check.storage is
    #   appended conditionally below (HEALTH_CHECK_SKIP_STORAGE). No rabbitmq plugin (redis cache).
    "health_check",  # required
    "health_check.db",  # stock Django health checkers
    "health_check.cache",
    "health_check.contrib.migrations",
    "health_check.contrib.psutil",  # disk + memory (needs psutil)
    "health_check.contrib.redis",  # redis cache is wired (REDIS_URL below)
    # Internal apps
    "apps.standup",
    "apps.user",
    "apps.project",
    "apps.track",
    "apps.journal",
    "apps.slack_availability",
    "apps.api_token",
]

# health_check.storage does a save/read/delete round-trip against the default storage backend
# on every /health-check/ poll. Enabled by default; set HEALTH_CHECK_SKIP_STORAGE=true to omit it
# where that round-trip is undesirable (e.g. a remote object store polled frequently).
if not env("HEALTH_CHECK_SKIP_STORAGE"):
    INSTALLED_APPS.append("health_check.storage")

MIDDLEWARE = [
    # banjo_utils HealthProbeMiddleware serves pod-local /healthz/live/ and
    # /healthz/ready/ (bypassing ALLOWED_HOSTS); keep it first.
    "banjo_utils.health.HealthProbeMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "main.middlewares.GraphQLCacheHeadersMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "main.middlewares.sentry_middleware",
    "allauth.account.middleware.AccountMiddleware",
]

ROOT_URLCONF = "main.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            "apps/templates",
        ],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "main.context_processors.app_contexts",
            ],
        },
    },
]

WSGI_APPLICATION = "main.wsgi.application"


# Database
# https://docs.djangoproject.com/en/4.2/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": env("DB_HOST"),
        "PORT": env("DB_PORT"),
        "NAME": env("DB_NAME"),
        "USER": env("DB_USER"),
        "PASSWORD": env("DB_PASSWORD"),
        "OPTIONS": {
            "options": "-c search_path=public",
            "sslmode": env("DB_SSLMODE"),
        },
    },
}


# Password validation
# https://docs.djangoproject.com/en/4.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

AUTH_USER_MODEL = "user.User"

# Internationalization
# https://docs.djangoproject.com/en/4.2/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = env("DJANGO_TIME_ZONE")

USE_I18N = True

USE_TZ = True

# The contract form in the admin posts every task of the contract, with several fields each
DATA_UPLOAD_MAX_NUMBER_FIELDS = 20_000


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.2/howto/static-files/

STATICFILES_DIRS = [
    Path("apps") / "static",
]


STATIC_URL = env("DJANGO_STATIC_URL")
MEDIA_URL = env("DJANGO_MEDIA_URL")

# Default
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

TEMP_FILE_DIR = env("TEMP_FILE_DIR")

AWS_S3_CACHED_TTL = 60 * 60 * 24

if env("AWS_S3_ENABLED"):
    AWS_S3_ENDPOINT_URL = env("AWS_S3_ENDPOINT_URL")

    AWS_S3_ACCESS_KEY_ID = env("AWS_S3_ACCESS_KEY_ID")
    AWS_S3_SECRET_ACCESS_KEY = env("AWS_S3_SECRET_ACCESS_KEY")
    AWS_S3_REGION_NAME = env("AWS_S3_REGION_NAME")

    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "bucket_name": env("AWS_S3_MEDIA_BUCKET_NAME"),
                "location": "media/",
                "file_overwrite": False,
                "querystring_expire": AWS_S3_CACHED_TTL + (60 * 60),
            },
        },
        "staticfiles": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "bucket_name": env("AWS_S3_STATIC_BUCKET_NAME"),
                "querystring_auth": False,
                "location": "static/",
                "file_overwrite": True,
            },
        },
    }
else:
    STATIC_ROOT = env("DJANGO_STATIC_ROOT")
    MEDIA_ROOT = env("DJANGO_MEDIA_ROOT")

# Default primary key field type
# https://docs.djangoproject.com/en/4.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

TIMUR_TRUSTED_ORIGINS = [
    APP_DOMAIN.geturl(),
    APP_FRONTEND_HOST.geturl(),
    *typing.cast("list[str]", env("ADDITIONAL_TRUSTED_ORIGINS")),
]

# CORS
CORS_ALLOWED_ORIGINS = TIMUR_TRUSTED_ORIGINS

CORS_ALLOW_CREDENTIALS = True
CORS_URLS_REGEX = r"(^/media/.*$)|(^/graphql/$)"
CORS_ALLOW_METHODS = (
    "DELETE",
    "GET",
    "OPTIONS",
    "PATCH",
    "POST",
    "PUT",
)

CORS_ALLOW_HEADERS = (
    *default_headers,
    # Misc
    "accept-encoding",
    "content-type",
    "origin",
    # Sentry
    "sentry-trace",
    "baggage",
)

# Sentry Config
SENTRY_ENABLED = env("SENTRY_ENABLED")

if SENTRY_ENABLED:
    SENTRY_CONFIG = SentryConfig(
        dsn=typing.cast("str", env("SENTRY_DSN")),
        debug=typing.cast("bool", env("SENTRY_DEBUG")),
        app_type=DJANGO_APP_TYPE,
        release=typing.cast("str", env("RELEASE")),
        environment=APP_ENVIRONMENT,
        send_default_pii=True,
        monitor_cron_tasks=typing.cast("bool", env("SENTRY_MONITOR_CRON_TASKS")),
        traces_sample_rate=typing.cast("float", env("SENTRY_TRACES_SAMPLE_RATE")),
        profiles_sample_rate=typing.cast("float", env("SENTRY_PROFILE_SAMPLE_RATE")),
        # Custom configs
        tags={"site": APP_DOMAIN.geturl()},
        # TODO: monitor_celery_beat_tasks=env("SENTRY_MONITOR_CELERY_BEAT_TASKS"),
    )
    SENTRY_CONFIG.init_sentry()


# See if we are inside a test environment (pytest)
TESTING = (
    any(
        [
            arg in sys.argv
            for arg in [
                "test",
                "pytest",
                "/usr/local/bin/pytest",
                "py.test",
                "/usr/local/bin/py.test",
                "/usr/local/lib/python3.6/dist-packages/py/test.py",
            ]
            # Provided by pytest-xdist
        ],
    )
    or env("PYTEST_XDIST_WORKER") is not None
)


# Security Header configuration
SESSION_COOKIE_NAME = f"timur-{APP_ENVIRONMENT}-sessionid"
CSRF_COOKIE_NAME = f"timur-{APP_ENVIRONMENT}-csrftoken"
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
CSP_DEFAULT_SRC = ["'self'"]
SECURE_REFERRER_POLICY = "same-origin"
if APP_DOMAIN.scheme == "https":
    SESSION_COOKIE_NAME = f"__Secure-{SESSION_COOKIE_NAME}"
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SECURE_HSTS_SECONDS = 30  # TODO: Increase this slowly
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

CSRF_TRUSTED_ORIGINS = TIMUR_TRUSTED_ORIGINS

# IPs/CIDRs of every proxy hop in front of the app: the edge reverse proxy and the ingress pods. X-Forwarded-For is
# read only from these (apps.api_token.auth.get_client_ip). Update it whenever the proxy chain changes.
TRUSTED_PROXY_NETWORKS = parse_networks(
    typing.cast("list[str]", env.list("TRUSTED_PROXY_NETWORKS")),
    "TRUSTED_PROXY_NETWORKS",
)

# IPs/CIDRs of the office network: the `office` alias of API tokens (apps.api_token.networks). Empty: `office` tokens
# are rejected everywhere.
API_TOKEN_OFFICE_NETWORKS = parse_networks(
    typing.cast("list[str]", env.list("API_TOKEN_OFFICE_NETWORKS")),
    "API_TOKEN_OFFICE_NETWORKS",
)

# https://docs.djangoproject.com/en/3.2/ref/settings/#std:setting-SESSION_COOKIE_DOMAIN
SESSION_COOKIE_DOMAIN = env("SESSION_COOKIE_DOMAIN")
SESSION_COOKIE_AGE = env("SESSION_COOKIE_AGE")
# https://docs.djangoproject.com/en/3.2/ref/settings/#csrf-cookie-domain
CSRF_COOKIE_DOMAIN = env("CSRF_COOKIE_DOMAIN")

TOKEN_DEFAULT_RESET_TIMEOUT_DAYS = 7

# EMAIL
SPECIFED_EMAIL_BACKEND: str = env("EMAIL_BACKEND").upper()  # type: ignore[assignment]
EMAIL_FROM = env("EMAIL_FROM")
DEFAULT_FROM_EMAIL = EMAIL_FROM
EMAIL_TIMEOUT = env("EMAIL_TIMEOUT")

if not TESTING and SPECIFED_EMAIL_BACKEND == "SES":
    EMAIL_BACKEND = "django_ses.SESBackend"
    # If environment variable are not provided, then EC2 Role will be used.
    AWS_SES_ACCESS_KEY_ID = env("AWS_SES_AWS_ACCESS_KEY_ID")
    AWS_SES_SECRET_ACCESS_KEY = env("AWS_SES_AWS_SECRET_ACCESS_KEY")
elif not TESTING and SPECIFED_EMAIL_BACKEND == "SMTP":
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = env("SMTP_EMAIL_HOST")
    EMAIL_PORT = env("SMTP_EMAIL_PORT")
    EMAIL_HOST_USER = env("SMTP_EMAIL_USERNAME")
    EMAIL_HOST_PASSWORD = env("SMTP_EMAIL_PASSWORD")
    EMAIL_USE_TLS = env("EMAIL_USE_TLS")
else:
    # DUMP EMAILS TO CONSOLE
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

# Strawberry
# -- Pagination
STRAWBERRY_ENUM_TO_STRAWBERRY_ENUM_MAP = "main.graphql.enums.ENUM_TO_STRAWBERRY_ENUM_MAP"
STRAWBERRY_DEFAULT_PAGINATION_LIMIT = 50
STRAWBERRY_MAX_PAGINATION_LIMIT = 100


# Redis
CELERY_REDIS_URL = env("CELERY_REDIS_URL")
DJANGO_CACHE_REDIS_URL = env("DJANGO_CACHE_REDIS_URL")
TEST_DJANGO_CACHE_REDIS_URL = env("TEST_DJANGO_CACHE_REDIS_URL")

# Caches
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": DJANGO_CACHE_REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            # Seconds. A Redis that is down or hangs fails the cache call instead of blocking the request
            "SOCKET_CONNECT_TIMEOUT": 5,
            "SOCKET_TIMEOUT": 5,
        },
        "KEY_PREFIX": "dj_cache-",
    },
    "local-memory": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "local-memory-02",
    },
}

# Celery
CELERY_BROKER_URL = CELERY_REDIS_URL
CELERY_RESULT_BACKEND = CELERY_REDIS_URL
CELERY_TIMEZONE = TIME_ZONE
CELERY_EVENT_QUEUE_PREFIX = "timur-celery-"
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True


AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# Google SSO
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*"]
ACCOUNT_UNIQUE_EMAIL = True
LOGIN_REDIRECT_URL = APP_FRONTEND_HOST.geturl()

# HEADLESS_ONLY = True

GOOGLE_SSO_ENABLED = env("GOOGLE_SSO_ENABLED")
if env("GOOGLE_SSO_ENABLED"):
    SOCIALACCOUNT_ADAPTER = "main.allauth.SocialAccountAdapter"
    ACCOUNT_EMAIL_VERIFICATION = "none"
    SOCIALACCOUNT_QUERY_EMAIL = True
    SOCIALACCOUNT_AUTO_SIGNUP = True
    SOCIALACCOUNT_ONLY = True

    SOCIALACCOUNT_PROVIDERS = {
        "google": {
            "FETCH_USERINFO": True,
            "EMAIL_AUTHENTICATION": True,
            "EMAIL_AUTHENTICATION_AUTO_CONNECT": True,
            "APP": {
                "verified_email": env("GOOGLE_SSO_ALLOWED_DOMAINS"),
                "client_id": env("GOOGLE_SSO_CLIENT_ID"),
                "secret": env("GOOGLE_SSO_SECRET"),
                "key": "",
            },
        },
    }

# TODO: We need these lines below to allow the Google sign in popup to work.
SECURE_REFERRER_POLICY = "no-referrer-when-downgrade"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin-allow-popups"

# Google services
GOOGLE_CREDENTIALS_B64_GZ = env("GOOGLE_CREDENTIALS_B64_GZ")
GOOGLE_CALENDAR_ID = env("GOOGLE_CALENDAR_ID")
GOOGLE_CALENDAR_INCLUDE_DEBUG_IN_EVENT = env("GOOGLE_CALENDAR_INCLUDE_DEBUG_IN_EVENT")

# Health check
# banjo_utils HealthProbeMiddleware pod-local probe URLs (see MIDDLEWARE)
BANJO_HEALTH_PROBE_LIVE_URL = "/healthz/live/"
BANJO_HEALTH_PROBE_READY_URL = "/healthz/ready/"

# django-health-check (/health-check/). health_check.contrib.redis connects to settings.REDIS_URL
# (it defaults to localhost otherwise) — point it at the same redis the app already uses.
REDIS_URL = DJANGO_CACHE_REDIS_URL
HEALTHCHECK_CACHE_KEY = "app_healthcheck_key"


def _health_check_threshold(env_key):
    # Empty / "none" disables the corresponding psutil check (the plugin isn't registered);
    # any other value is the numeric threshold. Lets each environment toggle it via env alone.
    raw = typing.cast("str", env(env_key)).strip()
    return None if raw.lower() in ("", "none") else int(raw)


HEALTH_CHECK = {
    # percent; None -> disk check skipped (env HEALTH_CHECK_DISK_USAGE_MAX)
    "DISK_USAGE_MAX": _health_check_threshold("HEALTH_CHECK_DISK_USAGE_MAX"),
    # MB toggle; None -> memory check skipped (env HEALTH_CHECK_MEMORY_MIN)
    "MEMORY_MIN": _health_check_threshold("HEALTH_CHECK_MEMORY_MIN"),
}

# Slack
SLACK_BOT_ENABLED = env("SLACK_BOT_ENABLED")
if SLACK_BOT_ENABLED:
    SLACK_BOT_NAME = env("SLACK_BOT_NAME")
    SLACK_BOT_ICON = env("SLACK_BOT_ICON")
    SLACK_BOT_TOKEN = env("SLACK_BOT_TOKEN")
    SLACK_STANDUP_CHANNEL_ID = env("SLACK_STANDUP_CHANNEL_ID")
SLACK_API_BASE_URL = env("SLACK_API_BASE_URL")

# Slack availability
SLACK_AVAILABILITY_MODES = ("off", "shadow", "live")
SLACK_AVAILABILITY_PARSERS = ("ollama",)
SLACK_AVAILABILITY_MODE = env("SLACK_AVAILABILITY_MODE")
SLACK_AVAILABILITY_RETENTION_DAYS = env("SLACK_AVAILABILITY_RETENTION_DAYS")
# Optional in off mode: lets the events endpoint answer Slack's URL verification
SLACK_SIGNING_SECRET = env("SLACK_SIGNING_SECRET")
if SLACK_AVAILABILITY_MODE not in SLACK_AVAILABILITY_MODES:
    raise ImproperlyConfigured(f"Invalid SLACK_AVAILABILITY_MODE: {SLACK_AVAILABILITY_MODE}")
if SLACK_AVAILABILITY_MODE != "off":
    if not SLACK_BOT_ENABLED:
        raise ImproperlyConfigured("SLACK_AVAILABILITY_MODE requires SLACK_BOT_ENABLED")
    if not SLACK_SIGNING_SECRET:
        raise ImproperlyConfigured("SLACK_AVAILABILITY_MODE requires SLACK_SIGNING_SECRET")
    SLACK_AVAILABILITY_CHANNEL_ID = env("SLACK_AVAILABILITY_CHANNEL_ID")
    SLACK_AVAILABILITY_PARSER = env("SLACK_AVAILABILITY_PARSER")
    if SLACK_AVAILABILITY_PARSER not in SLACK_AVAILABILITY_PARSERS:
        raise ImproperlyConfigured(f"Invalid SLACK_AVAILABILITY_PARSER: {SLACK_AVAILABILITY_PARSER}")
    if SLACK_AVAILABILITY_PARSER == "ollama":
        OLLAMA_BASE_URL = env("OLLAMA_BASE_URL")
        OLLAMA_MODEL = env("OLLAMA_MODEL")
        OLLAMA_API_KEY = env("OLLAMA_API_KEY")
        OLLAMA_TIMEOUT_SECONDS = env("OLLAMA_TIMEOUT_SECONDS")
        OLLAMA_NUM_CTX = env("OLLAMA_NUM_CTX")
        OLLAMA_KEEP_ALIVE = env("OLLAMA_KEEP_ALIVE")

# Daily Standup
DAILY_STANDUP_DOCUMENTATION_REF = env("DAILY_STANDUP_DOCUMENTATION_REF")
DAILY_STANDUP_MEET_LINK = env("DAILY_STANDUP_MEET_LINK")

# Loggging
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "render_extra_context": {
            "()": "django.utils.log.CallbackFilter",
            "callback": log_render_custom_field,
        },
        # Drop successful k8s health-probe (/healthz/*) request-line logs (django.server).
        "skip_health_probes": {
            "()": "django.utils.log.CallbackFilter",
            "callback": skip_health_probe_logs,
        },
    },
    "formatters": {
        "simple": {
            "format": ("%(asctime)s: - %(short_name)s - %(message)s %(context)s"),
            "datefmt": "%Y-%m-%dT%H:%M:%S",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "simple",
            "filters": ["render_extra_context", "skip_health_probes"],
        },
    },
    "loggers": {
        **{
            app: {
                "level": env("APP_LOG_LEVEL"),
                "handlers": ["console"],
                "propagate": False,
            }
            for app in ["apps", "main", "utils", "celery", "django"]
        },
    },
    "root": {
        "level": env("APP_LOG_LEVEL"),
        "handlers": ["console"],
    },
}

if DEBUG:
    LOGGING = {
        **LOGGING,
        "formatters": {
            **LOGGING["formatters"],  # type: ignore[reportGeneralTypeIssues]
            "colored_verbose": {
                "()": "colorlog.ColoredFormatter",
                "format": ("%(log_color)s%(asctime)s: %(red)s %(short_name)-s%(reset)s %(blue)s%(message)s %(context)s"),
                "datefmt": "%m/%d %H:%M:%S",
            },
        },
        "handlers": {
            **LOGGING["handlers"],  # type: ignore[reportGeneralTypeIssues]
            "colored_console": {
                "class": "logging.StreamHandler",
                "formatter": "colored_verbose",
                "filters": ["render_extra_context", "skip_health_probes"],
            },
        },
        "loggers": {
            **{
                key: {
                    **logger,  # type: ignore[reportGeneralTypeIssues]
                    "handlers": ["colored_console"],
                }
                for key, logger in LOGGING["loggers"].items()  # type: ignore[reportAttributeAccessIssue]
            },
        },
        "root": {
            "level": env("APP_LOG_LEVEL"),
            "handlers": ["colored_console"],
        },
    }
