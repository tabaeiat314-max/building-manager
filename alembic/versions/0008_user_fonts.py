"""Per-user font gateway: user_fonts (one custom font per person).

Guarded (0001 builds from current metadata, so fresh DBs already have
the table; existing DBs get it here).
"""
from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def _guid():
    return sa.dialects.postgresql.UUID(as_uuid=True) \
        if op.get_bind().dialect.name == "postgresql" else sa.CHAR(36)


def upgrade():
    bind = op.get_bind()
    if "user_fonts" not in set(sa.inspect(bind).get_table_names()):
        op.create_table(
            "user_fonts",
            sa.Column("id", _guid(), primary_key=True),
            sa.Column("person_id", _guid(),
                      sa.ForeignKey("persons.id"),
                      nullable=False, unique=True),
            sa.Column("filename", sa.String(255), nullable=False),
            sa.Column("format", sa.String(10), nullable=False),
            sa.Column("data", sa.LargeBinary(), nullable=False),
            sa.Column("active", sa.Boolean(), nullable=False,
                      server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True),
                      nullable=True),
        )


def downgrade():
    bind = op.get_bind()
    if "user_fonts" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("user_fonts")
