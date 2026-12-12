from alembic import op
from sqlalchemy import Column, Integer, Text


revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("chats", Column("format", Text(), nullable=False, server_default="image"))
    op.add_column("chats", Column("delete_confirm_sec", Integer(), nullable=False, server_default="15"))
    op.add_column("chats", Column("delete_error_sec", Integer(), nullable=False, server_default="60"))
    op.add_column("chats", Column("delete_menu_sec", Integer(), nullable=False, server_default="300"))
    op.add_column("chats", Column("delete_reply_sec", Integer(), nullable=False, server_default="300"))
    op.add_column("chats", Column("disabled_categories", Text(), nullable=False, server_default="{}"))
    op.add_column("chats", Column("pinned_message_id", Integer(), nullable=True))
    op.add_column("chats", Column("last_render_hash", Text(), nullable=True))
    op.create_table(
        "chat_delete_queue",
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("chat_id", Integer(), nullable=False),
        Column("message_id", Integer(), nullable=False),
        Column("due", Integer(), nullable=False),
        Column("kind", Text(), nullable=False, server_default="temp"),
    )
    op.create_index("chat_delete_queue_due", "chat_delete_queue", ["due"])


def downgrade():
    op.drop_index("chat_delete_queue_due", table_name="chat_delete_queue")
    op.drop_table("chat_delete_queue")
    for column in (
        "last_render_hash", "pinned_message_id", "disabled_categories", "delete_reply_sec",
        "delete_menu_sec", "delete_error_sec", "delete_confirm_sec", "format",
    ):
        op.drop_column("chats", column)
