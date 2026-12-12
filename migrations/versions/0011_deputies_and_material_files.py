from alembic import op
from sqlalchemy import Column, Text

revision = "0011"
down_revision = "0010"


def upgrade():
    op.add_column("materials", Column("file_id", Text()))
    op.execute("""CREATE TABLE elder_deputies (
        group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        appointed_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        PRIMARY KEY(group_id,user_id))""")
    op.execute("""CREATE TRIGGER elder_deputies_limit BEFORE INSERT ON elder_deputies
        WHEN (SELECT count(*) FROM elder_deputies WHERE group_id=NEW.group_id) >= 2
        BEGIN SELECT RAISE(ABORT, 'elder deputy limit'); END""")


def downgrade():
    op.drop_table("elder_deputies")
    op.drop_column("materials", "file_id")
