"""FundsService 的规则测试：开户 / 金额校验 / 充值 / 提现 / 转账 / 幂等 / 并发。

分三层验证同一件事：
- **service 层**（本文件）：业务规则与失败路径，断言"失败时库里没有半成品"。
- **仓储层**（``test_funds_repository.py``）：SQL 语义（锁、游标、约束翻译）。
- **HTTP 层**（``test_funds_api.py``）：错误码契约与余额的序列化形状。
"""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import text

from wheat_app.core.security import hash_password
from wheat_app.features.auth.models import AuthProvider
from wheat_app.features.auth.repository_auth_sql import SQLAlchemyAuthRepository
from wheat_app.features.funds.exceptions import (
    AccountAlreadyExists,
    AccountNotActive,
    AccountNotFound,
    DuplicateIdempotencyKey,
    IdempotencyKeyReused,
    InsufficientBalance,
    InvalidAmount,
    TransferInProgress,
    TransferToSelf,
    UserNotFound,
)
from wheat_app.features.funds.models import (
    Account,
    AccountStatus,
    Currency,
    EntryCursor,
    Transfer,
    TransferStatus,
)
from wheat_app.features.funds.repository_funds import FundsRepository
from wheat_app.features.funds.repository_funds_sql import SQLAlchemyFundsRepository
from wheat_app.features.funds.service_funds import FundsService

PASSWORD = "pass12345"


# ---------------------------------------------------------------- 测试工具


async def _make_user(session, account: str = "alice"):
    return await SQLAlchemyAuthRepository(session).create_user_with_identity(
        provider=AuthProvider.PASSWORD,
        identifier=account,
        nickname=account.capitalize(),
        secret_hash=hash_password(PASSWORD),
    )


async def _seed(session, account: str = "alice") -> tuple[FundsService, Account]:
    """建一个用户 + 他的资金账户，返回接好仓储的 service。"""
    user = await _make_user(session, account)
    funds = SQLAlchemyFundsRepository(session)
    return FundsService(funds), await funds.create_account(user_id=user.id)


async def _seed_two(session) -> tuple[FundsService, Account, Account]:
    funds = SQLAlchemyFundsRepository(session)
    alice = await _make_user(session, "alice")
    bob = await _make_user(session, "bob")
    return (
        FundsService(funds),
        await funds.create_account(user_id=alice.id),
        await funds.create_account(user_id=bob.id),
    )


async def _one(session, sql: str, **params):
    return (await session.execute(text(sql), params)).scalar()


async def _count(session, table: str) -> int:
    return await _one(session, f"SELECT count(*) FROM {table}")


# ---------------------------------------------------------------- 开户


async def test_open_account_creates_active_cny_account(factory):
    """开户：状态 active、币种 CNY、user_id 指向真实用户。"""
    async with factory() as session:
        user = await _make_user(session)
        account = await SQLAlchemyFundsRepository(session).create_account(
            user_id=user.id
        )
        await session.commit()

    assert account.status is AccountStatus.ACTIVE
    assert account.currency is Currency.CNY
    assert account.user_id == user.id
    assert account.created_at == account.updated_at


async def test_open_account_twice_raises_account_already_exists(factory):
    """同一用户开第二次：仓储抛 ConflictError，service 翻成 409 语义的领域异常。"""
    async with factory() as session:
        service, _ = await _seed(session)
        user = await _make_user(session, "bob")

        with pytest.raises(AccountAlreadyExists):
            await service.open_account(user.id)
            await service.open_account(user.id)


async def test_ensure_account_is_idempotent(factory):
    """``ensure_account`` 连调两次返回同一个账户，库里只有一行。"""
    async with factory() as session:
        user = await _make_user(session)
        service = FundsService(SQLAlchemyFundsRepository(session))

        first = await service.ensure_account(user.id)
        second = await service.ensure_account(user.id)
        await session.commit()

        assert first.id == second.id
        assert await _count(session, "accounts") == 1


