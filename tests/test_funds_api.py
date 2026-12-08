"""HTTP 契约测试：余额的传输形状与错误码。

领域层已经能算出余额，这里锁的是**前端看到的东西**：

- 金额是字符串 ``"0.0000"``（不是 ``0``、不是 ``0.0``）——前端一旦按 float 解析就会丢精度；
- 没有权限 401、账户冻结 409、账户不存在 404，错误体形状统一。

造数走 ``db.exec_sql``（同步、独立连接），不把 TestClient 的线程事件循环和
async ``factory`` 混在一起。
"""

import pytest

BALANCE_URL = "/funds/me/balance"


def _register(client, account: str = "alice") -> dict:
    r = client.post(
        "/auth/register/password", json={"account": account, "password": "pass12345"}
    )
    assert r.status_code == 201, r.text
    return r.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _get_balance(client, token: str):
    return client.get(BALANCE_URL, headers=_auth(token))


def _seed_deposit(db, user_id: str, amount: str) -> None:
    """直接写一笔充值（凭证 + 正分录），绕过 service。"""
    db.exec_sql(
        "INSERT INTO transfers (id, from_account_id, to_account_id, amount, status, created_at) "
        "VALUES (gen_random_uuid(), NULL, "
        "(SELECT id FROM accounts WHERE user_id = :u), :amount, 'succeeded', now())",
        {"u": user_id, "amount": amount},
    )
    db.exec_sql(
        "INSERT INTO entries (id, transfer_id, account_id, amount, created_at) "
        "SELECT gen_random_uuid(), t.id, t.to_account_id, t.amount, now() "
        "FROM transfers t WHERE t.to_account_id = "
        "(SELECT id FROM accounts WHERE user_id = :u)",
        {"u": user_id},
    )


# ---------------------------------------------------------------- 正常路径


def test_new_user_balance_is_zero_with_four_decimals(client):
    """注册即开户，余额为字符串 "0.0000"（契约：小数位固定 4 位）。"""
    body = _register(client)

    r = _get_balance(client, body["access_token"])

    assert r.status_code == 200
    assert r.json() == {"balance": "0.0000"}


def test_balance_reflects_entries(client, db):
    """库里有分录时接口返回同一个数（auth → service → repo → SUM 整条链路）。"""
    body = _register(client)
    _seed_deposit(db, body["user"]["id"], "12.3456")

    r = _get_balance(client, body["access_token"])

    assert r.status_code == 200
    assert r.json() == {"balance": "12.3456"}


# ---------------------------------------------------------------- 失败路径


def test_balance_requires_token(client):
    """未带令牌：401，不暴露任何业务信息。"""
    r = client.get(BALANCE_URL)

    assert r.status_code == 401
    assert r.json()["error_code"] == "AUTHENTICATION_FAILED"


def test_balance_with_garbage_token_returns_401(client):
    """签名不对的令牌：401，错误体形状与其他失败一致。"""
    r = _get_balance(client, "not-a-jwt")

    assert r.status_code == 401
    assert set(r.json()) >= {"error_code", "message"}


def test_balance_without_account_returns_404(client, db):
    """账户缺失（例如数据被清掉但令牌仍在）：404，而不是 500。"""
    body = _register(client)
    db.exec_sql("DELETE FROM accounts WHERE user_id = :id", {"id": body["user"]["id"]})

    r = _get_balance(client, body["access_token"])

    assert r.status_code == 404
    assert r.json()["error_code"] == "ACCOUNT_NOT_FOUND"


def test_frozen_account_returns_409(client, db):
    """账户冻结：409 ACCOUNT_NOT_ACTIVE，前端据此提示「账户不可用」而不是跳登录。"""
    body = _register(client)
    db.exec_sql(
        "UPDATE accounts SET status = 'frozen' WHERE user_id = :id",
        {"id": body["user"]["id"]},
    )

    r = _get_balance(client, body["access_token"])

    assert r.status_code == 409
    assert r.json()["error_code"] == "ACCOUNT_NOT_ACTIVE"


@pytest.mark.parametrize("path", [BALANCE_URL, BALANCE_URL + "/"])
def test_balance_path_is_stable(client, path: str):
    """路径契约：文档里只有不带尾斜杠的那一个（带尾斜杠由框架 307 重定向）。"""
    body = _register(client)

    assert client.get(path, headers=_auth(body["access_token"])).status_code == 200
