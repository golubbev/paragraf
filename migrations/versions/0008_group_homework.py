from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    op.execute("""CREATE TABLE group_homework(
        id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id),
        subject TEXT NOT NULL, body TEXT NOT NULL, due INTEGER, kind TEXT NOT NULL, file_id TEXT,
        draft_key TEXT NOT NULL UNIQUE)""")
    op.execute("CREATE INDEX group_homework_group ON group_homework(group_id,due)")
    op.execute("""CREATE TABLE group_homework_status(
        homework_id INTEGER NOT NULL REFERENCES group_homework(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        status TEXT NOT NULL, PRIMARY KEY(homework_id,user_id))""")


def downgrade():
    op.drop_table("group_homework_status")
    op.drop_table("group_homework")
