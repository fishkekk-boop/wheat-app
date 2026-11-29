"""请求级中间件。"""

import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

logger = structlog.get_logger(__name__)


class RequestContextMiddleware(BaseHTTPMiddleware):
    """为每个请求生成/透传 ``request_id``，并绑定到 structlog 的上下文变量。"""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex

        # 先清空，防止上一个请求的 contextvars 泄漏到当前请求。
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
        )

        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # 异常会继续往外走到 ServerErrorMiddleware 的兜底 handler（unhandled_exception）。
            # 这里**不能**清理 contextvars：清掉之后那条日志就没有 request_id 了，
            # 同一次 500 会变成两条无法关联的记录。请求自己的 anyio task 结束后
            # 上下文随之销毁，不会泄漏到下一个请求。
            logger.exception(
                "request_failed",
                status_code=500,
                duration_ms=round((time.perf_counter() - start) * 1000, 2),
            )
            raise
        else:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.info(
                "request_completed",
                status_code=response.status_code,
                duration_ms=duration_ms,
            )
            response.headers["X-Request-ID"] = request_id
            structlog.contextvars.clear_contextvars()
            return response
