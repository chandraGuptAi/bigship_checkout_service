"""Phase 5: CX Risk. Merchant-scoped order history and events, persisted evaluations, a small job queue (all forced RLS),
and the CX_RISK product marked implemented (config_version bumped so no cached entitlement survives, ADR-007).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-01 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0009'
down_revision: str | None = '0008'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ('cx_orders', 'cx_order_events', 'jobs', 'cx_assessments')


def _created() -> sa.Column:
    return sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()'))


def upgrade() -> None:
    op.create_table(
        'cx_orders', sa.Column('id', sa.Uuid(), nullable=False), sa.Column('merchant_id', sa.Uuid(), nullable=False),
        sa.Column('store_id', sa.Uuid(), nullable=False), sa.Column('order_ref', sa.String(64), nullable=False),
        sa.Column('customer_key', sa.String(64), nullable=False), sa.Column('payment_method', sa.String(8), nullable=False),
        sa.Column('amount', sa.Numeric(14, 2)), sa.Column('status', sa.String(12), nullable=False, server_default='PLACED'),
        sa.Column('assessment_id', sa.Uuid()), sa.Column('placed_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('outcome_at', sa.DateTime(timezone=True)), sa.Column('outcome_source', sa.String(12)), _created(),
        sa.CheckConstraint("payment_method IN ('COD', 'PREPAID')", name=op.f('ck_cx_orders_payment_method')),
        sa.CheckConstraint("status IN ('PLACED', 'CANCELLED', 'DELIVERED', 'RTO')", name=op.f('ck_cx_orders_status')),
        sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], name=op.f('fk_cx_orders_merchant_id_merchants')),
        sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_cx_orders_store_id_stores')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_cx_orders')),
        sa.UniqueConstraint('store_id', 'order_ref', name='uq_cx_orders_store_order'),
    )
    op.create_index('ix_cx_orders_merchant_customer', 'cx_orders', ['merchant_id', 'customer_key'])
    op.create_index('ix_cx_orders_merchant_placed', 'cx_orders', ['merchant_id', 'placed_at'])
    op.create_table(
        'cx_order_events', sa.Column('id', sa.Uuid(), nullable=False), sa.Column('merchant_id', sa.Uuid(), nullable=False),
        sa.Column('store_id', sa.Uuid(), nullable=False), sa.Column('event_id', sa.String(100), nullable=False),
        sa.Column('order_ref', sa.String(64), nullable=False), sa.Column('event_type', sa.String(20), nullable=False),
        sa.Column('source', sa.String(12), nullable=False), sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('applied', sa.Boolean(), nullable=False, server_default=sa.text('false')), _created(),
        sa.CheckConstraint("event_type IN ('order_placed', 'order_cancelled', 'delivered', 'rto')", name=op.f('ck_cx_order_events_event_type')),
        sa.CheckConstraint("source IN ('plugin', 'erp', 'merchant')", name=op.f('ck_cx_order_events_source')),
        sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], name=op.f('fk_cx_order_events_merchant_id_merchants')),
        sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_cx_order_events_store_id_stores')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_cx_order_events')),
        sa.UniqueConstraint('store_id', 'event_id', name='uq_cx_order_events_store_event'),
    )
    op.create_index('ix_cx_order_events_pending', 'cx_order_events', ['store_id', 'order_ref'], postgresql_where=sa.text('NOT applied'))
    op.create_table(
        'jobs', sa.Column('id', sa.Uuid(), nullable=False), sa.Column('merchant_id', sa.Uuid(), nullable=False),
        sa.Column('kind', sa.String(40), nullable=False), sa.Column('dedupe_key', sa.String(160), nullable=False),
        sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('status', sa.String(8), nullable=False, server_default='pending'),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('run_at', sa.DateTime(timezone=True), nullable=False), sa.Column('last_error', sa.String(200)), _created(),
        sa.CheckConstraint("status IN ('pending', 'done', 'failed')", name=op.f('ck_jobs_status')),
        sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], name=op.f('fk_jobs_merchant_id_merchants')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_jobs')),
        sa.UniqueConstraint('dedupe_key', name='uq_jobs_dedupe_key'),
    )
    op.create_index('ix_jobs_due', 'jobs', ['run_at'], postgresql_where=sa.text("status = 'pending'"))
    op.create_table(
        'cx_assessments', sa.Column('id', sa.Uuid(), nullable=False), sa.Column('merchant_id', sa.Uuid(), nullable=False),
        sa.Column('store_id', sa.Uuid(), nullable=False), sa.Column('eval_ref', sa.String(100), nullable=False),
        sa.Column('risk_level', sa.String(18), nullable=False), sa.Column('score', sa.SmallInteger()),
        sa.Column('reasons', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('decision', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('rule_version', sa.String(16), nullable=False), _created(),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint("risk_level IN ('LOW', 'MEDIUM', 'HIGH', 'INSUFFICIENT_DATA')", name=op.f('ck_cx_assessments_risk_level')),
        sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], name=op.f('fk_cx_assessments_merchant_id_merchants')),
        sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_cx_assessments_store_id_stores')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_cx_assessments')),
        sa.UniqueConstraint('store_id', 'eval_ref', name='uq_cx_assessments_store_ref'),
    )
    op.create_index('ix_cx_assessments_merchant_created', 'cx_assessments', ['merchant_id', 'created_at'])

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} "
                   f"USING (bsc_tenant_visible(merchant_id)) WITH CHECK (bsc_tenant_visible(merchant_id))")
    for table in ('cx_orders', 'cx_order_events', 'cx_assessments'):
        op.execute(f"CREATE TRIGGER trg_{table}_store_merchant BEFORE INSERT OR UPDATE OF store_id, merchant_id ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION bsc_ai_store_matches_merchant()")
    op.execute("UPDATE products SET implementation_status = 'available' WHERE code = 'CX_RISK'")
    op.execute("UPDATE stores SET config_version = config_version + 1")


def downgrade() -> None:
    op.execute("UPDATE products SET implementation_status = 'pending' WHERE code = 'CX_RISK'")
    op.execute("UPDATE stores SET config_version = config_version + 1")
    for table in reversed(TABLES):
        op.drop_table(table)
