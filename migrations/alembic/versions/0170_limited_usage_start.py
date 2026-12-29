"""Keep the LIMITED usage window independent of paid term changes."""

import sqlalchemy as sa
from alembic import op


revision = '0170'
down_revision = '0169'
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return any(c['name'] == 'limited_usage_start' for c in sa.inspect(op.get_bind()).get_columns('subscriptions'))


def upgrade() -> None:
    if not _has_column():
        op.add_column('subscriptions', sa.Column('limited_usage_start', sa.Date(), nullable=True))


def downgrade() -> None:
    if _has_column():
        op.drop_column('subscriptions', 'limited_usage_start')
