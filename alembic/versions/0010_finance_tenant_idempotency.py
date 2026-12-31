"""Finance P0: tenant-scoped idempotency keys.

Idempotency keys were globally unique, so the same client key in two
buildings collided (and a lookup by key alone could return another
building's row). Now uniqueness is (building_id, idempotency_key) on
ledger_events, payment_submissions, expenses and expense_payments;
payment_submissions / expense_payments gain a building_id column
(backfilled from unit / expense) to carry the tenant scope.

Guarded with inspector checks because 0001 builds from current
metadata, so a fresh database already has the composite uniques and
the new columns; this migration upgrades older databases. On SQLite a
column-level UNIQUE is not reflected as a constraint, so the legacy
global unique is detected from the table DDL and dropped by a batch
recreate (copy_from = reflected table minus the sole-key unique).
"""
import re

from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

# table -> (composite unique index name, backfill SQL or None)
TABLES = {
    "ledger_events": ("uq_ledger_events_building_idempotency", None),
    "payment_submissions": (
        "uq_payment_submissions_building_idempotency",
        "UPDATE payment_submissions SET building_id = "
        "(SELECT units.building_id FROM units "
        "WHERE units.id = payment_submissions.unit_id) "
        "WHERE building_id IS NULL"),
    "expenses": ("uq_expenses_building_idempotency", None),
    "expense_payments": (
        "uq_expense_payments_building_idempotency",
        "UPDATE expense_payments SET building_id = "
        "(SELECT expenses.building_id FROM expenses "
        "WHERE expenses.id = expense_payments.expense_id) "
        "WHERE building_id IS NULL"),
}
NEW_BUILDING_COLUMN = {"payment_submissions", "expense_payments"}


def _guid(bind):
    return sa.dialects.postgresql.UUID(as_uuid=True) \
        if bind.dialect.name == "postgresql" else sa.CHAR(36)


def _columns(bind, table):
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _has_composite_unique(bind, table):
    insp = sa.inspect(bind)
    for uq in insp.get_unique_constraints(table):
        if list(uq["column_names"]) == ["building_id", "idempotency_key"]:
            return True
    for ix in insp.get_indexes(table):
        if ix.get("unique") and list(ix["column_names"]) == [
                "building_id", "idempotency_key"]:
            return True
    return False


def _drop_legacy_global_unique(bind, table):
    """Drop UNIQUE(idempotency_key) alone, however it was declared."""
    insp = sa.inspect(bind)
    named = [uq for uq in insp.get_unique_constraints(table)
             if list(uq["column_names"]) == ["idempotency_key"] and uq["name"]]
    if bind.dialect.name != "sqlite":
        # PostgreSQL: a UNIQUE constraint owns its backing index, and
        # that index also shows up in get_indexes(). Dropping the index
        # first fails ("cannot drop index ... because constraint ...
        # requires it"), so drop the constraints first, then any
        # standalone unique index that is left.
        constraint_names = {uq["name"] for uq in named}
        for uq in named:
            op.drop_constraint(uq["name"], table, type_="unique")
        for ix in sa.inspect(bind).get_indexes(table):
            if ix.get("unique") and list(ix["column_names"]) == [
                    "idempotency_key"] and ix["name"] \
                    and ix["name"] not in constraint_names:
                op.drop_index(ix["name"], table_name=table)
        return
    for ix in insp.get_indexes(table):
        if ix.get("unique") and list(ix["column_names"]) == ["idempotency_key"] \
                and ix["name"]:
            op.drop_index(ix["name"], table_name=table)
    # SQLite: named constraints drop via batch; an unnamed table
    # constraint or a column-level UNIQUE (invisible to reflection,
    # visible only in the DDL) needs a recreate without it.
    ddl = bind.execute(sa.text(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=:t"),
        {"t": table}).scalar() or ""
    # Column-level: "idempotency_key VARCHAR(128) [NOT NULL] UNIQUE"
    # (the [^,]* stays inside this column's definition, so the fresh
    # composite "UNIQUE (building_id, idempotency_key)" after a comma
    # does not match).
    legacy_in_ddl = bool(
        re.search(r"unique\s*\(\s*idempotency_key\s*\)", ddl, re.I)
        or re.search(r"idempotency_key[^,]*\bunique\b", ddl, re.I))
    if named and not legacy_in_ddl:
        with op.batch_alter_table(table) as batch:
            for uq in named:
                batch.drop_constraint(uq["name"], type_="unique")
    elif legacy_in_ddl or named:
        reflected = sa.Table(table, sa.MetaData(), autoload_with=bind)
        for con in list(reflected.constraints):
            if isinstance(con, sa.UniqueConstraint) and \
                    [c.name for c in con.columns] == ["idempotency_key"]:
                reflected.constraints.remove(con)
        with op.batch_alter_table(table, recreate="always",
                                  copy_from=reflected):
            pass


def upgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for table, (index_name, backfill) in TABLES.items():
        if table not in tables:
            continue
        if table in NEW_BUILDING_COLUMN \
                and "building_id" not in _columns(bind, table):
            column = sa.Column(
                "building_id", _guid(bind),
                sa.ForeignKey("buildings.id",
                              name=f"fk_{table}_building_id"),
                nullable=True)
            if bind.dialect.name == "sqlite":
                # SQLite cannot ALTER in a foreign key; batch recreate.
                with op.batch_alter_table(table) as batch:
                    batch.add_column(column)
            else:
                op.add_column(table, column)
        if backfill and "building_id" in _columns(bind, table):
            bind.execute(sa.text(backfill))
        _drop_legacy_global_unique(bind, table)
        if not _has_composite_unique(bind, table):
            op.create_index(index_name, table,
                            ["building_id", "idempotency_key"], unique=True)


def downgrade():
    # Drop the composite uniques only. building_id columns and their
    # backfilled values are left in place (data-preserving, matching
    # 0009); the old global UNIQUE(idempotency_key) is not restored
    # because cross-building duplicate keys may legitimately exist now.
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for table, (index_name, _backfill) in TABLES.items():
        if table not in tables:
            continue
        indexes = {i["name"] for i in sa.inspect(bind).get_indexes(table)}
        if index_name in indexes:
            op.drop_index(index_name, table_name=table)
