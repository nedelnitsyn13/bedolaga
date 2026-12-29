"""Guest ticket access without a user account."""

import sqlalchemy as sa
from alembic import op

revision = '0171'
down_revision = '0170'
branch_labels = None
depends_on = None

TABLES = ('tickets', 'ticket_messages', 'ticket_notifications')


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in TABLES:
        if not next(c for c in inspector.get_columns(table) if c['name'] == 'user_id')['nullable']:
            op.alter_column(table, 'user_id', nullable=True)
    columns = {c['name'] for c in inspector.get_columns('tickets')}
    if 'guest_email' not in columns:
        op.add_column('tickets', sa.Column('guest_email', sa.String(254)))
    if 'guest_token_hash' not in columns:
        op.add_column('tickets', sa.Column('guest_token_hash', sa.String(64)))
    if 'ix_tickets_guest_token_hash' not in {i['name'] for i in inspector.get_indexes('tickets')}:
        op.create_index('ix_tickets_guest_token_hash', 'tickets', ['guest_token_hash'], unique=True)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text('SELECT 1 FROM tickets WHERE user_id IS NULL LIMIT 1')):
        raise RuntimeError('Archive guest tickets before removing guest support')
    for table in TABLES:
        op.alter_column(table, 'user_id', nullable=False)
    op.drop_index('ix_tickets_guest_token_hash', table_name='tickets')
    op.drop_column('tickets', 'guest_token_hash')
    op.drop_column('tickets', 'guest_email')
