"""Production settings: containers behind a TLS-terminating proxy, configured from the environment."""
from django.core.exceptions import ImproperlyConfigured

from careerbench_runner.settings.base import *  # noqa: F403

DEBUG = False
LOCAL_NO_LOGIN = False

# Known development placeholders. A deployment that copies one of these can have
# session and signing data forged.
_INSECURE_SECRET_KEYS = frozenset({"", "dev-insecure-change-me", "change-me-in-production"})
if SECRET_KEY in _INSECURE_SECRET_KEYS:  # noqa: F405
    raise ImproperlyConfigured(
        "Set DJANGO_SECRET_KEY to a unique value before running with the production settings."
    )

# Trust the proxy's scheme so request.is_secure() follows X-Forwarded-Proto.
# /healthz is answered before SecurityMiddleware, so a proxy can probe it over HTTP.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 0

# Container logs go to stdout; the platform's log driver keeps them.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "plain"},
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "django.request": {"level": "WARNING"},
        "httpx": {"level": "WARNING"},
    },
}

# Hashed filenames + gzip/brotli served by WhiteNoise; requires collectstatic
# (the production image runs it at build time).
STORAGES = {
    **STORAGES,  # noqa: F405
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
