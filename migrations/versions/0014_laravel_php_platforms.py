"""Laravel and plain PHP connectors: two more store platforms next to WooCommerce and Bagisto.

* ``stores.platform`` and ``plugin_installations.platform`` now also accept ``laravel`` (any Laravel application,
  connector ``Bigship\\ZipsipLaravel``) and ``php`` (any plain PHP site, connector ``Bigship\\ZipsipSdk``).

Downgrade fails if Laravel or PHP stores or installations exist, instead of silently deleting them.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-18 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0014'
down_revision: str | None = '0013'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW = "platform IN ('woocommerce', 'bagisto', 'laravel', 'php')"
_OLD = "platform IN ('woocommerce', 'bagisto')"


def upgrade() -> None:
    op.drop_constraint(op.f('ck_stores_platform'), 'stores', type_='check')
    op.create_check_constraint(op.f('ck_stores_platform'), 'stores', _NEW)
    op.drop_constraint(op.f('ck_plugin_installations_platform'), 'plugin_installations', type_='check')
    op.create_check_constraint(op.f('ck_plugin_installations_platform'), 'plugin_installations', _NEW)


def downgrade() -> None:
    conn = op.get_bind()
    in_use = conn.scalar(sa.text(
        "SELECT (SELECT count(*) FROM stores WHERE platform IN ('laravel', 'php'))"
        " + (SELECT count(*) FROM plugin_installations WHERE platform IN ('laravel', 'php'))"
    ))
    if in_use:
        raise RuntimeError("Laravel or PHP stores or installations exist; remove them before downgrading below 0014.")
    op.drop_constraint(op.f('ck_plugin_installations_platform'), 'plugin_installations', type_='check')
    op.create_check_constraint(op.f('ck_plugin_installations_platform'), 'plugin_installations', _OLD)
    op.drop_constraint(op.f('ck_stores_platform'), 'stores', type_='check')
    op.create_check_constraint(op.f('ck_stores_platform'), 'stores', _OLD)
