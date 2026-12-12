from alembic import op
from sqlalchemy import Column, Integer

revision = "0014"
down_revision = "0013"


def upgrade():
    op.add_column("invites", Column("revoked_at", Integer()))


def downgrade():
    op.drop_column("invites", "revoked_at")
