"""
Inventory and Stock Ledger domain services.
Provides atomic, concurrency-safe, non-negative stock posting and balance maintenance.
"""

from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.catalog.models import Item, StockMovement, WarehouseStock
from apps.core.models import Branch


def record_stock_movement(
    *,
    item: Item,
    branch: Branch,
    movement_type: str,
    direction: str,
    quantity: Decimal,
    unit_cost: Decimal = Decimal("0.00"),
    reference_document: str = "",
    notes: str = "",
    user=None,
    check_duplicate: bool = True,
    allow_negative: bool = False,
) -> StockMovement:
    """
    Records an immutable StockMovement and updates the authoritative WarehouseStock balance.
    Executes within an atomic transaction with row-level select_for_update locking.

    Enforces:
    - Positive decimal movement quantity.
    - Strict prohibition of negative stock balance.
    - Idempotent duplicate check when reference_document is provided.
    - Valid movement types and directions.
    """
    if quantity <= Decimal("0.0000"):
        raise ValidationError("Movement quantity must be strictly greater than zero.")

    direction = direction.upper().strip()
    if direction not in ("IN", "OUT"):
        raise ValidationError(f"Invalid movement direction '{direction}'. Must be 'IN' or 'OUT'.")

    valid_types = [t[0] for t in StockMovement.MOVEMENT_TYPES]
    if movement_type not in valid_types:
        raise ValidationError(
            f"Invalid movement type '{movement_type}'. Allowed types: {', '.join(valid_types)}"
        )

    # Protect against duplicate retries for identical source document reference
    if check_duplicate and reference_document:
        existing = StockMovement.objects.filter(
            reference_document=reference_document,
            movement_type=movement_type,
            item=item,
            branch=branch,
        ).first()
        if existing:
            return existing

    with transaction.atomic():
        # Lock or initialize warehouse stock balance for this item & branch
        stock_record, _ = WarehouseStock.objects.select_for_update().get_or_create(
            item=item,
            branch=branch,
            defaults={"quantity": Decimal("0.0000")},
        )

        if direction == "OUT":
            if not allow_negative and stock_record.quantity < quantity:
                raise ValidationError(
                    f"Insufficient stock for '{item.code}' in '{branch.code}'. "
                    f"Available on-hand: {stock_record.quantity}, requested: {quantity}."
                )
            stock_record.quantity -= quantity
        elif direction == "IN":
            stock_record.quantity += quantity

        stock_record.save(update_fields=["quantity", "updated_at"])

        movement = StockMovement.objects.create(
            item=item,
            branch=branch,
            movement_type=movement_type,
            direction=direction,
            quantity=quantity,
            unit_cost=unit_cost,
            reference_document=reference_document,
            notes=notes,
            created_by=user,
        )

        stock_record.last_movement_at = movement.created_at
        stock_record.save(update_fields=["last_movement_at"])

        return movement
