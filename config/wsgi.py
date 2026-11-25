"""WSGI config for Zamirzac Solutions ERP project."""

import os
from django.core.wsgi import get_wsgi_application

_env = os.getenv("ENVIRONMENT", "development").strip().lower()
os.environ.setdefault(
    "DJANGO_SETTINGS_MODULE",
    "config.settings.production" if _env and _env != "development" else "config.settings.local",
)
application = get_wsgi_application()
