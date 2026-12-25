"""Add users.token_version (session revocation)

Every access and refresh token carries the user's ``token_version`` as its ``tv``
claim; a token whose claim differs from the column is rejected. Bumping the column
(password reset, "log out everywhere", deactivation) ends every session at once
(EU-M1). Existing rows start at 0, which is what a token issued before this column
existed (no ``tv`` claim) counts as, so current sessions survive the deploy.

Revision ID: f0b6c7d8e9fa
Revises: e9a5b6c7d8e9
Create Date: 2026-12-25
"""

from alembic import op
import sqlalchemy as sa

revision = "f0b6c7d8e9fa"
down_revision = "e9a5b6c7d8e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("token_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    op.drop_column("users", "token_version")
