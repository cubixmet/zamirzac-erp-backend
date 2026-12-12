# 5. API reference

Base path: `/api/v1/`. Auth: `Authorization: Bearer <access>`.

Login: `POST /api/v1/auth/login/` with `{ "email", "password" }` returns `{ access, refresh, user }`. Refresh: `POST /api/v1/auth/refresh/`.

Errors look like `{ "error": { "message", "code", "details" } }` (`apps/common/exceptions.py`). List endpoints are paginated (`count`, `results`, page size 25).

Almost every business route is a viewset: `GET/POST` on the collection, `GET/PATCH/DELETE` on `/{id}/`, plus the extra actions below. All of them require a logged-in user with the matching module permission unless noted.

| Prefix | Auth | Notes |
|--------|------|--------|
| `POST /api/v1/auth/login/` | Public, throttled | 401 on bad password, 429 after 10/min |
| `POST /api/v1/auth/refresh/` `logout/` `magic-login/` | Public / bearer | Magic login never turns on Non-GST mode |
| `GET/PATCH /api/v1/auth/me/` | Bearer | PATCH only name, phone, department |
| `POST /api/v1/auth/change-password/` | Bearer | Django password validators |
| `POST /api/v1/auth/enter-non-gst/` | Superuser | Password must start with `****` |
| `POST /api/v1/auth/exit-non-gst/` | Superuser | Returns to normal mode |
| `GET /api/v1/dashboard/summary/` | Bearer | Non-GST invoices excluded in normal mode |
| `GET /api/v1/health/` | Bearer | Process check |
| `/api/v1/users/` `/roles/` `/branches/` `/activity/` `/notifications/` `/settings/` `/documents/` `/company/` | Bearer | Settings module for company and settings |
| `/api/v1/parties/customers/` `suppliers/` `transporters/` `customer-groups/` | CRM or Purchase | Codes generated server-side |
| `/api/v1/catalog/items/` `categories/` `stock/` `boms/` `transfers/` | Inventory | |
| `/api/v1/purchases/orders/` `bills/` `returns/` | Purchase | `post`, `void`, record-payment actions |
| `/api/v1/sales/invoices/` `quotations/` `orders/` `payments/` `returns/` `leads/` | Sales | Invoice list hides Non-GST unless mode is on |
| `/api/v1/manufacturing/orders/` + `complete/` | Manufacturing | |
| `/api/v1/finance/accounts/` `journal-entries/` `payment-batches/` `fiscal-years/` | Accounting | `post`, `reverse`, `approve`, `reconcile` |
| `GET /api/v1/finance/gstr/export/` | Accounting | CSV; Non-GST invoices are not included |
| `/api/v1/hr/employees/` `attendance/punch/` `leaves/` `payroll-runs/` `travel-claims/` | HR | Punch needs lat/long; welcome email does not echo the password |
| `/api/v1/communication/messages/` `templates/` `rules/` | Automation | |
| `GET/POST /api/v1/communication/webhook/` | Meta signature | Verify token / `X-Hub-Signature-256` |

Many viewsets also expose `export/` (CSV, XLSX, or PDF via `?format=`).

Django admin is a separate login at `/admin/` and is not used by the React app.
