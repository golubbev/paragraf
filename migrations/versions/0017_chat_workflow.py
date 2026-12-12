from alembic import op
from sqlalchemy import Column, Integer

revision = "0017"
down_revision = "0016"


def upgrade():
    op.add_column("chats", Column("bot_admin", Integer))
    op.add_column("chats", Column("admin_wait_since", Integer))
    op.add_column("chats", Column("admin_reminded", Integer, nullable=False, server_default="0"))
    op.add_column("chats", Column("auto_repin", Integer, nullable=False, server_default="1"))
    op.add_column("chats", Column("repin_due", Integer))
    op.add_column("chats", Column("last_repin", Integer, nullable=False, server_default="0"))
    op.execute("""CREATE TABLE chat_usernames (
        chat_id INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL,
        username TEXT NOT NULL,
        PRIMARY KEY(chat_id,user_id)
    )""")


def downgrade():
    op.drop_table("chat_usernames")
    for column in ("last_repin", "repin_due", "auto_repin", "admin_reminded", "admin_wait_since", "bot_admin"):
        op.drop_column("chats", column)
