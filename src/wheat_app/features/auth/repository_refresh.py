"""刷新令牌的存储端口（Protocol）。

实现见 ``repository_refresh_sql.py``；并发语义（``consume`` 为什么必须是单条
UPDATE、输家为什么不会加行锁）在实现文件的模块 docstring 里。
"""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from wheat_app.features.auth.models import RefreshToken, RevokedReason


class RefreshTokenRepository(Protocol):
    async def create(
        self,
        *,
        user_id: UUID,
        family_id: UUID,
        token_hash: str,
        generation: int,
        expires_at: datetime,
    ) -> RefreshToken:
        """落库一枚新令牌（family / generation 由调用方决定）。"""
        ...

    async def get_by_hash(self, token_hash: str) -> RefreshToken | None:
        """按 SHA-256 哈希查令牌；不存在返回 ``None``。"""
        ...

    async def consume(self, *, token_id: UUID, now: datetime) -> bool:
        """原子消费：``consumed_at`` 从 NULL 改成 ``now``。

        已被消费过或已撤销时返回 ``False``（调用方据此判重放），不抛异常。
        """
        ...

    async def revoke_family(
        self, family_id: UUID, *, reason: RevokedReason, now: datetime
    ) -> int:
        """按 family 批量写 ``revoked_at`` / ``reason``。

        返回受影响行数；0 表示家族不存在或已全部撤销。
        """
        ...
