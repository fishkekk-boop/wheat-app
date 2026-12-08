"""Funds 存储实现（SQLAlchemy 适配器）。

事务约定
--------
- 正常路径只 ``add`` / ``flush``，**不 commit**；提交与回滚由
  ``core.dependencies.get_db`` 统一负责。
- ``flush()`` 让约束错误在请求内提前暴露，才能被翻译成 4xx；否则会拖到请求结束的
  commit 上，客户端只能拿到 500。
- 翻译前必须 ``await session.rollback()``：``IntegrityError`` 之后事务处于 aborted
  状态，不清掉就连下一条 SQL 都发不出去。副作用是「本请求内先前的写也一起回滚」，
  对账本场景恰恰是期望行为——一笔凭证要么整体写入，要么整体不写。
- 本层不做金额精度校验；NUMERIC(19,4) 对超精度值静默舍入，service 必须先校验

锁约定
------
``lock_accounts`` 用**单条** ``SELECT ... FOR UPDATE``，并按 ``id`` 排序：一条语句既
减少往返，也让加锁顺序固定，避免 A→B 与 B→A 两笔转账互相等待。锁跟随调用方事务
释放，本层不开事务。

异常翻译约定
------------
只翻译「值可能来自客户端」的约束：

- ``accounts_user_id_fkey`` → 404（开户的 user 不存在）
- ``accounts_user_id_key`` → 409（同一用户重复开户）
- ``transfers_idempotency_key_key`` → ``DuplicateIdempotencyKey``（并发同键）
- ``transfers_from/to_account_id_fkey`` → 404（转账的对方账户可能由客户端指定）

其余约束（6 条业务 CHECK、3 条 enum CHECK、``entries`` 的两条外键）撞到都说明上层
漏了校验——这些列只由 service 生成——属于代码 bug，统一翻成 ``InfrastructureError``
（500），绝不能变成 4xx，否则 bug 会顶着「用户输入有误」的外壳永远藏在日志之外。
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import NoReturn
from uuid import UUID

from sqlalchemy import func, select, tuple_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from wheat_app.core.database import AsyncSession
from wheat_app.core.db_errors import get_constraint_name
from wheat_app.core.exceptions import ConflictError, EntityNotFound, InfrastructureError
from wheat_app.features.funds.exceptions import DuplicateIdempotencyKey
from wheat_app.features.funds.funds_orm import (
    CONSTRAINT_ACCOUNT_USER_FK,
    CONSTRAINT_ACCOUNT_USER_UNIQUE,
    CONSTRAINT_TRANSFER_FROM_ACCOUNT_FK,
    CONSTRAINT_TRANSFER_IDEMPOTENCY_KEY_UNIQUE,
    CONSTRAINT_TRANSFER_TO_ACCOUNT_FK,
    AccountORM,
    EntryORM,
    TransferORM,
)
from wheat_app.features.funds.models import (
    Account,
    Entry,
    EntryCursor,
    EntryDraft,
    Transfer,
    TransferStatus,
)


class SQLAlchemyFundsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_account(self, *, user_id: UUID) -> Account:
        """给已有用户开一个资金账户，返回库里真实的行。

        ``status`` / ``currency`` 一律用模型默认值（``active`` / ``CNY``），本层不
        接受调用方指定。用户已经有账户时撞 ``accounts_user_id_key``，抛
        ``ConflictError``——一个用户只能绑定一个资金账户。
        """
        try:
            account_orm = AccountORM(user_id=user_id)
            self.session.add(account_orm)
            await self.session.flush()
            return account_orm.to_domain()
        except IntegrityError as exc:
            await self._raise_account_integrity(exc, user_id=user_id)
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

    async def get_account(self, account_id: UUID) -> Account | None:
        """按主键查账户，不存在返回 ``None``。

        返回的是**快照**，不带行锁；要基于余额做写操作必须先用 ``lock_accounts``。
        """
        try:
            account = await self.session.get(AccountORM, account_id)
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return account.to_domain() if account is not None else None

    async def get_account_by_user_id(self, user_id: UUID) -> Account | None:
        """按 ``user_id`` 查账户，不存在返回 ``None``；快照语义同 ``get_account``。"""
        try:
            stmt = select(AccountORM).where(AccountORM.user_id == user_id)
            result = await self.session.execute(stmt)
            account = result.scalar_one_or_none()
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return account.to_domain() if account is not None else None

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
        stmt = (
            select(AccountORM)
            .where(AccountORM.id.in_(sorted(set(account_ids))))
            .order_by(AccountORM.id)
            .with_for_update()
        )
        try:
            rows = (await self.session.execute(stmt)).scalars().all()
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return [row.to_domain() for row in rows]

    async def balance_of(self, account_id: UUID) -> Decimal:
        """返回账户当前余额 = ``SUM(entries.amount)``。

        调用方必须先用 ``lock_accounts`` 锁住该账户：否则读到的是可能已被别人改写的
        快照，「余额是否够」的判断会失效。账户没有任何分录时
        返回 ``Decimal("0.0000")``（保留 4 位小数，HTTP 契约依赖这个形状）；
        账户不存在同样返回 0，所以要判存在性请用 ``lock_accounts`` / ``get_account``。
        """
        stmt = select(func.sum(EntryORM.amount)).where(
            EntryORM.account_id == account_id
        )
        try:
            total = (await self.session.execute(stmt)).scalar()
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return total if total is not None else Decimal("0.0000")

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
        try:
            transfer_orm = TransferORM(
                from_account_id=from_account_id,
                to_account_id=to_account_id,
                amount=amount,
                status=status,
                idempotency_key=idempotency_key,
                memo=memo,
                failure_reason=failure_reason,
            )
            self.session.add(transfer_orm)
            await self.session.flush()
            return transfer_orm.to_domain()
        except IntegrityError as exc:
            await self._raise_transfer_integrity(
                exc,
                from_account_id=from_account_id,
                to_account_id=to_account_id,
                idempotency_key=idempotency_key,
            )
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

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
        try:
            rows = [
                EntryORM(
                    transfer_id=transfer_id,
                    account_id=draft.account_id,
                    amount=draft.amount,
                )
                for draft in drafts
            ]
            self.session.add_all(rows)
            await self.session.flush()
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return [row.to_domain() for row in rows]

    async def get_transfer_by_idempotency_key(self, key: str) -> Transfer | None:
        """按幂等键查凭证，不存在返回 ``None``（说明这个键还没被用过）。"""
        try:
            stmt = select(TransferORM).where(TransferORM.idempotency_key == key)
            transfer_orm = (await self.session.execute(stmt)).scalar_one_or_none()
            return transfer_orm.to_domain() if transfer_orm is not None else None
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc

    async def list_entries(
        self, account_id: UUID, *, limit: int, before: EntryCursor | None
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
        limit = max(1, min(limit, 200))
        try:
            stmt = select(EntryORM).where(EntryORM.account_id == account_id)
            if before is not None:
                stmt = stmt.where(
                    tuple_(EntryORM.created_at, EntryORM.id)
                    < tuple_(before.created_at, before.id)
                )
            stmt = stmt.order_by(EntryORM.created_at.desc(), EntryORM.id.desc()).limit(
                limit
            )
            result = await self.session.execute(stmt)
        except SQLAlchemyError as exc:
            raise InfrastructureError() from exc
        return [row.to_domain() for row in result.scalars().all()]

    async def _raise_account_integrity(
        self, exc: IntegrityError, *, user_id: UUID
    ) -> NoReturn:
        """翻译 ``create_account`` 可能撞的约束；其余一律 500。

        不在这里打日志：``raise ... from exc`` 已经把原始 ``IntegrityError``（含约束名）
        串进异常链，``core.exception_handlers`` 会带堆栈记一条 ``infra_error``；再记一条
        就成了「一次失败两条日志」。
        """
        await self.session.rollback()
        constraint = get_constraint_name(exc)

        if constraint == CONSTRAINT_ACCOUNT_USER_FK:
            raise EntityNotFound(entity="User", entity_id=user_id) from exc
        if constraint == CONSTRAINT_ACCOUNT_USER_UNIQUE:
            raise ConflictError(entity="Account", identifier=str(user_id)) from exc

        raise InfrastructureError() from exc

    async def _raise_transfer_integrity(
        self,
        exc: IntegrityError,
        *,
        from_account_id: UUID | None,
        to_account_id: UUID | None,
        idempotency_key: str | None,
    ) -> NoReturn:
        """翻译 ``create_transfer`` 可能撞的约束；其余一律 500。"""
        await self.session.rollback()
        constraint = get_constraint_name(exc)

        if constraint == CONSTRAINT_TRANSFER_IDEMPOTENCY_KEY_UNIQUE:
            raise DuplicateIdempotencyKey(
                entity="Transfer", identifier=str(idempotency_key)
            ) from exc
        if constraint == CONSTRAINT_TRANSFER_FROM_ACCOUNT_FK and from_account_id:
            raise EntityNotFound(entity="Account", entity_id=from_account_id) from exc
        if constraint == CONSTRAINT_TRANSFER_TO_ACCOUNT_FK and to_account_id:
            raise EntityNotFound(entity="Account", entity_id=to_account_id) from exc

        raise InfrastructureError() from exc
