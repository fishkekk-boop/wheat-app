"""注册编排：先建 auth 账号，再开资金账户。

为什么放在独立 feature 而不是 ``AuthService``：开户需要 ``FundsService``，写进 auth
会让 ``features/auth`` 反向依赖 ``features/funds``。顺序也不能反——先开户后建号
会留下没有用户的账户（外键会拦，但错误发生在更晚、更难解释的地方）。
"""

from wheat_app.features.auth.models import AuthSession
from wheat_app.features.auth.service_auth import AuthService
from wheat_app.features.funds.service_funds import FundsService


class OnboardingService:
    def __init__(self, auth: AuthService, funds: FundsService) -> None:
        self.auth = auth
        self.funds = funds

    async def register_with_password(
        self, *, account: str, password: str, nickname: str | None = None
    ) -> AuthSession:
        session = await self.auth.register_with_password(
            account=account, password=password, nickname=nickname
        )
        await self.funds.ensure_account(session.user.id)
        return session
