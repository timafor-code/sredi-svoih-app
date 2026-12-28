from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings

settings = get_settings()
_application_engine = create_async_engine(settings.db_dsn, pool_pre_ping=True)
AsyncSessionLocal = async_sessionmaker(_application_engine, expire_on_commit=False)

# The shared rate limiter commits its counters in its own transaction while a
# business transaction may already hold a connection of the application pool.
# A dedicated and deliberately bounded pool keeps the limiter independent of
# the application pool: the limiter never waits for a business connection,
# the application pool never waits for the limiter, and an exhausted limiter
# pool fails closed instead of starving the request path.
rate_limit_engine = create_async_engine(
    settings.db_dsn,
    pool_size=5,
    max_overflow=10,
    pool_timeout=5,
    pool_pre_ping=True,
)
RateLimitSessionLocal = async_sessionmaker(rate_limit_engine, expire_on_commit=False)


class EngineGroup:
    """The application engine together with the rate-limit engine.

    Both engines keep pooled connections of the running event loop. The
    application disposes the engine after every test and at shutdown, so
    both engines are disposed together and the rate-limit pool never keeps
    a connection of a closed event loop.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        rate_limit_engine: AsyncEngine,
    ) -> None:
        self._engine = engine
        self._rate_limit_engine = rate_limit_engine

    def __getattr__(self, name: str) -> Any:
        return getattr(self._engine, name)

    async def dispose(self, close: bool = True) -> None:
        await self._engine.dispose(close)
        await self._rate_limit_engine.dispose(close)


engine = EngineGroup(_application_engine, rate_limit_engine)


async def get_db_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        yield session
