"""仓储层测试：SQL 语义（行锁 / 游标 / 约束翻译 / 故障翻译）。

这里不重复业务规则（那是 ``test_funds_service.py`` 的事），只验证那些「换个写法
仍然能通过 service 测试、但线上会出事」的地方：

- 锁是**真的**加在数据库行上（而不只是函数名叫 ``lock``）；
- 游标是半开区间，并列时间戳不漏行；
- 撞唯一键/外键时翻译成哪一类错误；
- 数据库真的挂了时不能漏成 500 堆栈。
"""

from decimal import Decimal
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from wheat_app.core.exceptions import ConflictError, EntityNotFound, InfrastructureError
from wheat_app.core.security import hash_password
from wheat_app.features.auth.models import AuthProvider
from wheat_app.features.auth.repository_auth_sql import SQLAlchemyAuthRepository
from wheat_app.features.funds.exceptions import DuplicateIdempotencyKey
from wheat_app.features.funds.models import (
    Account,
    EntryCursor,
    EntryDraft,
    TransferStatus,
)
from wheat_app.features.funds.repository_funds_sql import SQLAlchemyFundsRepository


async def _user(session, account: str = "alice"):
    return await SQLAlchemyAuthRepository(session).create_user_with_identity(
        provider=AuthProvider.PASSWORD,
        identifier=account,
        nickname=account.capitalize(),
        secret_hash=hash_password("pass12345"),
    )


async def _account(session, account: str = "alice") -> Account:
    user = await _user(session, account)
    return await SQLAlchemyFundsRepository(session).create_account(user_id=user.id)


async def _deposit(
    repo: SQLAlchemyFundsRepository,
    account: Account,
    amount: str,
    key: str | None,
) -> None:
    """用仓储直接写一笔充值（一条凭证 + 一条正分录），供游标/余额用例造数据。"""
    transfer = await repo.create_transfer(
        from_account_id=None,
        to_account_id=account.id,
        amount=Decimal(amount),
        status=TransferStatus.SUCCEEDED,
        idempotency_key=key,
    )
    await repo.create_entries(
        transfer_id=transfer.id,
        drafts=[EntryDraft(account_id=account.id, amount=Decimal(amount))],
    )


# ---------------------------------------------------------------- 开户


async def test_create_account_returns_persisted_row(factory):
    """返回的是库里的真实行：id / created_at / updated_at 都有值且相等。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        user = await _user(session)
        account = await repo.create_account(user_id=user.id)
        await session.commit()

        assert account.user_id == user.id
        assert account.created_at is not None
        assert account.created_at == account.updated_at
        assert await repo.get_account(account.id) is not None


async def test_create_account_duplicate_user_translates_conflict(factory):
    """同一用户开第二个账户撞 ``accounts_user_id_key`` → ConflictError（4xx 素材）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        user = await _user(session)
        await repo.create_account(user_id=user.id)

        with pytest.raises(ConflictError):
            await repo.create_account(user_id=user.id)


async def test_create_account_unknown_user_translates_entity_not_found(factory):
    """用户不存在撞 ``accounts_user_id_fkey`` → EntityNotFound，且带上了那个 id。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        user_id = uuid4()

        with pytest.raises(EntityNotFound) as err:
            await repo.create_account(user_id=user_id)

        assert err.value.entity_id == user_id


async def test_get_account_returns_none_for_unknown(factory):
    """查不到返回 None（service 才负责翻成 404）。"""
    async with factory() as session:
        assert await SQLAlchemyFundsRepository(session).get_account(uuid4()) is None


async def test_get_account_by_user_id(factory):
    """按用户 id 查账户：没开户返回 None，开户后能查到同一个账户。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        user = await _user(session)
        assert await repo.get_account_by_user_id(user.id) is None

        account = await repo.create_account(user_id=user.id)
        found = await repo.get_account_by_user_id(user.id)

        assert found is not None
        assert found.id == account.id


