"""资金用例的编排层。

所有写操作都是同一个骨架：**锁账户 → 校验状态/金额 → 幂等回读 → 写凭证 + 分录**。
校验失败一律在写凭证之前抛出，所以「失败不写库」不需要额外的补偿逻辑。

金额只接受 ``Decimal``；并发安全靠 ``lock_accounts`` 的行锁，见
``repository_funds_sql.lock_accounts`` 的事务约定。
"""

from decimal import Decimal
from typing import Literal
from uuid import UUID

import structlog

from wheat_app.core.exceptions import ConflictError, EntityNotFound
from wheat_app.features.funds.exceptions import (
    AccountAlreadyExists,
    AccountNotActive,
    AccountNotFound,
    DuplicateIdempotencyKey,
    IdempotencyKeyReused,
    InsufficientBalance,
    InvalidAmount,
    TransferInProgress,
    TransferToSelf,
    UserNotFound,
)
from wheat_app.features.funds.models import (
    Account,
    AccountStatus,
    Entry,
    EntryCursor,
    EntryDraft,
    Transfer,
    TransferStatus,
)
from wheat_app.features.funds.repository_funds import FundsRepository

logger = structlog.get_logger(__name__)

AMOUNT_QUANTUM = Decimal("0.0001")
AccountLookup = Literal["account_id", "user_id", "from_account_id", "to_account_id"]


