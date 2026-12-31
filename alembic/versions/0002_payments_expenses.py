"""Stage 5: payment submissions detail, counterparty bank accounts,
expense payable tracking.

Guarded with inspector checks because 0001 builds from current metadata
(create_all), so a fresh database already has these columns/tables; this
migration upgrades databases created before Stage 5.
"""
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

COLUMNS = {
    "payment_submissions": [
        ("paid_at", sa.DateTime(timezone=True)),
        ("note", sa.Text()),
        ("idempotency_key", sa.String(128)),
    ],
    "counterparties": [("national_id", sa.String(20))],
    "expenses": [
        ("expense_date", sa.Date()),
        ("note", sa.Text()),
        ("accounts_payable_toman", sa.BigInteger()),
        ("manager_payable_toman", sa.BigInteger()),
        ("idempotency_key", sa.String(128)),
    ],
    "expense_payments": [
        ("note", sa.Text()),
        ("idempotency_key", sa.String(128)),
        ("paid_by_person_id", sa.String(36)),
    ],
}


def _tables(bind):
    return set(sa.inspect(bind).get_table_names())


def _columns(bind, table):
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade():
    bind = op.get_bind()
    tables = _tables(bind)
    for table, cols in COLUMNS.items():
        if table not in tables:
            continue
        existing = _columns(bind, table)
        for name, type_ in cols:
            if name not in existing:
                op.add_column(table, sa.Column(name, type_, nullable=True))
    if "counterparty_bank_accounts" not in tables:
        guid = sa.dialects.postgresql.UUID(as_uuid=True) \
            if bind.dialect.name == "postgresql" else sa.CHAR(36)
        op.create_table(
            "counterparty_bank_accounts",
            sa.Column("id", guid, primary_key=True),
            sa.Column("counterparty_id", guid,
                      sa.ForeignKey("counterparties.id"), nullable=False),
            sa.Column("bank_name", sa.String(100)),
            sa.Column("account_number", sa.String(50), nullable=False),
            sa.Column("holder_name", sa.String(255)),
            sa.Column("is_default", sa.Boolean(), server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    # One payment per approved submission (approve idempotency at DB level).
    if "payments" in tables:
        indexes = {i["name"] for i in sa.inspect(bind).get_indexes("payments")}
        if "uq_payments_submission_id" not in indexes:
            op.create_index("uq_payments_submission_id", "payments",
                            ["submission_id"], unique=True)


def downgrade():
    bind = op.get_bind()
    tables = _tables(bind)
    if "payments" in tables:
        indexes = {i["name"] for i in sa.inspect(bind).get_indexes("payments")}
        if "uq_payments_submission_id" in indexes:
            op.drop_index("uq_payments_submission_id", table_name="payments")
    if "counterparty_bank_accounts" in tables:
        op.drop_table("counterparty_bank_accounts")
    for table, cols in COLUMNS.items():
        if table not in tables:
            continue
        existing = _columns(bind, table)
        with op.batch_alter_table(table) as batch:
            for name, _ in cols:
                if name in existing:
                    batch.drop_column(name)
