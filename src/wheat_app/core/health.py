"""健康检查路由。

单独成一个模块而不是在 ``create_app`` 里写闭包：路由能被独立引用与测试，
也避免应用工厂里夹带业务代码。
"""

from fastapi import APIRouter

router = APIRouter()


@router.get("/", include_in_schema=False)
async def health() -> dict[str, str]:
    """存活探针：进程能响应即返回 ok（不检查数据库）。"""
    return {"status": "ok"}
