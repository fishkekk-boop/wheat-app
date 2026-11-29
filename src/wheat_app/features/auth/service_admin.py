"""管理员操作：目前只有软删除用户。"""

from uuid import UUID

import structlog

from wheat_app.core.exceptions import Forbidden
from wheat_app.features.auth.exceptions import UserNotFound
from wheat_app.features.auth.models import User, UserRole, UserStatus
from wheat_app.features.auth.repository_auth import AuthRepository

logger = structlog.get_logger(__name__)


class AdminService:
    """需要管理员权限的用例；权限判定也在这里，路由只做参数校验。"""

    def __init__(self, auth_repo: AuthRepository) -> None:
        self.auth_repo = auth_repo

    async def delete_user(self, user_id: UUID, operator: User) -> None:
        """软删除用户：状态改 ``DELETED``，并给登录标识加后缀腾出唯一键。

        为什么是软删除：注册记录是审计/申诉依据，物理删除后"同名可重新注册"
        就变成了不可追溯的覆盖。给标识加 ``_deleted_<id>`` 后缀是为了释放唯一
        约束，让同一个账号名可以重新注册。
        """
        if operator.role is not UserRole.ADMIN:
            logger.warning(
                "delete_user_failed",
                operator_id=str(operator.id),
                reason="forbidden",
            )
            raise Forbidden()
        if operator.id == user_id:
            logger.warning(
                "delete_user_failed", operator_id=str(operator.id), reason="self_delete"
            )
            raise Forbidden("不能删除自己")

        user = await self.auth_repo.get_user_by_id(user_id)
        if user is None:
            raise UserNotFound()

        user.status = UserStatus.DELETED
        identities = await self.auth_repo.get_identities_by_user_id(user_id)
        for identity in identities:
            identity.identifier = f"{identity.identifier}_deleted_{identity.id}"
            await self.auth_repo.update_identity(identity)
        await self.auth_repo.update_user(user)

        logger.info(
            "delete_user_success",
            operator_id=str(operator.id),
            deleted_user_id=str(user_id),
            identity_count=len(identities),
        )
