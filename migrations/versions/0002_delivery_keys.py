from alembic import op
from sqlalchemy import Column, Text

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("homework", Column("draft_key", Text(), nullable=True))
    op.create_index("homework_draft_key", "homework", ["user_id", "draft_key"], unique=True)
    op.add_column("quiz_attempts", Column("run_key", Text(), nullable=True))
    op.create_index("quiz_attempt_run", "quiz_attempts", ["user_id", "run_key"], unique=True)
    op.create_index("audit_kind_stamp", "audit_events", ["kind", "stamp"])


def downgrade():
    op.drop_index("audit_kind_stamp", table_name="audit_events")
    op.drop_index("quiz_attempt_run", table_name="quiz_attempts")
    op.drop_column("quiz_attempts", "run_key")
    op.drop_index("homework_draft_key", table_name="homework")
    op.drop_column("homework", "draft_key")
