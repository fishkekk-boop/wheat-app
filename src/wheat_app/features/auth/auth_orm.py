# src/wheat_app/features/auth/auth_orm.py
"""SQLAlchemy 表结构（ORM 映射）。"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from wheat_app.core.database import Base, TimestampMixin
from wheat_app.features.auth.models import (
    AuthIdentity,
    AuthProvider,
    RefreshToken,
    RevokedReason,
    User,
    UserRole,
    UserStatus,
)

# 枚举列统一用 native_enum=False（VARCHAR + CHECK），并把 StrEnum 的 value 存进去，
# 这样数据库里是 'active' 而不是 'ACTIVE'，与领域/API 一致。
ENUM_KW = {"native_enum": False, "values_callable": lambda e: [m.value for m in e]}


class UserORM(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    nickname: Mapped[str] = mapped_column(String(30))
    avatar_url: Mapped[str | None] = mapped_column(String(500))
    bio: Mapped[str | None] = mapped_column(String(500))
    email: Mapped[str | None] = mapped_column(String(254), unique=True, index=True)
    phone: Mapped[str | None] = mapped_column(String(20), unique=True, index=True)
    status: Mapped[UserStatus] = mapped_column(
        SAEnum(UserStatus, name="user_status", **ENUM_KW),
        default=UserStatus.ACTIVE,
    )
    role: Mapped[UserRole] = mapped_column(
        SAEnum(UserRole, name="user_role", **ENUM_KW),
        default=UserRole.USER,
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    identities: Mapped[list["AuthIdentityORM"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        lazy="raise",
    )

    def to_domain(self) -> User:
        return User(
            id=self.id,
            nickname=self.nickname,
            avatar_url=self.avatar_url,
            bio=self.bio,
            email=self.email,
            phone=self.phone,
            status=self.status,
            role=self.role,
            created_at=self.created_at,
            updated_at=self.updated_at,
            last_login_at=self.last_login_at,
        )


class AuthIdentityORM(Base, TimestampMixin):
    __tablename__ = "auth_identities"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[AuthProvider] = mapped_column(
        SAEnum(AuthProvider, name="identity_provider", **ENUM_KW)
    )
    identifier: Mapped[str] = mapped_column(String(255))
    secret_hash: Mapped[str | None] = mapped_column(String(255))
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["UserORM"] = relationship(back_populates="identities", lazy="raise")

    __table_args__ = (
        # 全局唯一：同一个 (provider, identifier) 只能属于一个用户。
        UniqueConstraint("provider", "identifier", name="uq_auth_provider_identifier"),
        # 每用户每 provider 至多一条：一个用户只能有一个密码/邮箱/手机号身份。
        UniqueConstraint("user_id", "provider", name="uq_auth_user_provider"),
    )

    def to_domain(self) -> AuthIdentity:
        return AuthIdentity(
            id=self.id,
            user_id=self.user_id,
            provider=self.provider,
            identifier=self.identifier,
            secret_hash=self.secret_hash,
            is_verified=self.is_verified,
            created_at=self.created_at,
            updated_at=self.updated_at,
            last_used_at=self.last_used_at,
        )


class RefreshTokenORM(Base, TimestampMixin):
    __tablename__ = "refresh_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # 令牌家族 ID。一次登录/授权产生一个家族，其下所有轮换产生的令牌共享此 ID。
    # 重放检测触发时，按此字段撤销整个家族。
    family_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False, index=True
    )

    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    # 轮换代数。家族内第一个令牌为 0，每次成功轮换递增。
    # 用于审计“这是该家族第几次刷新”，也便于调试时理解令牌链。
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    # 被“消费”（即用于轮换）的时间。NULL 表示当前令牌仍有效且可用。
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # 家族被撤销的时间。一旦因登出、重放检测或管理员操作触发撤销，
    # 该家族下所有令牌立即失效（原因见 revoked_reason）。
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    revoked_reason: Mapped[RevokedReason | None] = mapped_column(
        SAEnum(RevokedReason, name="revoked_reason", **ENUM_KW),
        nullable=True,
    )

    def to_domain(self) -> RefreshToken:
        return RefreshToken(
            id=self.id,
            user_id=self.user_id,
            family_id=self.family_id,
            generation=self.generation,
            expires_at=self.expires_at,
            consumed_at=self.consumed_at,
            revoked_at=self.revoked_at,
            revoked_reason=self.revoked_reason,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )
