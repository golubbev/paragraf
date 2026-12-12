from alembic import op


revision = "0018"
down_revision = "0017"


def upgrade():
    op.execute("""UPDATE users SET settings=json_set(settings, '$.day_view',
        (SELECT json_extract(payload, '$.day_view') FROM ui_state WHERE user_id=users.id))
        WHERE json_extract(settings, '$.day_view') IS NULL AND id IN (
            SELECT user_id FROM ui_state WHERE json_extract(payload, '$.day_view') IN ('text','card')
        )""")


def downgrade():
    pass
