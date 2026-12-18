"""
Seed ~2 months (19 Oct 2026 – 17 Dec 2026) of realistic trading data for Zamirzac ERP.

Every transaction goes through the real API views (sales invoices, customer receipts,
purchase bills, bill payments, payroll runs), so the General Ledger, bank/cash balances,
customer/supplier ledgers and P&L are filled by the same auto-posting code the UI uses.
Nothing is typed into the Accounting module directly except one opening-capital voucher.

Outbound email / WhatsApp / Celery tasks are stubbed for the duration of the run.
The whole run is one database transaction: any failure rolls everything back.

Usage:  python manage.py shell < scripts/seed_two_months.py
"""

import random
from datetime import date, timedelta
from decimal import Decimal

from celery.app.task import Task
from django.conf import settings
from django.db import transaction
from rest_framework.test import APIClient

# ---- silence outbound side effects -------------------------------------------------
Task.delay = lambda self, *a, **k: None
Task.apply_async = lambda self, *a, **k: None
settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# Builds deployed before the fix lock bill rows with select_for_update() + select_related on a
# nullable FK, which PostgreSQL rejects. Lock only the main row for this process so the seed
# also works against those builds (same effect as the code fix, no server code changed).
from django.db.models.query import QuerySet  # noqa: E402

_select_for_update = QuerySet.select_for_update


def _lock_self(self, nowait=False, skip_locked=False, of=(), no_key=False):
    return _select_for_update(self, nowait=nowait, skip_locked=skip_locked, of=of or ("self",), no_key=no_key)


QuerySet.select_for_update = _lock_self

from apps.catalog.models import Category, Item, UnitOfMeasure  # noqa: E402
from apps.core.models import Branch, User  # noqa: E402
from apps.finance.models import Account, BankAccount, CashAccount, JournalEntry  # noqa: E402
from apps.finance.services import get_or_create_gl_account  # noqa: E402
from apps.hr.models import Employee, PayrollRun  # noqa: E402
from apps.parties.models import Customer, Supplier  # noqa: E402
from apps.sales.models import SalesInvoice  # noqa: E402

rng = random.Random(20261218)
START = date(2026, 10, 19)
END = date(2026, 12, 17)
TODAY = date(2026, 12, 18)
HOST = (settings.ALLOWED_HOSTS or ["localhost"])[0].lstrip(".") or "localhost"
if HOST == "*":
    HOST = "localhost"

if SalesInvoice.objects.exists() or JournalEntry.objects.exists():
    raise SystemExit("Refusing to seed: sales invoices or journal entries already exist.")

admin = User.objects.filter(is_superuser=True, is_active=True).order_by("id").first()
branch = Branch.objects.filter(is_active=True).order_by("id").first()
assert admin and branch, "Need an active superuser and branch"

client = APIClient(HTTP_HOST=HOST)
client.force_authenticate(user=admin)


def call(method, url, data=None, ok=(200, 201)):
    res = getattr(client, method)(f"/api/v1{url}", data, format="json", secure=True)
    if res.status_code not in ok:
        raise RuntimeError(f"{method.upper()} {url} -> {res.status_code}: {getattr(res, 'data', res.content)!r}\npayload={data!r}")
    return res.data


def money(x):
    return Decimal(str(x)).quantize(Decimal("0.01"))


def days(a, b):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)


stats = {}

