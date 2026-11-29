from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from wheat_app.core.db_errors import get_constraint_name
from wheat_app.core.exceptions import EntityNotFound
from wheat_app.features.auth.auth_orm import RefreshTokenORM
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
            constraint = get_constraint_name(exc)
            if constraint == "refresh_tokens_user_id_fkey":
                raise EntityNotFound(entity="User", entity_id=user_id)
            raise

    async def get_by_hash(self, token_hash: str) -> RefreshToken | None:
        stmt = select(RefreshTokenORM).where(RefreshTokenORM.token_hash == token_hash)
        result = await self.session.execute(stmt)
        token = result.scalar_one_or_none()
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
        rows = (await self.session.execute(stmt)).all()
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
        rows = (await self.session.execute(stmt)).all()
        return len(rows)
