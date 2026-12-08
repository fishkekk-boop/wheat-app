"""日志渲染测试：JSON 输出里的 UUID / Decimal 必须是纯字符串。"""

import json
from decimal import Decimal
from uuid import UUID

from wheat_app.core.logging import stringify_non_json_values


def test_stringify_converts_uuid_and_decimal():
    account_id = UUID("1b009611-0000-4000-8000-000000000000")
    event = {
        "event": "transfer_succeeded",
        "account_id": account_id,
        "amount": Decimal("100.0000"),
        "attempt": 2,
    }

    result = stringify_non_json_values(None, "info", event)

    assert result == {
        "event": "transfer_succeeded",
        "account_id": "1b009611-0000-4000-8000-000000000000",
        "amount": "100.0000",
        "attempt": 2,
    }


def test_processor_output_is_json_serializable():
    """渲染后的整行必须是合法 JSON，且金额能按字符串取出（不是 ``Decimal('…')``）。"""
    event = {"event": "deposit_succeeded", "amount": Decimal("0.0001")}

    line = json.dumps(stringify_non_json_values(None, "info", event))

    assert json.loads(line)["amount"] == "0.0001"
