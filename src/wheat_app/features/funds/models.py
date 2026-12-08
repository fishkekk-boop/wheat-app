"""资金域的领域模型。

三张表的分工：``accounts`` 是"钱放在哪"，``transfers`` 是"发生了一次什么意图"，
``entries`` 是"哪笔钱从哪个账户进出多少"。余额不存字段，由 ``SUM(entries.amount)``
派生，所以这里没有 ``balance``。

两个贯穿全文件的约定：

- 金额一律 ``Decimal``，至多 4 位小数（与 ``Numeric(19,4)`` 对齐），绝不与 ``float`` 混算。
- 时间一律带时区（``AwareDatetime``），naive 时间直接拒绝。

``entries.amount`` 有符号（转出为负、转入为正）；``transfers.amount`` 恒为正，方向由
``from_account_id`` / ``to_account_id`` 表达，系统侧（充值/提现）的那一端为 ``None``。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from wheat_app.shared.constraints import StrippedStr


class AccountStatus(StrEnum):
    ACTIVE = "active"
    FROZEN = "frozen"
    CLOSED = "closed"  # 预留：当前没有销户接口，停用只走 FROZEN


class TransferStatus(StrEnum):
    # PENDING / FAILED 是为异步清算预留的：当前流水只在写成功后落一条 SUCCEEDED，
    # 失败的单直接不写库，所以库里不会出现这两个值。
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Currency(StrEnum):
    CNY = "CNY"


class ValidateAccountIdType(StrEnum):
    USER = "user_id"
    ACCOUNT = "account_id"


class Account(BaseModel):
    id: UUID
    user_id: UUID
    status: AccountStatus = AccountStatus.ACTIVE
    currency: Currency = Currency.CNY
    created_at: AwareDatetime
    updated_at: AwareDatetime


class Transfer(BaseModel):
    id: UUID
    from_account_id: UUID | None = None
    to_account_id: UUID | None = None
    amount: Annotated[Decimal, Field(gt=0, max_digits=19, decimal_places=4)]
    status: TransferStatus
    idempotency_key: (
        Annotated[StrippedStr, Field(min_length=1, max_length=64)] | None
    ) = None
    memo: Annotated[str, Field(max_length=200)] | None = None
    failure_reason: Annotated[str, Field(max_length=32)] | None = None
    created_at: AwareDatetime

    @model_validator(mode="after")
    def _validate_status_failed(self) -> "Transfer":
        if self.failure_reason is not None and self.status != TransferStatus.FAILED:
            raise ValueError("failure_reason 只在 status=failed 时才允许有值")
        if self.status == TransferStatus.FAILED and self.failure_reason is None:
            raise ValueError("status=failed 时必须填写 failure_reason")
        return self

    @model_validator(mode="after")
    def _validate_account_provided(self) -> "Transfer":
        if self.from_account_id is None and self.to_account_id is None:
            raise ValueError("from_account_id 和 to_account_id 至少有一个")
        if self.from_account_id == self.to_account_id:
            raise ValueError("from_account_id 不能等于 to_account_id")
        return self


class Entry(BaseModel):
    id: UUID
    transfer_id: UUID
    account_id: UUID
    amount: Annotated[Decimal, Field(max_digits=19, decimal_places=4)]
    created_at: AwareDatetime

    @field_validator("amount")
    @classmethod
    def _amount_not_zero(cls, value: Decimal) -> Decimal:
        if value == 0:
            raise ValueError("分录金额不能为 0")
        return value


@dataclass(frozen=True, slots=True)
class EntryDraft:
    """待写入的分录：还没有 id 和 created_at，由数据库在插入时生成。"""

    account_id: UUID
    amount: Decimal


@dataclass(frozen=True, slots=True)
class EntryCursor:
    """流水游标：``created_at`` 会并列，必须带上 ``id`` 才能唯一定位一行。"""

    created_at: datetime
    id: UUID
