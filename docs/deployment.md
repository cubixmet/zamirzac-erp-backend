# 9. Deployment notes

Live layout (already on the Hostinger box, not changed by this audit):

- Code: `/srv/django/erp01_api`
- User: `erp01`
- Gunicorn: `127.0.0.1:8001` (`erp01-api.service`)
- Celery: `erp01-celery.service`
- Nginx + Let's Encrypt: `https://erp01-api.zamirzac.com`
- Postgres database: `zamirzac_erp01`

This audit branch is **not** deployed. Deploy only after you review the diff.

Typical update, once you choose to ship:

```bash
cd /srv/django/erp01_api
git pull
./venv/bin/pip install -r requirements.txt
sudo -u erp01 bash -lc 'set -a; source .env; set +a; ./venv/bin/python manage.py migrate --noinput'
systemctl restart erp01-api erp01-celery
```

Do not copy the laptop `.env` onto the server. The server file already has production Postgres settings.

`DEBUG` must stay false. `ALLOWED_HOSTS` must list `erp01-api.zamirzac.com` and must not be `*`.
