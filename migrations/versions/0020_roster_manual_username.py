from alembic import op
from sqlalchemy import Column, Integer


revision = "0020"
down_revision = "0019"


def upgrade():
    op.add_column("attendance_roster", Column("username_manual", Integer(), nullable=False, server_default="0"))


def downgrade():
    op.drop_column("attendance_roster", "username_manual")
