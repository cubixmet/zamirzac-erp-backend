# Frontend Follow-Up Tasks Required After Backend Hardening

Running list of frontend changes needed to stay compatible with backend security & integrity hardening on `fix/security-and-qa` (to be implemented cleanly in the dedicated frontend phase).

1. **Notifications Topbar / Alerts (`NotificationViewSet`)**
   - `POST /api/v1/notifications/` is disabled (server-generated notifications only); `PATCH` cannot mutate arbitrary notification fields outside dedicated read actions (`mark-read`, `mark-all-read`), and `DELETE /api/v1/notifications/{id}/` only permits deleting a user's own notification (global broadcasts with `user=None` return `403`/`404`).
   - Action required: Ensure the frontend UI hides or disables Dismiss/Delete on global broadcast notifications and uses `mark-read` / `mark-all-read` rather than `POST` or generic `PATCH` on `/notifications/`.

2. **Activity Log Page (`AuditLogViewSet`)**
   - `AuditLogViewSet` requires `Settings.View` permission (aligned with frontend route `/activity` gating behind Settings), so non-Settings roles cannot fetch audit logs via API.
   - Action required: Confirm no screens outside Settings attempt to fetch `/api/v1/audit-logs/`.

3. **Bank Account Numbers Masking (`BankAccount` & `Employee` APIs)**
   - Both `BankAccountSerializer` (`/api/v1/finance/bank-accounts/`) and `EmployeeSerializer` (`/api/v1/hr/employees/`) mark `account_number` as `write_only=True` and return read-only `account_number_masked` (`•••• •••• {last4}`). Submitting a masked placeholder string (`••••`, `····`, `****`, `XXXX...`) on `POST`/`PATCH`/`PUT` is rejected with `400 Bad Request`; omitting `account_number` on `PATCH`/`PUT` preserves the stored number unchanged. `?q=` search on `/api/v1/finance/bank-accounts/` matches `account_number` strictly on exact last 4 digits (`?q=<last4>`).
   - Actions required:
     - `zamirzac-erp-frontend/src/components/accounting/sections.tsx` (lines ~47 & ~768): read `b.account_number_masked` instead of `b.account_number ? ...slice(-4) : "—"`.
     - `zamirzac-erp-frontend/src/components/hr/attendance-sections.tsx` (line ~158): read `e.account_number_masked || ""` instead of `e.account_number || ""`.
     - `zamirzac-erp-frontend/src/components/hr/employee-sections.tsx` (line ~96, `openEditSalary`, `handleSaveSalary`, salary dialog): map `e.account_number_masked || "—"` for display/payslip input, show the masked value as a hint in the salary modal while leaving the `account_number` input blank (`""`) unless the user enters a new full account number, and omit `account_number` from the `PATCH /hr/employees/{id}/` payload unless non-empty/changed (and update related frontend unit tests).

4. **Remove Developer Mode GPS Bypass Button**
   - Remove the Developer Mode GPS bypass button and forced `"verified"` geofence fallback on the frontend (`hr-sections.tsx` / attendance check-in), relying solely on backend geofence validation.

5. **Fix Stored/DOM XSS Sinks & Pre-Existing TypeScript / Unit Test Issues**
   - Sanitize HTML interpolation in `printPaymentReceipt`, `printPayslip`, and `LeafletRouteMap` tooltips/popups.
   - Fix the 3 pre-existing `tsc` errors and `tests/frontend-unit.test.mjs` failures.

6. **Communication & WhatsApp Buttons Outside Settings (`CommunicationMessage`, Templates, Rules)**
   - Communication endpoints are gated by `Automation` module permissions (`View`/`Create`/`Edit`), whereas `HR & Payroll Officer` lacks `Edit` on `Automation` (`retry`, `cancel`, `toggle`).
   - Action required: Audit UI buttons that send WhatsApp notifications or payment reminders from Sales Invoices / Quotations / HR screens so users without `Automation` permissions do not see failing actions or trigger silent 403s.

7. **Travel Claim Approval UI (`TravelClaimViewSet`)**
   - `POST /api/v1/hr/travel-claims/{id}/approve/` and `/reject/` require `Employees.Approve` permission and forbid self-approval (the claimant cannot approve/reject their own claim).
   - Action required: Gate Approve/Reject buttons on `Employees.Approve` and hide/disable them on a user's own claim.

