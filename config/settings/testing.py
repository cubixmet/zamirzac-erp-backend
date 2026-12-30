# ruff: noqa: F403, F405
"""Testing settings for running unit tests in isolation."""

import os

# Force safe in-memory broker/cache & offline simulation in os.environ before loading base settings
os.environ["CELERY_BROKER_URL"] = "memory://"
os.environ["CELERY_RESULT_BACKEND"] = "cache+memory://"
os.environ["CELERY_TASK_ALWAYS_EAGER"] = "True"
os.environ["REDIS_URL"] = ""
os.environ["WHATSAPP_SIMULATE"] = "True"
os.environ["WHATSAPP_API_TOKEN"] = ""
os.environ["WHATSAPP_PHONE_NUMBER_ID"] = ""
os.environ.setdefault("ENVIRONMENT", "development")

from .base import *  # noqa: E402

DEBUG = False

# Use a >= 32-byte synthetic test secret key to satisfy RFC 7518 HMAC SHA-256 key length
SECRET_KEY = "test-only-synthetic-secret-key-at-least-64-bytes-long-for-jwt-hs256"
SIMPLE_JWT = {
    **SIMPLE_JWT,
    "SIGNING_KEY": SECRET_KEY,
}
REST_FRAMEWORK = {
    **REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {
        "auth": "10000/min",
    },
}

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
        "ATOMIC_REQUESTS": False,
    }
}

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "zamirzac-erp-test",
    }
}

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

# Faster password hashing for test execution speed
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
]

# Celery synchronous execution for unit & integration testing
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
