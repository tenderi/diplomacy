"""EU-M2 (history), step 3b: drop games.order_history and games.resolution_history

``game_turn_history`` has held every past turn since ``b2d3e4f5a6b7``, which filled
it from these two columns. Nothing reads or writes them any more: they are null in a
newer game and frozen at an old turn in an older one, so dropping them loses nothing.

The downgrade adds them back filled from the table, because v5.59.1 and v5.60.0, on
the revision below, still read them.

Revision ID: c3e4f5a6b7c8
Revises: b2d3e4f5a6b7
Create Date: 2026-12-31
"""

from alembic import op
import sqlalchemy as sa

revision = "c3e4f5a6b7c8"
down_revision = "b2d3e4f5a6b7"
branch_labels = None
depends_on = None


FILL_SQL = """
UPDATE games g
   SET order_history = (
           SELECT json_object_agg(h.turn_number::text, h.orders ORDER BY h.turn_number)
             FROM game_turn_history h WHERE h.game_id = g.id AND h.orders IS NOT NULL),
       resolution_history = (
           SELECT json_object_agg(h.turn_number::text, h.resolution ORDER BY h.turn_number)
             FROM game_turn_history h WHERE h.game_id = g.id AND h.resolution IS NOT NULL)
"""


def upgrade() -> None:
    op.drop_column("games", "resolution_history")
    op.drop_column("games", "order_history")


def downgrade() -> None:
    op.add_column("games", sa.Column("order_history", sa.JSON(), nullable=True))
    op.add_column("games", sa.Column("resolution_history", sa.JSON(), nullable=True))
    op.execute(FILL_SQL)
