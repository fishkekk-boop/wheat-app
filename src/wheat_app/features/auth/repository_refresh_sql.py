"""刷新令牌仓库的 SQLAlchemy 实现。

事务约定
--------
与 ``repository_auth_sql.py`` 相同：只 ``add`` / ``flush`` / ``update``，**不提交**；
提交与回滚由 ``core.dependencies.get_db`` 在请求边界负责。

并发约定（改动前务必读完）
--------------------------
``consume`` 必须是**单条** ``UPDATE ... WHERE id = :id AND consumed_at IS NULL``：

- 判定与写入在同一条语句里完成，没有"先读后写"的空窗，天然免疫 TOCTOU；
  若改成先 ``get_by_hash`` 再判再写，两个并发请求会都读到 NULL，同一枚令牌
  被换出两条合法链，重放检测就失效了。
- ``rowcount``（这里用 ``.returning(id)`` 的返回行数）是"我是不是唯一赢家"的
  唯一依据，输家匹配 0 行。
- 输家的 ``UPDATE`` 匹配不到行，**Postgres 不会给它加行锁**，所以"判重放后
  另开事务撤销整族"（见 ``security_events_sql.py``）不会和自己互锁。
- ``expires_at`` / ``revoked_at`` 的检查**不要**并进这条 WHERE：同样是 401，
  "过期"要保留令牌不动、"重放"要撤销整族，两者语义相反，混在一起就分不清了。
  这类"读完不会被别人改"的条件放在 ``TokenService.rotate`` 里判断。
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from wheat_app.core.db_errors import get_constraint_name
from wheat_app.core.exceptions import EntityNotFound, InfrastructureError
from wheat_app.features.auth.auth_orm import (
    CONSTRAINT_REFRESH_USER_FK,
    RefreshTokenORM,
)
from wheat_app.features.auth.models import RefreshToken, RevokedReason


class SQLAlchemyRefreshTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(
        self,
        *,
        user_id: UUID,
        family_id: UUID,
        token_hash: str,
        generation: int,
        expires_at: datetime,
    ) -> RefreshToken:
        try:
            refresh_orm = RefreshTokenORM(
                user_id=user_id,
                family_id=family_id,
                generation=generation,
                expires_at=expires_at,
                token_hash=token_hash,
            )
            self.session.add(refresh_orm)
            await self.session.flush()
            return refresh_orm.to_domain()
        except IntegrityError as exc:
            await self.session.rollback()
            if get_constraint_name(exc) == CONSTRAINT_REFRESH_USER_FK:
                raise EntityNotFound(entity="User", entity_id=user_id) from exc
            raise
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

    async def get_by_hash(self, token_hash: str) -> RefreshToken | None:
        try:
            stmt = select(RefreshTokenORM).where(
                RefreshTokenORM.token_hash == token_hash
            )
            token = (await self.session.execute(stmt)).scalar_one_or_none()
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return token.to_domain() if token is not None else None

    async def consume(self, *, token_id: UUID, now: datetime) -> bool:
        stmt = (
            update(RefreshTokenORM)
            .where(
                RefreshTokenORM.id == token_id,
                RefreshTokenORM.consumed_at.is_(None),
                RefreshTokenORM.revoked_at.is_(None),
            )
            .values(consumed_at=now)
            .execution_options(synchronize_session=False)
            .returning(RefreshTokenORM.id)
        )
        try:
            rows = (await self.session.execute(stmt)).all()
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return len(rows) == 1

    async def revoke_family(
        self, family_id: UUID, *, reason: RevokedReason, now: datetime
    ) -> int:
        stmt = (
            update(RefreshTokenORM)
            .where(
                RefreshTokenORM.family_id == family_id,
                RefreshTokenORM.revoked_at.is_(None),
            )
            .values(revoked_at=now, revoked_reason=reason)
            .execution_options(synchronize_session=False)
            .returning(RefreshTokenORM.id)
        )
        try:
            rows = (await self.session.execute(stmt)).all()
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return len(rows)
