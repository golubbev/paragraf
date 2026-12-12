import asyncio
from pathlib import Path

import pytest

from app.core.db import DB, migrate
from app.core.settings import Settings


@pytest.fixture
async def database(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    await asyncio.to_thread(migrate, settings)
    db = DB(settings)
    try:
        yield db, settings
    finally:
        await db.close()
