# Decisions made during the autonomous audit

## 1. Stay on the existing git history
The repo already existed on `main` (`a2ae867`). A new branch `audit/full-review` was created from that commit. The original state is the parent of this branch, so it is reversible without a second baseline commit.

## 2. Do not touch the live server or production data
All checks used the local virtualenv, `config.settings.testing` (memory SQLite), and `manage.py check`. No SSH, no production `.env` edits, no emails, no WhatsApp calls.

## 3. Production Postgres wins over a leftover local SQLite flag
`build_database_config` used to abort as soon as `USE_SQLITE=True` or `DB_ENGINE=sqlite` was present, even when `DB_NAME` / `DB_USER` / `DB_HOST` or a `postgres://` URL was also set. A developer `.env` therefore made `import config.settings.production` crash. Complete Postgres settings now take priority. SQLite is still rejected in production when no Postgres target is configured.

## 4. Production always enables `CONN_HEALTH_CHECKS`
The local `.env` sets `DB_CONN_HEALTH_CHECKS=False` for SQLite. Production settings now force health checks on after the database dict is built, so a laptop `.env` cannot disable them on the server.

## 5. Windows SQLite paths are not joined to `BASE_DIR`
`Path("D:/...")` is not absolute on macOS. `resolve_sqlite_name` now treats a drive letter as absolute so the path is stored as given.

## 6. Welcome-email responses never include the password
The password is still generated and emailed. It is removed from the HTTP body and from the helper return value so API clients and nested `details` cannot read it. Operators who need the password must use the email, not the API.

## 7. Login throttle is 10 requests per minute
`CustomTokenObtainPairView` uses DRF `ScopedRateThrottle` with scope `auth`. Tests raise the limit to `10000/min` so the rest of the suite is not blocked. The throttle test temporarily sets `2/min`.

## 8. SQLite lock retries stay in the party-code path
Concurrent customer/supplier creates deadlock on SQLite ("database table is locked") even with `select_for_update`. Retries plus `PRAGMA busy_timeout` are a local-dev safety net. PostgreSQL row locks remain the real concurrency mechanism.

## 9. No broad rewrite
Views that already pass tests were left in place. Fixes are limited to the nine failures and the password leak they exposed.
