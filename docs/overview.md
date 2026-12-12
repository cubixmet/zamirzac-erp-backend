# 1. What this project actually does

This is the API for an Indian manufacturing/trading ERP (ID cards, print jobs, GST invoices) used by Zamirzac Solutions in Kerala.

It is **not** a website with HTML pages. The browser UI is a separate React app. This repo exposes JSON under `/api/v1/` plus Django admin at `/admin/`.

## Apps

| App | What it really does |
|-----|---------------------|
| `core` | Users, roles, branches, company profile, login (JWT), dashboard numbers, notifications, audit log |
| `parties` | Customers, suppliers, transporters, supplier bank accounts |
| `catalog` | Items, units, categories, stock, bills of materials, transfers |
| `purchases` | Purchase orders, bills, returns, and posting them to stock and the ledger |
| `sales` | Leads, quotations, orders, GST invoices, Non-GST bills, payments, returns |
| `manufacturing` | Production orders that consume components and create finished stock |
| `finance` | Chart of accounts, journals, GST return compile, payment batches |
| `hr` | Employees, attendance punch, leave, payroll, travel claims |
| `communication` | WhatsApp templates, outbound messages, Meta webhook |
| `common` | Shared permissions, pagination, export helpers, error shape |

## Feature status (after this audit)

| Feature | Before | After | How it was checked |
|---------|--------|-------|--------------------|
| Login + JWT | Working, no rate limit | Working, 10/min | Tests |
| Password change | Accepted `12345678` | Rejects weak passwords | Tests |
| Welcome email API | Returned the new password | Password omitted | Tests |
| Sales invoices + GST totals | Working | Working | Existing sales tests |
| Non-GST bills | Working for superusers only | Unchanged | Existing sales/security tests |
| Purchases, stock, manufacturing | Working | Working | Existing app tests |
| Payroll and attendance | Working | Working | Existing HR tests |
| Payment batches / bank crypto | Working in tests | Working | Existing finance tests |
| WhatsApp send | Needs live token; tests mock it | Not live-tested | Code + unit tests |
| Email send | Needs SMTP; tests use Django's memory backend | Not live-tested | Code + unit tests |

There is no separate "fake button" layer in this repo. If a screen in the React app does nothing, that bug is in the frontend, not here.
