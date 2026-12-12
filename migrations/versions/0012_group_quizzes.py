from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    op.execute("ALTER TABLE quizzes ADD COLUMN group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE")
    op.create_index("quizzes_group", "quizzes", ["group_id", "id"])


def downgrade():
    op.drop_index("quizzes_group", table_name="quizzes")
    op.drop_column("quizzes", "group_id")
