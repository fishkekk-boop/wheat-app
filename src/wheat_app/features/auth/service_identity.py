"""登录方式（身份）的增删查：绑定、解绑、列出本人的登录方式。"""

from uuid import UUID

import structlog

from wheat_app.core.security import verify_password_async
from wheat_app.features.auth.exceptions import (
    IdentifierAlreadyBound,
    IdentityNotFound,
    InvalidCurrentPassword,
    LastIdentityRequired,
    ProviderAlreadyBound,
)
from wheat_app.features.auth.models import AuthIdentity, AuthProvider, User
from wheat_app.features.auth.repository_auth import AuthRepository

logger = structlog.get_logger(__name__)


class IdentityService:
    """只操作 ``auth_identities``，不签发令牌、不碰资料字段。"""

    # 目前只有密码身份有登录入口；等邮箱/手机号登录实现后把对应 provider 加进来，
    # 否则解绑后用户可能只剩一个"绑了但登不了"的身份。
    _LOGIN_CAPABLE_PROVIDERS = frozenset({AuthProvider.PASSWORD})

    def __init__(self, auth_repo: AuthRepository) -> None:
        self.auth_repo = auth_repo

    # ---------------------------------------------------------------- 查询

    async def get_user_identities(self, user_id: UUID) -> list[AuthIdentity]:
        """列出某用户的全部登录方式（不含 secret_hash 的对外转换在 schema 层）。"""
        return await self.auth_repo.get_identities_by_user_id(user_id)

    @staticmethod
    def _find_identity(
        identities: list[AuthIdentity], provider: AuthProvider
    ) -> AuthIdentity | None:
        return next((i for i in identities if i.provider is provider), None)

    # ---------------------------------------------------------------- 绑定

    async def bind_identifier(
        self,
        *,
        user: User,
        provider: AuthProvider,
        identifier: str,
        secret_hash: str | None = None,
        is_verified: bool = False,
    ) -> AuthIdentity:
        """给当前用户绑定一条新登录方式。

        业务规则：
        - 该 (provider, identifier) 全局唯一（被别的账号占用则拒绝）
        - 同一用户同一 provider 只能有一条
        """
        if await self.auth_repo.get_identity(provider, identifier) is not None:
            logger.warning(
                "bind_identity_failed", user_id=str(user.id), reason="identifier_taken"
            )
            raise IdentifierAlreadyBound()

        identities = await self.auth_repo.get_identities_by_user_id(user.id)
        if self._find_identity(identities, provider) is not None:
            logger.warning(
                "bind_identity_failed", user_id=str(user.id), reason="provider_bound"
            )
            raise ProviderAlreadyBound()

        identity = await self.auth_repo.add_identity(
            user_id=user.id,
            provider=provider,
            identifier=identifier,
            secret_hash=secret_hash,
            is_verified=is_verified,
        )
        logger.info(
            "bind_identity_success", user_id=str(user.id), provider=provider.value
        )
        return identity

    # ---------------------------------------------------------------- 解绑

    async def unbind_identifier(
        self, *, user: User, provider: AuthProvider, current_password: str
    ) -> None:
        """解绑一条登录方式；需重新输入当前密码。"""
        identities = await self.auth_repo.get_identities_by_user_id(user.id)

        target = self._find_identity(identities, provider)
        if target is None:
            raise IdentityNotFound(provider)

        password_identity = self._find_identity(identities, AuthProvider.PASSWORD)
        # 没有密码身份（或哈希缺失）时不能拿空串去校验：pwdlib 会抛 UnknownHashError → 500。
        # 这里也不需要等时防御——调用方已通过 access token 认证，不存在账号枚举面。
        if password_identity is None or not password_identity.secret_hash:
            raise InvalidCurrentPassword()
        if not await verify_password_async(
            current_password, password_identity.secret_hash
        ):
            raise InvalidCurrentPassword()

        # 解绑后必须还剩至少一条「已验证、且当前有登录入口」的身份，否则用户会被锁死。
        remaining = [i for i in identities if i.id != target.id]
        still_usable = [
            i
            for i in remaining
            if i.is_verified and i.provider in self._LOGIN_CAPABLE_PROVIDERS
        ]
        if not still_usable:
            raise LastIdentityRequired()

        await self.auth_repo.delete_identity(target)
        logger.info(
            "unbind_identity_success", user_id=str(user.id), provider=provider.value
        )
