"""资金 HTTP 层。

当前只开放查询（余额）；充值/提现/转账的 service 已实现，但接口等结算与风控规则
确定后再暴露，避免先出一个改不动的契约。
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from wheat_app.features.auth.dependencies import CurrentUser
from wheat_app.features.funds.dependencies import get_funds_service
from wheat_app.features.funds.schemas import BalanceResponse
from wheat_app.features.funds.service_funds import FundsService

router = APIRouter(prefix="/funds", tags=["funds"])


@router.get(
    "/me/balance",
    status_code=200,
    response_model=BalanceResponse,
    summary="获取用户余额",
)
async def get_balance(
    service: Annotated[FundsService, Depends(get_funds_service)],
    current_user: CurrentUser,
) -> BalanceResponse:
    return BalanceResponse(
        balance=await service.get_balance_for_user(user_id=current_user.id)
    )
