"""Submit message templates to Meta and read their approval status."""

import json
import os
import re
import urllib.parse
import urllib.request

from django.conf import settings

from apps.communication.models import MessageTemplate

EXAMPLES = {
    "customer_name": "Anil Kumar",
    "business": "Zamirzac Solutions",
    "invoice_number": "INV-JAN27-0001",
    "receipt_number": "RCP-0001",
    "order_number": "SO-0001",
    "order_status": "ready to dispatch",
    "amount": "₹1,250.00",
    "due_date": "15 Jan 2027",
}


def meta_body(body: str) -> tuple[str, list[str]]:
    """Our {{customer_name}} placeholders as Meta's {{1}}, {{2}}, and their names in order."""
    names = list(dict.fromkeys(re.findall(r"{{\s*(\w+)\s*}}", body)))
    text = re.sub(r"{{\s*(\w+)\s*}}", lambda m: "{{%d}}" % (names.index(m.group(1)) + 1), body)
    return text, names


def _call(method: str, query: dict | None = None, payload: dict | None = None) -> dict:
    account = os.environ.get("WHATSAPP_BUSINESS_ACCOUNT_ID", "").strip()
    token = (os.environ.get("WHATSAPP_API_TOKEN") or os.environ.get("WHATSAPP_TOKEN") or "").strip()
    if not account or not token:
        raise RuntimeError("Set WHATSAPP_BUSINESS_ACCOUNT_ID and WHATSAPP_API_TOKEN first.")
    url = f"https://graph.facebook.com/{settings.WHATSAPP_GRAPH_VERSION}/{account}/message_templates"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _ours():
    return MessageTemplate.objects.exclude(meta_template_name="").filter(channel__in=["WhatsApp", "Both"])


def sync_templates() -> dict:
    """A template counts as approved only when Meta approved exactly the text we have."""
    remote = {}
    query = {"fields": "name,language,status,category,components", "limit": 100}
    while True:
        page = _call("GET", query)
        for row in page.get("data", []):
            remote[(row["name"], row["language"])] = row
        after = page.get("paging", {}).get("cursors", {}).get("after")
        if not after or not page.get("paging", {}).get("next"):
            break
        query["after"] = after

    result = {}
    for tpl in _ours():
        row = remote.get((tpl.meta_template_name, tpl.language))
        if not row:
            status = "LOCAL_ONLY"
        else:
            text = next((c.get("text", "") for c in row.get("components", []) if c.get("type") == "BODY"), "")
            if row["status"] == "APPROVED":
                # Marketing messages need separate consent, so a recategorised template is not used
                usable = text.strip() == meta_body(tpl.body)[0].strip() and row.get("category") == "UTILITY"
                status = "APPROVED" if usable else "REJECTED"
            else:
                status = "PENDING" if row["status"] in ("PENDING", "IN_APPEAL") else "REJECTED"
        if tpl.meta_status != status:
            MessageTemplate.objects.filter(pk=tpl.pk).update(meta_status=status)
        result[tpl.meta_template_name] = status
    return result


def submit_templates() -> dict:
    """Send the templates Meta does not have yet for approval. Nothing is sent to customers."""
    status = sync_templates()
    for tpl in _ours().filter(is_active=True):
        if status.get(tpl.meta_template_name) != "LOCAL_ONLY":
            continue
        text, names = meta_body(tpl.body)
        body = {"type": "BODY", "text": text}
        if names:
            body["example"] = {"body_text": [[EXAMPLES.get(n, "Example") for n in names]]}
        _call(
            "POST",
            payload={
                "name": tpl.meta_template_name,
                "language": tpl.language,
                "category": "UTILITY",
                "components": [body],
            },
        )
    return sync_templates()
