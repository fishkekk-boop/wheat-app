"""structlog 全局配置。

开发/测试用彩色控制台输出，生产用 JSON（便于日志系统解析）。
``setup_logging()`` 由 ``create_app`` 在进程启动时调用一次；它内部用
``force=True`` 重置 root handler，重复调用会丢掉其它库配置的 handler。
"""

import logging
import sys

import structlog
from structlog.typing import Processor

from wheat_app.config import Env, get_settings


def setup_logging() -> None:
    """在 create_app() 中调用一次。开发用彩色输出，生产用 JSON。"""
    settings = get_settings()
    is_dev = settings.env in (Env.DEV, Env.TEST)

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=logging.INFO,
        force=True,
    )

    # structlog 的 processor 管道：从原始 event 到最终输出，依次经过这些处理器
    shared_processors: list[Processor] = [
        # 把中间件 bind 的 request_id / method / path 注入每条日志。
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
    ]

    if is_dev:
        renderer = structlog.dev.ConsoleRenderer(colors=True)
    else:
        renderer = structlog.processors.JSONRenderer()

    structlog.configure(
        processors=[*shared_processors, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),  # 最终交给标准库 handler
        cache_logger_on_first_use=True,
    )
