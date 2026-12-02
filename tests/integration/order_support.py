"""
PURPOSE:    Insert a minimal, CHECK-valid placed order directly (for tests of the ports and reads that need an order to
            exist before checkout is involved: open-order deletion block, first-order history, snapshot reads).
LAYER:      tests
"""

from __future__ import annotations

import json
import uuid

from app.common.ids import uuid7
from tests.conftest import ScratchDb
from tests.integration.coupon_support import sql


async def insert_order(
    db: ScratchDb, customer_id: uuid.UUID, outlet_id: uuid.UUID | str, *, status: str = "PENDING", total: int = 25900
) -> uuid.UUID:
    """One order of `total` paise (inclusive GST at 5 %, intra-state, COD) with one line."""
    order_id = uuid7()
    tax = (2 * total * 500 + 10500) // (2 * 10500)
    cgst = tax // 2
    await sql(
        db,
        "INSERT INTO orders (id, customer_id, outlet_id, checkout_saga_id, status, channel, payment_method,"
        " payment_status, customer_name, address, delivery_location, outlet_gstin, outlet_state,"
        " place_of_supply_state, supply_kind, tax_mode, items_subtotal_paise, item_discount_paise,"
        " packaging_fee_paise, delivery_fee_paise, delivery_discount_paise, taxable_paise, cgst_paise, sgst_paise,"
        " igst_paise, grand_total_paise, wallet_applied_paise, payable_paise, rounding_strategy, pricing_hash,"
        " breakdown, event_version, version)"
        " VALUES ($1, $2, $3, $4, $5, 'ONLINE', 'COD', 'PENDING', 'Test Buyer', $6::jsonb,"
        " ST_SetSRID(ST_MakePoint(77.6412, 12.9719), 4326)::geography, '29ABCDE1234F1Z5', '29', '29', 'INTRA_STATE',"
        " 'INCLUSIVE', $7, 0, 0, 0, 0, $8, $9, $10, 0, $7, 0, $7, 'half_up', $11, '{}'::jsonb, 0, 1)",
        order_id,
        customer_id,
        uuid.UUID(str(outlet_id)),
        uuid7(),
        status,
        json.dumps(
            {"label": "Home", "line1": "1 Test Road", "city": "Bengaluru", "pincode": "560001", "state_code": "29"}
        ),
        total,
        total - tax,
        cgst,
        tax - cgst,
        "0" * 64,
    )
    return order_id
