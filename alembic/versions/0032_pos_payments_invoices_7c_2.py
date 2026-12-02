"""pos payments invoices 7c 2

PURPOSE:    Phase 7c-2 (ADR 0032): counter payments, GST invoices, shift close.
            - New tables (plain indexes): pos_payments (+ partial UNIQUE: one PENDING payment per bill; UNIQUE client
              key per bill), invoices (+ UNIQUE order / (outlet, FY, seq) / number; an append-only trigger).
            - outlets.invoice_series: a new sequence; the column added NULL, backfilled ('0001', '0002' ... in creation
              order), its default set, NOT NULL via a validated CHECK (no long lock); the format CHECK. The UNIQUE index
              is built CONCURRENTLY in 0033.
            - pos_bills: paid_at; the status CHECK gains PAID; CHECK paid_data.
            - pos_shifts: the close columns (closed_by, counted / expected cash, variance, reason, z_report); CHECK
              closed_data swapped for the stricter one; counted_not_negative, variance_math.
            - orders.payment_method gains SPLIT; otp_codes.purpose gains POS_WALLET (CHECK swaps).
            - Every CHECK on an existing table: NOT VALID, then VALIDATED in its own autocommit transaction.
LAYER:      migrations
Revision:   0032  (down: 0031)
Created:    2026-10-28

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0032"
down_revision: str | Sequence[str] | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# FROZEN copies at this revision (a migration never imports the live enums)
OTP_OLD = ("REGISTER", "LOGIN", "RESET_PASSWORD", "ADMIN_RESET_PASSWORD", "ADMIN_2FA", "CHANGE_CONTACT", "REAUTH")
OTP_NEW = (*OTP_OLD, "POS_WALLET")
METHODS_OLD = ("COD", "ONLINE", "WALLET", "CASH", "CARD", "UPI")
METHODS_NEW = (*METHODS_OLD, "SPLIT")
BILL_OLD = ("OPEN", "HELD", "SENT", "VOID")
BILL_NEW = ("OPEN", "HELD", "SENT", "PAID", "VOID")
SERIES_DEFAULT = "lpad(nextval('outlet_invoice_series_seq')::text, 4, '0')"
BACKFILL_SERIES = (
    "UPDATE outlets o SET invoice_series = s.series FROM (SELECT id, "  # noqa: S608 - constants only
    + SERIES_DEFAULT
    + " AS series FROM (SELECT id FROM outlets ORDER BY created_at, id) ordered) s WHERE o.id = s.id"
)
CLOSED_OLD = "(status = 'CLOSED') = (closed_at IS NOT NULL)"
CLOSED_NEW = (
    "(status = 'CLOSED') = (closed_at IS NOT NULL AND closed_by IS NOT NULL AND counted_cash_paise IS NOT NULL"
    " AND expected_cash_paise IS NOT NULL AND variance_paise IS NOT NULL AND z_report IS NOT NULL)"
)
NEW_CHECKS = (  # (table, name, expression): added NOT VALID, validated below
    ("outlets", "ck_outlets_invoice_series_format", "invoice_series ~ '^([A-Z][A-Z0-9]{0,3}|[0-9]{4})$'"),
    ("outlets", "ck_outlets_invoice_series_present", "invoice_series IS NOT NULL"),  # helper for SET NOT NULL
    (
        "pos_bills",
        "ck_pos_bills_paid_data",
        "(status = 'PAID') = (paid_at IS NOT NULL) AND (status <> 'PAID' OR order_id IS NOT NULL)",
    ),
    ("pos_shifts", "ck_pos_shifts_counted_not_negative", "counted_cash_paise IS NULL OR counted_cash_paise >= 0"),
    (
        "pos_shifts",
        "ck_pos_shifts_variance_math",
        "variance_paise IS NULL OR variance_paise = counted_cash_paise - expected_cash_paise",
    ),
)
IMMUTABLE_FN = """
CREATE FUNCTION invoices_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'invoices are append-only (% rejected): issue a credit note instead', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$
"""


def _in(values: tuple[str, ...]) -> str:
    return "('" + "', '".join(values) + "')"


def _swap(table: str, name: str, expression: str) -> None:
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expression}) NOT VALID")


def _swaps(
    otp: tuple[str, ...], methods: tuple[str, ...], bills: tuple[str, ...], closed: str
) -> list[tuple[str, str]]:
    swaps = [
        ("otp_codes", "ck_otp_codes_purpose", f"purpose IN {_in(otp)}"),
        ("orders", "ck_orders_payment_method", f"payment_method IN {_in(methods)}"),
        ("pos_bills", "ck_pos_bills_status", f"status IN {_in(bills)}"),
        ("pos_shifts", "ck_pos_shifts_closed_data", closed),
    ]
    for table, name, expression in swaps:
        _swap(table, name, expression)
    return [(t, n) for t, n, _ in swaps]


def upgrade() -> None:
    op.create_table(
        "pos_payments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("bill_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("shift_id", sa.Uuid(), nullable=False),
        sa.Column("client_key", sa.String(length=64), nullable=False),
        sa.Column("method", sa.String(length=8), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("tendered_paise", sa.Integer(), nullable=True),
        sa.Column("change_paise", sa.Integer(), nullable=True),
        sa.Column("reference", sa.String(length=64), nullable=True),
        sa.Column("pay_url", sa.String(length=300), nullable=True),
        sa.Column("customer_id", sa.Uuid(), nullable=True),
        sa.Column("ledger_entry_id", sa.Uuid(), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("method IN ('CASH', 'CARD', 'UPI', 'WALLET')", name=op.f("ck_pos_payments_method")),
        sa.CheckConstraint(
            "status IN ('PENDING', 'CAPTURED', 'FAILED', 'CANCELLED')", name=op.f("ck_pos_payments_status")
        ),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_pos_payments_amount_positive")),
        sa.CheckConstraint(
            "(status = 'CAPTURED') = (captured_at IS NOT NULL)", name=op.f("ck_pos_payments_captured_data")
        ),
        sa.CheckConstraint("status <> 'PENDING' OR method = 'UPI'", name=op.f("ck_pos_payments_only_upi_pends")),
        sa.CheckConstraint(
            "(method = 'CASH') = (tendered_paise IS NOT NULL AND change_paise IS NOT NULL)"
            " AND (tendered_paise IS NULL OR (tendered_paise >= amount_paise"
            " AND change_paise = tendered_paise - amount_paise))",
            name=op.f("ck_pos_payments_cash_math"),
        ),
        sa.CheckConstraint(
            "method NOT IN ('CARD', 'UPI') OR reference IS NOT NULL", name=op.f("ck_pos_payments_reference_present")
        ),
        sa.CheckConstraint(
            "(method = 'WALLET') = (customer_id IS NOT NULL AND ledger_entry_id IS NOT NULL)",
            name=op.f("ck_pos_payments_wallet_data"),
        ),
        sa.ForeignKeyConstraint(["bill_id"], ["pos_bills.id"], name=op.f("fk_pos_payments_bill_id_pos_bills")),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], name=op.f("fk_pos_payments_order_id_orders")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_pos_payments_outlet_id_outlets")),
        sa.ForeignKeyConstraint(["shift_id"], ["pos_shifts.id"], name=op.f("fk_pos_payments_shift_id_pos_shifts")),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"], name=op.f("fk_pos_payments_customer_id_customers")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pos_payments")),
    )
    op.create_index("uq_pos_payments_bill_key", "pos_payments", ["bill_id", "client_key"], unique=True)
    op.create_index(
        "uq_pos_payments_pending",
        "pos_payments",
        ["bill_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index("ix_pos_payments_shift", "pos_payments", ["shift_id", "method", "status"], unique=False)
    op.create_index("ix_pos_payments_order", "pos_payments", ["order_id"], unique=False)
    op.create_table(
        "invoices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("financial_year", sa.String(length=7), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("number", sa.String(length=16), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("channel", sa.String(length=8), nullable=False),
        sa.Column("supply_kind", sa.String(length=12), nullable=False),
        sa.Column("place_of_supply_state", sa.String(length=2), nullable=False),
        sa.Column("seller", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("lines", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("payments", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("taxable_paise", sa.Integer(), nullable=False),
        sa.Column("cgst_paise", sa.Integer(), nullable=False),
        sa.Column("sgst_paise", sa.Integer(), nullable=False),
        sa.Column("igst_paise", sa.Integer(), nullable=False),
        sa.Column("discount_paise", sa.Integer(), nullable=False),
        sa.Column("grand_total_paise", sa.Integer(), nullable=False),
        sa.CheckConstraint("seq > 0", name=op.f("ck_invoices_seq_positive")),
        sa.CheckConstraint("financial_year ~ '^[0-9]{4}-[0-9]{2}$'", name=op.f("ck_invoices_fy_format")),
        sa.CheckConstraint("channel IN ('ONLINE', 'POS')", name=op.f("ck_invoices_channel")),
        sa.CheckConstraint(
            "taxable_paise >= 0 AND cgst_paise >= 0 AND sgst_paise >= 0 AND igst_paise >= 0 AND discount_paise >= 0"
            " AND grand_total_paise = taxable_paise + cgst_paise + sgst_paise + igst_paise",
            name=op.f("ck_invoices_money"),
        ),
        sa.CheckConstraint(
            "(supply_kind = 'INTRA_STATE' AND igst_paise = 0) OR (supply_kind = 'INTER_STATE' AND cgst_paise = 0"
            " AND sgst_paise = 0)",
            name=op.f("ck_invoices_tax_heads"),
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], name=op.f("fk_invoices_order_id_orders")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_invoices_outlet_id_outlets")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invoices")),
    )
    op.create_index("uq_invoices_order", "invoices", ["order_id"], unique=True)
    op.create_index("uq_invoices_outlet_fy_seq", "invoices", ["outlet_id", "financial_year", "seq"], unique=True)
    op.create_index("uq_invoices_number", "invoices", ["number"], unique=True)
    # SAFETY: an issued invoice is never edited or deleted, by ANY role (corrections are credit notes).
    op.execute(IMMUTABLE_FN)
    op.execute(
        "CREATE TRIGGER invoices_immutable BEFORE UPDATE OR DELETE ON invoices "
        "FOR EACH ROW EXECUTE FUNCTION invoices_immutable()"
    )

    # ---- outlets.invoice_series: expand (nullable), backfill, default, then NOT NULL through a validated CHECK
    op.execute("CREATE SEQUENCE outlet_invoice_series_seq START 1 MAXVALUE 9999 NO CYCLE")
    op.add_column("outlets", sa.Column("invoice_series", sa.String(length=4), nullable=True))
    op.execute(BACKFILL_SERIES)  # outlets is small (one row per kitchen): one statement, in creation order
    op.execute(f"ALTER TABLE outlets ALTER COLUMN invoice_series SET DEFAULT {SERIES_DEFAULT}")
    op.execute("ALTER SEQUENCE outlet_invoice_series_seq OWNED BY outlets.invoice_series")

    op.add_column("pos_bills", sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("pos_shifts", sa.Column("closed_by", sa.Uuid(), nullable=True))
    op.add_column("pos_shifts", sa.Column("counted_cash_paise", sa.Integer(), nullable=True))
    op.add_column("pos_shifts", sa.Column("expected_cash_paise", sa.Integer(), nullable=True))
    op.add_column("pos_shifts", sa.Column("variance_paise", sa.Integer(), nullable=True))
    op.add_column("pos_shifts", sa.Column("variance_reason", sa.String(length=200), nullable=True))
    op.add_column("pos_shifts", sa.Column("z_report", postgresql.JSONB(astext_type=sa.Text()), nullable=True))

    op.execute("SET LOCAL lock_timeout = '5s'")
    for table, name, expression in NEW_CHECKS:
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expression}) NOT VALID")
    swapped = _swaps(OTP_NEW, METHODS_NEW, BILL_NEW, CLOSED_NEW)
    with op.get_context().autocommit_block():
        for table, name, _ in NEW_CHECKS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
        for table, name in swapped:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
        # PG 12+: SET NOT NULL skips the table scan when a VALID CHECK proves it; then the helper goes
        op.execute("ALTER TABLE outlets ALTER COLUMN invoice_series SET NOT NULL")
        op.execute("ALTER TABLE outlets DROP CONSTRAINT ck_outlets_invoice_series_present")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # rows only 7c-2 can produce cannot satisfy the 7c-1 schema (dev / test only: before any deployment)
    op.execute("DELETE FROM otp_codes WHERE purpose = 'POS_WALLET'")
    op.execute("UPDATE orders SET payment_method = NULL WHERE payment_method = 'SPLIT'")
    op.execute("UPDATE pos_bills SET status = 'SENT' WHERE status = 'PAID'")  # closed shifts keep closed_at: valid
    op.drop_table("pos_payments")
    op.execute("DROP TRIGGER invoices_immutable ON invoices")
    op.execute("DROP FUNCTION invoices_immutable()")
    op.drop_table("invoices")
    for table, name, _ in NEW_CHECKS:
        if name != "ck_outlets_invoice_series_present":  # dropped by upgrade already
            op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    swapped = _swaps(OTP_OLD, METHODS_OLD, BILL_OLD, CLOSED_OLD)
    for column in ("z_report", "variance_reason", "variance_paise", "expected_cash_paise", "counted_cash_paise"):
        op.drop_column("pos_shifts", column)
    op.drop_column("pos_shifts", "closed_by")
    op.drop_column("pos_bills", "paid_at")
    op.drop_column("outlets", "invoice_series")  # drops the OWNED sequence with it
    with op.get_context().autocommit_block():
        for table, name in swapped:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
