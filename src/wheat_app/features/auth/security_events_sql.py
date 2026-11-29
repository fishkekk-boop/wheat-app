"""安全事件的 Postgres 实现：判出令牌重放后撤销整个家族。

为什么必须另开一条 session（改动前务必读完）
-------------------------------------------
``TokenService.rotate`` 判出重放后会 ``raise RefreshTokenReused``，而
``core.dependencies.get_db`` 对异常一律 ``rollback()``——撤销写在同一事务里
会被一起丢掉，"重放检测"就退化成只写了一条日志（历史 P0）。因此这里用
``async_sessionmaker`` 再借一条连接、自己 ``commit()``，与业务事务解耦。

代价与约束：
- 多占一个连接（``pool_size=10, max_overflow=20`` 足够）。
- 撤销语句是单条 ``UPDATE ... WHERE family_id = :id AND revoked_at IS NULL``，
  与 ``consume`` 的那条 UPDATE 不冲突：输家匹配 0 行不加行锁，不会互等。
- **不要**把这里的 session 换成外面传进来的业务 session。
"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.stdlib import get_logger

from wheat_app.features.auth.models import RevokedReason
from wheat_app.features.auth.repository_refresh_sql import (
    SQLAlchemyRefreshTokenRepository,
)

logger = get_logger(__name__)


class PostgresSecurityEventStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def revoke_family_after_reuse(
        self, family_id: UUID, *, user_id: UUID
    ) -> None:
        async with self._session_factory() as session:
            revoked = await SQLAlchemyRefreshTokenRepository(session).revoke_family(
                family_id=family_id,
                reason=RevokedReason.REUSE_DETECTED,
                now=datetime.now(UTC),
            )
            await session.commit()
        # 独立事务已提交，这里再记日志：撤销是我们唯一的事后证据，
        # 日志里必须带上 family/user 与影响行数，便于排查"为什么用户被踢下线"。
        logger.warning(
            "refresh_family_revoked",
            family_id=str(family_id),
            user_id=str(user_id),
            revoked_count=revoked,
        )
