"""JWT 的签发与校验。"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

import jwt
from jwt.exceptions import InvalidTokenError

from wheat_app.config import get_settings


class TokenType(StrEnum):
    """令牌用途。写进 payload 的 ``type`` 字段，防止两种令牌互相冒用。"""

    ACCESS = "access"
    REFRESH = "refresh"


@dataclass(frozen=True)
class IssuedToken:
    token: str
    jti: str
    expires_at: datetime


def encode_token(
    user_id: UUID, *, token_type: TokenType, expires_delta: timedelta
) -> IssuedToken:
    """签发一枚 token。

    ``token_type`` 会写进 payload 的 ``type`` 字段，``decode_token`` 据此拒绝
    "拿 access token 当 refresh token 用"这类混用。
    """
    now = datetime.now(UTC)
    exp = now + expires_delta
    jti = uuid4().hex
    payload = {
        "sub": str(user_id),
        "type": token_type.value,
        "iat": now,
        "exp": exp,
        "jti": jti,  # 未来做撤销/黑名单用
    }
    settings = get_settings()
    token = jwt.encode(
        payload,
        settings.secret_key.get_secret_value(),
        algorithm=settings.algorithm,
    )
    return IssuedToken(token=token, jti=jti, expires_at=exp)


def create_access_token(user_id: UUID) -> IssuedToken:
    settings = get_settings()
    return encode_token(
        user_id,
        token_type=TokenType.ACCESS,
        expires_delta=timedelta(minutes=settings.access_token_expire_minutes),
    )


def decode_token(token: str, expected_type: TokenType) -> dict:
    """校验签名并返回 payload；类型不符抛 ``InvalidTokenError``。

    这里**不记日志**：本函数不知道调用方是"登录校验"还是"刷新"，同一类失败
    不同端点要记不同的事件名；由调用方按业务语义记，避免一次失败记三条。
    """
    settings = get_settings()
    payload = jwt.decode(
        token,
        key=settings.secret_key.get_secret_value(),
        algorithms=[settings.algorithm],
    )
    if payload.get("type") != expected_type.value:
        raise InvalidTokenError(f"expected {expected_type.value} token")
    return payload


def hash_token(raw_token: str) -> str:
    """计算 refresh token 的 SHA-256 哈希，用作数据库查询键。"""
    return hashlib.sha256(raw_token.encode()).hexdigest()
