# 7. Background work and integrations

## Celery

Defined in `config/celery.py`. Tasks live in `apps/*/tasks.py` (invoice email, WhatsApp, stock alerts, purchase mail).

- Local and tests: `CELERY_TASK_ALWAYS_EAGER=True` runs the task immediately. No Redis required.
- Production: worker process `erp01-celery.service`, broker `redis://127.0.0.1:6379/4` (index 4 so it does not collide with the other app on this server).

## Email

`django.core.mail` SMTP. Failures are caught, written to `AuditLog`, and returned as `success: false`. Tests use the locmem backend, so nothing leaves the machine.

`TEST_EMAIL_RECIPIENT` is forced to `None` in production settings so a dev inbox is not CC'd on live mail.

## WhatsApp

`apps/communication/services/whatsapp.py` calls Meta's Cloud API when `WHATSAPP_API_TOKEN` and `WHATSAPP_PHONE_NUMBER_ID` are set. The webhook verifies `WHATSAPP_APP_SECRET`. If those token fields are set in production and the app secret is empty, Django refuses to start.

## Payments

Supplier account numbers are encrypted with `PAYMENT_BENEFICIARY_ENCRYPTION_KEYS`. This audit did not call a bank.
