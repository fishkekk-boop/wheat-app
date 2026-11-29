from typing import Protocol
from uuid import UUID


class SecurityEventStore(Protocol):
    async def record_reuse(self, family_id: UUID, *, user_id: UUID) -> None:
        """记录「同一枚 refresh token 被用了两次」，并撤销整个家族。"""
