from alembic import op
from sqlalchemy import Column, Integer, Text, ForeignKey


revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(Column("role", Text(), nullable=False, server_default="student"))
    with op.batch_alter_table("groups") as batch_op:
        batch_op.add_column(Column("elder_id", Integer(), nullable=True))
        batch_op.add_column(Column("elder_name", Text(), nullable=True))
        batch_op.add_column(Column("curator_name", Text(), nullable=True))
    op.create_index("users_role", "users", ["role"])
    op.create_index("groups_elder", "groups", ["elder_id"])


def downgrade():
    op.drop_index("groups_elder", table_name="groups")
    op.drop_index("users_role", table_name="users")
    with op.batch_alter_table("groups") as batch_op:
        batch_op.drop_column("curator_name")
        batch_op.drop_column("elder_name")
        batch_op.drop_column("elder_id")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("role")
