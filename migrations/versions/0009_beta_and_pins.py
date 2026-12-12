from alembic import op
from sqlalchemy import Column, Integer


revision = "0009"
down_revision = "0008"


def upgrade():
    op.add_column("chats", Column("previous_schedule_message_id", Integer()))
    op.add_column("chats", Column("schedule_needs_pin", Integer(), nullable=False, server_default="0"))
    op.execute("UPDATE chats SET schedule_needs_pin=1 WHERE active=1 AND pinned_message_id IS NOT NULL")
    op.execute("CREATE TABLE bot_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")


def downgrade():
    op.drop_table("bot_settings")
    op.drop_column("chats", "schedule_needs_pin")
    op.drop_column("chats", "previous_schedule_message_id")