async def test_open_account_unknown_user_raises_user_not_found(factory):
    """用户不存在：外键 ``accounts_user_id_fkey`` → 仓储 EntityNotFound → service 翻成 UserNotFound。"""
    async with factory() as session:
        service = FundsService(SQLAlchemyFundsRepository(session))

        with pytest.raises(UserNotFound):
            await service.open_account(uuid4())

        # 仓储翻译前已 rollback，所以事务还能继续用
        assert await _count(session, "accounts") == 0


async def test_get_account_unknown_user_raises_account_not_found(factory):
    """没开户的用户查账户：AccountNotFound（404），不是返回 None。"""
    async with factory() as session:
        service = FundsService(SQLAlchemyFundsRepository(session))
        with pytest.raises(AccountNotFound):
            await service.get_account_by_user(uuid4())


async def test_frozen_account_cannot_deposit(factory):
    """冻结账户：写入前被拦成 AccountNotActive（409），不产生凭证。"""
    async with factory() as session:
        service, account = await _seed(session)
        await session.execute(
            text("UPDATE accounts SET status = 'frozen' WHERE id = :id"),
            {"id": account.id},
        )
        await session.commit()

        with pytest.raises(AccountNotActive):
            await service.deposit(
                account_id=account.id, amount=Decimal("1"), idempotency_key="dep-frozen"
            )
        await session.commit()

        assert await _count(session, "transfers") == 0


# ---------------------------------------------------------------- 金额校验


@pytest.mark.parametrize(
    ("amount", "reason"),
    [
        (Decimal("0"), "0 不是正数"),
        (Decimal("-1"), "负数"),
        (Decimal("0.00001"), "小数位超过 4"),
        (Decimal("1.23456"), "5 位小数会被 NUMERIC(19,4) 静默舍入"),
        (Decimal("1e15"), "超过 NUMERIC(19,4) 的整数部分上限"),
        (Decimal("NaN"), "非有限值（否则比较运算本身抛 InvalidOperation）"),
        (Decimal("Infinity"), "无穷大"),
    ],
)
async def test_deposit_rejects_invalid_amount_without_writing(
    factory, amount: Decimal, reason: str
):
    """非法金额一律 InvalidAmount，且不留下任何凭证/分录。"""
    async with factory() as session:
        service, account = await _seed(session)

        with pytest.raises(InvalidAmount):
            await service.deposit(
                account_id=account.id, amount=amount, idempotency_key=f"k-{amount}"
            )
        await session.commit()

        assert await _count(session, "transfers") == 0, reason
        assert await _count(session, "entries") == 0, reason


@pytest.mark.parametrize(
    "amount", [Decimal("0.0001"), Decimal("1"), Decimal("999.9999")]
)
async def test_deposit_accepts_boundary_amounts(factory, amount: Decimal):
    """4 位小数、整数、上界附近的小数都应通过。"""
    async with factory() as session:
        service, account = await _seed(session)
        await service.deposit(
            account_id=account.id, amount=amount, idempotency_key=f"k-{amount}"
        )
        await session.commit()

        assert await service.get_balance_for_user(user_id=account.user_id) == amount


# ---------------------------------------------------------------- 充值


