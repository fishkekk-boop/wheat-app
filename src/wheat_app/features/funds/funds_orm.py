"""资金账本的持久化映射。

``entries.amount`` 是**有符号**的：负数=流出，正数=流入；
余额 = ``SUM(entries.amount)``，``accounts`` 故意不存余额列，
避免「余额与流水不一致」这种无法自愈的状态。

外键全部是 RESTRICT（不写 ``ondelete``）：账本行不能跟着账户消失。
停用账户改 ``accounts.status``，永远不物理删除。

``transfers`` 是凭证头，不一定是「两个账户之间的划转」：
``deposit`` 只有 ``to_account_id``，没有 ``from_account_id``。
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from wheat_app.core.database import Base, TimestampMixin, enum_column
from wheat_app.features.funds.models import (
    Account,
    AccountStatus,
    Currency,
    Entry,
    Transfer,
    TransferStatus,
)

# 数据库契约名：repository 靠这些名字把 IntegrityError 翻译成业务异常，
# 必须与迁移落库的名字逐字相同，改这里等于改契约。
CONSTRAINT_ACCOUNT_USER_UNIQUE = "accounts_user_id_key"
CONSTRAINT_ACCOUNT_USER_FK = "accounts_user_id_fkey"
CONSTRAINT_TRANSFER_IDEMPOTENCY_KEY_UNIQUE = "transfers_idempotency_key_key"
CONSTRAINT_TRANSFER_FROM_ACCOUNT_FK = "transfers_from_account_id_fkey"
CONSTRAINT_TRANSFER_TO_ACCOUNT_FK = "transfers_to_account_id_fkey"

# CHECK 的标签：`ck` 命名约定含 ``%(constraint_name)s``，所以每条 CheckConstraint
# 都必须给 name。标签描述的是「规则」而非字段，落库名形如
# ``transfers_amount_positive_check``（表名前缀由约定补，这里不要重复）。
CHECK_TRANSFER_AMOUNT_POSITIVE = "amount_positive"
CHECK_TRANSFER_AT_LEAST_ONE_SIDE = "at_least_one_side"
CHECK_TRANSFER_DIFFERENT_ACCOUNTS = "different_accounts"
CHECK_TRANSFER_FAILURE_REASON = "failure_reason_matches_status"
CHECK_TRANSFER_IDEMPOTENCY_KEY_NOT_BLANK = "idempotency_key_not_blank"
CHECK_ENTRY_AMOUNT_NONZERO = "amount_nonzero"


class AccountORM(Base, TimestampMixin):
    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id")
    )
    status: Mapped[AccountStatus] = mapped_column(
        enum_column(AccountStatus, name="account_status"), default=AccountStatus.ACTIVE
    )
    currency: Mapped[Currency] = mapped_column(
        enum_column(Currency, name="account_currency"), default=Currency.CNY
    )

    __table_args__ = (UniqueConstraint("user_id", name=CONSTRAINT_ACCOUNT_USER_UNIQUE),)

    def to_domain(self) -> Account:
        return Account(
            id=self.id,
            user_id=self.user_id,
            status=self.status,
            currency=self.currency,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class TransferORM(Base):
    __tablename__ = "transfers"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    from_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("accounts.id"), nullable=True
    )
    to_account_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("accounts.id"), nullable=True
    )
    amount: Mapped[Decimal] = mapped_column(
        Numeric(precision=19, scale=4), nullable=False
    )
    # 不给默认值，因为不知道会成为什么状态
    status: Mapped[TransferStatus] = mapped_column(
        enum_column(TransferStatus, name="transfer_status"),
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    memo: Mapped[str | None] = mapped_column(String(200), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "idempotency_key", name=CONSTRAINT_TRANSFER_IDEMPOTENCY_KEY_UNIQUE
        ),
        CheckConstraint("amount > 0", name=CHECK_TRANSFER_AMOUNT_POSITIVE),
        CheckConstraint(
            "from_account_id IS NOT NULL OR to_account_id IS NOT NULL",
            name=CHECK_TRANSFER_AT_LEAST_ONE_SIDE,
        ),
        # service 也要判断是否为同一账户
        CheckConstraint(
            "from_account_id != to_account_id",
            name=CHECK_TRANSFER_DIFFERENT_ACCOUNTS,
        ),
        CheckConstraint(
            "(status = 'failed') = (failure_reason IS NOT NULL)",
            name=CHECK_TRANSFER_FAILURE_REASON,
        ),
        CheckConstraint(
            "idempotency_key IS NULL OR length(idempotency_key) > 0",
            name=CHECK_TRANSFER_IDEMPOTENCY_KEY_NOT_BLANK,
        ),
    )

    def to_domain(self) -> Transfer:
        return Transfer(
            id=self.id,
            from_account_id=self.from_account_id,
            to_account_id=self.to_account_id,
            amount=self.amount,
            status=self.status,
            idempotency_key=self.idempotency_key,
            memo=self.memo,
            failure_reason=self.failure_reason,
            created_at=self.created_at,
        )


class EntryORM(Base):
    __tablename__ = "entries"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    transfer_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("transfers.id"), nullable=False
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("accounts.id"), nullable=False
    )
    amount: Mapped[Decimal] = mapped_column(
        Numeric(precision=19, scale=4), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("amount != 0", name=CHECK_ENTRY_AMOUNT_NONZERO),
        Index("entries_account_id_created_at_idx", "account_id", "created_at"),
        Index("entries_transfer_id_idx", "transfer_id"),
    )

    def to_domain(self) -> Entry:
        return Entry(
            id=self.id,
            transfer_id=self.transfer_id,
            account_id=self.account_id,
            amount=self.amount,
            created_at=self.created_at,
        )
