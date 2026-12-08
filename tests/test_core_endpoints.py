"""基础设施层的 HTTP 契约测试：健康检查、统一错误体、request_id、422 形状。"""

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from wheat_app.core.exception_handlers import register_exception_handlers
from wheat_app.core.exceptions import AuthenticationError
from wheat_app.core.logging import setup_logging
from wheat_app.core.middleware import RequestContextMiddleware


def test_health_endpoint(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_unknown_route_uses_unified_error_body(client):
    r = client.get(f"/no-such-path/{uuid4()}")
    assert r.status_code == 404
    assert r.json() == {"error_code": "NOT_FOUND", "message": "Not Found"}


def test_method_not_allowed_uses_unified_error_body(client):
    r = client.get("/auth/login/password")  # 该路径只支持 POST
    assert r.status_code == 405
    assert r.json()["error_code"] == "METHOD_NOT_ALLOWED"


def test_request_id_is_echoed(client):
    r = client.get("/", headers={"X-Request-ID": "trace-123"})
    assert r.headers["X-Request-ID"] == "trace-123"


def test_request_id_is_generated_when_absent(client):
    r = client.get("/")
    assert r.headers["X-Request-ID"]  # 32 位 hex


def test_validation_error_shape(client):
    """422 只回字段与原因，不回显原始输入（防密码泄漏）。"""
    r = client.post(
        "/auth/register/password",
        json={"account": "a", "password": "secret-should-not-echo"},
    )

    assert r.status_code == 422
    body = r.json()
    assert body["error_code"] == "VALIDATION_ERROR"
    assert isinstance(body["errors"], list)
    assert any(e["field"] == "account" for e in body["errors"])
    assert "secret-should-not-echo" not in r.text


def test_openapi_schema_is_available(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    assert "/auth/users/me" in paths
    assert "/auth/users/me/identities" in paths


def test_unexpected_error_logs_two_correlated_lines(capsys):
    """未预期异常要留下两条日志，且共用同一个 request_id。

    - ``request_failed``：中间件记的"哪个请求、耗时多久"
    - ``unhandled_exception``：兜底 handler 记的堆栈

    如果中间件在异常路径上提前 clear_contextvars，第二条就会丢 request_id，
    线上只能看到两条孤立的错误。
    """
    setup_logging()
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    with TestClient(
        app, raise_server_exceptions=False, headers={"X-Request-ID": "trace-boom"}
    ) as client:
        r = client.get("/boom")

    assert r.status_code == 500
    assert r.json()["error_code"] == "INTERNAL_ERROR"

    out = capsys.readouterr().out
    assert "request_failed" in out
    assert "unhandled_exception" in out
    # 两条日志都带同一个 request_id（中间件绑定 → handler 仍可见）
    assert out.count("trace-boom") >= 2


def test_app_error_str_uses_default_message():
    """无参构造时 ``str(exc)`` 也应是默认文案，而不是字符串 "None"。"""
    assert str(AuthenticationError()) == AuthenticationError.default_message
    assert str(AuthenticationError("自定义文案")) == "自定义文案"
