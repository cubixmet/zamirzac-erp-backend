from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("sales", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="salesinvoice",
            name="is_non_gst",
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text="When True, this bill is excluded from GST returns, GST reports, and Normal Mode totals.",
            ),
        ),
        migrations.AddIndex(
            model_name="salesinvoice",
            index=models.Index(
                fields=["is_non_gst", "-invoice_date"],
                name="idx_salesinv_nongst_date",
            ),
        ),
    ]
