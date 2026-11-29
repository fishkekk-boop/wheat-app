from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import structlog

from wheat_app.config import get_settings
from wheat_app.features.auth.exceptions import RefreshTokenInvalid, RefreshTokenReused
from wheat_app.features.auth.models import Tokens
from wheat_app.features.auth.repository_refresh import RefreshTokenRepository
from wheat_app.features.auth.security_events import SecurityEventStore
from wheat_app.features.auth.tokens import create_access_token, encode_token, hash_token

logger = structlog.get_logger(__name__)


class TokenService:
    def __init__(
        self, refresh_repo: RefreshTokenRepository, events: SecurityEventStore
    ) -> None:
        self.refresh_repo = refresh_repo
        self.events = events

    async def _generate_refresh_token(
        self, *, user_id: UUID, family_id: UUID, generation: int
    ) -> str:
        """签发一枚 refresh token 并落库；返回原文（库里只存哈希）。"""
        settings = get_settings()
        token = encode_token(
            user_id=user_id,
            token_type="refresh",
            expires_delta=timedelta(days=settings.refresh_token_expire_days),
        )
        # 用户是否可用由上层保证（登录刚校验过密码，刷新先校验过 ACTIVE），
        # 因此这里撞外键只可能是「校验与落库之间用户被删」，仓库已把它翻成 EntityNotFound，不吞。
        await self.refresh_repo.create(
            user_id=user_id,
            family_id=family_id,
            token_hash=hash_token(token.token),
            generation=generation,
            expires_at=token.expires_at,
        )

        return token.token

    async def issue(self, user_id: UUID) -> Tokens:
        """为通过验证的用户签发 access_token 和 refresh_token 并落库"""
        refresh_token = await self._generate_refresh_token(
            user_id=user_id, family_id=uuid4(), generation=0
        )
        return Tokens(
            access_token=create_access_token(user_id).token,
            refresh_token=refresh_token,
        )

    async def rotate(self, refresh_token: str, user_id: UUID) -> Tokens:
        """轮换：消费旧令牌并签发新的一对。

        同一枚令牌被用第二次（并发或重放）时撤销整族并抛 ``RefreshTokenReused``。
        """
        refresh_hash = hash_token(refresh_token)
        old_refresh = await self.refresh_repo.get_by_hash(refresh_hash)
        now = datetime.now(UTC)
        if (
            old_refresh is None
            or old_refresh.revoked_at is not None
            or old_refresh.expires_at < now
            or user_id != old_refresh.user_id
        ):
            raise RefreshTokenInvalid("无效 Token")

        refresh_is_valid = await self.refresh_repo.consume(
            token_id=old_refresh.id, now=now
        )
        if not refresh_is_valid:
            logger.warning(
                "refresh_reuse_detected", family_id=str(old_refresh.family_id)
            )
            await self.events.record_reuse(
                family_id=old_refresh.family_id, user_id=user_id
            )
            raise RefreshTokenReused()
        new_refresh = await self._generate_refresh_token(
            user_id=old_refresh.user_id,
            family_id=old_refresh.family_id,
            generation=(old_refresh.generation + 1),
        )
        # 后续改造 access_token 并加入 Redis 进行状态控制
        return Tokens(
            access_token=create_access_token(old_refresh.user_id).token,
            refresh_token=new_refresh,
        )
