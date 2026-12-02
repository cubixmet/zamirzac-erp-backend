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
   - Currently records bill payments by calling `PATCH /api/v1/purchases/bills/{id}/` with `{"paid_amount": ...}`, which is now blocked on `Posted` bills.
   - Action required: Switch `SupplierPayments` to `POST /api/v1/purchases/bills/{id}/record-payment/` (implemented).

10. **Stock Movements & Transfers Immutability (`StockMovementViewSet`, `StockTransferViewSet`)**
    - Both ViewSets allow only `GET` and `POST` (`PATCH`/`PUT`/`DELETE` return `405 Method Not Allowed`).
    - Action required: Confirm no frontend screen offers edit/delete actions on stock movements or stock transfers.

11. **Wire `Void` Buttons to Backend Reversal Endpoints**
    - `DataTable` (`src/components/erp/DataTable.tsx`) removes a row from local React state only when `removeLabel="Void"` has no `onDelete` handler:
      - `JournalEntries` (`src/components/accounting/sections.tsx`): wire to `POST /finance/journal-entries/{id}/reverse/`.
      - `Receipts` (`accounting/sections.tsx`) & `CustomerReceipts` (`sales/sales-sections.tsx`): wire to `POST /sales/payments/{id}/void/`.
      - `PurchaseBills` (`ops/purchase-sections.tsx`): wire to `POST /purchases/bills/{id}/void/`.
      - `SalesInvoices` (`sales/sales-sections.tsx`): wire to `POST /sales/invoices/{id}/void/` instead of `DELETE`.
      - `Payments` (`accounting/sections.tsx`) & `CashBank` Transfers (`accounting/sections.tsx`) / `CreditNotes` (`sales/sales-sections.tsx`): hide/disable Void where no direct void endpoint applies, or wire Supplier Payments to `/purchases/bills/{id}/void-payment/`.

12. **Manufacturing Order Completion (`ProductionOrderViewSet`)**
    - `POST /api/v1/manufacturing/orders/{id}/complete/` now requires `Manufacturing.Edit` permission (`action_permissions_map = {"complete": "Edit"}`).
    - Action required: Ensure the Completion button on Manufacturing Production Orders is gated on `Manufacturing.Edit` rather than only `Manufacturing.Create`/`View`.
