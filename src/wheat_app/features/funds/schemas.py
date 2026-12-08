"""资金 HTTP 契约。

余额用 ``Decimal`` 序列化成**字符串**（``"1000.0000"``，固定 4 位小数）：
客户端必须用十进制库解析，转 ``float`` 再算金额会丢精度。
"""

from decimal import Decimal

from pydantic import BaseModel, Field


class BalanceResponse(BaseModel):
    """余额响应。

    ``balance`` 以**字符串**传输（Pydantic 对 Decimal 的默认行为）：
    精度 4 位小数，客户端需用十进制库解析，禁止转 float 后再参与金额运算。
    """

    balance: Decimal = Field(examples=["1000.0000"])
