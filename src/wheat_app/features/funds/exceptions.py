"""资金领域异常。

分类：400 = 金额/参数非法；404 = 账户不存在；409 = 状态不允许（冻结、余额不足、
重复键、并发同键）。``error_code`` 是前端分支依据，**不要复用或改名**。
"""

from wheat_app.core.exceptions import ConflictError, DomainError, NotFound


class DuplicateIdempotencyKey(ConflictError):
    """并发插入了同一个 ``idempotency_key``。

    它是**内部控制流信号**：service 捕获后应改为「取回已有凭证」返回 200。
    继承 ``ConflictError`` 只为兜底时给客户端 409（Stripe 的 ``idempotency_error``
    同样是 409），不代表「这个异常可以正常地漏到 HTTP 层」。
    """

    error_code = "DUPLICATE_IDEMPOTENCY_KEY"
    default_message = "已存在该 key"
    http_status = 409


"""
| 异常                        | HTTP | `error_code`             | 触发条件                                     |
| ------------------------- | ---- | ------------------------ | ---------------------------------------- |
| `AccountNotFound`         | 404  | `ACCOUNT_NOT_FOUND`      | 用户没有账户（理论上不该发生，说明开户链路漏了）                 |
| `AccountNotActive`        | 409  | `ACCOUNT_NOT_ACTIVE`     | `frozen` / `closed`                      |
| `InsufficientBalance`     | 400  | `INSUFFICIENT_BALANCE`   | 锁内余额 < 金额                                |
| `InvalidAmount`           | 400  | `INVALID_AMOUNT`         | ≤ 0、小数位 > 4、超过上限                         |
| `TransferToSelf`          | 400  | `TRANSFER_TO_SELF`       | 转给自己                                     |
| `DuplicateIdempotencyKey` | 不返回  | —                        | **内部信号**：service 捕获后转为"返回原单"，对客户端表现为 200 |
| `AccountAlreadyExists`    | 409  | `ACCOUNT_ALREADY_EXISTS` | 重复开户                                     |
"""


class AccountNotFound(NotFound):
    error_code = "ACCOUNT_NOT_FOUND"
    default_message = "找不到该资金账户"


class AccountNotActive(DomainError):
    error_code = "ACCOUNT_NOT_ACTIVE"
    default_message = "该资金账户已禁用"
    http_status = 409


class InsufficientBalance(DomainError):
    error_code = "INSUFFICIENT_BALANCE"
    default_message = "余额不足"


class InvalidAmount(DomainError):
    error_code = "INVALID_AMOUNT"
    default_message = "金额格式错误"


class TransferToSelf(DomainError):
    error_code = "TRANSFER_TO_SELF"
    default_message = "不能向自己转账"


class TransferInProgress(ConflictError):
    error_code = "TRANSFER_IN_PROGRESS"
    default_message = "转账正在处理中"


class IdempotencyKeyReused(ConflictError):
    error_code = "IDEMPOTENCY_KEY_REUSED"
    default_message = "Idempotency Key 已被使用"


class AccountAlreadyExists(DomainError):
    error_code = "ACCOUNT_ALREADY_EXISTS"
    default_message = "用户已有资金账户"


class UserNotFound(NotFound):
    """按 id 查用户不存在（404）。"""

    error_code = "USER_NOT_FOUND"
    default_message = "用户不存在"
