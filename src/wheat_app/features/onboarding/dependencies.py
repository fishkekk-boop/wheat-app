"""onboarding 依赖装配：同时需要 auth 与 funds 两个 service。"""

from typing import Annotated

from fastapi import Depends

from wheat_app.features.auth.dependencies import get_auth_service
from wheat_app.features.auth.service_auth import AuthService
from wheat_app.features.funds.dependencies import get_funds_service
from wheat_app.features.funds.service_funds import FundsService
from wheat_app.features.onboarding.service_onboarding import OnboardingService


def get_onboarding_service(
    auth: Annotated[AuthService, Depends(get_auth_service)],
    funds: Annotated[FundsService, Depends(get_funds_service)],
) -> OnboardingService:
    return OnboardingService(auth, funds)
