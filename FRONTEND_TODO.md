# Frontend Follow-Up Tasks Required After Backend Hardening

Running list of frontend changes needed to stay compatible with backend security & integrity hardening on `fix/security-and-qa` (to be implemented cleanly in the dedicated frontend phase).

1. **Notifications Topbar / Alerts (`NotificationViewSet`)**
   - `POST /api/v1/notifications/` is disabled (server-generated notifications only); `PATCH` cannot mutate arbitrary notification fields outside dedicated read actions (`mark-read`, `mark-all-read`), and `DELETE /api/v1/notifications/{id}/` only permits deleting a user's own notification (global broadcasts with `user=None` return `403`/`404`).
   - Action required: Ensure the frontend UI hides or disables Dismiss/Delete on global broadcast notifications and uses `mark-read` / `mark-all-read` rather than `POST` or generic `PATCH` on `/notifications/`.

2. **Activity Log Page (`AuditLogViewSet`)**
   - `AuditLogViewSet` requires `Settings.View` permission (aligned with frontend route `/activity` gating behind Settings), so non-Settings roles cannot fetch audit logs via API.
   - Action required: Confirm no screens outside Settings attempt to fetch `/api/v1/audit-logs/`.

3. **Bank Account Numbers Masking (`Employee` API)**
   - `EmployeeSerializer.account_number` is `write_only=True` and responses return `account_number_masked` (e.g., `XXXX1234`); blank edits omit `account_number` so existing stored account numbers are preserved untouched.
   - Action required: Update employee edit/view forms (`employee-sections.tsx` and related unit tests) to display `account_number_masked` and only send `account_number` when the user types a new value.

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
