"""SQLAlchemy 版仓库（适配器）。

事务约定
--------
- 正常路径：只 ``add`` / ``flush``，**不提交**；由 ``core.dependencies.get_db``
  在请求结束时统一 commit / rollback。
- ``flush()`` 会把唯一约束/外键约束错误提前抛到本层，从而能被翻译成业务异常
  （否则会延迟到请求结束的 commit，客户端只能拿到 500）。
- 捕获 ``IntegrityError`` 后本层会 ``rollback()`` 再翻译成业务异常；
  这意味着该请求内的其它写也会被回滚——当前每个用例都是单步写，可接受。
  若将来出现"一个用例里先写 A、再写 B，B 失败但 A 要保留"的情况，
  正确做法是把 B 包进 ``async with self.session.begin_nested():``（存点），
  只回滚到存点，而不是整体 ``rollback()``。
- 非约束类的数据库故障（连接断开、超时）翻译成 ``InfrastructureError``（5xx）；
  它们**不该**变成 4xx，否则会把"我们的问题"报成"用户填错了"。读操作不单独
  兜底：异常一路抛到 ``get_db``，由全局 handler 记堆栈并返回 500。
"""

from typing import NoReturn
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from wheat_app.core.db_errors import get_constraint_name
from wheat_app.core.exceptions import ConflictError, EntityNotFound, InfrastructureError
from wheat_app.features.auth.auth_orm import (
    CONSTRAINT_IDENTITY_PROVIDER_UNIQUE,
    CONSTRAINT_IDENTITY_USER_FK,
    CONSTRAINT_IDENTITY_USER_PROVIDER_UNIQUE,
    CONSTRAINT_USER_EMAIL_UNIQUE,
    CONSTRAINT_USER_PHONE_UNIQUE,
    AuthIdentityORM,
    UserORM,
)
from wheat_app.features.auth.models import AuthIdentity, AuthProvider, User


class SQLAlchemyAuthRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ---------------------------------------------------------------- 创建

    async def create_user_with_identity(
        self,
        *,
        provider: AuthProvider,
        identifier: str,
        nickname: str,
        secret_hash: str | None = None,
        is_verified: bool = False,
    ) -> User:
        """创建用户及其首条身份，同一事务内完成。"""
        try:
            user_orm = UserORM(nickname=nickname)
            self.session.add(user_orm)
            await self.session.flush()

            identity_orm = AuthIdentityORM(
                user_id=user_orm.id,
                provider=provider,
                identifier=identifier,
                secret_hash=secret_hash,
                is_verified=is_verified,
            )
            self.session.add(identity_orm)
            await self.session.flush()
            await self.session.refresh(user_orm)  # 载入 created_at/updated_at
            return user_orm.to_domain()
        except IntegrityError as exc:
            await self._raise_for_integrity(
                exc, provider=provider, identifier=identifier
            )
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

    async def add_identity(
        self,
        *,
        user_id: UUID,
        provider: AuthProvider,
        identifier: str,
        secret_hash: str | None = None,
        is_verified: bool = False,
    ) -> AuthIdentity:
        """给已有用户绑定一条新身份。"""
        try:
            identity_orm = AuthIdentityORM(
                user_id=user_id,
                provider=provider,
                identifier=identifier,
                secret_hash=secret_hash,
                is_verified=is_verified,
            )
            self.session.add(identity_orm)
            await self.session.flush()
            await self.session.refresh(identity_orm)
            return identity_orm.to_domain()
        except IntegrityError as exc:
            await self._raise_for_integrity(
                exc, provider=provider, identifier=identifier, user_id=user_id
            )
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

    # ---------------------------------------------------------------- 查询

    async def get_user_by_id(self, user_id: UUID) -> User | None:
        try:
            user = await self.session.get(UserORM, user_id)
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return user.to_domain() if user is not None else None

    async def get_identity(
        self,
        provider: AuthProvider,
        identifier: str,
    ) -> AuthIdentity | None:
        stmt = select(AuthIdentityORM).where(
            AuthIdentityORM.provider == provider,
            AuthIdentityORM.identifier == identifier,
        )
        try:
            identity = (await self.session.execute(stmt)).scalar_one_or_none()
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return identity.to_domain() if identity is not None else None

    async def get_identities_by_user_id(self, user_id: UUID) -> list[AuthIdentity]:
        stmt = select(AuthIdentityORM).where(AuthIdentityORM.user_id == user_id)
        try:
            result = await self.session.execute(stmt)
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return [row.to_domain() for row in result.scalars().all()]

    # ---------------------------------------------------------------- 更新

    async def update_user(self, user: User) -> User:
        """整行覆盖用户。"""
        user_orm = await self.session.get(
            UserORM, user.id, with_for_update=True, populate_existing=True
        )
        if user_orm is None:
            raise EntityNotFound("User", user.id)

        try:
            user_orm.nickname = user.nickname
            user_orm.avatar_url = user.avatar_url
            user_orm.bio = user.bio
            user_orm.email = user.email
            user_orm.phone = user.phone
            user_orm.status = user.status
            user_orm.role = user.role
            user_orm.last_login_at = user.last_login_at
            await self.session.flush()
            await self.session.refresh(user_orm)
            return user_orm.to_domain()
        except IntegrityError as exc:
            await self._raise_for_integrity(exc, email=user.email, phone=user.phone)
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

    async def update_identity(self, identity: AuthIdentity) -> AuthIdentity:
        """整行覆盖登录身份。"""
        identity_orm = await self.session.get(
            AuthIdentityORM,
            identity.id,
            with_for_update=True,
            populate_existing=True,
        )
        if identity_orm is None:
            raise EntityNotFound("AuthIdentity", identity.id)

        try:
            identity_orm.provider = identity.provider
            identity_orm.identifier = identity.identifier
            identity_orm.secret_hash = identity.secret_hash
            identity_orm.is_verified = identity.is_verified
            identity_orm.last_used_at = identity.last_used_at
            await self.session.flush()
            await self.session.refresh(identity_orm)
            return identity_orm.to_domain()
        except IntegrityError as exc:
            await self._raise_for_integrity(
                exc,
                provider=identity.provider,
                identifier=identity.identifier,
                user_id=identity.user_id,
            )
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

    # ---------------------------------------------------------------- 删除

    async def delete_identity(self, identity: AuthIdentity) -> None:
        stmt = delete(AuthIdentityORM).where(AuthIdentityORM.id == identity.id)
        try:
            await self.session.execute(stmt)
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

    # ---------------------------------------------------------------- 内部

    async def _raise_for_integrity(
        self,
        exc: IntegrityError,
        *,
        provider: AuthProvider | None = None,
        identifier: str | None = None,
        user_id: UUID | None = None,
        email: str | None = None,
        phone: str | None = None,
    ) -> NoReturn:
        """把 IntegrityError 按约束名翻译成业务异常。

        集中一处的好处：加约束时只改这里，不用在五个 ``except`` 里各抄一遍；
        调用方传进来的 ``provider``/``identifier`` 等只用于拼错误信息。
        """
        await self.session.rollback()
        constraint = get_constraint_name(exc)

        if constraint == CONSTRAINT_IDENTITY_USER_FK and user_id is not None:
            raise EntityNotFound(entity="User", entity_id=user_id) from exc

        identity_constraints = (
            CONSTRAINT_IDENTITY_PROVIDER_UNIQUE,
            CONSTRAINT_IDENTITY_USER_PROVIDER_UNIQUE,
        )
        if constraint in identity_constraints:
            label = (
                f"{provider.value}:{identifier}"
                if provider is not None and identifier is not None
                else "unknown"
            )
            raise ConflictError(entity="AuthIdentity", identifier=label) from exc

        if constraint in CONSTRAINT_USER_EMAIL_UNIQUE:
            raise ConflictError(entity="User", identifier=f"email={email}") from exc

        if constraint in CONSTRAINT_USER_PHONE_UNIQUE:
            raise ConflictError(entity="User", identifier=f"phone={phone}") from exc

        raise exc
