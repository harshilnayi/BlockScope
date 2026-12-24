"""create api_keys table and link scans to the key that created them

Revision ID: 0003_api_keys_scan_owner
Revises: 0002_add_indexes
Create Date: 2026-12-24

The ``APIKey`` model existed without a migration, so a database built with
``alembic upgrade head`` had no ``api_keys`` table and every request that
carried an ``X-API-Key`` header failed.  This revision creates the table and
adds ``scans.api_key_id`` so a scan can be tied to the key that created it.
Existing scans keep ``api_key_id = NULL`` (submitted without a key).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003_api_keys_scan_owner"
down_revision: Union[str, Sequence[str], None] = "0002_add_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create api_keys and add scans.api_key_id."""
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("key_hash", sa.String(128), nullable=False),
        sa.Column("key_prefix", sa.String(16), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.String(1000), nullable=True),
        sa.Column("owner_email", sa.String(255), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("tier", sa.String(50), nullable=False, server_default="free"),
        sa.Column("total_requests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("allowed_ips", sa.String(1000), nullable=True),
    )
    op.create_index("ix_api_keys_id", "api_keys", ["id"])
    op.create_index("ix_api_keys_key_hash", "api_keys", ["key_hash"], unique=True)
    op.create_index("ix_api_keys_key_prefix", "api_keys", ["key_prefix"])
    op.create_index("idx_api_keys_active", "api_keys", ["is_active", "is_revoked"])
    op.create_index("idx_api_keys_tier", "api_keys", ["tier"])
    op.create_index("idx_api_keys_created", "api_keys", ["created_at"])

    # batch_alter_table lets SQLite add the foreign key (it rebuilds the
    # table); on PostgreSQL it issues plain ALTER TABLE statements.
    with op.batch_alter_table("scans") as batch:
        batch.add_column(sa.Column("api_key_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_scans_api_key_id", "api_keys", ["api_key_id"], ["id"], ondelete="CASCADE"
        )
        batch.create_index("ix_scans_api_key_id", ["api_key_id"])


def downgrade() -> None:
    """Drop scans.api_key_id and the api_keys table."""
    with op.batch_alter_table("scans") as batch:
        batch.drop_index("ix_scans_api_key_id")
        batch.drop_constraint("fk_scans_api_key_id", type_="foreignkey")
        batch.drop_column("api_key_id")

    op.drop_table("api_keys")
