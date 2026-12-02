# Deployment & Manual Operations Notes

Running checklist of manual configuration, database, and server actions required during deployment (not automated by migrations or code).

1. **Grant `Employees.Approve` to HR Role in Live Database**
   - `TravelClaimViewSet` enforces `erp_module = "Employees"` with `action_permissions_map = {"approve": "Approve", "reject": "Approve"}`.
   - Seeded `populate_roles.py` leaves `HR & Payroll Officer` with `Employees: VCEDX` (`Approve: False`).
   - Action required: In the live database (or Settings → Roles UI), grant `Employees.Approve = True` to the `HR & Payroll Officer` role (and any HR manager role expected to approve/reject travel claims).

2. **Protect `/media/` Uploads and Force Safe Download Headers in Reverse Proxy (Nginx)**
   - In production (`DEBUG=False`), Django does not serve `MEDIA_URL` (`config/urls.py` serves media only when `DEBUG=True`, and WhiteNoise serves `staticfiles` only).
   - Direct `/media/...` URLs stored on models (e.g. `CompanyDocument.file`) bypass Django authentication and `SecurityMiddleware` unless intercepted by your proxy.
   - Action required:
     - Configure Nginx/reverse proxy to block unauthenticated direct downloads under `/media/` (use `auth_request` or `X-Accel-Redirect` via Django's authenticated `/api/v1/documents/{id}/download/` endpoint).
     - Set `add_header X-Content-Type-Options "nosniff" always;` and `Content-Disposition: attachment` on any user-uploaded media responses served outside Django.

3. **Run Read-Only Data Integrity Audit on Production Copy**
   - Command: `python manage.py audit_data_integrity`
   - Checks (strictly read-only):
     - `PurchaseBill` records with `stage="Posted"` missing a `JournalEntry` or `StockMovement`
     - `Branch` records with `null` `latitude` or `longitude` (where geofence check cannot run)
     - `CompanyDocument` records with extensions outside `ALLOWED_DOCUMENT_EXTENSIONS`
     - `PayrollRun` records sharing the same normalized month under different spellings or codes
     - Duplicate `PayrollSlip` records for the same `(payroll_run, employee)`
     - Active `User` accounts with no linked active `Employee` profile
   - Action required: Inspect any reported anomalies manually on a DB copy before applying repair scripts or constraints.

4. **Production Environment Variables & Secret Rotation**
   - Set `ENVIRONMENT=production` explicitly in production (missing `ENVIRONMENT` fails closed for `TEST_EMAIL_RECIPIENT`).
   - Whenever `WHATSAPP_API_TOKEN` is set in production, `WHATSAPP_APP_SECRET` must also be set (`ImproperlyConfigured` otherwise), along with a strong non-empty `WHATSAPP_WEBHOOK_VERIFY_TOKEN`.
   - Rotate any credentials/tokens that were previously committed or stored in `.env` prior to hardening.

5. **PostgreSQL Advisory Lock Behavior (`generate_monthly`)**
   - `PayrollRunViewSet.generate_monthly` uses `pg_advisory_xact_lock` inside `transaction.atomic()` when running on PostgreSQL (no-op on SQLite) so concurrent requests for an uncreated month wait cleanly instead of racing on `PayrollRun.objects.create`.
   - The lock key is derived from the normalized `(year, month)` (`PR-{year}-{month:02d}`) as a signed 64-bit integer (`bigint`), so `"Oct 2026"` and `"October 2026"` acquire the identical lock key.
   - Note: Neither Docker nor local PostgreSQL was available on the test workstation, so payroll tests have been run on SQLite only. Run `pytest apps/hr/tests/test_hr.py apps/hr/tests/test_hr_security.py` against a real PostgreSQL instance in staging/CI before release.
