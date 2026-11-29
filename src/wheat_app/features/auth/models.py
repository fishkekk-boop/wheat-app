"""Auth 领域模型（纯 Pydantic / dataclass，不依赖数据库/传输层）。"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    EmailStr,
    Field,
    StringConstraints,
    model_validator,
)

from wheat_app.shared.constraints import PhoneNumber, StrippedStr


class UserStatus(StrEnum):
    """账号状态。"""

    ACTIVE = "active"
    DISABLED = "disabled"
    DELETED = "deleted"


class UserRole(StrEnum):
    """用户角色（权限判定直接比较枚举成员，不引入等级数值）。"""

    USER = "user"
    PREMIUM = "premium"
    ADMIN = "admin"


class AuthProvider(StrEnum):
    """登录方式。"""

    PASSWORD = "password"
    EMAIL = "email"
    PHONE = "phone"


class RevokedReason(StrEnum):
    """令牌被撤销的原因。"""

    LOGOUT = "logout"
    REUSE_DETECTED = "reuse_detected"
    ADMIN_REVOKED = "admin_revoked"
    PASSWORD_CHANGED = "password_changed"


class User(BaseModel):
    id: UUID
    nickname: Annotated[StrippedStr, Field(min_length=1, max_length=30)]
    avatar_url: Annotated[str, Field(max_length=500)] | None = None
    bio: Annotated[str, StringConstraints(max_length=500)] | None = None
    email: EmailStr | None = None
    phone: PhoneNumber | None = None
    status: UserStatus = UserStatus.ACTIVE
    role: UserRole = UserRole.USER
    created_at: AwareDatetime
    updated_at: AwareDatetime
    last_login_at: AwareDatetime | None = None


class AuthIdentity(BaseModel):
    """一条登录凭证（user 与 provider/identifier 是多对一关系）。"""

    id: UUID
    user_id: UUID
    provider: AuthProvider
    identifier: Annotated[str, Field(min_length=1, max_length=255)]
    secret_hash: Annotated[str, Field(max_length=255)] | None = None
    is_verified: bool = False
    created_at: AwareDatetime
    updated_at: AwareDatetime
    last_used_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _password_requires_secret_hash(self) -> "AuthIdentity":
        if self.provider is AuthProvider.PASSWORD and not self.secret_hash:
            raise ValueError("password 登录方式必须提供 secret_hash")
        return self


class RefreshToken(BaseModel):
    """一枚刷新令牌（库里只存哈希，原文只出现在响应体里）。

    字段语义：
    - ``family_id``：令牌家族。一次登录产生一个家族，之后每次轮换都留在同一家族。
    - ``generation``：家族内的第几代，首个令牌为 0，每次成功轮换 +1。
    - ``consumed_at``：被用于轮换的时间。**NULL 表示仍可用**；非 NULL 说明它
      已经被换成下一代，任何再次使用都是重放。置位必须走原子的 ``consume``。
    - ``revoked_at`` / ``revoked_reason``：家族级撤销。非 NULL 时整族立即失效
      （登出、重放检测、管理员操作、改密码）。
    """

    id: UUID
    user_id: UUID
    family_id: UUID
    generation: Annotated[int, Field(ge=0)]
    expires_at: AwareDatetime
    consumed_at: AwareDatetime | None = None
    revoked_at: AwareDatetime | None = None
    revoked_reason: RevokedReason | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime


@dataclass(frozen=True)
class TokenPair:
    """一对新签发的令牌（领域值对象，不含用户）。"""

    access_token: str
    refresh_token: str


@dataclass(frozen=True)
class AuthSession(TokenPair):
    """一次认证会话的领域结果：谁 + 一对新 token。"""

    user: User
