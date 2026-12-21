"""Schema cleanup: drop three tables that duplicate state held elsewhere.

* ``address_scoring_rules``: rule sets are defined in code (``address_intelligence/rules.py``) and the configured version is
  validated against them at startup. The table was a second copy whose only job was to be an FK target, so every new
  rule version had to be released twice. ``address_assessments.rule_version`` stays as a plain column.
* ``plugin_heartbeats``: insert-only history that nothing read. The latest heartbeat (version, capabilities, status,
  config revision, last sync, error code, time) is already kept on ``plugin_installations``. It also grew by one row per
  heartbeat per store without a retention job.
* ``entitlements``: every catalogue product was assigned to the store on connect and nothing ever unassigned, so the
  ``assigned`` flag was always true. Access is computed from subscriptions + store/installation state +
  ``module_configurations`` (the merchant's per-store on/off switch).

Downgrade recreates the tables with their RLS policies, re-seeds the released rule set(s) and restores one assignment
per store and product, which is exactly what the application would have written. Heartbeat history is not restored.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-16 12:00:00
"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0012'
down_revision: str | None = '0011'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RULE_FK = 'fk_address_assessments_rule_version_address_scoring_rules'


def upgrade() -> None:
    op.drop_constraint(_RULE_FK, 'address_assessments', type_='foreignkey')
    op.drop_table('address_scoring_rules')  # its RLS policies are dropped with it

    op.drop_index('ix_plugin_heartbeats_merchant_id_received_at', table_name='plugin_heartbeats')
    op.drop_index('ix_plugin_heartbeats_installation_id_received_at', table_name='plugin_heartbeats')
    op.drop_table('plugin_heartbeats')

    op.drop_table('entitlements')


def _ruleset_1_0_0() -> dict:
    """The rule set frozen in migration 0007 (a released version never changes)."""
    path = Path(__file__).with_name('0007_address_assessments_and_reviews.py')
    spec = importlib.util.spec_from_file_location('_bsc_migration_0007', path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.RULESET_1_0_0


def _tenant_rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {table} "
        f"USING (bsc_tenant_visible(merchant_id)) WITH CHECK (bsc_tenant_visible(merchant_id))"
    )


def downgrade() -> None:
    # The backfills below read forced-RLS tables (stores, address_assessments): use the transaction-local system context.
    op.execute("SELECT set_config('app.tenant_bypass', 'on', true)")

    # entitlements (0002)
    op.create_table('entitlements',
    sa.Column('merchant_id', sa.Uuid(), nullable=False),
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('product_code', sa.String(length=32), nullable=False),
    sa.Column('assigned', sa.Boolean(), nullable=False),
    sa.Column('assigned_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('unassigned_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], name=op.f('fk_entitlements_merchant_id_merchants')),
    sa.ForeignKeyConstraint(['product_code'], ['products.code'], name=op.f('fk_entitlements_product_code_products')),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_entitlements_store_id_stores')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_entitlements')),
    sa.UniqueConstraint('store_id', 'product_code', name=op.f('uq_entitlements_store_id_product_code'))
    )
    # The app assigned every product to every store that was ever connected; restore that before RLS is forced.
    op.execute(
        "INSERT INTO entitlements (id, merchant_id, store_id, product_code, assigned, assigned_at) "
        "SELECT gen_random_uuid(), s.merchant_id, s.id, p.code, true, coalesce(s.connected_at, s.created_at) "
        "FROM stores s CROSS JOIN products p WHERE s.connection_status <> 'pending'"
    )
    _tenant_rls('entitlements')

    # plugin_heartbeats (0002); history is not recoverable
    op.create_table('plugin_heartbeats',
    sa.Column('installation_id', sa.Uuid(), nullable=False),
    sa.Column('merchant_id', sa.Uuid(), nullable=False),
    sa.Column('store_id', sa.Uuid(), nullable=False),
    sa.Column('received_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('plugin_version', sa.String(length=32), nullable=False),
    sa.Column('config_revision', sa.Integer(), nullable=True),
    sa.Column('operational_status', sa.String(length=16), nullable=False),
    sa.Column('capabilities', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('last_sync_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('error_code', sa.String(length=64), nullable=True),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.CheckConstraint("operational_status IN ('ok', 'degraded', 'error')", name=op.f('ck_plugin_heartbeats_operational_status')),
    sa.ForeignKeyConstraint(['installation_id'], ['plugin_installations.id'], name=op.f('fk_plugin_heartbeats_installation_id_plugin_installations')),
    sa.ForeignKeyConstraint(['merchant_id'], ['merchants.id'], name=op.f('fk_plugin_heartbeats_merchant_id_merchants')),
    sa.ForeignKeyConstraint(['store_id'], ['stores.id'], name=op.f('fk_plugin_heartbeats_store_id_stores')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_plugin_heartbeats'))
    )
    op.create_index('ix_plugin_heartbeats_installation_id_received_at', 'plugin_heartbeats', ['installation_id', sa.literal_column('received_at DESC')], unique=False)
    op.create_index('ix_plugin_heartbeats_merchant_id_received_at', 'plugin_heartbeats', ['merchant_id', sa.literal_column('received_at DESC')], unique=False)
    _tenant_rls('plugin_heartbeats')

    # address_scoring_rules (0007)
    op.create_table('address_scoring_rules',
    sa.Column('version', sa.String(length=16), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('definition', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('active', 'retired')", name=op.f('ck_address_scoring_rules_status')),
    sa.PrimaryKeyConstraint('version', name=op.f('pk_address_scoring_rules'))
    )
    rules = sa.table('address_scoring_rules', sa.column('version', sa.String), sa.column('status', sa.String),
                     sa.column('definition', postgresql.JSONB))
    op.bulk_insert(rules, [{"version": "1.0.0", "status": "active", "definition": _ruleset_1_0_0()}])
    # Any other version already referenced by an assessment gets a placeholder row so the FK can be restored.
    op.execute(
        "INSERT INTO address_scoring_rules (version, status, definition) "
        "SELECT DISTINCT rule_version, 'retired', '{}'::jsonb FROM address_assessments "
        "WHERE rule_version NOT IN (SELECT version FROM address_scoring_rules)"
    )
    op.create_foreign_key(_RULE_FK, 'address_assessments', 'address_scoring_rules', ['rule_version'], ['version'])
    op.execute("ALTER TABLE address_scoring_rules ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE address_scoring_rules FORCE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY reference_read ON address_scoring_rules FOR SELECT USING (true)")
    op.execute(
        "CREATE POLICY reference_maintenance ON address_scoring_rules FOR ALL "
        "USING (coalesce(current_setting('app.tenant_bypass', true), '') = 'on') "
        "WITH CHECK (coalesce(current_setting('app.tenant_bypass', true), '') = 'on')"
    )