# ---------------------------------------------------------------- 行锁


async def test_lock_accounts_dedupes_and_sorts_by_id(factory):
    """重复 id 只返回一行；返回顺序按 id 升序（加锁顺序固定才不会互相死锁）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        first = await _account(session, "alice")
        second = await _account(session, "bob")
        await session.commit()

        rows = await repo.lock_accounts([second.id, first.id, second.id])

        assert [row.id for row in rows] == sorted([first.id, second.id])


async def test_lock_accounts_ignores_missing_ids(factory):
    """不存在的账户不抛异常（API 契约：返回实际拿到的行，由调用方判数量）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)
        await session.commit()

        rows = await repo.lock_accounts([account.id, uuid4()])

        assert [row.id for row in rows] == [account.id]
        assert await repo.lock_accounts([]) == []


async def test_lock_accounts_really_blocks_second_writer(factory):
    """锁是真的：另一个事务拿同一行会被阻塞，直到 ``lock_timeout`` 超时。

    反证法比断言 SQL 文本可靠——如果实现退化成普通 ``SELECT``，第二个事务会立刻返回，
    这里就不会抛 ``InfrastructureError``。
    """
    async with factory() as holder:
        repo = SQLAlchemyFundsRepository(holder)
        account = await _account(holder)
        await holder.commit()
        await repo.lock_accounts([account.id])

        async with factory() as waiter:
            waiter_repo = SQLAlchemyFundsRepository(waiter)
            # 只让这一个事务等 100ms，避免测试卡死
            await waiter.execute(text("SET LOCAL lock_timeout = '100ms'"))

            with pytest.raises(InfrastructureError):
                await waiter_repo.lock_accounts([account.id])

        await holder.rollback()


# ---------------------------------------------------------------- 余额


async def test_balance_of_empty_account_is_zero_with_scale(factory):
    """无分录时返回 4 位小数的 0.0000（不是 int 0，否则响应里的字符串会变 "0"）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)

        balance = await repo.balance_of(account.id)

        assert balance == Decimal("0.0000")
        assert str(balance) == "0.0000"


async def test_balance_of_sums_entries(factory):
    """余额 = 该账户全部分录之和（正负都算）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)
        await _deposit(repo, account, "100", "dep-1")
        await _deposit(repo, account, "25.5", "dep-2")

        assert await repo.balance_of(account.id) == Decimal("125.5000")


# ---------------------------------------------------------------- 凭证


async def test_create_transfer_returns_db_generated_fields(factory):
    """``created_at`` 由数据库默认值生成并随 INSERT 带回（不是 None）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)

        transfer = await repo.create_transfer(
            from_account_id=None,
            to_account_id=account.id,
            amount=Decimal("10"),
            status=TransferStatus.SUCCEEDED,
            idempotency_key="dep-1",
            memo="首充",
        )

        assert transfer.created_at is not None
        assert transfer.memo == "首充"
        assert transfer.idempotency_key == "dep-1"


async def test_create_transfer_duplicate_key_translates_duplicate(factory):
    """撞 ``transfers_idempotency_key_key`` → DuplicateIdempotencyKey（内部信号，不是 409 出口）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)
        await _deposit(repo, account, "10", "same-key")

        with pytest.raises(DuplicateIdempotencyKey) as err:
            await repo.create_transfer(
                from_account_id=None,
                to_account_id=account.id,
                amount=Decimal("10"),
                status=TransferStatus.SUCCEEDED,
                idempotency_key="same-key",
            )

        assert err.value.error_code == "DUPLICATE_IDEMPOTENCY_KEY"


