"""仓储层把数据库故障翻译成 5xx 的路径。

这些分支平时测不到（要数据库真的挂），但它们是"数据库错误不能漏成 500 堆栈"的最后一道闸：
``SQLAlchemyError`` → ``InfrastructureError`` → 统一错误体 ``INTERNAL_ERROR``。
用替身 session 制造故障，比等线下环境出事故便宜。
"""

from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from wheat_app.core.exceptions import InfrastructureError
from wheat_app.features.auth.models import AuthProvider, RevokedReason
from wheat_app.features.auth.repository_auth_sql import SQLAlchemyAuthRepository
from wheat_app.features.auth.repository_refresh_sql import (
    SQLAlchemyRefreshTokenRepository,
)


class _BrokenSession:
    """任何真实 I/O 都失败，用来验证 ``except SQLAlchemyError`` 分支。"""

    def __init__(self) -> None:
        self.rolled_back = 0

    def add(self, _obj: object) -> None:
        return None

    async def flush(self) -> None:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    async def execute(self, *_args: object, **_kwargs: object) -> None:
        raise OperationalError("SELECT", {}, Exception("connection lost"))

    async def get(self, *_args: object, **_kwargs: object) -> None:
        raise OperationalError("SELECT", {}, Exception("connection lost"))

    async def rollback(self) -> None:
        self.rolled_back += 1


def _refresh_repo() -> tuple[SQLAlchemyRefreshTokenRepository, _BrokenSession]:
    session = _BrokenSession()
    return (
        SQLAlchemyRefreshTokenRepository(cast(AsyncSession, session)),
        session,
    )


def _auth_repo() -> tuple[SQLAlchemyAuthRepository, _BrokenSession]:
    session = _BrokenSession()
    return SQLAlchemyAuthRepository(cast(AsyncSession, session)), session


async def test_refresh_repo_create_translates_db_error():
    repo, session = _refresh_repo()

    with pytest.raises(InfrastructureError):
        await repo.create(
            user_id=uuid4(),
            family_id=uuid4(),
            token_hash="hash",
            generation=0,
            expires_at=datetime.now(UTC),
        )


async def test_refresh_repo_reads_translate_db_error():
    repo, _ = _refresh_repo()

    with pytest.raises(InfrastructureError):
        await repo.get_by_hash("hash")
    with pytest.raises(InfrastructureError):
        await repo.consume(token_id=uuid4(), now=datetime.now(UTC))
    with pytest.raises(InfrastructureError):
        await repo.revoke_family(
            family_id=uuid4(),
            reason=RevokedReason.REUSE_DETECTED,
            now=datetime.now(UTC),
        )


async def test_auth_repo_writes_translate_db_error():
    repo, _ = _auth_repo()

    with pytest.raises(InfrastructureError):
        await repo.get_identity(AuthProvider.PASSWORD, "someone")
    with pytest.raises(InfrastructureError):
        await repo.get_user_by_id(uuid4())
