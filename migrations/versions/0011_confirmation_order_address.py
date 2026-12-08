"""Address Fill: the seller sees which address each order used.

Adds to ``address_confirmations`` the WooCommerce order number and an encrypted snapshot of the confirmed address
(envelope-encrypted like the address vault), kept until ``snapshot_expires_at`` and then cleared by the retention purge.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-07 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0011'
down_revision: str | None = '0010'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('address_confirmations', sa.Column('order_ref', sa.String(length=64), nullable=True))
    op.add_column('address_confirmations', sa.Column('address_snapshot_enc', sa.Text(), nullable=True))
    op.add_column('address_confirmations', sa.Column('snapshot_expires_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('address_confirmations', 'snapshot_expires_at')
    op.drop_column('address_confirmations', 'address_snapshot_enc')
    op.drop_column('address_confirmations', 'order_ref')
