"""安全事件的写入端口（Protocol）。

实现见 ``security_events_sql.py``。这个端口只做"失败也要留痕"的写操作，
所以它拿的是会话工厂而不是会话——必须在业务事务之外独立提交。
"""

from typing import Protocol
from uuid import UUID


class SecurityEventStore(Protocol):
    async def revoke_family_after_reuse(
        self, family_id: UUID, *, user_id: UUID
    ) -> None:
        """检测到令牌重放：撤销整个家族，并留下一条安全日志。

        名字里写明副作用——它不只是"记一条事件"，而是把整族令牌置为失效；
        调用方在 ``raise RefreshTokenReused`` 之前必须已经调用过它，且这次撤销
        必须落在独立事务里（业务事务会随异常回滚）。
        """
