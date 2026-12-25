"""Store reset tokens and link codes as sha256 hashes (EU-L3)

``password_reset_tokens.token`` and ``link_codes.code`` now hold ``sha256`` of the
secret in hex (64 chars), never the secret itself. ``link_codes.code`` widens from
32 to 64 characters. Every existing row holds a plaintext secret that would no longer
match, so the upgrade deletes them: both live an hour at most, and a reset link or
link code issued just before the deploy has to be requested again.

Revision ID: a1c2d3e4f5a6
Revises: f0b6c7d8e9fa
Create Date: 2026-12-25
"""

from alembic import op
import sqlalchemy as sa

revision = "a1c2d3e4f5a6"
down_revision = "f0b6c7d8e9fa"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM password_reset_tokens")
    op.execute("DELETE FROM link_codes")
    op.alter_column(
        "link_codes", "code", existing_type=sa.String(32), type_=sa.String(64), existing_nullable=False
    )


def downgrade() -> None:
    # Hashes would neither fit the narrower column nor match a plaintext lookup.
    op.execute("DELETE FROM password_reset_tokens")
    op.execute("DELETE FROM link_codes")
    op.alter_column(
        "link_codes", "code", existing_type=sa.String(64), type_=sa.String(32), existing_nullable=False
    )
