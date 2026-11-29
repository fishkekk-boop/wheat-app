"""SQLAlchemy 表结构（ORM 映射）。"""

import uuid
from datetime import datetime
from enum import StrEnum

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

# 约束名集中定义：它们是 schema 的一部分，被仓库用来把 IntegrityError 翻译成
# 业务异常。改名后这里不会报错，只会让翻译静默走错分支，所以在迁移里改约束名
# 必须同步改这里。
CONSTRAINT_IDENTITY_PROVIDER_UNIQUE = "uq_auth_provider_identifier"
CONSTRAINT_IDENTITY_USER_PROVIDER_UNIQUE = "uq_auth_user_provider"
CONSTRAINT_IDENTITY_USER_FK = "auth_identities_user_id_fkey"
CONSTRAINT_REFRESH_USER_FK = "refresh_tokens_user_id_fkey"
CONSTRAINT_REFRESH_TOKEN_HASH_UNIQUE = "refresh_tokens_token_hash_key"
# unique=True + index=True 在 Postgres 里生成唯一索引（_idx），显式 UniqueConstraint 才是 _key；
# 两种都列上，将来改写表定义时不用改仓库。
CONSTRAINT_USER_EMAIL_UNIQUE = frozenset({"users_email_idx", "users_email_key"})
CONSTRAINT_USER_PHONE_UNIQUE = frozenset({"users_phone_idx", "users_phone_key"})


def enum_column(enum_cls: type[StrEnum], *, name: str) -> SAEnum:
    """构造枚举列的公共参数。

    ``native_enum=False``：用 VARCHAR + CHECK 而不是 Postgres 原生 enum，
    以后加枚举值不用 ``ALTER TYPE``。
    ``values_callable``：SQLAlchemy 默认存枚举的 *name*（``ACTIVE``），
    加上它才存 *value*（``active``），与领域模型/API 一致；漏传会退化成
    "库里 ACTIVE、接口返回 active"（W04 踩过这个坑）。
    """
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        values_callable=lambda members: [member.value for member in members],
    )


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
        enum_column(UserStatus, name="user_status"),
        default=UserStatus.ACTIVE,
    )
    role: Mapped[UserRole] = mapped_column(
        enum_column(UserRole, name="user_role"),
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
        enum_column(AuthProvider, name="identity_provider")
    )
    identifier: Mapped[str] = mapped_column(String(255))
    secret_hash: Mapped[str | None] = mapped_column(String(255))
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["UserORM"] = relationship(back_populates="identities", lazy="raise")

    __table_args__ = (
        UniqueConstraint(
            "provider", "identifier", name=CONSTRAINT_IDENTITY_PROVIDER_UNIQUE
        ),
        UniqueConstraint(
            "user_id", "provider", name=CONSTRAINT_IDENTITY_USER_PROVIDER_UNIQUE
        ),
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
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    # 被"消费"（即用于轮换）的时间。NULL 表示当前令牌仍有效且可用；
    # 置位必须走仓库的原子 consume，不能先读后写。
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # 家族被撤销的时间。一旦因登出、重放检测或管理员操作触发撤销，
    # 该家族下所有令牌立即失效（原因见 revoked_reason）。
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    revoked_reason: Mapped[RevokedReason | None] = mapped_column(
        enum_column(RevokedReason, name="revoked_reason"),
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
