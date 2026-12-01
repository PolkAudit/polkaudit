"""Add historical_island_blocks for non-destructive island coverage

Revision ID: i9j0k1l2m3n4
Revises: h8i9j0k1l2m3
Create Date: 2026-11-10

Local/P0-8A — do not apply to shared/production without authorization.
Additive table only; does not alter indexer_cursor semantics.
"""

from alembic import op
import sqlalchemy as sa


revision = "i9j0k1l2m3n4"
down_revision = "h8i9j0k1l2m3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "historical_island_blocks",
        sa.Column("block_number", sa.BigInteger(), nullable=False),
        sa.Column("block_hash", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False, server_default="island_ingest"),
        sa.Column("status", sa.String(), nullable=False, server_default="ok"),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("block_number"),
    )
    op.create_index(
        "ix_historical_island_blocks_block_number",
        "historical_island_blocks",
        ["block_number"],
    )


def downgrade() -> None:
    op.drop_index("ix_historical_island_blocks_block_number", table_name="historical_island_blocks")
    op.drop_table("historical_island_blocks")
