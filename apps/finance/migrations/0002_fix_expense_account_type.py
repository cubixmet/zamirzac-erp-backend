"""Repair GL accounts auto-created with the invalid account_type "Expense".

Older purchase-bill posting created account 5100 with type "Expense" instead of
"Expenses", which made it credit-normal and left it out of P&L expense totals.
"""

from django.db import migrations


def forwards(apps, schema_editor):
    Account = apps.get_model("finance", "Account")
    Account.objects.filter(account_type="Expense").update(account_type="Expenses")


class Migration(migrations.Migration):
    dependencies = [
        ("finance", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
