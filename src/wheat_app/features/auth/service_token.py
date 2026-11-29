"""令牌机制：签发、轮换、重放检测。

只负责"令牌"这一件事，不认识注册/密码等用户流程——编排在上层的 ``AuthService``。
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import structlog

from wheat_app.config import get_settings
from wheat_app.features.auth.exceptions import RefreshTokenInvalid, RefreshTokenReused
from wheat_app.features.auth.models import RefreshToken, TokenPair
from wheat_app.features.auth.repository_refresh import RefreshTokenRepository
from wheat_app.features.auth.security_events import SecurityEventStore
from wheat_app.features.auth.tokens import (
    TokenType,
    create_access_token,
    encode_token,
    hash_token,
)

logger = structlog.get_logger(__name__)


class TokenService:
    def __init__(
        self, refresh_repo: RefreshTokenRepository, events: SecurityEventStore
    ) -> None:
        self.refresh_repo = refresh_repo
        self.events = events

    async def issue(self, user_id: UUID) -> TokenPair:
        """为已通过验证的用户签发一对令牌（refresh 落库，家族从这里开始）。"""
        refresh_token = await self._create_refresh(
            user_id=user_id, family_id=uuid4(), generation=0
        )
        return TokenPair(
            access_token=create_access_token(user_id).token,
            refresh_token=refresh_token,
        )

    async def rotate(self, refresh_token: str, user_id: UUID) -> TokenPair:
        """消费旧令牌并签发下一代；同一枚令牌被用第二次时撤销整族。

        失败分两类，处理相反，不能合并：
        - 令牌本身不可用（查不到/家族已撤销/已过期/不属于此人）→ 401，**不动**
          库里的令牌；
        - 令牌可用但已被消费 → 说明有人在重放，→ 401 并**撤销整族**。
        """
        now = datetime.now(UTC)
        old_refresh = await self.refresh_repo.get_by_hash(hash_token(refresh_token))
        if old_refresh is None:
            logger.warning("refresh_rejected", reason="not_found", user_id=str(user_id))
            raise RefreshTokenInvalid()

        reason = self._rejection_reason(old_refresh, user_id=user_id, now=now)
        if reason is not None:
            logger.warning(
                "refresh_rejected",
                reason=reason,
                user_id=str(user_id),
                family_id=str(old_refresh.family_id),
            )
            raise RefreshTokenInvalid()

        won_rotation = await self.refresh_repo.consume(token_id=old_refresh.id, now=now)
        if not won_rotation:
            logger.warning(
                "refresh_reuse_detected",
                user_id=str(user_id),
                family_id=str(old_refresh.family_id),
                generation=old_refresh.generation,
            )
            await self.events.revoke_family_after_reuse(
                family_id=old_refresh.family_id, user_id=user_id
            )
            raise RefreshTokenReused()

        new_refresh = await self._create_refresh(
            user_id=old_refresh.user_id,
            family_id=old_refresh.family_id,
            generation=old_refresh.generation + 1,
        )
        # TODO(redis): access token 目前无状态，登出/撤销后到期前仍有效，需 Redis 黑名单兜底。
        return TokenPair(
            access_token=create_access_token(old_refresh.user_id).token,
            refresh_token=new_refresh,
        )

    def _rejection_reason(
        self, token: RefreshToken, *, user_id: UUID, now: datetime
    ) -> str | None:
        """判定令牌是否"本来就不可用"；返回拒绝原因，可用则返回 ``None``。

        这些都是"读完不会被别人改"的条件，所以放在 service 判；``consumed_at``
        会并发变化，必须留在 SQL 的 WHERE 里（见 ``repository_refresh_sql``）。
        """
        if token.revoked_at is not None:
            return "family_revoked"
        if token.expires_at <= now:
            return "expired"
        if token.user_id != user_id:
            return "user_mismatch"
        return None

    async def _create_refresh(
        self, *, user_id: UUID, family_id: UUID, generation: int
    ) -> str:
        """签发一枚 refresh token 并落库；返回原文（库里只存哈希）。"""
        settings = get_settings()
        token = encode_token(
            user_id=user_id,
            token_type=TokenType.REFRESH,
            expires_delta=timedelta(days=settings.refresh_token_expire_days),
        )
        # 用户是否可用由上层保证（登录刚校验过密码，刷新先校验过 ACTIVE），
        # 因此这里撞外键只可能是"校验与落库之间用户被删"，仓库已翻成 EntityNotFound，不吞。
        await self.refresh_repo.create(
            user_id=user_id,
            family_id=family_id,
            token_hash=hash_token(token.token),
            generation=generation,
            expires_at=token.expires_at,
        )
        return token.token
