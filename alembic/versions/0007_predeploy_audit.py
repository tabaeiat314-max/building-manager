"""Pre-deployment audit v0.1: verified amount, duplicate flag, forced handover.

Guarded (0001 builds from current metadata, so fresh DBs already have
these columns; existing DBs get them here).
"""
from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def _guid():
    return sa.dialects.postgresql.UUID(as_uuid=True) \
        if op.get_bind().dialect.name == "postgresql" else sa.CHAR(36)


def _columns():
    return {
    "payment_submissions": [
        sa.Column("verified_amount_toman", sa.BigInteger(), nullable=True),
        sa.Column("duplicate_flag", sa.Boolean(), nullable=True,
                  server_default=sa.false()),
        sa.Column("duplicate_reason", sa.Text(), nullable=True),
    ],
    "payment_verifications": [
        sa.Column("verified_amount_toman", sa.BigInteger(), nullable=True),
    ],
    "manager_handovers": [
        sa.Column("is_forced", sa.Boolean(), nullable=True,
                  server_default=sa.false()),
        sa.Column("force_reason", sa.Text(), nullable=True),
        sa.Column("supervisor_person_id", _guid(), nullable=True),
        sa.Column("supervisor_confirmed_at",
                  sa.DateTime(timezone=True), nullable=True),
        sa.Column("owner_person_id", _guid(), nullable=True),
        sa.Column("owner_confirmed_at",
                  sa.DateTime(timezone=True), nullable=True),
    ],
}


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for table, cols in _columns().items():
        existing = {c["name"] for c in insp.get_columns(table)}
        for col in cols:
            if col.name not in existing:
                op.add_column(table, col)


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for table, cols in _columns().items():
        existing = {c["name"] for c in insp.get_columns(table)}
        for col in cols:
            if col.name in existing:
                op.drop_column(table, col.name)
