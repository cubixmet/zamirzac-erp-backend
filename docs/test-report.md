# Test report (API, automated)

Environment: Python 3.12.13, Django 5.1.15, `config.settings.testing`, in-memory SQLite. No browser. No production.

Second full run: **489 passed, 0 failed**.

| Feature | Steps | Expected | Actual | Result | Severity |
|---------|-------|----------|--------|--------|----------|
| Password change rejects `12345678` | POST `/auth/change-password/` | 400 | Was 200, now 400 | Pass after fix | High |
| Password change rejects a number | JSON `new_password: 123456789` | 400, no crash | 400 | Pass | High |
| Password change rejects the same password | POST same value | 400 | 400 | Pass | Medium |
| Login throttle | 3 bad logins with 2/min | third is 429 | Was missing `throttle_scope`, now 429 | Pass after fix | High |
| Welcome email does not leak password | POST employee `resend-welcome` | body has no `password` | Was present in body and `details`, now removed | Pass after fix | Critical |
| Travel claim isolation | Staff lists claims | only own claim; cannot approve self | 200 list without the other claim; approve 403 | Pass | High |
| Production settings with Postgres env | import production settings | Postgres engine, health checks on | Was blocked by local `USE_SQLITE=True`, now Postgres | Pass after fix | High |
| Production settings from `DATABASE_URL` | postgres URL, leftover sqlite flag | Postgres + health checks | Pass after fix | Pass | High |
| WhatsApp secret required | production + token, no app secret | ImproperlyConfigured mentioning `WHATSAPP_APP_SECRET` | Pass | Pass | High |
| SQLite path with `D:/...` | local settings | path not prefixed with the Mac project folder | Pass after fix | Pass | Low |
| Concurrent supplier codes | 4 threads create suppliers | unique `SUP-###`, no lock error | Pass after retry | Pass | Medium |
| Sales, purchase, stock, GST, payroll, RBAC | existing suite | assertions in each test module | 489 passed including these | Pass | — |

Not verified: clicking the React app, sending a real email, calling Meta, or posting a real bank file.
