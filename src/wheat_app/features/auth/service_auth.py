"""Auth 用例编排：注册、登录、本人资料、令牌刷新。

负责"先做什么再做什么"；令牌机制在 ``TokenService``，登录方式的增删在
``IdentityService``，管理员操在 ``AdminService``。本类不认识它们，只在需要时
拿一个令牌服务；身份绑定/解绑由路由直接调 ``IdentityService``，避免本文件长成
上帝对象。
"""

import secrets
from datetime import UTC, datetime
from uuid import UUID

import structlog
from jwt.exceptions import InvalidTokenError

from wheat_app.core.exceptions import (
    AuthenticationError,
    ConflictError,
    InvalidCredentials,
)
from wheat_app.core.security import (
    DUMMY_HASH,
    hash_password_async,
    verify_password_async,
)
from wheat_app.features.auth.exceptions import (
    IdentifierAlreadyRegistered,
    RefreshTokenInvalid,
    UserDisabled,
    UserNotFound,
)
from wheat_app.features.auth.models import (
    AuthIdentity,
    AuthProvider,
    AuthSession,
    TokenPair,
    User,
    UserStatus,
)
from wheat_app.features.auth.repository_auth import AuthRepository
from wheat_app.features.auth.service_token import TokenService
from wheat_app.features.auth.tokens import TokenType, decode_token
from wheat_app.shared.pii import mask_identifier

logger = structlog.get_logger(__name__)


