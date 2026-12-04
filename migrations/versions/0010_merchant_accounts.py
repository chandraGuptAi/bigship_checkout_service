"""Merchant accounts: logins created through this platform's own signup (identity provider ``local``).

Adds ``merchant_accounts`` (forced RLS like the other merchant tables; signup and login look rows up inside an explicit
system context) and allows ``local`` as a merchants.identity_provider.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-04 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0010'
down_revision: str | None = '0009'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f('ck_merchants_identity_provider'), 'merchants', type_='check')
    op.create_check_constraint(op.f('ck_merchants_identity_provider'), 'merchants', "identity_provider IN ('mock', 'bigship', 'local')")
    op.create_table(
        'merchant_accounts',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('merchant_id', sa.Uuid(), nullable=False),
        sa.Column('email', sa.String(length=254), nullable=False),
        sa.Column('mobile', sa.String(length=10), nullable=False),
        sa.Column('password_hash', sa.String(length=255), nullable=False),
        sa.Column('full_name', sa.String(length=120), nullable=False),
        sa.Column('business_name', sa.String(length=200), nullable=False),
        sa.Column('website', sa.String(length=2048), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('email_verified_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('mobile_verified_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status IN ('active', 'disabled')", name=op.f('ck_merchant_accounts_status')),
        sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], name=op.f('fk_merchant_accounts_merchant_id_merchants')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_merchant_accounts')),
        sa.UniqueConstraint('email', name=op.f('uq_merchant_accounts_email')),
        sa.UniqueConstraint('mobile', name=op.f('uq_merchant_accounts_mobile')),
        sa.UniqueConstraint('merchant_id', name=op.f('uq_merchant_accounts_merchant_id')),
    )
    op.execute("ALTER TABLE merchant_accounts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE merchant_accounts FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation ON merchant_accounts "
        "USING (bsc_tenant_visible(merchant_id)) WITH CHECK (bsc_tenant_visible(merchant_id))"
    )


def downgrade() -> None:
    op.drop_table('merchant_accounts')
    # Local merchants may own stores and subscriptions, so they are kept: the old rule is restored for new rows only.
    op.drop_constraint(op.f('ck_merchants_identity_provider'), 'merchants', type_='check')
    op.execute("ALTER TABLE merchants ADD CONSTRAINT ck_merchants_identity_provider CHECK (identity_provider IN ('mock', 'bigship')) NOT VALID")
