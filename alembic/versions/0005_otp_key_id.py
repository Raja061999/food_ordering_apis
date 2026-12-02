"""otp_codes.key_id: which pepper key hashed the code (OTP secret rotation).

PURPOSE:    Codes are now HMAC(pepper[key_id], key_id|otp_id|purpose|channel|destination|code). Storing key_id lets
            OTP_PEPPER_KEYS rotate without stranding codes issued just before the switch.
LAYER:      migrations
Revision:   0005  (down: 0004)

Backfill: existing rows get key_id='legacy'. They were hashed in the old format, are short-lived (5 min) and no
configured key is called 'legacy', so they simply fail verification and the user requests a new code.
No new index: lookups stay on ix_otp_codes_active_lookup (destination_hash IN (one hash per key), purpose).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("otp_codes", sa.Column("key_id", sa.String(32), nullable=True))
    op.execute("UPDATE otp_codes SET key_id = 'legacy' WHERE key_id IS NULL")
    op.alter_column("otp_codes", "key_id", nullable=False)


def downgrade() -> None:
    op.drop_column("otp_codes", "key_id")