class AuthService:
    _DEFAULT_NICKNAME_PREFIX = "麦田用户"

    def __init__(
        self,
        auth_repo: AuthRepository,
        token_service: TokenService,
    ) -> None:
        self.auth_repo = auth_repo
        self.token_service = token_service

    # ---------------------------------------------------------------- 内部

    def _generate_default_nickname(self) -> str:
        return f"{self._DEFAULT_NICKNAME_PREFIX}_{secrets.token_hex(3)}"

    def _log_login_failure(self, reason: str, **extra: object) -> None:
        """登录失败统一出口：``reason`` 用固定枚举，便于按原因聚合。"""
        logger.warning("login_failed", reason=reason, **extra)

    @staticmethod
    def _user_id_from_payload(payload: dict) -> UUID:
        """从 token payload 取 ``sub``；缺失/格式错一律 401。"""
        sub = payload.get("sub")
        if sub is None:
            logger.warning("auth_failed", reason="missing_sub")
            raise AuthenticationError()
        try:
            return UUID(sub)
        except ValueError as exc:
            logger.warning("auth_failed", reason="invalid_sub_format")
            raise AuthenticationError() from exc

    async def _create_account(
        self,
        *,
        provider: AuthProvider,
        identifier: str,
        nickname: str,
        secret_hash: str | None = None,
        is_verified: bool = False,
    ) -> User:
        try:
            user = await self.auth_repo.create_user_with_identity(
                provider=provider,
                identifier=identifier,
                nickname=nickname,
                secret_hash=secret_hash,
                is_verified=is_verified,
            )
            return user
        except ConflictError as exc:
            logger.warning(
                "register_conflict",
                provider=provider.value,
                identifier=mask_identifier(identifier),
            )
            raise IdentifierAlreadyRegistered() from exc

    async def _load_user(self, user_id: UUID) -> User:
        user = await self.auth_repo.get_user_by_id(user_id)
        if user is None:
            raise UserNotFound()
        return user

    # ---------------------------------------------------------------- 注册

    async def register_with_password(
        self, *, account: str, password: str, nickname: str | None = None
    ) -> AuthSession:
        """密码注册并直接登录（返回会话，省掉一次登录往返）。"""
        logger.info(
            "register_attempt", provider="password", identifier=mask_identifier(account)
        )
        user = await self._create_account(
            provider=AuthProvider.PASSWORD,
            identifier=account,
            nickname=nickname or self._generate_default_nickname(),
            secret_hash=await hash_password_async(password),
            is_verified=True,  # 密码注册视为已验证
        )
        logger.info("register_success", user_id=str(user.id), provider="password")
        return await self.issue_session(user)

    # ---------------------------------------------------------------- 登录

    async def login_with_password(self, *, account: str, password: str) -> AuthSession:
        logger.info(
            "login_attempt", provider="password", identifier=mask_identifier(account)
        )
        identity = await self.auth_repo.get_identity(AuthProvider.PASSWORD, account)

        # 账号不存在时也做一次哈希比对，避免响应时间差被用来枚举账号。
        if identity is None or not identity.secret_hash:
            await verify_password_async(password, DUMMY_HASH)
            self._log_login_failure("invalid_credentials")
            raise InvalidCredentials()

        if not await verify_password_async(password, identity.secret_hash):
            self._log_login_failure("invalid_credentials")
            raise InvalidCredentials()

        user = await self._complete_login(identity)
        return await self.issue_session(user)

    async def _complete_login(self, identity: AuthIdentity) -> User:
        """登录校验通过后：加载用户、检查状态、更新审计字段。"""
        user = await self.auth_repo.get_user_by_id(identity.user_id)
        if user is None:
            self._log_login_failure("user_missing", identity_id=str(identity.id))
            raise InvalidCredentials()
        if user.status is not UserStatus.ACTIVE:
            self._log_login_failure("inactive_user", user_id=str(user.id))
            raise InvalidCredentials()

        now = datetime.now(UTC)
        identity.last_used_at = now
        await self.auth_repo.update_identity(identity)
        user.last_login_at = now
        await self.auth_repo.update_user(user)

        logger.info(
            "login_success", user_id=str(user.id), provider=identity.provider.value
        )
        return user

    async def issue_session(self, user: User) -> AuthSession:
        """为已认证用户签发一对 token。"""
        tokens = await self.token_service.issue(user.id)
        return AuthSession(
            user=user,
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
        )

    # ---------------------------------------------------------------- 查询

    async def get_user(self, user_id: UUID) -> User:
        """按 id 查用户；不存在抛 ``UserNotFound``（404）。"""
        return await self._load_user(user_id)

    async def require_active_user(self, user_id: UUID) -> User:
        """认证用：用户必须存在且 ACTIVE，否则 401。"""
        user = await self._load_user(user_id)
        if user.status is not UserStatus.ACTIVE:
            raise UserDisabled()
        return user

    async def user_from_token_payload(self, payload: dict) -> User:
        """把已解码的 token payload 还原成可用用户；任何失败一律 401。"""
        user_id = self._user_id_from_payload(payload)
        try:
            return await self.require_active_user(user_id)
        except UserNotFound as exc:
            raise AuthenticationError() from exc

    # ---------------------------------------------------------------- 更新

    async def update_user_profile(
        self,
        *,
        user: User,
        nickname: str | None,
        bio: str | None,
        avatar_url: str | None,
    ) -> User:
        """更新本人资料；只允许改 nickname / bio / avatar_url。"""
        if nickname is not None:
            user.nickname = nickname
        if bio is not None:
            user.bio = bio
        if avatar_url is not None:
            user.avatar_url = avatar_url

        updated = await self.auth_repo.update_user(user)
        # 写成功才记：日志必须反映"已经发生的事"，不能记在执行之前。
        logger.info("update_user_profile_success", user_id=str(user.id))
        return updated

    # ---------------------------------------------------------------- Token

    async def refresh_session(self, token: str) -> TokenPair:
        """校验 refresh token 并轮换出新的一对。

        契约：**每次刷新都会作废旧 refresh token**（一次性），客户端必须用
        响应里的新 token 覆盖旧值；旧 token 再用一次即被判为重放。

        对外统一用 ``RefreshTokenInvalid``（401）表示"要重新登录"，不区分原因；
        具体原因（签名错 / 库里没有 / 过期 / 已撤销 / 用户不可用）只写日志。
        重放是唯一例外：``RefreshTokenReused`` 另给一个码，便于前端/告警区分。
        """
        try:
            payload = decode_token(token, expected_type=TokenType.REFRESH)
        except InvalidTokenError as exc:
            logger.warning("refresh_failed", reason="invalid_token")
            raise RefreshTokenInvalid() from exc

        try:
            user = await self.user_from_token_payload(payload)
        except AuthenticationError as exc:  # 含 UserDisabled、用户已被删
            logger.warning("refresh_failed", reason="user_unavailable")
            raise RefreshTokenInvalid() from exc

        return await self.token_service.rotate(token, user.id)
