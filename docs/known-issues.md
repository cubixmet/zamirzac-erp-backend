# 10. Known issues and debt

Still open after the fixes:

1. **Views are large.** `apps/core/views.py`, `apps/hr/views.py`, `apps/sales/views.py`, and `apps/purchases/views.py` each mix HTTP, permissions, and some business rules. They work and are tested. Splitting them is cleanup, not a bugfix.
2. **No rate limit except login.** Password change, punch, and exports are not throttled.
3. **SQLite concurrency is only retried, not perfect.** Party-code tests can still be slower on SQLite. Production Postgres does not have this problem.
4. **`staticfiles/` warning in tests.** WhiteNoise warns because the directory is missing until `collectstatic`. Harmless for the API.
5. **N+1 was not re-measured on every list.** Several list views already use `select_related` / `prefetch_related`, and there are tests named `test_*_query_optimization.py`. This pass did not attach django-debug-toolbar or record before/after query counts for every endpoint.
6. **Secrets in the local `.env`.** Git ignores the file, but the values are real. Rotate them. See QUESTIONS.md.
7. **Frontend and backend can drift.** This repo does not contain the React screens. A green API test does not prove every button on `erp.zamirzac.com` is wired.
