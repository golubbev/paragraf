from alembic import context
from sqlalchemy import create_engine, pool

from app.core.settings import Settings

config = context.config

if context.is_offline_mode():
    context.configure(url=Settings().sqlite_url(), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(config.attributes.get("database_url") or Settings().sqlite_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()
