"""资金域依赖装配。

repo 与 service 都挂在请求级 session 上（``get_db``）：事务边界只有一处，
service 不 commit，仓储层也不 commit。
"""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from wheat_app.core.dependencies import get_db
from wheat_app.features.funds.repository_funds import FundsRepository
from wheat_app.features.funds.repository_funds_sql import SQLAlchemyFundsRepository
from wheat_app.features.funds.service_funds import FundsService


def get_funds_repo(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> FundsRepository:
    return SQLAlchemyFundsRepository(session)


def get_funds_service(
    repo: Annotated[FundsRepository, Depends(get_funds_repo)],
) -> FundsService:
    return FundsService(repo)
