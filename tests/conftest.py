from collections.abc import AsyncGenerator
import os
import subprocess
import sys

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import appointment_booking.models  # noqa: F401
from appointment_booking.config import settings
from appointment_booking.database import Base, get_session
from main import app

TEST_DB_NAME = "appointment_booking_test"

_base_url = make_url(settings.database_url)
ADMIN_DATABASE_URL = _base_url.set(database="postgres").render_as_string(
    hide_password=False
)
TEST_DATABASE_URL = _base_url.set(database=TEST_DB_NAME).render_as_string(
    hide_password=False
)

test_engine = create_async_engine(TEST_DATABASE_URL, echo=False)
test_session_maker = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(scope="session", autouse=True)
async def setup_test_database() -> AsyncGenerator[None, None]:
    admin_engine = create_async_engine(
        ADMIN_DATABASE_URL,
        isolation_level="AUTOCOMMIT",
    )
    try:
        async with admin_engine.connect() as conn:
            result = await conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :db_name"),
                {"db_name": TEST_DB_NAME},
            )
            if result.scalar() is None:
                await conn.execute(text(f'CREATE DATABASE "{TEST_DB_NAME}"'))
    finally:
        await admin_engine.dispose()

    async with test_engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))

    alembic_env = {**os.environ, "DB_NAME": TEST_DB_NAME}
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env=alembic_env,
        check=True,
    )

    yield

    subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "base"],
        env=alembic_env,
        check=True,
    )
    await test_engine.dispose()


@pytest.fixture(autouse=True)
async def clean_tables(setup_test_database: None) -> AsyncGenerator[None, None]:
    yield
    table_names = ", ".join(
        f'"{table.name}"' for table in reversed(Base.metadata.sorted_tables)
    )
    if table_names:
        async with test_engine.begin() as conn:
            await conn.execute(
                text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE")
            )


@pytest.fixture
async def db_session(clean_tables: None) -> AsyncGenerator[AsyncSession, None]:
    async with test_session_maker() as session:
        yield session


@pytest.fixture
async def client(clean_tables: None) -> AsyncGenerator[AsyncClient, None]:
    async def override_get_session() -> AsyncGenerator[AsyncSession, None]:
        async with test_session_maker() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()
