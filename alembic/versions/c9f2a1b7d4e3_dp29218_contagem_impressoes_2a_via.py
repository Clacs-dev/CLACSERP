"""dp 292/18: contagem de impressoes para a 2.a via

Revision ID: c9f2a1b7d4e3
Revises: 7befd047d473
Create Date: 2026-12-17 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c9f2a1b7d4e3'
down_revision: Union[str, Sequence[str], None] = '7befd047d473'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('sales_documents', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('print_count', sa.Integer(), nullable=False, server_default='0')
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('sales_documents', schema=None) as batch_op:
        batch_op.drop_column('print_count')