async def test_deposit_writes_transfer_and_entry(factory):
    """充值：一条成功凭证（无转出方）+ 一条正分录，余额等于金额。"""
    async with factory() as session:
        service, account = await _seed(session)
        transfer = await service.deposit(
            account_id=account.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        await session.commit()

        assert transfer.from_account_id is None
        assert transfer.to_account_id == account.id
        assert transfer.idempotency_key == "dep-1"
        assert await service.get_balance_for_user(user_id=account.user_id) == Decimal(
            "100.0000"
        )
        assert await _one(session, "SELECT sum(amount) FROM entries") == Decimal(
            "100.0000"
        )


async def test_deposit_replay_returns_same_transfer_and_adds_money_once(factory):
    """同 key 同参数重放：返回同一笔凭证，余额只加一次。"""
    async with factory() as session:
        service, account = await _seed(session)
        first = await service.deposit(
            account_id=account.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        await session.commit()

        replay = await service.deposit(
            account_id=account.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        await session.commit()

        assert replay.id == first.id
        assert await service.get_balance_for_user(user_id=account.user_id) == Decimal(
            "100.0000"
        )
        assert await _count(session, "transfers") == 1
        assert await _count(session, "entries") == 1


async def test_deposit_same_key_different_amount_raises_reused(factory):
    """同 key 不同金额：409 IDEMPOTENCY_KEY_REUSED，余额不变。"""
    async with factory() as session:
        service, account = await _seed(session)
        await service.deposit(
            account_id=account.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        await session.commit()

        with pytest.raises(IdempotencyKeyReused):
            await service.deposit(
                account_id=account.id, amount=Decimal("200"), idempotency_key="dep-1"
            )
        await session.commit()

        assert await service.get_balance_for_user(user_id=account.user_id) == Decimal(
            "100.0000"
        )


async def test_deposit_to_unknown_account_raises_not_found(factory):
    """账户不存在：锁不到行 → AccountNotFound，不写任何凭证。"""
    async with factory() as session:
        service = FundsService(SQLAlchemyFundsRepository(session))
        with pytest.raises(AccountNotFound):
            await service.deposit(
                account_id=uuid4(), amount=Decimal("1"), idempotency_key="dep-x"
            )
        await session.commit()

        assert await _count(session, "transfers") == 0


# ---------------------------------------------------------------- 提现


async def test_withdraw_decreases_balance_with_negative_entry(factory):
    """提现：余额减少，分录为负，凭证无转入方。"""
    async with factory() as session:
        service, account = await _seed(session)
        await service.deposit(
            account_id=account.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        transfer = await service.withdraw(
            account_id=account.id, amount=Decimal("30"), idempotency_key="wd-1"
        )
        await session.commit()

        assert transfer.from_account_id == account.id
        assert transfer.to_account_id is None
        assert await service.get_balance_for_user(user_id=account.user_id) == Decimal(
            "70.0000"
        )
        assert await _one(session, "SELECT amount FROM entries WHERE amount < 0") == (
            Decimal("-30.0000")
        )


async def test_withdraw_insufficient_balance_writes_nothing(factory):
    """余额不足：抛 InsufficientBalance，库里连凭证都不能有。

    这条是「先判余额再写」的回归闸：如果有人把 create_transfer 提到余额检查之前，
    这里会看到多余的 transfers 行。
    """
    async with factory() as session:
        service, account = await _seed(session)
        await service.deposit(
            account_id=account.id, amount=Decimal("10"), idempotency_key="dep-1"
        )
        await session.commit()

        with pytest.raises(InsufficientBalance):
            await service.withdraw(
                account_id=account.id, amount=Decimal("10.01"), idempotency_key="wd-1"
            )
        await session.commit()

        assert await _count(session, "transfers") == 1  # 只有那笔充值
        assert await service.get_balance_for_user(user_id=account.user_id) == Decimal(
            "10.0000"
        )


async def test_withdraw_entire_balance_allowed(factory):
    """余额刚好等于金额：允许，余额归零（不是「小于等于」被误判）。"""
    async with factory() as session:
        service, account = await _seed(session)
        await service.deposit(
            account_id=account.id, amount=Decimal("50"), idempotency_key="dep-1"
        )
        await service.withdraw(
            account_id=account.id, amount=Decimal("50"), idempotency_key="wd-1"
        )
        await session.commit()

        assert await service.get_balance_for_user(user_id=account.user_id) == Decimal(
            "0.0000"
        )


async def test_withdraw_replay_is_idempotent(factory):
    """同 key 重放：返回同一笔凭证，余额只减一次。"""
    async with factory() as session:
        service, account = await _seed(session)
        await service.deposit(
            account_id=account.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        first = await service.withdraw(
            account_id=account.id, amount=Decimal("30"), idempotency_key="wd-1"
        )
        await session.commit()

        replay = await service.withdraw(
            account_id=account.id, amount=Decimal("30"), idempotency_key="wd-1"
        )
        await session.commit()

        assert replay.id == first.id
        assert await service.get_balance_for_user(user_id=account.user_id) == Decimal(
            "70.0000"
        )


# ---------------------------------------------------------------- 转账


async def test_transfer_moves_money_and_keeps_ledger_balanced(factory):
    """转账：两边余额正确，同一笔凭证的两条分录之和为 0（有借必有贷）。"""
    async with factory() as session:
        service, alice, bob = await _seed_two(session)
        await service.deposit(
            account_id=alice.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        transfer = await service.transfer(
            from_account_id=alice.id,
            to_account_id=bob.id,
            amount=Decimal("40"),
            idempotency_key="tr-1",
        )
        await session.commit()

        assert await service.get_balance_for_user(user_id=alice.user_id) == Decimal(
            "60.0000"
        )
        assert await service.get_balance_for_user(user_id=bob.user_id) == Decimal(
            "40.0000"
        )
        assert await _one(
            session,
            "SELECT sum(amount) FROM entries WHERE transfer_id = :t",
            t=transfer.id,
        ) == Decimal("0.0000")
        # 全库守恒：分录总和 = 系统外流入 - 系统外流出 = 100
        assert await _one(session, "SELECT sum(amount) FROM entries") == Decimal(
            "100.0000"
        )


async def test_transfer_to_self_rejected_before_locking(factory):
    """转给自己：400 TRANSFER_TO_SELF，且不产生凭证。"""
    async with factory() as session:
        service, account = await _seed(session)
        await service.deposit(
            account_id=account.id, amount=Decimal("10"), idempotency_key="dep-1"
        )
        await session.commit()

        with pytest.raises(TransferToSelf):
            await service.transfer(
                from_account_id=account.id,
                to_account_id=account.id,
                amount=Decimal("1"),
                idempotency_key="tr-1",
            )
        await session.commit()

        assert await _count(session, "transfers") == 1


async def test_transfer_insufficient_balance(factory):
    """转出方余额不足：抛 InsufficientBalance，不写凭证。"""
    async with factory() as session:
        service, alice, bob = await _seed_two(session)
        with pytest.raises(InsufficientBalance):
            await service.transfer(
                from_account_id=alice.id,
                to_account_id=bob.id,
                amount=Decimal("1"),
                idempotency_key="tr-1",
            )
        await session.commit()

        assert await _count(session, "transfers") == 0


async def test_transfer_unknown_target_raises_not_found(factory):
    """转入账户不存在：404，文案指明是转入方。"""
    async with factory() as session:
        service, alice, _ = await _seed_two(session)
        await service.deposit(
            account_id=alice.id, amount=Decimal("10"), idempotency_key="dep-1"
        )
        await session.commit()

        with pytest.raises(AccountNotFound) as err:
            await service.transfer(
                from_account_id=alice.id,
                to_account_id=uuid4(),
                amount=Decimal("1"),
                idempotency_key="tr-1",
            )
        assert "转入" in str(err.value.message)


async def test_transfer_to_frozen_account_rejected(factory):
    """转入账户被冻结：409，且不写凭证。"""
    async with factory() as session:
        service, alice, bob = await _seed_two(session)
        await service.deposit(
            account_id=alice.id, amount=Decimal("10"), idempotency_key="dep-1"
        )
        await session.execute(
            text("UPDATE accounts SET status = 'frozen' WHERE id = :id"),
            {"id": bob.id},
        )
        await session.commit()

        with pytest.raises(AccountNotActive):
            await service.transfer(
                from_account_id=alice.id,
                to_account_id=bob.id,
                amount=Decimal("1"),
                idempotency_key="tr-1",
            )
        await session.commit()

        assert await _count(session, "transfers") == 1


async def test_transfer_replay_is_idempotent(factory):
    """同 key 同参数重放：返回同一笔凭证，两边余额只变一次。"""
    async with factory() as session:
        service, alice, bob = await _seed_two(session)
        await service.deposit(
            account_id=alice.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        first = await service.transfer(
            from_account_id=alice.id,
            to_account_id=bob.id,
            amount=Decimal("40"),
            idempotency_key="tr-1",
        )
        await session.commit()

        replay = await service.transfer(
            from_account_id=alice.id,
            to_account_id=bob.id,
            amount=Decimal("40"),
            idempotency_key="tr-1",
        )
        await session.commit()

        assert replay.id == first.id
        assert await service.get_balance_for_user(user_id=alice.user_id) == Decimal(
            "60.0000"
        )
        assert await service.get_balance_for_user(user_id=bob.user_id) == Decimal(
            "40.0000"
        )


async def test_transfer_same_key_different_target_raises_reused(factory):
    """同 key 但转入方不同：409 IDEMPOTENCY_KEY_REUSED（不能把旧单当新单返回）。"""
    async with factory() as session:
        service, alice, bob = await _seed_two(session)
        carol = await SQLAlchemyFundsRepository(session).create_account(
            user_id=(await _make_user(session, "carol")).id
        )
        await service.deposit(
            account_id=alice.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        await service.transfer(
            from_account_id=alice.id,
            to_account_id=bob.id,
            amount=Decimal("10"),
            idempotency_key="tr-1",
        )
        await session.commit()

        with pytest.raises(IdempotencyKeyReused):
            await service.transfer(
                from_account_id=alice.id,
                to_account_id=carol.id,
                amount=Decimal("10"),
                idempotency_key="tr-1",
            )


# ---------------------------------------------------------------- 并发


async def test_concurrent_withdraw_cannot_overdraw(factory):
    """两个并发请求各取 100（余额 100）：只能成功一次，余额不会变成 -100。"""
    async with factory() as session:
        service, account = await _seed(session)
        await service.deposit(
            account_id=account.id, amount=Decimal("100"), idempotency_key="dep-1"
        )
        await session.commit()
        account_id = account.id

    async def attempt(key: str) -> str:
        async with factory() as session:
            service = FundsService(SQLAlchemyFundsRepository(session))
            try:
                await service.withdraw(
                    account_id=account_id,
                    amount=Decimal("100"),
                    idempotency_key=key,
                )
            except InsufficientBalance:
                await session.rollback()
                return "insufficient"
            await session.commit()
            return "ok"

    results = await asyncio.gather(attempt("wd-a"), attempt("wd-b"))

    assert sorted(results) == ["insufficient", "ok"]
    async with factory() as session:
        balance = await _one(
            session,
            "SELECT coalesce(sum(amount), 0) FROM entries WHERE account_id = :a",
            a=account_id,
        )
        withdraws = await _one(
            session,
            "SELECT count(*) FROM transfers WHERE from_account_id = :a AND to_account_id IS NULL",
            a=account_id,
        )

    assert balance == Decimal("0.0000")
    assert withdraws == 1


async def test_concurrent_deposit_same_key_adds_money_once(factory):
    """两个并发请求用同一个幂等键充值：只能入账一次，两个调用拿到同一笔凭证。"""
    async with factory() as session:
        service, account = await _seed(session)
        await session.commit()
        account_id = account.id

    async def attempt() -> str:
        async with factory() as session:
            service = FundsService(SQLAlchemyFundsRepository(session))
            transfer = await service.deposit(
                account_id=account_id,
                amount=Decimal("50"),
                idempotency_key="dep-same",
            )
            await session.commit()
            return str(transfer.id)

    first, second = await asyncio.gather(attempt(), attempt())

    assert first == second
    async with factory() as session:
        balance = await _one(
            session,
            "SELECT coalesce(sum(amount), 0) FROM entries WHERE account_id = :a",
            a=account_id,
        )
        transfers = await _count(session, "transfers")

    assert balance == Decimal("50.0000")
    assert transfers == 1


async def test_opposite_direction_transfers_do_not_deadlock(factory):
    """A→B 与 B→A 同时转账：``lock_accounts`` 按 id 排序取锁，两边都应成功而不是死锁。"""
    async with factory() as session:
        service, alice, bob = await _seed_two(session)
        await service.deposit(
            account_id=alice.id, amount=Decimal("100"), idempotency_key="dep-a"
        )
        await service.deposit(
            account_id=bob.id, amount=Decimal("100"), idempotency_key="dep-b"
        )
        await session.commit()
        alice_id, bob_id = alice.id, bob.id

    async def move(from_id, to_id, key: str) -> None:
        async with factory() as session:
            service = FundsService(SQLAlchemyFundsRepository(session))
            await service.transfer(
                from_account_id=from_id,
                to_account_id=to_id,
                amount=Decimal("30"),
                idempotency_key=key,
            )
            await session.commit()

    # 任一方向若先锁自己再锁对方，两个事务就会互相等待到超时；这里要求两边都成功。
    await asyncio.gather(
        move(alice_id, bob_id, "tr-ab"),
        move(bob_id, alice_id, "tr-ba"),
    )

    async with factory() as session:
        balances = dict(
            (
                await session.execute(
                    text(
                        "SELECT account_id, sum(amount) FROM entries GROUP BY account_id"
                    )
                )
            ).all()
        )

    # 各自 +100 初始、转出 30、转入 30 → 余额不变
    assert balances[alice_id] == Decimal("100.0000")
    assert balances[bob_id] == Decimal("100.0000")


# ---------------------------------------------------------------- 内部信号分支


class _StubRepo:
    """模拟「并发写入撞唯一键」的那一瞬间。

    ``get_transfer_by_idempotency_key`` 第一次返回 None（正常路径没查到），第二次返回
    ``existing``（另一个事务已提交，回读到了）。用它区分两个结局：回读不到 → 409
    TRANSFER_IN_PROGRESS；回读到了 → 直接把那一笔当结果返回。
    """

    def __init__(
        self,
        *,
        accounts: list[Account],
        existing: Transfer | None,
        balance: Decimal = Decimal("1000"),
    ) -> None:
        self.accounts = accounts
        self.existing = existing
        self.balance = balance
        self.reads = 0

    async def lock_accounts(self, _ids):
        return self.accounts

    async def balance_of(self, _account_id):
        return self.balance

    async def get_transfer_by_idempotency_key(self, _key):
        self.reads += 1
        return None if self.reads == 1 else self.existing

    async def create_transfer(self, **_kwargs):
        raise DuplicateIdempotencyKey(entity="Transfer", identifier="tr-race")


def _existing_transfer(
    *,
    from_account_id=None,
    to_account_id=None,
    amount: Decimal = Decimal("1"),
) -> Transfer:
    """造一笔「别人已经写成功」的凭证，用来当回读结果。

    形状必须与调用方一致：``_get_transfer`` 会比对金额和两端账户，不一致会按「同 key
    不同参数」抛 ``IdempotencyKeyReused``。
    """
    return Transfer(
        id=uuid4(),
        from_account_id=from_account_id,
        to_account_id=to_account_id,
        amount=amount,
        status=TransferStatus.SUCCEEDED,
        created_at=datetime.now(UTC),
    )


def _stub_service(repo: _StubRepo) -> FundsService:
    return FundsService(cast("FundsRepository", repo))


async def test_deposit_conflict_without_visible_row_raises_in_progress(factory):
    """撞唯一键但回读不到：另一个事务还没提交 → 409 TRANSFER_IN_PROGRESS。"""
    async with factory() as session:
        _, account = await _seed(session)
        service = _stub_service(_StubRepo(accounts=[account], existing=None))

        with pytest.raises(TransferInProgress):
            await service.deposit(
                account_id=account.id, amount=Decimal("1"), idempotency_key="tr-race"
            )


async def test_deposit_conflict_with_visible_row_returns_existing(factory):
    """撞唯一键但回读到了：那个请求已经提交，重放语义成立，直接返回它。"""
    async with factory() as session:
        _, account = await _seed(session)
        existing = _existing_transfer(to_account_id=account.id)
        service = _stub_service(_StubRepo(accounts=[account], existing=existing))

        assert (
            await service.deposit(
                account_id=account.id, amount=Decimal("1"), idempotency_key="tr-race"
            )
        ).id == existing.id


async def test_withdraw_conflict_without_visible_row_raises_in_progress(factory):
    """提现同样有并发分支：回读不到 → 409。"""
    async with factory() as session:
        _, account = await _seed(session)
        service = _stub_service(_StubRepo(accounts=[account], existing=None))

        with pytest.raises(TransferInProgress):
            await service.withdraw(
                account_id=account.id, amount=Decimal("1"), idempotency_key="wd-race"
            )


async def test_withdraw_conflict_with_visible_row_returns_existing(factory):
    """提现撞唯一键且回读到了 → 返回已有凭证，不重复扣钱。"""
    async with factory() as session:
        _, account = await _seed(session)
        existing = _existing_transfer(from_account_id=account.id)
        service = _stub_service(_StubRepo(accounts=[account], existing=existing))

        assert (
            await service.withdraw(
                account_id=account.id, amount=Decimal("1"), idempotency_key="wd-race"
            )
        ).id == existing.id


async def test_transfer_conflict_without_visible_row_raises_in_progress(factory):
    """转账并发分支：回读不到 → 409（不能重复记账）。"""
    async with factory() as session:
        service, alice, bob = await _seed_two(session)
        stub = _stub_service(_StubRepo(accounts=[alice, bob], existing=None))

        with pytest.raises(TransferInProgress):
            await stub.transfer(
                from_account_id=alice.id,
                to_account_id=bob.id,
                amount=Decimal("1"),
                idempotency_key="tr-race",
            )


async def test_transfer_conflict_with_visible_row_returns_existing(factory):
    """转账并发分支：回读到了 → 返回已有凭证，两边余额只变一次。"""
    async with factory() as session:
        _, alice, bob = await _seed_two(session)
        existing = _existing_transfer(from_account_id=alice.id, to_account_id=bob.id)
        stub = _stub_service(_StubRepo(accounts=[alice, bob], existing=existing))

        assert (
            await stub.transfer(
                from_account_id=alice.id,
                to_account_id=bob.id,
                amount=Decimal("1"),
                idempotency_key="tr-race",
            )
        ).id == existing.id


# ---------------------------------------------------------------- 流水分页


async def test_list_entries_newest_first_and_cursor_has_no_gap(factory):
    """流水按时间倒序；游标用 (created_at, id) 时同一时间戳的多行不会漏。"""
    async with factory() as session:
        service, account = await _seed(session)
        for index in range(5):
            await service.deposit(
                account_id=account.id,
                amount=Decimal(index + 1),
                idempotency_key=f"dep-{index}",
            )
        # 把前三条压成同一时间戳，专门制造 (created_at 并列) 的游标场景
        await session.execute(
            text(
                "UPDATE entries SET created_at = now() WHERE id IN "
                "(SELECT id FROM entries ORDER BY id LIMIT 3)"
            )
        )
        await session.commit()

        seen: list = []
        cursor = None
        for _ in range(10):
            page = await service.list_entries(
                account_id=account.id, limit=2, before=cursor
            )
            if not page:
                break
            seen.extend(page)
            cursor = EntryCursor(created_at=page[-1].created_at, id=page[-1].id)

        assert len(seen) == 5
        assert len({entry.id for entry in seen}) == 5
        # 严格倒序（时间相同时按 id 倒序）
        for previous, current in zip(seen, seen[1:], strict=False):
            assert (previous.created_at, previous.id) > (
                current.created_at,
                current.id,
            )
