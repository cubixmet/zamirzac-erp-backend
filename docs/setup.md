# 4. Setup

## Development

Requirements: Python 3.12, pip. Postgres and Redis are optional locally.

```bash
python3.12 -m venv ../venv
source ../venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# set USE_SQLITE=True and DB_ENGINE=django.db.backends.sqlite3 for local only
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

`manage.py` loads `config.settings.local` when `ENVIRONMENT=development`, otherwise `config.settings.production`.

## Environment variables

| Name | Local | Production |
|------|-------|------------|
| `ENVIRONMENT` | `development` | `production` |
| `DJANGO_SECRET_KEY` | any long random string | required, not a placeholder |
| `DJANGO_DEBUG` | `True` | `False` |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | real hostnames, no `*` |
| `USE_SQLITE` | `True` for laptops | must not be the only database |
| `DB_NAME` `DB_USER` `DB_PASSWORD` `DB_HOST` | ignored when SQLite | required Postgres |
| `CELERY_TASK_ALWAYS_EAGER` | `True` if no Redis | `False` |
| `REDIS_URL` / `CELERY_BROKER_URL` | optional | Redis on localhost, separate DB index from other apps |
| `CORS_ALLOWED_ORIGINS` | localhost ports | `https://erp.zamirzac.com` |
| `FRONTEND_URL` | local Vite URL | public frontend URL (used in emails) |
| `EMAIL_*` | optional | SMTP |
| `PAYMENT_BENEFICIARY_ENCRYPTION_KEYS` | 64 hex chars | real key, JSON `{"v1":"..."}` |
| `PAYMENT_BENEFICIARY_HMAC_KEY` | 64 hex chars | real key |
| `WHATSAPP_API_TOKEN` | empty in tests | live token if you send WhatsApp |
| `WHATSAPP_APP_SECRET` | empty locally | **required in production if WhatsApp is enabled** |

Never commit `.env`. It is gitignored.

## Production

See [deployment.md](deployment.md) and `DEPLOYMENT_NOTES.md`.
