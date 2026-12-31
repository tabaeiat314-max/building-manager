"""Bale OTP delivery + fixed password.

- bale_links: person <-> Bale chat binding + one-time link code hash.
- user_auth_methods.must_change: forced fixed-password change after a
  manager reset.
Guarded (0001 builds from current metadata, so fresh DBs already have
these; existing DBs get them here).
"""
from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def _guid():
    # Match app.core.database.GUID storage: native UUID on PostgreSQL,
    # CHAR(36) elsewhere.
    return sa.dialects.postgresql.UUID(as_uuid=True) \
        if op.get_bind().dialect.name == "postgresql" else sa.CHAR(36)


def upgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "bale_links" not in tables:
        op.create_table(
            "bale_links",
            sa.Column("id", _guid(), primary_key=True),
            sa.Column("person_id", _guid(),
                      sa.ForeignKey("persons.id"), nullable=False,
                      unique=True),
            sa.Column("bale_chat_id", sa.String(50), nullable=True,
                      unique=True),
            sa.Column("bale_username", sa.String(100), nullable=True),
            sa.Column("link_code_hash", sa.String(255), nullable=True),
            sa.Column("link_code_expires_at",
                      sa.DateTime(timezone=True), nullable=True),
            sa.Column("linked_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True),
                      nullable=True),
        )
    if "user_auth_methods" in tables:
        existing = {c["name"] for c in
                    sa.inspect(bind).get_columns("user_auth_methods")}
        if "must_change" not in existing:
            op.add_column("user_auth_methods",
                          sa.Column("must_change", sa.Boolean(),
                                    nullable=False, server_default=sa.false()))


def downgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "user_auth_methods" in tables:
        existing = {c["name"] for c in
                    sa.inspect(bind).get_columns("user_auth_methods")}
        if "must_change" in existing:
            with op.batch_alter_table("user_auth_methods") as batch:
                batch.drop_column("must_change")
    if "bale_links" in tables:
        op.drop_table("bale_links")
