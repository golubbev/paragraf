from alembic import op


revision = "0021"
down_revision = "0020"


def upgrade():
    op.execute("""CREATE TABLE widget_devices (
        user_id INTEGER NOT NULL,
        platform TEXT NOT NULL CHECK(platform IN ('ios', 'android')),
        group_id INTEGER NOT NULL,
        device_id TEXT NOT NULL UNIQUE,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, platform)
    )""")
    op.execute("""
        INSERT INTO widget_devices (user_id, platform, group_id, device_id, created_at)
        SELECT user_id, 'ios', group_id, device_id, created_at FROM ios_widget_devices
    """)
    op.execute("CREATE INDEX widget_devices_group ON widget_devices(group_id)")
    op.drop_table("ios_widget_devices")


def downgrade():
    # The older bot cannot revoke Android keys. Disconnect those devices first.
    if op.get_bind().exec_driver_sql("SELECT 1 FROM widget_devices WHERE platform = 'android' LIMIT 1").first():
        raise RuntimeError("Disconnect Android widget devices before downgrading")
    op.execute("""CREATE TABLE ios_widget_devices (
        user_id INTEGER PRIMARY KEY,
        group_id INTEGER NOT NULL,
        device_id TEXT NOT NULL UNIQUE,
        created_at INTEGER NOT NULL
    )""")
    op.execute("""
        INSERT INTO ios_widget_devices (user_id, group_id, device_id, created_at)
        SELECT user_id, group_id, device_id, created_at FROM widget_devices WHERE platform = 'ios'
    """)
    op.execute("CREATE INDEX ios_widget_group ON ios_widget_devices(group_id)")
    op.drop_table("widget_devices")
