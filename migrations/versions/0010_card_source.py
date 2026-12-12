from alembic import op
from sqlalchemy import Column, Text

revision = "0010"
down_revision = "0009"


def upgrade():
    op.add_column("cards", Column("source", Text()))


def downgrade():
    op.drop_column("cards", "source")
