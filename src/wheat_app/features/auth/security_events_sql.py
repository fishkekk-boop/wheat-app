from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from wheat_app.features.auth.models import RevokedReason
from wheat_app.features.auth.repository_refresh_sql import (
    SQLAlchemyRefreshTokenRepository,
)


class PostgresSecurityEventStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def record_reuse(self, family_id: UUID, *, user_id: UUID) -> None:
        async with self._session_factory() as session:
            await SQLAlchemyRefreshTokenRepository(session).revoke_family(
                family_id=family_id,
                reason=RevokedReason.REUSE_DETECTED,
                now=datetime.now(UTC),
            )
            await session.commit()
