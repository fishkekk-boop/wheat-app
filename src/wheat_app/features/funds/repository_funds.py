"""Funds 存储端口（Protocol）。

service 依赖这个协议，而不是具体实现；换数据库/测试替身时 service 不改。
实现见 ``repository_funds_sql.py``。

事务约定：本层只 ``add`` / ``flush``，**不 commit**——会话的提交与回滚由
``core.dependencies.get_db`` 统一负责；在本层 commit 会把「写凭证 + 写分录」
拆成两个事务，出问题时留下没有分录的凭证。唯一例外是撞约束后需要先 ``rollback``
才能继续翻译 ``IntegrityError``，那一步在实现内部完成。

"""

from collections.abc import Sequence
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from wheat_app.features.funds.models import (
    Account,
    Entry,
    EntryCursor,
    EntryDraft,
    Transfer,
    TransferStatus,
)


class FundsRepository(Protocol):
    async def create_account(self, *, user_id: UUID) -> Account:
        """给已有用户开一个资金账户，返回库里真实的行。

        ``status`` / ``currency`` 一律用模型默认值（``active`` / ``CNY``），本层不
        接受调用方指定。用户已经有账户时撞 ``accounts_user_id_key``，抛
        ``ConflictError``——一个用户只能绑定一个资金账户。
        """
        ...

    async def get_account(self, account_id: UUID) -> Account | None:
        """按主键查账户，不存在返回 ``None``。

        返回的是**快照**，不带行锁；要基于余额做写操作必须先用 ``lock_accounts``。
        """
        ...

    async def get_account_by_user_id(self, user_id: UUID) -> Account | None:
        """按 ``user_id`` 查账户，不存在返回 ``None``；快照语义同 ``get_account``。"""
        ...

    async def lock_accounts(self, account_ids: Sequence[UUID]) -> list[Account]:
        """对给定账户加行级锁（``SELECT ... FOR UPDATE``），返回加锁后的账户。

        三条调用方必须知道的约定：

        - 实现内部**按 ``account_id`` 升序**加锁。调用方不要自己排序后分两次调用，
          否则 A→B 与 B→A 两笔转账会互相等待（死锁）。
        - 返回顺序**不保证**与入参一致，调用方要按 ``id`` 建字典再取。
        - 账户不存在时**不抛异常**，返回的列表会少元素；多账户场景下「哪个不存在」
          是业务判断，由调用方比对数量后自行抛 ``EntityNotFound``。
        - 调用方必须在同一个事务内完成 lock_accounts → 业务修改 → commit/rollback；
          本方法不开事务，锁随调用方事务结束而释放。
        """
        ...

    async def balance_of(self, account_id: UUID) -> Decimal:
        """返回账户当前余额 = ``SUM(entries.amount)``。

        调用方必须先用 ``lock_accounts`` 锁住该账户：否则读到的是可能已被别人改写的
        快照，「余额是否够」的判断会失效。账户没有任何分录时
        返回 ``Decimal("0.0000")``（保留 4 位小数，HTTP 契约依赖这个形状）；
        账户不存在同样返回 0，所以要判存在性请用 ``lock_accounts`` / ``get_account``。
        """
        ...

    async def create_transfer(
        self,
        *,
        from_account_id: UUID | None,
        to_account_id: UUID | None,
        amount: Decimal,
        status: TransferStatus,
        idempotency_key: str | None = None,
        memo: str | None = None,
        failure_reason: str | None = None,
    ) -> Transfer:
        """写入一条凭证头，返回库里真实的行（含数据库生成的 ``id`` / ``created_at``）。

        - ``from_account_id`` 为空表示系统侧入账（``deposit``）；``to_account_id``
          为空表示系统侧出账（``withdraw``）。可以有一个为空，不能同时为空。
        - 两个都非空时不能相等（自己转自己）。
        - ``idempotency_key`` 三个写方法（充值/提现/转账）都必须传：它们都可能被客户端
          网络重试，业务层靠这个键去重。
        - ``failure_reason`` 有值当且仅当 ``status`` 为 ``failed``。
        - 撞 ``transfers_idempotency_key_key`` 抛 ``DuplicateIdempotencyKey``：说明并发
          请求已经建了同一笔单，service 据此走「取回已有凭证」分支，而不是重试写入。
        - ``from_account_id`` / ``to_account_id`` 指向不存在的账户时抛
          ``EntityNotFound``（对方账户可能直接来自客户端输入）。

        金额与状态的合法性由领域模型 / ``service`` 校验，本层不重复判断。
        """
        ...

    async def create_entries(
        self, *, transfer_id: UUID, drafts: Sequence[EntryDraft]
    ) -> list[Entry]:
        """写入一条凭证的分录，返回带 ``id`` / ``created_at`` 的行。

        ``id`` / ``created_at`` 由数据库生成，所以入参是 ``EntryDraft`` 而不是
        ``Entry``。一次调用只写**同一笔凭证**的分录（所有 ``transfer_id`` 必须一致），
        「有借必有贷、金额之和是否符合该笔凭证的类型」由调用方保证。

        多条分录用一条 ``INSERT ... VALUES (...), (...)``（``insertmanyvalues``）写入，
        ``RETURNING`` 直接把 ``id`` / ``created_at`` 带回，不需要逐条 ``refresh``。

        本方法**不做约束翻译**：``transfer_id`` / ``account_id`` 只由 service 生成，
        能走到这里说明凭证和账户已在同一事务里确认存在，此时撞外键或 CHECK 只可能是
        代码 bug，应当 500。
        """
        ...

    async def get_transfer_by_idempotency_key(self, key: str) -> Transfer | None:
        """按幂等键查凭证，不存在返回 ``None``（说明这个键还没被用过）。"""
        ...

    async def list_entries(
        self, *, account_id: UUID, limit: int, before: EntryCursor | None
    ) -> list[Entry]:
        """按「时间倒序 + 主键倒序」翻页返回某账户的分录。

        游标是 ``(created_at, id)`` 而不是单个时间：同一笔转账的两条分录在同一个事务
        里插入，``now()`` 完全相同，只用时间做游标会把并列的行永久漏掉。实现必须写成
        行比较 ``WHERE (created_at, id) < (:created_at, :id)``，排序也必须写成
        ``ORDER BY created_at DESC, id DESC``——排序方向要与游标比较方向一致，否则
        翻页会重复或跳行。

        ``before`` 为 ``None`` 时取第一页；``limit`` 由实现夹紧到合理范围（建议
        1..200）。返回值不含 ``before`` 指向的那一行（半开区间）。
        """
        ...