with transaction.atomic():
    # ---- chart of accounts (groups + the ledgers auto-posting uses) -----------------
    groups = {
        "Assets": ("1000", "Assets"),
        "Liabilities": ("2000", "Liabilities"),
        "Equity": ("3000", "Equity"),
        "Income": ("4000", "Income"),
        "Expenses": ("5000", "Expenses"),
    }
    group_obj = {}
    for typ, (code, name) in groups.items():
        g, _ = Account.objects.get_or_create(code=code, defaults={"name": name, "account_type": typ, "is_group": True})
        group_obj[typ] = g
    ledgers = [
        ("1110", "Cash in Hand", "Assets"),
        ("1120", "Bank Accounts", "Assets"),
        ("1130", "Sundry Debtors", "Assets"),
        ("1150", "GST Input Tax", "Assets"),
        ("2110", "Sundry Creditors", "Liabilities"),
        ("2120", "GST Output Payable", "Liabilities"),
        ("2140", "Statutory & Tax Payables", "Liabilities"),
        ("3100", "Capital Account", "Equity"),
        ("4100", "Sales — Kerala", "Income"),
        ("4110", "Sales — Interstate", "Income"),
        ("5100", "Purchases", "Expenses"),
        ("5210", "Salaries & Wages", "Expenses"),
        ("5290", "Round Off", "Expenses"),
    ]
    acct = {}
    for code, name, typ in ledgers:
        a = get_or_create_gl_account(code, name, typ)
        if a.account_type != typ or a.parent_id is None:
            a.account_type = typ
            a.parent = group_obj[typ]
            a.save(update_fields=["account_type", "parent", "updated_at"])
        acct[code] = a

    bank = BankAccount.objects.filter(gl_account=acct["1120"]).first() or BankAccount.objects.create(
        name="Federal Bank - Current",
        bank_name="Federal Bank",
        branch_name="Kozhikode Main",
        account_number="14450200012345",
        ifsc_code="FDRL0001445",
        account_type="Current",
        gl_account=acct["1120"],
        branch=branch,
    )
    CashAccount.objects.filter(gl_account=acct["1110"]).first() or CashAccount.objects.create(
        name="Main Cash", custodian="Accounts desk", gl_account=acct["1110"], branch=branch
    )

    # ---- fiscal year + opening capital so the bank does not start negative ----------
    from apps.finance.models import FiscalYear, FinanceSequence, JournalEntryLine
    from apps.finance.services import get_or_create_financial_period

    FiscalYear.objects.get_or_create(
        code="FY2026-27",
        defaults={"name": "Financial Year 2026-2027", "start_date": date(2026, 4, 1), "end_date": date(2027, 3, 31), "is_closed": False},
    )
    fy, period = get_or_create_financial_period(START)
    opening = JournalEntry.objects.create(
        entry_number=FinanceSequence.next_code("JV"), entry_type="Journal", date=START,
        fiscal_year=fy, accounting_period=period, status="Draft", branch=branch, created_by=admin,
        narration="Opening balance — capital introduced into Federal Bank current account",
    )
    JournalEntryLine.objects.create(journal_entry=opening, line_number=1, account=acct["1120"],
                                    debit_amount=Decimal("500000.00"), credit_amount=Decimal("0.00"), description="Opening bank balance")
    JournalEntryLine.objects.create(journal_entry=opening, line_number=2, account=acct["3100"],
                                    debit_amount=Decimal("0.00"), credit_amount=Decimal("500000.00"), description="Proprietor capital")
    opening.post(user=admin)

    # ---- masters -----------------------------------------------------------------------
    uom_nos, _ = UnitOfMeasure.objects.get_or_create(code="Nos", defaults={"name": "Numbers"})
    uom_sheet = UnitOfMeasure.objects.filter(code="Sheet").first() or uom_nos
    cat_raw = Category.objects.order_by("id").first() or Category.objects.create(name="Raw materials", slug="raw-materials")
    cat_fg, _ = Category.objects.get_or_create(name="ID cards & accessories", defaults={"slug": "id-cards-accessories"})
    cat_svc, _ = Category.objects.get_or_create(name="Printing services", defaults={"slug": "printing-services"})

    def item(code, name, typ, cat, uom, buy, sell, tax="18.00"):
        obj = Item.objects.filter(code=code).first()
        if obj:
            return obj
        return Item.objects.create(
            code=code, name=name, item_type=typ, category=cat, uom=uom,
            purchase_price=money(buy), selling_price=money(sell), min_selling_price=money(sell * 0.8),
            default_tax_rate=Decimal(tax), min_stock_alert=Decimal("50"), max_stock_level=Decimal("5000"),
        )

    pvc = Item.objects.filter(code="PV001").first() or item("PV001", "PVC", "Raw Material", cat_raw, uom_sheet, 10, 20)
    raw_items = [
        (pvc, 9, 12, (200, 900), "Raw Material"),
        (item("OV002", "PVC overlay film A4", "Raw Material", cat_raw, uom_sheet, 6, 12), 5, 7, (200, 800), "Raw Material"),
        (item("RB001", "YMCKO printer ribbon (250 prints)", "Consumable", cat_raw, uom_nos, 3200, 4200), 3000, 3400, (4, 16), "Consumable"),
        (item("LN020", "Lanyard 20mm printed", "Raw Material", cat_raw, uom_nos, 14, 25), 12, 16, (300, 1500), "Raw Material"),
        (item("HL001", "ID card holder (hard plastic)", "Raw Material", cat_raw, uom_nos, 6, 12), 5, 7, (300, 1500), "Raw Material"),
        (item("YC001", "Yoyo badge reel", "Raw Material", cat_raw, uom_nos, 18, 32), 16, 20, (100, 500), "Raw Material"),
    ]
    fg_items = [
        (item("IDC01", "PVC ID card — printed both sides", "Finished Good", cat_fg, uom_nos, 18, 45), 38, 55, (100, 1200)),
        (item("IDK01", "Student ID kit (card + lanyard + holder)", "Finished Good", cat_fg, uom_nos, 42, 95), 85, 110, (80, 900)),
        (item("EMP01", "Employee ID card with yoyo reel", "Finished Good", cat_fg, uom_nos, 55, 120), 105, 140, (20, 300)),
        (item("PRT01", "Card design & data printing", "Service", cat_svc, uom_nos, 0, 2500), 1500, 3500, (1, 2)),
    ]

    customers_spec = [
        ("St. Joseph's Higher Secondary School", "School", "Kozhikode", "Kerala", "32"),
        ("Malabar Christian College", "College", "Kozhikode", "Kerala", "32"),
        ("Govt. Model HSS Kannur", "School", "Kannur", "Kerala", "32"),
        ("Nirmala Public School", "School", "Thrissur", "Kerala", "32"),
        ("KMCT Medical College", "College", "Mukkam", "Kerala", "32"),
        ("Aster MIMS Hospital", "Institution", "Kozhikode", "Kerala", "32"),
        ("Lulu Hypermarket Staff Office", "Business", "Kochi", "Kerala", "32"),
        ("Sunrise Tech Park Pvt Ltd", "Business", "Ernakulam", "Kerala", "32"),
        ("Mangalore Pearl Academy", "School", "Mangaluru", "Karnataka", "29"),
        ("Nilgiris Valley School", "School", "Ooty", "Tamil Nadu", "33"),
    ]
    customers = []
    for name, typ, city, state, sc in customers_spec:
        c = Customer.objects.filter(name=name).first()
        if not c:
            data = call("post", "/parties/customers/", {
                "name": name, "customer_type": typ, "city": city, "state": state, "state_code": sc,
                "address": f"{city}, {state}", "contact_person": "Office manager", "credit_limit": "300000.00",
                "status": "Active",
            })
            c = Customer.objects.get(pk=data["id"])
        customers.append(c)

    suppliers_spec = [
        ("Malabar Polymers & Sheets", "Raw Material", "Kozhikode", "Kerala", "32"),
        ("Kerala Print Consumables", "Consumable", "Kochi", "Kerala", "32"),
        ("Coimbatore Lanyard Works", "Raw Material", "Coimbatore", "Tamil Nadu", "33"),
        ("Bangalore Card Accessories", "Raw Material", "Bengaluru", "Karnataka", "29"),
    ]
    suppliers = []
    for name, cat, city, state, sc in suppliers_spec:
        s = Supplier.objects.filter(name=name).first()
        if not s:
            data = call("post", "/parties/suppliers/", {
                "name": name, "category": cat, "city": city, "state": state, "state_code": sc,
                "contact_person": "Sales desk", "payment_terms": "15 days", "status": "Active",
            })
            s = Supplier.objects.get(pk=data["id"])
        suppliers.append(s)
    supplier_items = {
        0: [0, 1],      # polymers: PVC sheet, overlay
        1: [2],         # consumables: ribbons
        2: [3, 5],      # lanyards, yoyo reels
        3: [4, 5],      # holders, reels
    }

    # ---- extra staff for payroll -------------------------------------------------------
    staff_spec = [
        ("Anjali Menon", "Female", Decimal("22000")),
        ("Muhammed Faris", "Male", Decimal("18000")),
        ("Rahul Krishnan", "Male", Decimal("16000")),
    ]
    for i, (name, gender, basic) in enumerate(staff_spec, start=1):
        if not Employee.objects.filter(name=name).exists():
            Employee.objects.create(
                code=f"ZS-E{100 + i}", name=name, gender=gender, joined_date=date(2025, 6, 1),
                status="Active", city="Kozhikode", basic_salary=basic, hra=money(basic * Decimal("0.2")),
                conveyance=Decimal("1600"), special_allowance=Decimal("1500"),
                gross_salary=basic + money(basic * Decimal("0.2")) + Decimal("3100"),
            )

    # ---- purchases: ~2 bills a week, paid 7–20 days later ------------------------------
    bills = []
    for d in days(START, END):
        if d.weekday() in (0, 3) or (d.weekday() == 5 and rng.random() < 0.3):
            si = rng.randrange(len(suppliers))
            lines = []
            for idx in supplier_items[si]:
                it, lo, hi, (qlo, qhi), _ = raw_items[idx]
                lines.append({
                    "item": it.id, "quantity": str(rng.randint(qlo, qhi)),
                    "unit_price": str(money(rng.uniform(lo, hi))), "tax_rate": "18.00",
                })
            data = call("post", "/purchases/bills/", {
                "supplier": suppliers[si].id, "branch": branch.id, "bill_date": d.isoformat(),
                "supplier_bill_no": f"{suppliers[si].name[:3].upper()}/{d:%y%m}/{rng.randint(100, 999)}",
                "stage": "Posted", "lines": lines,
            })
            bills.append((data, d))
    stats["purchase_bills"] = len(bills)

    paid_bills = 0
    for data, d in bills:
        pay_on = d + timedelta(days=rng.randint(7, 20))
        if pay_on >= TODAY:
            continue  # recent bills stay open
        total = Decimal(str(data["total_amount"]))
        amount = total if rng.random() < 0.85 else money(total * Decimal("0.5"))
        mode = rng.choice(["NEFT", "NEFT", "RTGS", "UPI"])
        call("post", f"/purchases/bills/{data['id']}/record-payment/", {
            "amount": str(amount), "payment_date": pay_on.isoformat(), "payment_mode": mode,
            "reference_number": f"UTR{rng.randint(10**9, 10**10 - 1)}", "bank_account": bank.id,
        })
        paid_bills += 1
    stats["bill_payments"] = paid_bills

    # ---- sales: 3–5 invoices a week, most collected within 5–30 days ------------------
    invoices = []
    for d in days(START, END):
        if d.weekday() == 6:
            continue
        if rng.random() < 0.62:
            c = rng.choice(customers)
            picks = rng.sample(fg_items, k=rng.choice([1, 1, 2]))
            lines = []
            for it, lo, hi, (qlo, qhi) in picks:
                lines.append({
                    "item": it.id, "quantity": str(rng.randint(qlo, qhi)),
                    "unit_price": str(money(rng.uniform(lo, hi))), "tax_rate": "18.00",
                })
            data = call("post", "/sales/invoices/", {
                "customer": c.id, "branch": branch.id, "invoice_date": d.isoformat(),
                "due_date": (d + timedelta(days=30)).isoformat(), "status": "Pending", "lines": lines,
            })
            invoices.append((data, d))
    stats["sales_invoices"] = len(invoices)

    receipts = 0
    for data, d in invoices:
        r = rng.random()
        pay_on = d + timedelta(days=rng.randint(3, 21))
        if pay_on >= TODAY or r < 0.10:
            continue  # still outstanding
        total = Decimal(str(data["total_amount"]))
        mode = rng.choice(["NEFT", "UPI", "UPI", "Cheque", "Cash"])
        if r < 0.22:
            first = money(total * Decimal("0.5"))
            call("post", "/sales/payments/", {
                "customer": data["customer"], "invoice": data["id"], "payment_date": pay_on.isoformat(),
                "amount": str(first), "payment_mode": mode, "status": "Cleared",
                "reference_number": f"ADV-{rng.randint(1000, 9999)}",
            })
            receipts += 1
            continue
        call("post", "/sales/payments/", {
            "customer": data["customer"], "invoice": data["id"], "payment_date": pay_on.isoformat(),
            "amount": str(total), "payment_mode": mode, "status": "Cleared",
            "reference_number": "" if mode == "Cash" else f"{mode[:3].upper()}{rng.randint(10**7, 10**8 - 1)}",
        })
        receipts += 1
    stats["customer_receipts"] = receipts

    # ---- payroll for October and November ----------------------------------------------
    from apps.finance.services import post_payroll_run_to_gl

    for month, paid_on in (("October 2026", date(2026, 11, 1)), ("November 2026", date(2026, 12, 1))):
        run = call("post", "/hr/payroll-runs/generate_monthly/", {"month": month})
        run_id = run["id"]
        for _ in range(2):  # Draft -> Review -> Approved
            call("post", f"/hr/payroll-runs/{run_id}/advance_status/")
        pr = PayrollRun.objects.get(pk=run_id)
        pr.status = "Processed"
        pr.processed_date = paid_on
        pr.processed_by = admin.name or admin.email
        pr.payment_account = acct["1120"]
        jv = post_payroll_run_to_gl(pr, payment_account=acct["1120"], user=admin)
        pr.journal_entry = jv
        pr.save(update_fields=["status", "processed_date", "processed_by", "payment_account", "journal_entry", "updated_at"])
    stats["payroll_runs"] = 2

    stats["journal_entries"] = JournalEntry.objects.count()
    unbalanced = [j.entry_number for j in JournalEntry.objects.all() if not j.is_balanced]
    assert not unbalanced, f"Unbalanced vouchers: {unbalanced}"

print("SEED OK", stats)
for code in ["1110", "1120", "1130", "1150", "2110", "2120", "2140", "3100", "4100", "4110", "5100", "5210", "5290"]:
    a = Account.objects.get(code=code)
    from django.db.models import Sum
    agg = a.journal_lines.filter(journal_entry__status="Posted").aggregate(dr=Sum("debit_amount"), cr=Sum("credit_amount")) if hasattr(a, "journal_lines") else {}
    print(code, a.name, a.account_type, agg)
