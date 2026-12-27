# 3. Data model

Money is `Decimal`. Document numbers (`INV-0001`, `NG-0001`, `CUST-0001`, `SUP-001`) come from sequence tables with row locks.

```mermaid
erDiagram
  User ||--o{ Role : has
  User }o--|| Branch : works_at
  Customer ||--o{ SalesInvoice : billed
  SalesInvoice ||--|{ SalesInvoiceLine : contains
  SalesInvoice ||--o{ CustomerPayment : paid_by
  Supplier ||--o{ PurchaseBill : billed
  Item ||--o{ WarehouseStock : stored_as
  Item ||--o{ SalesInvoiceLine : sold_as
  Item ||--o{ BOMLine : component
  ProductionOrder ||--|{ ProductionOrderLine : makes
  JournalEntry ||--|{ JournalEntryLine : posts
  Account ||--o{ JournalEntryLine : debited
  Employee ||--o{ AttendanceRecord : punches
  Employee ||--o{ PayrollSlip : paid
  PayrollRun ||--|{ PayrollSlip : contains
```

Important flags:

- `SalesInvoice.is_non_gst` — excluded from GSTR and from normal dashboard totals. Only a superuser JWT with `non_gst_mode=true` can list or create these.
- `JournalEntry` lines must be debit XOR credit (database check constraints).
- Supplier bank accounts are encrypted (`apps/finance/crypto.py`) and looked up with an HMAC blind index.

`on_delete` is mostly `PROTECT` for customers, items, and accounts so posted documents cannot vanish, and `CASCADE` for child lines.
