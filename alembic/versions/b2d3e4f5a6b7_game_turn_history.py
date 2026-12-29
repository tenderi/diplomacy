"""EU-M2 (history), step 1: per-turn history rows, backfilled

``game_turn_history`` holds one row per processed turn, keyed like the
``games.order_history`` / ``games.resolution_history`` JSON columns
(``turn_number`` = the history key): the orders adjudicated in that turn and
their resolution. The upgrade backfills it from those columns; from now on
``GameRepo`` writes both in the same transaction, and reads stay on the JSON
columns until a later step switches them.

Revision ID: b2d3e4f5a6b7
Revises: a1c2d3e4f5a6
Create Date: 2026-12-29
"""

from alembic import op
import sqlalchemy as sa

revision = "b2d3e4f5a6b7"
down_revision = "a1c2d3e4f5a6"
branch_labels = None
depends_on = None


# Every key of either column that is a turn number as ``str(int)`` writes it
# (so "01" and "1" cannot collide) and fits an INTEGER becomes a row; the phase is that turn's
# ``map_snapshots`` row's (the board the turn began on), null without one. A
# column holding something other than a JSON object contributes nothing.
BACKFILL_SQL = """
INSERT INTO game_turn_history (game_id, turn_number, phase_code, orders, resolution, created_at)
SELECT g.id, k.key::integer, ms.phase_code,
       CASE WHEN json_typeof(g.order_history) = 'object' THEN g.order_history -> k.key END,
       CASE WHEN json_typeof(g.resolution_history) = 'object' THEN g.resolution_history -> k.key END,
       timezone('UTC', now())
  FROM games g
  CROSS JOIN LATERAL (
        SELECT key FROM json_each(CASE WHEN json_typeof(g.order_history) = 'object'
                                       THEN g.order_history ELSE '{}'::json END)
        UNION
        SELECT key FROM json_each(CASE WHEN json_typeof(g.resolution_history) = 'object'
                                       THEN g.resolution_history ELSE '{}'::json END)
  ) AS k
  LEFT JOIN map_snapshots ms ON ms.game_id = g.id AND ms.turn_number = k.key::integer
 WHERE k.key ~ '^(0|[1-9][0-9]{0,8})$'
"""


def upgrade() -> None:
    op.create_table(
        "game_turn_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("game_id", sa.Integer(), sa.ForeignKey("games.id", ondelete="CASCADE"), nullable=False),
        sa.Column("turn_number", sa.Integer(), nullable=False),
        sa.Column("phase_code", sa.String(10), nullable=True),
        sa.Column("orders", sa.JSON(), nullable=True),
        sa.Column("resolution", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("timezone('UTC', now())")),
        sa.UniqueConstraint("game_id", "turn_number", name="uq_game_turn_history_game_turn"),
    )
    op.execute(BACKFILL_SQL)


def downgrade() -> None:
    # The JSON columns still hold every entry, so nothing is lost.
    op.drop_table("game_turn_history")
