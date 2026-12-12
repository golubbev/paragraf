from alembic import op
from sqlalchemy import Column, Integer, Text

revision = "0015"
down_revision = "0014"


def upgrade():
    op.add_column("users", Column("username", Text()))
    op.add_column("groups", Column("roster_mode", Text(), nullable=False, server_default="name"))
    op.add_column("attendance_roster", Column("username", Text()))
    op.add_column("attendance_roster", Column("telegram_id", Integer()))
    op.execute("CREATE UNIQUE INDEX roster_username ON attendance_roster(group_id, username)")
    op.execute("CREATE UNIQUE INDEX roster_telegram_id ON attendance_roster(group_id, telegram_id)")
    op.execute("CREATE TABLE user_bans (user_id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL)")
    op.execute("""CREATE TABLE grade_records (
        id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        subject TEXT NOT NULL, subject_key TEXT NOT NULL, grade TEXT NOT NULL, published_at INTEGER NOT NULL,
        batch TEXT NOT NULL)""")
    op.execute("CREATE INDEX grade_recipient ON grade_records(user_id, group_id, subject_key, id)")
    op.execute("""CREATE TABLE grade_batches (
        id TEXT PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
        published_at INTEGER NOT NULL)""")


def downgrade():
    op.drop_table("grade_batches")
    op.drop_table("grade_records")
    op.drop_table("user_bans")
    op.drop_index("roster_telegram_id", table_name="attendance_roster")
    op.drop_index("roster_username", table_name="attendance_roster")
    op.drop_column("attendance_roster", "telegram_id")
    op.drop_column("attendance_roster", "username")
    op.drop_column("groups", "roster_mode")
    op.drop_column("users", "username")
