"""orders.id and order_items.order_id -> BIGINT (ЛР7: id замовлення містить seq, вузол і кошик)

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("order_items", "order_id", type_=sa.BigInteger())
    op.alter_column("orders", "id", type_=sa.BigInteger())
    op.execute("ALTER SEQUENCE IF EXISTS orders_id_seq AS BIGINT")


def downgrade() -> None:
    op.execute("ALTER SEQUENCE IF EXISTS orders_id_seq AS INTEGER")
    op.alter_column("orders", "id", type_=sa.Integer())
    op.alter_column("order_items", "order_id", type_=sa.Integer())
