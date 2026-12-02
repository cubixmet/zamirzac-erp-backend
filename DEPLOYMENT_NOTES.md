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
   - Note: Neither Docker nor local PostgreSQL was available on the test workstation, so payroll tests have been run on SQLite only. Run the `.github/workflows/tests.yml` GitHub Actions PostgreSQL suite (`pytest --ds=config.settings.local` against `postgres:16`) before deployment.

6. **Compare Chart of Accounts Before First Posting**
   - Auto-posting lookups in `get_or_create_gl_account` search **by `code` only** (not `name` or `account_type`) and create these leaf accounts on demand if missing:
     - `5100` — `Purchases` (`Expense`)
     - `1150` — `GST Input Tax` (`Assets`)
     - `2110` — `Sundry Creditors` (`Liabilities`)
     - `1130` — `Sundry Debtors` (`Assets`)
     - `2120` — `GST Output Payable` (`Liabilities`)
     - `4100` / `4110` — `Sales — Kerala` / `Sales — Interstate` (`Income`), `1110` (`Cash in Hand`), `1120` (`Bank Accounts`)
     - `5290` — `Round Off` (`Expenses`)
   - Action required: Compare your real Chart of Accounts against these exact `code` values before posting bills or invoices so duplicate accounts under different codes are not created automatically.

7. **Frontend Follow-Ups Required (Purchases)**
   - **Supplier Payments screen (`zamirzac-erp-frontend/src/components/ops/purchase-sections.tsx` `SupplierPayments`)**: Currently records bill payments by calling `PATCH /api/v1/purchases/bills/{id}/` with `{"paid_amount": ...}`, which is now blocked on `Posted` bills. Switch this screen to a dedicated supplier payment endpoint once approved/implemented.
   - **Purchase Bill Branch Selection (`NewBill` & `AiBillEntry` in `purchase-sections.tsx`)**: Neither form sends a `branch` ID in the payload yet. When multiple active branches exist in the DB and the user has no `user.branch` set, creating a `Posted` bill will return `400` asking to select a branch until a branch picker is wired into the form.

8. **GitHub Actions CI Workflow (`.github/workflows/tests.yml`) Has Never Been Executed**
   - `.github/workflows/tests.yml` has been added and validated locally with PyYAML (`yaml.safe_load`; `actionlint` is not installed in this environment), but **it has never been executed on GitHub Actions** and no local PostgreSQL 16 / Docker instance was available to run it.
   - Action required: Push to CI or run `pytest --ds=config.settings.local -q` against PostgreSQL 16 (ensuring `ENVIRONMENT=ci`, `DJANGO_DEBUG=False`, and `assert connection.vendor == 'postgresql'`) before merge/deployment.
   - Note on test discovery: `main` (`fc37dca`) did not commit `pytest.ini`, `config/settings/testing.py`, or the legacy symlinked `apps/**/tests/test_*.py` files; only the newly committed security/QA test suites are tracked in Git on `fix/security-and-qa`.

9. **Parties Concurrent Code Generation Test Must Be Verified on PostgreSQL CI**
   - On SQLite, `apps/parties/tests/test_party_code_concurrency.py` (`test_concurrent_customer_creation` / `test_concurrent_supplier_creation`) is flaky under multi-threaded write contention (`database table is locked`) because SQLite uses database-wide write locks and ignores `SELECT ... FOR UPDATE`.
   - Action required: Verify both concurrency tests pass reliably under PostgreSQL 16 in the CI run (`SELECT ... FOR UPDATE` row locking on `PartySequence` + unique constraints on `Customer.code` / `Supplier.code`).

10. **Void / Reversing-Entry Endpoints**
    - `JournalEntryViewSet` exposes `POST /api/v1/finance/journal-entries/{id}/reverse/`.
    - Reversing `void` actions (never hard-deleting GL history) are also exposed on:
      - `POST /api/v1/sales/payments/{id}/void/`
      - `POST /api/v1/sales/invoices/{id}/void/`
      - `POST /api/v1/purchases/bills/{id}/void-payment/`
      - `POST /api/v1/purchases/bills/{id}/void/`
    - Posted GL entries, GL-posted payments, `Posted`/`Paid` `PurchaseBill`s, and `Pending`/`Partial`/`Paid`/`Cancelled` `SalesInvoice`s cannot be deleted directly.

11. **Supplier Payment Flow (`record-payment`)**
    - `POST /api/v1/purchases/bills/{id}/record-payment/` atomically settles a `Posted` bill, updates `paid_amount`/`balance_amount`/`payment_status`, and posts a balanced `JournalEntry` (Debit `2110` Sundry Creditors / Credit `1120` Bank, selected bank GL, or `1110` Cash).

12. **Manufacturing `complete` Permission Change**
    - `ProductionOrderViewSet.complete` now requires `Manufacturing.Edit` (`action_permissions_map = {"complete": "Edit"}`) instead of defaulting to `Create`. Review any custom roles that hold `Manufacturing.Create` without `Manufacturing.Edit`.

13. **Committed Full Test Suite & Testing Configuration**
    - `pytest.ini`, `config/settings/testing.py`, and all app `tests/` packages (with synthetic email fixtures instead of personal Gmail addresses) are now committed directly on `fix/security-and-qa` as real files rather than untracked external copies, so clean checkouts and CI run the full suite.

14. **Masked Bank Account APIs & Search Restriction (`BankAccount`, `Employee`)**
    - `BankAccountSerializer` and `EmployeeSerializer` keep `account_number` `write_only=True` and return `account_number_masked` (`•••• •••• {last4}`). Masked strings sent in writes are rejected with `400`; omitting `account_number` on `PATCH`/`PUT` leaves the DB value unchanged.
    - `/api/v1/finance/bank-accounts/?q=` matches `account_number` only for an exact 4-digit query (`iendswith`), blocking prefix/substring enumeration.
    - Note for Bank Execution CSV: `/api/v1/finance/payment-batches/{id}/download-file/` intentionally emits decrypted unmasked beneficiary account numbers for portal execution and logs an `ExportBankFile` `AuditLog` entry.
