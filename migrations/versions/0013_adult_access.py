from alembic import op
from sqlalchemy import Column, Integer

revision = "0013"
down_revision = "0012"


def upgrade():
    op.add_column("users", Column("adult_confirmed_at", Integer()))
    op.create_index("invites_used_by", "invites", ["used_by"])


def downgrade():
    op.drop_index("invites_used_by", table_name="invites")
    op.drop_column("users", "adult_confirmed_at")