class FundsService:
    def __init__(self, repo: FundsRepository) -> None:
        self.repo = repo

    @staticmethod
    def _validate_amount(amount: Decimal) -> None:
        if not amount.is_finite():
            raise InvalidAmount("金额格式错误")
        if amount <= 0:
            raise InvalidAmount("金额必须大于 0")
        if amount >= Decimal("10") ** 15:  # Numeric(19,4) 的整数部分上限
            raise InvalidAmount("金额超出限制")
        if amount != amount.quantize(AMOUNT_QUANTUM):
            raise InvalidAmount("金额小数点最多 4 位")

    def _validate_account(
        self,
        *,
        account: Account | None,
        lookup: AccountLookup,
        value: UUID,
        event: str,
        err_not_found_message: str | None = None,
        err_not_active_message: str | None = None,
    ) -> Account:
        log_fields: dict[str, object] = {
            "reason": "account_not_found",
            lookup: str(value),
        }

        if account is None:
            logger.warning(event, **log_fields)
            raise AccountNotFound(err_not_found_message)
        if account.status != AccountStatus.ACTIVE:
            log_fields["reason"] = "account_not_active"
            log_fields["status"] = account.status.value
            logger.warning(event, **log_fields)
            raise AccountNotActive(err_not_active_message)
        return account

    async def _get_transfer(
        self,
        *,
        idempotency_key: str,
        amount: Decimal,
        from_account_id: UUID | None = None,
        to_account_id: UUID | None = None,
    ) -> Transfer | None:
        transfer = await self.repo.get_transfer_by_idempotency_key(idempotency_key)
        if transfer is not None:
            if (transfer.amount, transfer.from_account_id, transfer.to_account_id) != (
                amount,
                from_account_id,
                to_account_id,
            ):
                raise IdempotencyKeyReused(
                    entity="Transfer", identifier=str(idempotency_key)
                )
            return transfer
        return None

    async def ensure_account(self, user_id: UUID) -> Account:
        """幂等开户：没有就建，有就返回原账户。注册链路重试/存量用户补账户都可复用。"""
        existing = await self.repo.get_account_by_user_id(user_id)
        if existing is not None:
            return existing
        return await self.open_account(user_id)

    async def open_account(self, user_id: UUID) -> Account:
        """创建账户，只在用户注册时调用一次"""
        try:
            account = await self.repo.create_account(user_id=user_id)
        except EntityNotFound as exc:
            logger.warning(
                "create_account_failed",
                user_id=user_id,
                reason="user_not_found",
            )
            raise UserNotFound("创建资金账户时找不到该用户") from exc
        except ConflictError as exc:
            logger.warning(
                "create_account_failed",
                user_id=user_id,
                reason="account_exists",
            )
            raise AccountAlreadyExists() from exc
        return account

    async def get_account_by_user(self, user_id: UUID) -> Account:
        """根据 user_id 查找资金账户，不存在时抛 AccountNotFound"""
        account = await self.repo.get_account_by_user_id(user_id)
        return self._validate_account(
            account=account,
            value=user_id,
            lookup="user_id",
            event="get_account_failed",
        )

    async def get_balance_for_user(self, *, user_id: UUID) -> Decimal:
        account = self._validate_account(
            account=await self.repo.get_account_by_user_id(user_id),
            value=user_id,
            lookup="user_id",
            event="get_balance_for_user_failed",
        )
        balance = await self.repo.balance_of(account.id)
        return balance.quantize(AMOUNT_QUANTUM)

    async def deposit(
        self,
        *,
        account_id: UUID,
        amount: Decimal,
        idempotency_key: str,
        memo: str | None = None,
    ) -> Transfer:
        """系统侧入账（充值）。

        - 先锁账户再校验状态与金额，并发充值不会读到过期的余额快照。
        - ``idempotency_key`` 必填：同一笔充值重试时返回首次写入的凭证，不会重复入账；
          同一个键配不同金额抛 ``IdempotencyKeyReused``（409）。
        - 任何一步失败都不写库（整个事务回滚），可能抛 ``AccountNotFound`` /
          ``AccountNotActive`` / ``InvalidAmount``。
        """
        locked = await self.repo.lock_accounts([account_id])
        account = locked[0] if locked else None
        self._validate_account(
            account=account,
            value=account_id,
            lookup="account_id",
            event="deposit_failed",
        )
        self._validate_amount(amount)
        existing = await self._get_transfer(
            idempotency_key=idempotency_key, amount=amount, to_account_id=account_id
        )
        if existing is not None:
            return existing
        try:
            transfer = await self.repo.create_transfer(
                from_account_id=None,
                to_account_id=account_id,
                amount=amount,
                status=TransferStatus.SUCCEEDED,
                idempotency_key=idempotency_key,
                memo=memo,
                failure_reason=None,
            )
        except DuplicateIdempotencyKey as exc:
            existing = await self._get_transfer(
                idempotency_key=idempotency_key,
                amount=amount,
                to_account_id=account_id,
            )
            if existing is None:
                raise TransferInProgress(
                    entity="Transfer", identifier=str(idempotency_key)
                ) from exc
            return existing
        await self.repo.create_entries(
            transfer_id=transfer.id,
            drafts=[EntryDraft(account_id=account_id, amount=amount)],
        )
        return transfer

    async def withdraw(
        self,
        *,
        account_id: UUID,
        amount: Decimal,
        idempotency_key: str,
        memo: str | None = None,
    ) -> Transfer:
        """系统侧出账（取款），分录记负数。

        流程与 ``deposit`` 相同：锁账户 → 校验 → 幂等回读 → 判余额 → 写凭证与分录。
        余额不足抛 ``InsufficientBalance``（409），且不产生任何凭证或分录。
        """
        locked = await self.repo.lock_accounts([account_id])
        account = locked[0] if locked else None
        self._validate_account(
            account=account,
            value=account_id,
            lookup="account_id",
            event="withdraw_failed",
        )
        self._validate_amount(amount)
        existing = await self._get_transfer(
            idempotency_key=idempotency_key, amount=amount, from_account_id=account_id
        )
        if existing is not None:
            return existing

        balance = await self.repo.balance_of(account_id)
        if balance < amount:
            raise InsufficientBalance()
        try:
            transfer = await self.repo.create_transfer(
                from_account_id=account_id,
                to_account_id=None,
                amount=amount,
                status=TransferStatus.SUCCEEDED,
                idempotency_key=idempotency_key,
                memo=memo,
                failure_reason=None,
            )

        except DuplicateIdempotencyKey as exc:
            existing = await self._get_transfer(
                idempotency_key=idempotency_key,
                amount=amount,
                from_account_id=account_id,
            )
            if existing is None:
                raise TransferInProgress(
                    entity="Transfer", identifier=str(idempotency_key)
                ) from exc
            return existing
        await self.repo.create_entries(
            transfer_id=transfer.id,
            drafts=[EntryDraft(account_id=account_id, amount=-amount)],
        )
        return transfer

    async def transfer(
        self,
        *,
        from_account_id: UUID,
        to_account_id: UUID,
        amount: Decimal,
        idempotency_key: str,
        memo: str | None = None,
    ) -> Transfer:
        """账户间转账：一个事务内写一条凭证 + 两条分录（转出负数、转入正数）。

        - 两个账户按 ``id`` 排序一次性加锁（``lock_accounts``），所以 A→B 与 B→A
          并发不会死锁。
        - 余额判断在锁内做，两个并发转出不会把余额转成负数。
        - 幂等：同一个键重放返回首次的凭证；键相同但金额/收付方不同抛
          ``IdempotencyKeyReused``；并发写同一键时输家回读，读不到抛
          ``TransferInProgress``（409，让客户端稍后重试）。
        - 失败（余额不足、账户不存在/冻结、金额非法）不写库。
        """
        if from_account_id == to_account_id:
            raise TransferToSelf()
        locked = await self.repo.lock_accounts([from_account_id, to_account_id])
        accounts = {a.id: a for a in locked}
        from_account = accounts.get(from_account_id)
        to_account = accounts.get(to_account_id)
        self._validate_account(
            account=from_account,
            value=from_account_id,
            lookup="from_account_id",
            event="transfer_failed",
            err_not_found_message="找不到转出资金账户",
            err_not_active_message="转出资金账户已被禁用",
        )
        self._validate_account(
            account=to_account,
            value=to_account_id,
            lookup="to_account_id",
            event="transfer_failed",
            err_not_found_message="找不到转入资金账户",
            err_not_active_message="转入资金账户已被禁用",
        )
        self._validate_amount(amount)
        existing = await self._get_transfer(
            idempotency_key=idempotency_key,
            amount=amount,
            from_account_id=from_account_id,
            to_account_id=to_account_id,
        )
        if existing is not None:
            return existing

        if await self.repo.balance_of(from_account_id) < amount:
            raise InsufficientBalance()
        logger.info(
            "transfer_attempt",
            from_account_id=from_account_id,
            to_account_id=to_account_id,
            amount=amount,
            key=idempotency_key,
        )
        try:
            transfer = await self.repo.create_transfer(
                from_account_id=from_account_id,
                to_account_id=to_account_id,
                amount=amount,
                status=TransferStatus.SUCCEEDED,
                memo=memo,
                idempotency_key=idempotency_key,
                failure_reason=None,
            )
            await self.repo.create_entries(
                transfer_id=transfer.id,
                drafts=[
                    EntryDraft(account_id=from_account_id, amount=-amount),
                    EntryDraft(account_id=to_account_id, amount=amount),
                ],
            )
        except DuplicateIdempotencyKey as exc:
            existing = await self._get_transfer(
                idempotency_key=idempotency_key,
                amount=amount,
                from_account_id=from_account_id,
                to_account_id=to_account_id,
            )
            if existing is None:
                raise TransferInProgress(
                    entity="Transfer", identifier=str(idempotency_key)
                ) from exc
            return existing
        logger.info(
            "transfer_succeeded",
            from_account_id=from_account_id,
            to_account_id=to_account_id,
            amount=amount,
            key=idempotency_key,
        )
        return transfer

    async def list_entries(
        self, *, account_id: UUID, limit: int, before: EntryCursor | None
    ) -> list[Entry]:
        """按时间倒序分页返回分录；``before`` 是上一页最后一条的游标（半开区间）。"""
        return await self.repo.list_entries(
            account_id=account_id, limit=limit, before=before
        )
