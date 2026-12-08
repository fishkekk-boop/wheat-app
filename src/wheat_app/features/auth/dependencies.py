"""Auth 的依赖注入（把存储/服务/当前用户接进路由）。"""

from typing import Annotated

import structlog
from fastapi import Depends, Request
from jwt.exceptions import InvalidTokenError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from wheat_app.core.dependencies import get_db
from wheat_app.core.exceptions import AuthenticationError
from wheat_app.core.security import oauth2_scheme
from wheat_app.features.auth.models import User
from wheat_app.features.auth.repository_auth import AuthRepository
from wheat_app.features.auth.repository_auth_sql import SQLAlchemyAuthRepository
from wheat_app.features.auth.repository_refresh import RefreshTokenRepository
from wheat_app.features.auth.repository_refresh_sql import (
    SQLAlchemyRefreshTokenRepository,
)
from wheat_app.features.auth.security_events import SecurityEventStore
from wheat_app.features.auth.security_events_sql import PostgresSecurityEventStore
from wheat_app.features.auth.service_admin import AdminService
from wheat_app.features.auth.service_auth import AuthService
from wheat_app.features.auth.service_identity import IdentityService
from wheat_app.features.auth.service_token import TokenService
from wheat_app.features.auth.tokens import TokenType, decode_token

logger = structlog.get_logger(__name__)


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    """会话工厂：安全事件要用它另开独立事务（不能复用请求 session）。"""
    return request.app.state.db_session_factory


def get_security_event_store(
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> SecurityEventStore:
    return PostgresSecurityEventStore(factory)


def get_refresh_repo(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> RefreshTokenRepository:
    """刷新令牌仓库；与 auth 仓库共用同一个 session，轮换才是单事务。"""
    return SQLAlchemyRefreshTokenRepository(session)


def get_token_service(
    refresh_repo: Annotated[RefreshTokenRepository, Depends(get_refresh_repo)],
    events: Annotated[SecurityEventStore, Depends(get_security_event_store)],
) -> TokenService:
    return TokenService(refresh_repo, events)


def get_auth_repo(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> AuthRepository:
    """构造 SQL 仓库；session 由请求级依赖管理事务。"""
    return SQLAlchemyAuthRepository(session)


def get_auth_service(
    auth_repo: Annotated[AuthRepository, Depends(get_auth_repo)],
    token_service: Annotated[TokenService, Depends(get_token_service)],
) -> AuthService:
    return AuthService(auth_repo, token_service)


def get_identity_service(
    auth_repo: Annotated[AuthRepository, Depends(get_auth_repo)],
) -> IdentityService:
    return IdentityService(auth_repo)


def get_admin_service(
    auth_repo: Annotated[AuthRepository, Depends(get_auth_repo)],
) -> AdminService:
    return AdminService(auth_repo)


async def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    service: Annotated[AuthService, Depends(get_auth_service)],
) -> User:
    """从 Bearer token 还原当前用户；凭证无效/过期/用户不可用均 401。"""
    try:
        payload = decode_token(token, expected_type=TokenType.ACCESS)
    except InvalidTokenError as exc:
        logger.warning("auth_failed", reason="invalid_token")
        raise AuthenticationError() from exc

    return await service.user_from_token_payload(payload)


# 各 feature 的路由统一用这个别名声明「当前登录用户」，认证方式变了只改这里。
CurrentUser = Annotated[User, Depends(get_current_user)]
