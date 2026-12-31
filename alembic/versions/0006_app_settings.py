"""In-app settings gateway: app_settings (encrypted secrets + config).

Guarded (0001 builds from current metadata, so fresh DBs already have
the table; existing DBs get it here).
"""
from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def _guid():
    return sa.dialects.postgresql.UUID(as_uuid=True) \
        if op.get_bind().dialect.name == "postgresql" else sa.CHAR(36)


def upgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "app_settings" not in tables:
        op.create_table(
            "app_settings",
            sa.Column("id", _guid(), primary_key=True),
            sa.Column("key", sa.String(100), nullable=False, unique=True),
            sa.Column("value_encrypted", sa.Text(), nullable=True),
            sa.Column("value_plain", sa.Text(), nullable=True),
            sa.Column("updated_by_person_id", _guid(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True),
                      nullable=True),
        )


def downgrade():
    bind = op.get_bind()
    if "app_settings" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("app_settings")
