"""领域模型的不变式：这些规则一旦失守，账本会记下无法解释的行。

只测 ``models.py`` 里的校验，不碰数据库——它们是"写库之前就该拦住"的那一层。
分层上，HTTP 层的 422 由 ``schemas.py`` 负责，这里是 4xx 业务码/编程错误的最后防线。
"""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from wheat_app.features.funds.models import (
    Account,
    AccountStatus,
    Currency,
    Entry,
    Transfer,
    TransferStatus,
)

NOW = datetime.now(UTC)


def _transfer(**overrides) -> Transfer:
    payload = {
        "id": uuid4(),
        "from_account_id": uuid4(),
        "to_account_id": uuid4(),
        "amount": Decimal("10"),
        "status": TransferStatus.SUCCEEDED,
        "created_at": NOW,
    }
    payload.update(overrides)
    return Transfer(**payload)


def _entry(**overrides) -> Entry:
    payload = {
        "id": uuid4(),
        "transfer_id": uuid4(),
        "account_id": uuid4(),
        "amount": Decimal("10"),
        "created_at": NOW,
    }
    payload.update(overrides)
    return Entry(**payload)


# ---------------------------------------------------------------- Account


def test_account_defaults_and_enum_values():
    """默认状态 active、币种 CNY；枚举以字符串值存储（库里是 VARCHAR + CHECK）。"""
    account = Account(id=uuid4(), user_id=uuid4(), created_at=NOW, updated_at=NOW)

    assert account.status is AccountStatus.ACTIVE
    assert account.currency is Currency.CNY
    assert account.status.value == "active"


def test_account_rejects_unknown_currency():
    """币种是枚举：写错币种应在模型层就被拦，而不是落库后才发现。"""
    with pytest.raises(ValidationError):
        # 从 dict 构造：静态类型检查看不到这个错误值，正是要测的运行时行为
        Account.model_validate(
            {
                "id": uuid4(),
                "user_id": uuid4(),
                "currency": "USD",
                "created_at": NOW,
                "updated_at": NOW,
            }
        )


# ---------------------------------------------------------------- Transfer 金额


@pytest.mark.parametrize(
    "amount",
    ["0", "-1", "0.00001", "1.23456", "1000000000000000"],
)
def test_transfer_rejects_invalid_amount(amount: str):
    """金额必须为正、最多 4 位小数、且不越过 NUMERIC(19,4) 的整数部分上限。"""
    with pytest.raises(ValidationError):
        _transfer(amount=Decimal(amount))


def test_transfer_accepts_four_decimal_places():
    assert _transfer(amount=Decimal("0.0001")).amount == Decimal("0.0001")


# ---------------------------------------------------------------- Transfer 方向


def test_transfer_allows_deposit_and_withdraw_shapes():
    """充值只有转入方、提现只有转出方，两者都合法。"""
    assert _transfer(from_account_id=None).to_account_id is not None
    assert _transfer(to_account_id=None).from_account_id is not None


def test_transfer_requires_at_least_one_side():
    """两端都空等于凭空造钱/烧钱，必须拦。"""
    with pytest.raises(ValidationError, match="至少有一个"):
        _transfer(from_account_id=None, to_account_id=None)


def test_transfer_rejects_self_transfer():
    """自己转自己：钱没动却多两条分录，必须拦。"""
    same = uuid4()
    with pytest.raises(ValidationError, match="不能等于"):
        _transfer(from_account_id=same, to_account_id=same)


# ---------------------------------------------------------------- Transfer 状态


def test_failed_transfer_requires_failure_reason():
    """失败必须有原因，否则排障时只剩一个 failed。"""
    with pytest.raises(ValidationError, match="必须填写 failure_reason"):
        _transfer(status=TransferStatus.FAILED, failure_reason=None)


def test_succeeded_transfer_rejects_failure_reason():
    """成功却带失败原因：状态和原因自相矛盾，必须拦。"""
    with pytest.raises(ValidationError, match="只在 status=failed"):
        _transfer(status=TransferStatus.SUCCEEDED, failure_reason="余额不足")


def test_failed_transfer_with_reason_is_valid():
    transfer = _transfer(status=TransferStatus.FAILED, failure_reason="余额不足")

    assert transfer.failure_reason == "余额不足"


# ---------------------------------------------------------------- Entry


def test_entry_rejects_zero_amount():
    """0 元分录没有任何会计意义，还会让余额校验形同虚设。"""
    with pytest.raises(ValidationError, match="不能为 0"):
        _entry(amount=Decimal("0"))


def test_entry_accepts_negative_amount_for_credit_side():
    """分录金额有符号：转出方记负数。"""
    assert _entry(amount=Decimal("-10")).amount == Decimal("-10")
