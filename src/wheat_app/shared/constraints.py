"""跨 feature 复用的字段格式约束。"""

from typing import Annotated

from pydantic import Field, StringConstraints

# 自动去除首尾空格的字符串。
StrippedStr = Annotated[str, StringConstraints(strip_whitespace=True)]

# E.164 手机号格式（可带 +，1-15 位数字）。
PhoneNumber = Annotated[str, Field(pattern=r"^\+?[1-9]\d{1,14}$")]
