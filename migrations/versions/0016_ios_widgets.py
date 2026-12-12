from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.execute("""CREATE TABLE ios_widget_devices (
        user_id INTEGER PRIMARY KEY,
        group_id INTEGER NOT NULL,
        device_id TEXT NOT NULL UNIQUE,
        created_at INTEGER NOT NULL
    )""")
    op.execute("CREATE INDEX ios_widget_group ON ios_widget_devices(group_id)")


def downgrade():
    op.drop_table("ios_widget_devices")
