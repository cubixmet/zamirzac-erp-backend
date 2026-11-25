"""
Celery configuration for Zamirzac Solutions ERP.
Defines Celery app instance and autodiscovery of tasks across all Django apps.
"""

import os
from celery import Celery

# Set default Django settings module for celery
_env = os.getenv("ENVIRONMENT", "development").strip().lower()
os.environ.setdefault(
    "DJANGO_SETTINGS_MODULE",
    "config.settings.production" if _env and _env != "development" else "config.settings.local",
)

app = Celery("zamirzac_erp")

# Read configuration from Django settings, using 'CELERY' namespace
app.config_from_object("django.conf:settings", namespace="CELERY")

# Autodiscover tasks in all installed apps (apps.*.tasks)
app.autodiscover_tasks()


@app.task(bind=True, ignore_result=True)
def debug_task(self):
    print(f"Request: {self.request!r}")
