# Audit report

## Executive summary

This is a real Django REST API, not a skeleton. A previous pass had already added hundreds of tests. On this machine those tests were **480 passing and 9 failing**. The failures were real: a password came back in an API response, weak passwords were accepted, login was not rate-limited, and a laptop SQLite flag made production settings impossible to import.

After the fixes on branch `audit/full-review`, the same suite is **489 passing, twice in a row**. `manage.py check` is clean. Migrations match the models.

| | Score | Why |
|--|-------|-----|
| Before this pass | **6.5 / 10** | Core flows tested and mostly correct, but a credential leak and missing login throttle were still open, and 9 tests failed. |
| After this pass | **8 / 10** | Those holes are closed and the suite is green. Points are held back because the React UI was not clicked, query counts were not re-measured on every list, and live email/WhatsApp/bank files were not exercised. |

## Top 10 risks

1. **Welcome email returned the new password** in `apps/hr/views.py` `resend_welcome` (around the response that included `"password": raw_password` and `"details": res`). Fixed. The email helper no longer returns the password either (`apps/hr/services/email_notifications.py`).
2. **Password change skipped Django's validators** (`ChangePasswordView` in `apps/core/views.py`). `12345678` was stored. Fixed with `validate_password`.
3. **Login had no throttle** even though tests and `testing.py` expected scope `auth`. Fixed on `CustomTokenObtainPairView`.
4. **Local `.env` could block production settings** via `USE_SQLITE=True` inside `build_database_config` (`config/settings/base.py`). Fixed so a complete Postgres configuration wins.
5. **Live secrets sit in `.env`** (gitignored, but real). Not rotated here. See QUESTIONS.md.
6. **WhatsApp without `WHATSAPP_APP_SECRET` must not boot in production.** The check exists and the test passes. Confirm the server value.
7. **Large view modules** are hard to change safely. Not split in this pass.
8. **Only login is throttled.** Exports and punches are not.
9. **SQLite write locks** under threads. Retries added for party codes. Postgres is the production database.
10. **Frontend is a separate app.** API tests do not prove every screen works.

## What was fixed

- Password rules and type checks on change-password.
- Auth throttle scope and default rate `10/min`.
- Password removed from welcome-email HTTP responses.
- Production database selection ignores a leftover SQLite flag when Postgres settings are present.
- Production forces connection health checks on.
- Windows-style SQLite paths are not prefixed with `BASE_DIR`.
- Party create retries transient SQLite locks.

## What was already in good shape (verified, not rewritten)

- 489 tests covering auth, RBAC, invoices, GST compile, journals, payment batches, payroll, attendance, and IDOR-style travel claims.
- `makemigrations --check` reports no drift.
- Non-GST invoices are a boolean on `SalesInvoice`, filtered in the queryset and in `gstr_service.py`.
- Posted invoices cannot be deleted; credit notes are the intended reversal.
- Supplier bank fields use encryption plus an HMAC index.

## What remains

See [docs/known-issues.md](docs/known-issues.md) and [QUESTIONS.md](QUESTIONS.md).

## Roadmap

1. Rotate Gmail, WhatsApp, and payment keys. Confirm `WHATSAPP_APP_SECRET` on the server.
2. Review this branch, then deploy with migrate + service restart.
3. Add throttles on exports and password change.
4. Add `pytest-cov` in CI (workflow file `.github/workflows/tests.yml` already exists).
5. Later, split the largest view files only when you next change those features.

## Phase notes

- **Phase 1–3:** Mapped apps, settings, and the nine failing tests. No hallucinated imports turned up in the failing path; the bugs were missing checks and env leakage.
- **Phase 4:** Did not attach django-debug-toolbar. Existing `test_*_query_optimization.py` files still pass. No before/after query table was produced.
- **Phase 5:** Ran the full pytest suite twice. Did not drive a browser. This backend has no HTML app screens.
- **Phase 6:** Fixes are the commits on `audit/full-review`.
- **Phase 7:** `docs/` plus this file.
