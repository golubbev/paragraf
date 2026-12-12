from alembic import op
from sqlalchemy import Column, Integer, Text, ForeignKey


revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "attendance",
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("group_id", Integer(), nullable=False),
        Column("student_id", Integer(), nullable=False),
        Column("day", Integer(), nullable=False),
        Column("month", Integer(), nullable=False),
        Column("year", Integer(), nullable=False),
        Column("pairs", Integer(), nullable=False, server_default="0"),
        Column("status", Text(), nullable=False, server_default="white"),
        Column("hours", Integer(), nullable=False, server_default="0"),
        Column("updated_at", Integer(), nullable=False, server_default="0"),
    )
    op.create_index("attendance_group_student", "attendance", ["group_id", "student_id"])


def downgrade():
    op.drop_index("attendance_group_student", table_name="attendance")
    op.drop_table("attendance")
