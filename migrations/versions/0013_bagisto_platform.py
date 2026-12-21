"""Bagisto connector: a second store platform next to WooCommerce.

* ``stores.platform`` now also accepts ``bagisto``.
* ``plugin_installations`` records which platform the connector runs on (``platform``, default ``woocommerce`` so
  every existing row stays a WooCommerce installation) and, for non-WordPress platforms, the store software version
  (``platform_version``).

Downgrade fails if Bagisto stores or installations exist, instead of silently deleting them.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-18 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0013'
down_revision: str | None = '0012'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f('ck_stores_platform'), 'stores', type_='check')
    op.create_check_constraint(op.f('ck_stores_platform'), 'stores', "platform IN ('woocommerce', 'bagisto')")

    op.add_column('plugin_installations', sa.Column('platform', sa.String(length=16), server_default=sa.text("'woocommerce'"), nullable=False))
    op.add_column('plugin_installations', sa.Column('platform_version', sa.String(length=16), nullable=True))
    op.create_check_constraint(
        op.f('ck_plugin_installations_platform'), 'plugin_installations', "platform IN ('woocommerce', 'bagisto')"
    )


def downgrade() -> None:
    conn = op.get_bind()
    in_use = conn.scalar(sa.text(
        "SELECT (SELECT count(*) FROM stores WHERE platform <> 'woocommerce')"
        " + (SELECT count(*) FROM plugin_installations WHERE platform <> 'woocommerce')"
    ))
    if in_use:
        raise RuntimeError("Bagisto stores or installations exist; remove them before downgrading below 0013.")
    op.drop_constraint(op.f('ck_plugin_installations_platform'), 'plugin_installations', type_='check')
    op.drop_column('plugin_installations', 'platform_version')
    op.drop_column('plugin_installations', 'platform')
    op.drop_constraint(op.f('ck_stores_platform'), 'stores', type_='check')
    op.create_check_constraint(op.f('ck_stores_platform'), 'stores', "platform IN ('woocommerce')")
