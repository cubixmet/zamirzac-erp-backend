# 8. Testing

```bash
source ../venv/bin/activate
pytest
```

`pytest.ini` sets `DJANGO_SETTINGS_MODULE=config.settings.testing`.

What that settings file does:

- Database `:memory:` SQLite (your `db.sqlite3` is not used)
- Celery eager, broker `memory://`
- WhatsApp token cleared
- Password hasher MD5 (faster only in tests)
- Login throttle raised to 10000/min so normal tests are not rate-limited

Last two full runs on this branch: **489 passed**, 0 failed, about 8 seconds.

The tests are not empty. They create users, post invoices, check totals, and assert 403 when a staff user touches another user's travel claim. They do **not** click the React UI. That UI is a different repository.

`ruff` is installed (`ruff check apps config`) but was not made a failing gate in this pass. `mypy` and `bandit` are not in `requirements.txt`.

Coverage percentage was not measured (`pytest-cov` is not installed). See QUESTIONS.md.
