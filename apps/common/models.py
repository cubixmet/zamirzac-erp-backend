"""
Reusable abstract base models for Zamirzac Solutions ERP.

Provides:
- TimeStampedModel: Automatic created_at and updated_at tracking with database indexes.
- AuditableModel: Tracks the user who created and last modified a record.
- BaseERPModel: Composite abstract base for all business entities, supporting UUIDs and status.
"""

import datetime as dt
import uuid
from django.conf import settings
from django.db import models
from django.utils import timezone


def format_monthly_doc_prefix(base_prefix: str, doc_date=None) -> str:
    """
    Build a monthly prefix (e.g. INV-DEC26) from a base code and date.

    Two-digit year on purpose: GST allows at most 16 characters in an invoice
    number (CGST Rule 46), and INV-DEC-2026-0001 has 17.
    """
    clean_base = str(base_prefix or "DOC").strip().rstrip("-").upper()
    resolved = timezone.localdate()
    if isinstance(doc_date, dt.datetime):
        resolved = doc_date.date()
    elif isinstance(doc_date, dt.date):
        resolved = doc_date
    elif isinstance(doc_date, str) and doc_date.strip():
        try:
            resolved = dt.date.fromisoformat(doc_date.strip()[:10])
        except ValueError:
            resolved = timezone.localdate()
    return f"{clean_base}-{resolved.strftime('%b%y').upper()}"


class TimeStampedModel(models.Model):
    """
    Abstract base model providing indexed timestamp tracking.
    All business models inherit from this to ensure consistent audit timestamps.
    """

    created_at = models.DateTimeField(
        auto_now_add=True, db_index=True, help_text="Timestamp when record was created"
    )
    updated_at = models.DateTimeField(
        auto_now=True, help_text="Timestamp when record was last updated"
    )

    class Meta:
        abstract = True
        ordering = ["-created_at"]


class AuditableModel(TimeStampedModel):
    """
    Abstract base model adding user attribution tracking.
    Captures the specific user accounts responsible for creation and updates.
    """

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(app_label)s_%(class)s_created",
        help_text="User who created this record",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(app_label)s_%(class)s_updated",
        help_text="User who last updated this record",
    )

    class Meta:
        abstract = True


class BaseERPModel(AuditableModel):
    """
    Composite abstract base model for core business documents and master data.
    Provides a UUID identifier option and an active/status flag.
    """

    uuid = models.UUIDField(
        default=uuid.uuid4, editable=False, unique=True, db_index=True
    )
    is_active = models.BooleanField(
        default=True, db_index=True, help_text="Soft-delete / active status flag"
    )

    class Meta:
        abstract = True
