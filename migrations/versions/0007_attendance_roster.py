from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE attendance_roster(
        id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id),
        name TEXT NOT NULL, name_key TEXT NOT NULL, UNIQUE(group_id, name_key))""")
    op.execute("""DELETE FROM attendance WHERE id IN (
        SELECT id FROM (SELECT id, row_number() OVER (
            PARTITION BY group_id,student_id,year,month,day ORDER BY updated_at DESC,id DESC
        ) AS position FROM attendance) WHERE position > 1)""")
    op.create_index("attendance_day", "attendance", ["group_id", "student_id", "year", "month", "day"], unique=True)


def downgrade():
    op.drop_index("attendance_day", table_name="attendance")
    op.drop_table("attendance_roster")
