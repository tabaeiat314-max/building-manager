"""users.is_platform_admin (deployment-wide operator flag).

Revision 0011 chains after 0010 (parallel migration); guarded so a
fresh DB built from current metadata (0001) is a no-op.
"""
from alembic import op
import sqlalchemy as sa

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("users")}
    if "is_platform_admin" not in cols:
        op.add_column("users", sa.Column(
            "is_platform_admin", sa.Boolean(), nullable=False,
            server_default=sa.false()))


def downgrade():
    # Data-preserving style of earlier migrations: leave the column.
    pass
