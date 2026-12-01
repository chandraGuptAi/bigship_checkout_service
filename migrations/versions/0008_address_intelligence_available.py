"""Phase 4G: the Address Intelligence backend module ships (APIs, entitlement gate, metering), so the product is marked
implemented. Every store's config_version is bumped so no cached access from before the change survives (ADR-007).
CX Risk stays 'pending'.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-01 10:30:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = '0008'
down_revision: str | None = '0007'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE products SET implementation_status = 'available' WHERE code = 'ADDRESS_INTELLIGENCE'")
    op.execute("UPDATE stores SET config_version = config_version + 1")


def downgrade() -> None:
    op.execute("UPDATE products SET implementation_status = 'pending' WHERE code = 'ADDRESS_INTELLIGENCE'")
    op.execute("UPDATE stores SET config_version = config_version + 1")
