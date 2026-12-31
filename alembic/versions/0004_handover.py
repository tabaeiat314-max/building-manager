"""Stage 7: manager handover status/checklist/snapshot/confirmations.

Guarded (0001 builds from current metadata). On PostgreSQL a trigger makes
COMPLETED/CANCELLED handovers immutable; backfills legacy rows.
"""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if "manager_handovers" not in set(sa.inspect(bind).get_table_names()):
        return
    existing = {c["name"] for c in sa.inspect(bind).get_columns("manager_handovers")}
    cols = [
        ("status", sa.String(50)),
        ("checklist", sa.JSON()),
        ("balances_snapshot", sa.JSON()),
        ("outgoing_confirmed_at", sa.DateTime(timezone=True)),
        ("incoming_confirmed_at", sa.DateTime(timezone=True)),
        ("cancelled_at", sa.DateTime(timezone=True)),
    ]
    for name, type_ in cols:
        if name not in existing:
            op.add_column("manager_handovers", sa.Column(name, type_, nullable=True))
    op.execute("UPDATE manager_handovers SET status='COMPLETED' "
               "WHERE status IS NULL AND completed_at IS NOT NULL")
    op.execute("UPDATE manager_handovers SET status='PENDING' WHERE status IS NULL")
    if bind.dialect.name == "postgresql":
        op.execute("""
        CREATE OR REPLACE FUNCTION forbid_finished_handover() RETURNS trigger AS $$
        BEGIN
          IF OLD.status IN ('COMPLETED','CANCELLED') THEN
            RAISE EXCEPTION 'finished handover is immutable';
          END IF;
          IF TG_OP='DELETE' THEN RETURN OLD; END IF;
          RETURN NEW;
        END; $$ LANGUAGE plpgsql;
        """)
        op.execute("DROP TRIGGER IF EXISTS trg_handover_immutable ON manager_handovers")
        op.execute("CREATE TRIGGER trg_handover_immutable BEFORE UPDATE OR DELETE "
                   "ON manager_handovers FOR EACH ROW "
                   "EXECUTE FUNCTION forbid_finished_handover()")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_handover_immutable ON manager_handovers")
        op.execute("DROP FUNCTION IF EXISTS forbid_finished_handover()")
    if "manager_handovers" not in set(sa.inspect(bind).get_table_names()):
        return
    existing = {c["name"] for c in sa.inspect(bind).get_columns("manager_handovers")}
    with op.batch_alter_table("manager_handovers") as batch:
        for name in ["status", "checklist", "balances_snapshot",
                     "outgoing_confirmed_at", "incoming_confirmed_at",
                     "cancelled_at"]:
            if name in existing:
                batch.drop_column(name)
