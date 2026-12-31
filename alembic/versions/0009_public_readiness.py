"""Public readiness: invites, support tickets, manager proof, legal
acceptance columns. Guarded (0001 builds from current metadata, so
fresh DBs already have these; existing DBs get them here).
"""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def _guid():
    return sa.dialects.postgresql.UUID(as_uuid=True) \
        if op.get_bind().dialect.name == "postgresql" else sa.CHAR(36)


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "building_invites" not in tables:
        op.create_table(
            "building_invites",
            sa.Column("id", _guid(), primary_key=True),
            sa.Column("building_id", _guid(),
                      sa.ForeignKey("buildings.id"), nullable=False),
            sa.Column("unit_id", _guid(), sa.ForeignKey("units.id"),
                      nullable=True),
            sa.Column("role", sa.String(50), nullable=False,
                      server_default="RESIDENT"),
            sa.Column("code_hash", sa.String(255), nullable=False,
                      unique=True),
            sa.Column("created_by_person_id", _guid(),
                      sa.ForeignKey("persons.id"), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True),
                      nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("used_by_person_id", _guid(),
                      sa.ForeignKey("persons.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True),
                      nullable=True),
        )
    if "support_tickets" not in tables:
        op.create_table(
            "support_tickets",
            sa.Column("id", _guid(), primary_key=True),
            sa.Column("person_id", _guid(), sa.ForeignKey("persons.id"),
                      nullable=False),
            sa.Column("building_id", _guid(),
                      sa.ForeignKey("buildings.id"), nullable=True),
            sa.Column("subject", sa.String(200), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("status", sa.String(50), nullable=False,
                      server_default="OPEN"),
            sa.Column("reply", sa.Text(), nullable=True),
            sa.Column("replied_by_person_id", _guid(),
                      sa.ForeignKey("persons.id"), nullable=True),
            sa.Column("replied_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True),
                      nullable=True),
        )
    building_cols = _columns("buildings")
    if "manager_proof_status" not in building_cols:
        op.add_column("buildings", sa.Column(
            "manager_proof_status", sa.String(50), nullable=False,
            server_default="SELF_DECLARED"))
    if "manager_proof_verified_at" not in building_cols:
        op.add_column("buildings", sa.Column(
            "manager_proof_verified_at", sa.DateTime(timezone=True),
            nullable=True))
    if "manager_proof_note" not in building_cols:
        op.add_column("buildings", sa.Column(
            "manager_proof_note", sa.Text(), nullable=True))
    person_cols = _columns("persons")
    if "legal_version_accepted" not in person_cols:
        op.add_column("persons", sa.Column(
            "legal_version_accepted", sa.Integer(), nullable=True))
    if "legal_accepted_at" not in person_cols:
        op.add_column("persons", sa.Column(
            "legal_accepted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for table in ("support_tickets", "building_invites"):
        if table in tables:
            op.drop_table(table)
    # Added columns are left in place on downgrade (data-preserving),
    # matching the guarded style of earlier migrations.