async def test_create_transfer_unknown_source_account_translates_not_found(factory):
    """转出账户不存在 → EntityNotFound，``entity_id`` 是那个账户 id（不是调试字符串）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        destination = await _account(session)
        missing = uuid4()

        with pytest.raises(EntityNotFound) as err:
            await repo.create_transfer(
                from_account_id=missing,
                to_account_id=destination.id,
                amount=Decimal("1"),
                status=TransferStatus.SUCCEEDED,
                idempotency_key="tr-1",
            )

        assert err.value.entity_id == missing


async def test_get_transfer_by_idempotency_key(factory):
    """幂等键不存在返回 None；写入后能按同一个键取回。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)

        assert await repo.get_transfer_by_idempotency_key("dep-1") is None

        created = await repo.create_transfer(
            from_account_id=None,
            to_account_id=account.id,
            amount=Decimal("10"),
            status=TransferStatus.SUCCEEDED,
            idempotency_key="dep-1",
        )
        found = await repo.get_transfer_by_idempotency_key("dep-1")

        assert found is not None
        assert found.id == created.id


# ---------------------------------------------------------------- 分录


async def test_create_entries_returns_ids_and_timestamps(factory):
    """一次 flush 写入多条分录，且每条都带回 id / created_at。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        alice = await _account(session, "alice")
        bob = await _account(session, "bob")
        transfer = await repo.create_transfer(
            from_account_id=alice.id,
            to_account_id=bob.id,
            amount=Decimal("40"),
            status=TransferStatus.SUCCEEDED,
            idempotency_key="tr-1",
        )

        entries = await repo.create_entries(
            transfer_id=transfer.id,
            drafts=[
                EntryDraft(account_id=alice.id, amount=Decimal("-40")),
                EntryDraft(account_id=bob.id, amount=Decimal("40")),
            ],
        )

        assert len(entries) == 2
        assert all(entry.id is not None for entry in entries)
        assert all(entry.created_at is not None for entry in entries)
        assert sum(entry.amount for entry in entries) == Decimal("0")
        # 同一事务里两条分录的时间戳相同——这正是游标必须带 id 的原因
        assert entries[0].created_at == entries[1].created_at


# ---------------------------------------------------------------- 流水分页


async def test_list_entries_newest_first(factory):
    """默认按创建时间倒序（最新的在最前）。

    时间戳显式错开：``now()`` 是**事务开始时间**，同一事务里连插三笔会得到同一个
    时间戳，顺序只能靠 uuid 主键，测不出「按时间排」这个承诺。
    """
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)
        await _deposit(repo, account, "1", "dep-1")
        await _deposit(repo, account, "2", "dep-2")
        await _deposit(repo, account, "3", "dep-3")
        await session.execute(
            text(
                "UPDATE entries SET created_at = now() - ((10 - amount)::text || ' seconds')::interval"
            )
        )

        entries = await repo.list_entries(account.id, limit=10, before=None)

        assert [entry.amount for entry in entries] == [
            Decimal("3.0000"),
            Decimal("2.0000"),
            Decimal("1.0000"),
        ]


async def test_list_entries_cursor_is_half_open_and_has_no_gap(factory):
    """游标 (created_at, id) 半开：不含游标行，且并列时间戳的行不会被跳过。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)
        for index in range(5):
            await _deposit(repo, account, str(index + 1), f"dep-{index}")
        # 把 5 条压成同一时间戳，制造「只用时间做游标会漏行」的场景
        await session.execute(text("UPDATE entries SET created_at = now()"))

        seen: list = []
        cursor: EntryCursor | None = None
        while True:
            page = await repo.list_entries(account.id, limit=2, before=cursor)
            if not page:
                break
            assert cursor is None or all(
                (entry.created_at, entry.id) < (cursor.created_at, cursor.id)
                for entry in page
            )
            seen.extend(page)
            cursor = EntryCursor(created_at=page[-1].created_at, id=page[-1].id)

        assert len(seen) == 5
        assert len({entry.id for entry in seen}) == 5


