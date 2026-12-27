# Questions only a human can answer

These were stubbed or left as-is so the audit could finish. Nothing here was guessed as a live secret.

1. **Real SMTP and WhatsApp credentials.** `.env` on this machine and on the server contain live Gmail and Meta tokens. This audit did not rotate them and did not send mail. You should rotate the Gmail app password and the WhatsApp token, because they have appeared in chat and in local files. Set `WHATSAPP_APP_SECRET` in production or the server will refuse to boot once WhatsApp is enabled (`config/settings/production.py`).

2. **Who may see Non-GST bills.** Superusers enter Non-GST Mode with a `****` password prefix. Confirm that is still the business rule. Staff must never see those invoices; the API filters them out unless the JWT claim `non_gst_mode` is true.

3. **Payment-batch bank files.** Export code can build bank files. Confirm the beneficiary encryption keys in production are the real ones (not the example zeros) before any live payout.

4. **Frontend origin.** Production CORS currently expects `https://erp.zamirzac.com`. If the Vercel URL changes, update `CORS_ALLOWED_ORIGINS` and `CSRF_TRUSTED_ORIGINS` on the server.

5. **Coverage tool.** `pytest-cov` is not installed. This audit reports pass/fail counts, not a percentage. Add `pytest-cov` if you want a coverage number in CI.
