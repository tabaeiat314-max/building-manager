"""initial schema"""
from alembic import op
import sqlalchemy as sa
from app.core.database import Base
import app.models  # noqa

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

IMMUTABLE = ["ledger_events","financial_ledger","payments","payment_verifications","charge_allocations","audit_logs"]

def upgrade():
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)
    if bind.dialect.name == "postgresql":
        op.execute("CREATE UNIQUE INDEX uq_active_manager ON building_manager_assignments(building_id) WHERE status='ACTIVE'")
        op.execute("""
        CREATE OR REPLACE FUNCTION forbid_mutation() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION 'immutable table: %', TG_TABLE_NAME; END;
        $$ LANGUAGE plpgsql;
        """)
        for t in IMMUTABLE:
            op.execute(f"CREATE TRIGGER trg_immutable_{t} BEFORE UPDATE OR DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION forbid_mutation()")

def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for t in IMMUTABLE:
            op.execute(f"DROP TRIGGER IF EXISTS trg_immutable_{t} ON {t}")
        op.execute("DROP FUNCTION IF EXISTS forbid_mutation()")
    Base.metadata.drop_all(bind=bind)
