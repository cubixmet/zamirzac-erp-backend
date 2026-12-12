# Zamirzac ERP backend

Django 5.1 / Django REST Framework API for Zamirzac Solutions. It covers customers, inventory, purchases, sales, GST, accounting, payroll, attendance, and WhatsApp notifications.

The React app lives in a separate repo (`zamirzac-erp-frontend`) and talks to this API at `/api/v1/`.

## Status after the December 2026 audit

| Area | Status |
|------|--------|
| Automated tests | **489 passed** (in-memory SQLite, no network) |
| `manage.py check` | Clean |
| Migrations | In sync (`makemigrations --check`) |
| Login rate limit | Working (`auth` throttle, 10/min) |
| Password change | Rejects weak, numeric, and non-string passwords |
| Welcome-email API | No longer returns the new password |

Full findings: [AUDIT.md](AUDIT.md). Setup and API notes: [docs/](docs/).

## Run locally

```bash
python3.12 -m venv ../venv
source ../venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py runserver 127.0.0.1:8000
```

Use SQLite for local work (`USE_SQLITE=True` in `.env`). Production on the server uses PostgreSQL. Do not point a local `.env` at the live database.

## Tests

```bash
pytest
```

Tests use `config.settings.testing` (in-memory SQLite, Celery eager, no real email or WhatsApp).
