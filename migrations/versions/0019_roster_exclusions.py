from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE attendance_roster_exclusions (
        group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
        student_id INTEGER NOT NULL,
        PRIMARY KEY (group_id, student_id)
    )""")


def downgrade():
    op.drop_table("attendance_roster_exclusions")