8. **Purchase Bill Branch Selection (`NewBill` & `AiBillEntry` in `purchase-sections.tsx`)**
   - Creating a `Posted` `PurchaseBill` requires a resolved `branch` (`payload branch -> user.branch -> sole active branch -> 400`); neither `NewBill` nor `AiBillEntry` sends `branch` today.
   - Action required: Add a branch selector in `NewBill` and `AiBillEntry` (or send the selected active branch) so multi-branch companies do not receive `400` when the user has no assigned `user.branch`.

9. **Supplier Payments Screen (`SupplierPayments` in `purchase-sections.tsx`)**
   - Currently records bill payments by calling `PATCH /api/v1/purchases/bills/{id}/` with `{"paid_amount": ...}`, which is now blocked on `Posted` bills (only `notes` can be patched on a `Posted` bill).
   - Action required: Switch `SupplierPayments` to the dedicated supplier payment flow once approved and implemented on the backend.

10. **Stock Movements & Transfers Immutability (`StockMovementViewSet`, `StockTransferViewSet`)**
    - Both ViewSets allow only `GET` and `POST` (`PATCH`/`PUT`/`DELETE` return `405 Method Not Allowed`).
    - Action required: Confirm no frontend screen offers edit/delete actions on stock movements or stock transfers.

11. **Known Gap — Unwired or Backend-Unsupported `Void` Buttons in UI**
    - `DataTable` (`src/components/erp/DataTable.tsx`) removes a row from local React state only and shows `"<id> voided"` when `removeLabel="Void"` is set without an `onDelete` handler (calling **no backend API**), and no backend `void` / reversing-entry endpoint exists for `CustomerPayment`, supplier payments, `SalesInvoice`, or `PurchaseBill` (only `JournalEntry` has `POST /api/v1/finance/journal-entries/{id}/reverse/`):
      - `Receipts` (`src/components/accounting/sections.tsx:1068`) & `CustomerReceipts` (`src/components/sales/sales-sections.tsx:729`): `removeLabel="Void"` with no `onDelete`; no backend void/reversal endpoint for `CustomerPayment` (`DELETE` is blocked with `400` once a `JournalEntry` exists).
      - `Payments` (`src/components/accounting/sections.tsx:1211`): `removeLabel="Void"` with no `onDelete`; no backend supplier-payment delete/void/reversal endpoint exists.
      - `CashBank` Transfers tab (`src/components/accounting/sections.tsx:928`) & `JournalEntries` (`src/components/accounting/sections.tsx:689`): `removeLabel="Void"` with no `onDelete` (`JournalEntries` does not invoke existing `POST /finance/journal-entries/{id}/reverse/`, and Cash/Bank transfers have no dedicated void/reversal endpoint).
      - `PurchaseBills` (`src/components/ops/purchase-sections.tsx:680`): `removeLabel="Void"` with no `onDelete`; backend blocks `DELETE` (`400`) on `Posted`/`Paid`/`Partial` bills (requires Purchase Return / Debit Note).
      - `SalesInvoices` (`src/components/sales/sales-sections.tsx:291`): `removeLabel="Void"` calls `DELETE /api/v1/sales/invoices/{id}/`, which backend blocks (`400`) on `Pending`/`Partial`/`Paid`/GL-posted invoices (requires Credit Note / Sales Return).
      - `CreditNotes` (`src/components/sales/sales-sections.tsx:986`): `removeLabel="Void"` calls `DELETE /api/v1/sales/credit-notes/{id}/` (hard delete, not a reversing void).
    - Action required: Wire `JournalEntries` Void to `/reverse/`, disable/hide Void on GL-posted/settled records until reversing/void endpoints are designed, or clarify reversal workflow with Product/Accounting.

12. **Manufacturing Order Completion (`ProductionOrderViewSet`)**
    - `POST /api/v1/manufacturing/orders/{id}/complete/` now requires `Manufacturing.Edit` permission (`action_permissions_map = {"complete": "Edit"}`).
    - Action required: Ensure the Completion button on Manufacturing Production Orders is gated on `Manufacturing.Edit` rather than only `Manufacturing.Create`/`View`.
