from alembic import op
from sqlalchemy import Column, Integer, Text

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chats",
        Column("chat_id", Integer(), primary_key=True, autoincrement=False),
        Column("title", Text(), nullable=False, server_default=""),
        Column("group_id", Integer(), nullable=True),
        Column("settings", Text(), nullable=False, server_default="{}"),
        Column("added_at", Integer(), nullable=False, server_default="0"),
        Column("active", Integer(), nullable=False, server_default="1"),
    )
    op.create_index("chats_group", "chats", ["group_id", "active"])
    op.create_table(
        "chat_outbox",
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("chat_id", Integer(), nullable=False),
        Column("due", Integer(), nullable=False),
        Column("expires", Integer(), nullable=False),
        Column("key", Text(), nullable=False, unique=True),
        Column("payload", Text(), nullable=False),
        Column("status", Text(), nullable=False, server_default="pending"),
    )
    op.create_index("chat_outbox_due", "chat_outbox", ["status", "due"])
    op.create_index("outbox_user", "outbox", ["user_id", "status"])


def downgrade():
    op.drop_index("outbox_user", table_name="outbox")
    op.drop_index("chat_outbox_due", table_name="chat_outbox")
    op.drop_table("chat_outbox")
    op.drop_index("chats_group", table_name="chats")
    op.drop_table("chats")