async def test_list_entries_clamps_limit(factory):
    """limit 被夹到 1..200：传 0 不会返回空页（否则前端会以为没数据）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        account = await _account(session)
        await _deposit(repo, account, "1", "dep-1")

        assert len(await repo.list_entries(account.id, limit=0, before=None)) == 1


# ---------------------------------------------------------------- 故障翻译


class _BrokenSession:
    """任何真实 I/O 都失败，用来验证 ``except SQLAlchemyError`` 分支。"""

    def add(self, _obj: object) -> None:
        return None

    def add_all(self, _objs: object) -> None:
        return None

    async def flush(self) -> None:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    async def execute(self, *_args: object, **_kwargs: object) -> None:
        raise OperationalError("SELECT", {}, Exception("connection lost"))

    async def get(self, *_args: object, **_kwargs: object) -> None:
        raise OperationalError("SELECT", {}, Exception("connection lost"))

    async def rollback(self) -> None:
        return None


def _broken_repo() -> SQLAlchemyFundsRepository:
    return SQLAlchemyFundsRepository(cast(AsyncSession, _BrokenSession()))


async def test_repository_translates_db_failure_to_infrastructure_error(
    factory,
):
    """数据库故障一律 5xx（InfrastructureError），不能把驱动异常漏给上层。"""
    repo = _broken_repo()

    with pytest.raises(InfrastructureError):
        await repo.create_account(user_id=uuid4())
    with pytest.raises(InfrastructureError):
        await repo.get_account(uuid4())
    with pytest.raises(InfrastructureError):
        await repo.get_account_by_user_id(uuid4())
    with pytest.raises(InfrastructureError):
        await repo.lock_accounts([uuid4()])
    with pytest.raises(InfrastructureError):
        await repo.balance_of(uuid4())
    with pytest.raises(InfrastructureError):
        await repo.create_transfer(
            from_account_id=None,
            to_account_id=uuid4(),
            amount=Decimal("1"),
            status=TransferStatus.SUCCEEDED,
        )
    with pytest.raises(InfrastructureError):
        await repo.create_entries(transfer_id=uuid4(), drafts=[])
    with pytest.raises(InfrastructureError):
        await repo.get_transfer_by_idempotency_key("k")
    with pytest.raises(InfrastructureError):
        await repo.list_entries(uuid4(), limit=10, before=None)


async def test_create_transfer_unknown_destination_translates_not_found(factory):
    """转入账户不存在 → EntityNotFound（两条 FK 都要翻译，不能只翻转出方）。"""
    async with factory() as session:
        repo = SQLAlchemyFundsRepository(session)
        source = await _account(session)
        missing = uuid4()

        with pytest.raises(EntityNotFound) as err:
            await repo.create_transfer(
                from_account_id=source.id,
                to_account_id=missing,
                amount=Decimal("1"),
                status=TransferStatus.SUCCEEDED,
                idempotency_key="tr-1",
            )

        assert err.value.entity_id == missing


class _ConflictSession:
    """flush 抛一个「认不出来」的 IntegrityError，验证兜底分支。"""

    def add(self, _obj: object) -> None:
        return None

    def add_all(self, _objs: object) -> None:
        return None

    async def flush(self) -> None:
        raise IntegrityError("INSERT", {}, Exception("no constraint in this fake"))

    async def execute(self, *_args: object, **_kwargs: object) -> None:
        raise IntegrityError("SELECT", {}, Exception("no constraint in this fake"))

    async def rollback(self) -> None:
        return None


async def test_unknown_constraint_violation_becomes_infrastructure_error(factory):
    """认不出的约束违反一律 500：宁可暴露 bug，也不翻译成可能误导用户的 4xx。"""
    repo = SQLAlchemyFundsRepository(cast(AsyncSession, _ConflictSession()))

    with pytest.raises(InfrastructureError):
        await repo.create_account(user_id=uuid4())
    with pytest.raises(InfrastructureError):
        await repo.create_transfer(
            from_account_id=None,
            to_account_id=uuid4(),
            amount=Decimal("1"),
            status=TransferStatus.SUCCEEDED,
        )
