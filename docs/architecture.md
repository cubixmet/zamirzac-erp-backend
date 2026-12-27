# 2. Architecture

```
React (Vercel, erp.zamirzac.com)
        |  HTTPS + Bearer JWT
        v
Nginx :443  ->  Gunicorn :8001  ->  Django /api/v1/
                                      |
                    +-----------------+------------------+
                    |                 |                  |
                PostgreSQL          Redis            SMTP / Meta
                (production)     (Celery broker)    (email / WhatsApp)
```

Locally, SQLite replaces Postgres and Celery runs inside the request (`CELERY_TASK_ALWAYS_EAGER=True`).

## Folder map

```
manage.py
config/settings/base.py         shared settings, loads .env
config/settings/local.py        development, may fall back to SQLite
config/settings/production.py   HTTPS, Postgres required, WhatsApp secret required
config/settings/testing.py      memory DB, no network
config/urls.py                  mounts each app under /api/v1/
apps/<name>/models.py           tables
apps/<name>/serializers.py      JSON in/out
apps/<name>/views.py            HTTP handlers
apps/<name>/services.py         posting, email, GST math (where it exists)
apps/<name>/tasks.py            Celery jobs
apps/<name>/tests/              pytest modules
```

## How a request is allowed

1. `JWTAuthentication` reads `Authorization: Bearer`.
2. Default permission is `IsAuthenticated` (anonymous calls get 401).
3. Most viewsets also use `HasERPModulePermission`, which checks the user's role matrix (`View/Create/Edit/Delete/Approve/Export`) for that module.
4. `is_superuser` bypasses the matrix.

Login, refresh, magic-link, and the WhatsApp webhook are the main anonymous exceptions. The webhook checks Meta's signature when `WHATSAPP_APP_SECRET` is set.
