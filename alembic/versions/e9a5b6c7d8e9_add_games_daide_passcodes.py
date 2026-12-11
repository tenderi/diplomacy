"""Add games.daide_passcodes (the DAIDE listener's passcode verifiers)

``{power: hex HMAC-SHA256 of the passcode}`` for every power a DAIDE client holds
in the listener's game, so an ``IAM (power) (passcode)`` still reclaims the power
after an API restart (EK3). Null for every other game.

Revision ID: e9a5b6c7d8e9
Revises: d8f4a5b6c7d8
Create Date: 2026-12-11
"""

from alembic import op
import sqlalchemy as sa

revision = "e9a5b6c7d8e9"
down_revision = "d8f4a5b6c7d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("games", sa.Column("daide_passcodes", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("games", "daide_passcodes")
