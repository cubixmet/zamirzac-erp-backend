# 6. Roles and main workflows

## Roles

A `Role.matrix` is JSON: module name to `{View, Create, Edit, Delete, Approve, Export}`. Modules include Accounting, GST, Sales, Purchase, Inventory, Manufacturing, Employees, Attendance, Payroll, Travel, Automation, Reports, Settings, Documents.

- **Anonymous:** 401 on business URLs. Can attempt login.
- **Staff:** only the modules in their matrix. Cannot edit superusers or set `is_staff`.
- **Superuser:** full access. Can enter Non-GST Mode.

## Sales invoice

1. `POST /api/v1/sales/invoices/` with customer, dates, and lines.
2. Server assigns `INV-####`, computes taxable value, CGST/SGST or IGST from state codes, and total.
3. If status is Pending/Partial/Paid, a journal entry is posted and email/WhatsApp tasks are queued.
4. Payments increase `received_amount` and reduce `balance_amount`.

## Non-GST bill

1. Superuser calls `POST /api/v1/auth/enter-non-gst/` with password `****` + real password.
2. New access token has `non_gst_mode=true`.
3. New invoices are saved with `is_non_gst=true`, tax forced to 0, code `NG-####`.
4. They are omitted from GSTR, dashboard sales, and normal invoice lists.
5. `POST /api/v1/auth/exit-non-gst/` hides them again. Rows are not deleted.

## Purchase to stock

Purchase bill post increases warehouse stock and writes a journal. Void reverses both. Tests cover this in `apps/purchases/tests/`.

## Payroll

`POST /api/v1/hr/payroll-runs/generate_monthly/` builds slips from employees. Advancing the run can post to the ledger (`apps/hr/tests/test_payroll_gl_and_revisions.py`).

## Attendance

`POST /api/v1/hr/attendance/punch/` stores check-in or check-out, optional selfie, and coordinates. Appeals are a separate queue an approver accepts or rejects.
