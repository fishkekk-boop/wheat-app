# tests/test_auth_refresh.py
"""refresh token 轮换的测试：正常轮换 / 重放 / 并发 / 过期 / 已撤销。

为什么分两层：
- **API 层**（``client``）走真实事务边界（``get_db`` 成功提交、异常回滚），
  「撤销写入会不会被回滚」只有这一层能测出来。
- **service 层**（``factory``）并发必须两个独立 session / 连接，
  TestClient 是串行的，测不出锁竞争。
"""

import asyncio

from sqlalchemy import text

from wheat_app.core.security import hash_password
from wheat_app.features.auth.exceptions import RefreshTokenReused
from wheat_app.features.auth.models import AuthProvider, Tokens
from wheat_app.features.auth.repository_auth_sql import SQLAlchemyAuthRepository
from wheat_app.features.auth.repository_refresh_sql import (
    SQLAlchemyRefreshTokenRepository,
)
from wheat_app.features.auth.security_events_sql import PostgresSecurityEventStore
from wheat_app.features.auth.service_token import TokenService

REGISTER_URL = "/auth/register/password"
REFRESH_URL = "/auth/token/refresh"
ME_URL = "/auth/users/me"
PASSWORD = "pass12345"


def _register(client, account: str = "alice") -> dict:
    r = client.post(REGISTER_URL, json={"account": account, "password": PASSWORD})
    assert r.status_code == 201, r.text
    return r.json()


def _refresh(client, token: str):
    return client.post(REFRESH_URL, json={"refresh_token": token})


# ---------------------------------------------------------------- 正常轮换


def test_refresh_rotates_within_same_family(client, db):
    """轮换：旧令牌被消费、新令牌入同一家族、generation +1，新 access 可用。"""
    first = _register(client)
    r = _refresh(client, first["refresh_token"])
    assert r.status_code == 200, r.text
    second = r.json()

    assert second["refresh_token"] != first["refresh_token"]
    assert second["token_type"] == "bearer"

    state = db.refresh_state()
    assert [row["generation"] for row in state] == [0, 1]
    assert len({row["family_id"] for row in state}) == 1
    assert state[0]["consumed"] is True
    assert state[1]["consumed"] is False
    assert all(row["revoked"] is False for row in state)

    me = client.get(
        ME_URL, headers={"Authorization": f"Bearer {second['access_token']}"}
    )
    assert me.status_code == 200

    # 新令牌可以继续轮换
    assert _refresh(client, second["refresh_token"]).status_code == 200


def test_refresh_rejects_access_token(client):
    """拿 access token 当 refresh token 用：签名合法但类型不对。"""
    tokens = _register(client)
    r = _refresh(client, tokens["access_token"])
    assert r.status_code == 401


# ---------------------------------------------------------------- 重放


def test_replay_old_token_revokes_whole_family(client, db):
    """重放旧令牌：401 + 整族撤销 + 手里最新的令牌也失效。"""
    first = _register(client)
    second = _refresh(client, first["refresh_token"]).json()

    replay = _refresh(client, first["refresh_token"])
    assert replay.status_code == 401
    assert replay.json()["error_code"] == "REFRESH_TOKEN_REUSED"

    state = db.refresh_state()
    assert all(row["revoked"] for row in state), state
    assert {row["revoked_reason"] for row in state} == {"reuse_detected"}

    # 整族已撤销：最新的那一枚也不能再用
    assert _refresh(client, second["refresh_token"]).status_code == 401


# ---------------------------------------------------------------- 并发


async def test_concurrent_rotate_has_single_winner(factory):
    """两个连接同时拿同一枚令牌轮换：只能有一个赢家，另一个判重放。"""
    async with factory() as session:
        auth_repo = SQLAlchemyAuthRepository(session)
        service = TokenService(
            SQLAlchemyRefreshTokenRepository(session),
            PostgresSecurityEventStore(factory),
        )
        user = await auth_repo.create_user_with_identity(
            provider=AuthProvider.PASSWORD,
            identifier="alice",
            nickname="Alice",
            secret_hash=hash_password(PASSWORD),
            is_verified=True,
        )
        issued = await service.issue(user.id)
        await session.commit()

    async def attempt():
        async with factory() as session:
            try:
                rotated = await TokenService(
                    SQLAlchemyRefreshTokenRepository(session),
                    PostgresSecurityEventStore(factory),
                ).rotate(issued.refresh_token, user.id)
            except RefreshTokenReused:
                await session.rollback()
                return "reused"
            await session.commit()
            return rotated

    results = await asyncio.gather(attempt(), attempt())
    winners = [r for r in results if isinstance(r, Tokens)]
    losers = [r for r in results if r == "reused"]

    assert len(winners) == 1, results
    assert len(losers) == 1, results

    # 库里只能有 gen0（已消费）+ 一条 gen1
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT generation, consumed_at IS NOT NULL AS consumed, "
                    "revoked_at IS NOT NULL AS revoked, revoked_reason "
                    "FROM refresh_tokens ORDER BY generation"
                )
            )
        ).all()

    assert [row.generation for row in rows] == [0, 1]
    assert rows[0].consumed is True
    assert rows[1].consumed is False
    # 判出重放后整族被撤销（含赢家刚签出的那枚），且撤销是独立事务写的、没被输家的 rollback 带走
    assert all(row.revoked for row in rows)
    assert {row.revoked_reason for row in rows} == {"reuse_detected"}


# ---------------------------------------------------------------- 过期 / 已撤销


def test_expired_token_rejected_without_consuming(client, db):
    """库里已过期：401 REFRESH_TOKEN_INVALID，且不能把它标记成已消费。"""
    tokens = _register(client)
    db.exec_sql("UPDATE refresh_tokens SET expires_at = now() - interval '1 second'")

    r = _refresh(client, tokens["refresh_token"])
    assert r.status_code == 401
    assert r.json()["error_code"] == "REFRESH_TOKEN_INVALID"

    state = db.refresh_state()
    assert len(state) == 1
    assert state[0]["consumed"] is False


def test_revoked_family_rejected(client, db):
    """家族已被撤销（例如登出）：401，且不再签发新令牌。"""
    tokens = _register(client)
    db.exec_sql(
        "UPDATE refresh_tokens SET revoked_at = now(), revoked_reason = 'logout'"
    )

    r = _refresh(client, tokens["refresh_token"])
    assert r.status_code == 401
    assert r.json()["error_code"] == "REFRESH_TOKEN_INVALID"
    assert len(db.refresh_state()) == 1


# ---------------------------------------------------------------- 错误码契约


def test_refresh_uses_one_error_code_for_ordinary_failures(client):
    """除了重放，刷新失败对外只有 REFRESH_TOKEN_INVALID 一个码（前端据此跳登录）。"""
    tokens = _register(client)
    for bad in ("not-a-jwt", tokens["access_token"]):
        r = _refresh(client, bad)
        assert r.status_code == 401
        assert r.json()["error_code"] == "REFRESH_TOKEN_INVALID"
