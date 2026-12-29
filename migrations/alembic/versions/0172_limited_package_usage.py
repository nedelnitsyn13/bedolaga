"""Track LIMITED package spending independently of the monthly usage window."""

import sqlalchemy as sa
from alembic import op

revision = '0172'
down_revision = '0171'
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    purchases = 'limited_companion_traffic_purchases'
    if 'limited_cart_revision' not in {c['name'] for c in inspector.get_columns(purchases)}:
        op.add_column(purchases, sa.Column('limited_cart_revision', sa.String(64), unique=True))
    for table, column in (
        ('subscriptions', sa.Column('limited_node_bytes', sa.JSON())),
        ('subscriptions', sa.Column('limited_package_used_bytes', sa.BigInteger())),
        (
            'limited_companion_traffic_purchases',
            sa.Column('spent_bytes', sa.BigInteger(), nullable=False, server_default='0'),
        ),
    ):
        if column.name not in {c['name'] for c in inspector.get_columns(table)}:
            op.add_column(table, column)


def downgrade() -> None:
    op.drop_column('limited_companion_traffic_purchases', 'limited_cart_revision')
    op.drop_column('limited_companion_traffic_purchases', 'spent_bytes')
    op.drop_column('subscriptions', 'limited_package_used_bytes')
    op.drop_column('subscriptions', 'limited_node_bytes')
