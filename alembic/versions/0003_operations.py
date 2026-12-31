"""Stage 6: announcements publish/expire, polls, maintenance detail.

Guarded with inspector checks because 0001 builds from current metadata
(create_all), so a fresh database already has these columns; this
migration upgrades databases created before Stage 6. Note: the old
unique(poll_id, person_id) on poll_votes is replaced by
unique(poll_id, unit_id) for per-unit owner voting; on PostgreSQL the
old constraint is dropped by name lookup, on SQLite via batch mode.
"""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _guid(bind):
    return sa.dialects.postgresql.UUID(as_uuid=True) \
        if bind.dialect.name == "postgresql" else sa.CHAR(36)


def _columns(bind, table):
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _add(bind, table, cols):
    if table not in set(sa.inspect(bind).get_table_names()):
        return
    existing = _columns(bind, table)
    for name, type_ in cols:
        if name not in existing:
            op.add_column(table, sa.Column(name, type_, nullable=True))


def upgrade():
    bind = op.get_bind()
    guid = _guid(bind)
    _add(bind, "announcements", [
        ("published_at", sa.DateTime(timezone=True)),
        ("expires_at", sa.DateTime(timezone=True)),
    ])
    _add(bind, "polls", [
        ("description", sa.Text()),
        ("created_by_person_id", guid),
        ("status", sa.String(50)),
        ("results_visibility", sa.String(50)),
        ("closed_at", sa.DateTime(timezone=True)),
    ])
    _add(bind, "poll_votes", [("unit_id", guid)])
    _add(bind, "maintenance_requests", [
        ("category", sa.String(100)),
        ("priority", sa.String(50)),
        ("assigned_person_id", guid),
        ("counterparty_id", guid),
        ("expense_id", guid),
        ("resolved_at", sa.DateTime(timezone=True)),
    ])
    if "poll_votes" in set(sa.inspect(bind).get_table_names()):
        uniques = sa.inspect(bind).get_unique_constraints("poll_votes")
        for uq in uniques:
            if set(uq["column_names"]) == {"poll_id", "person_id"} and uq["name"]:
                if bind.dialect.name == "sqlite":
                    with op.batch_alter_table("poll_votes") as batch:
                        batch.drop_constraint(uq["name"], type_="unique")
                else:
                    op.drop_constraint(uq["name"], "poll_votes", type_="unique")
        indexes = {i["name"] for i in sa.inspect(bind).get_indexes("poll_votes")}
        if "uq_poll_votes_poll_unit" not in indexes:
            op.create_index("uq_poll_votes_poll_unit", "poll_votes",
                            ["poll_id", "unit_id"], unique=True)


def downgrade():
    bind = op.get_bind()
    if "poll_votes" in set(sa.inspect(bind).get_table_names()):
        indexes = {i["name"] for i in sa.inspect(bind).get_indexes("poll_votes")}
        if "uq_poll_votes_poll_unit" in indexes:
            op.drop_index("uq_poll_votes_poll_unit", table_name="poll_votes")
    for table, cols in {
        "announcements": ["published_at", "expires_at"],
        "polls": ["description", "created_by_person_id", "status",
                  "results_visibility", "closed_at"],
        "poll_votes": ["unit_id"],
        "maintenance_requests": ["category", "priority", "assigned_person_id",
                                 "counterparty_id", "expense_id",
                                 "resolved_at"],
    }.items():
        if table not in set(sa.inspect(bind).get_table_names()):
            continue
        existing = _columns(bind, table)
        with op.batch_alter_table(table) as batch:
            for name in cols:
                if name in existing:
                    batch.drop_column(name)
