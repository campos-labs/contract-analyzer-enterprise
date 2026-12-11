"""Efeitos do orçamento sob troca da posse do job em PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from contract_analyzer_enterprise.database import open_pool
from contract_analyzer_enterprise.jobs import (
    InspectionJobManager,
    queue_app,
)
from contract_analyzer_enterprise.migrate import migrate
from contract_analyzer_enterprise.reviews.budget import (
    BudgetExhausted,
    BudgetLimits,
    CachedResult,
    Cost,
    LostLease,
    Reservation,
    ReviewBudget,
    SourceIneligible,
    Usage,
)
from contract_analyzer_enterprise.settings import Settings

TEST_DSN = os.getenv('CAE_TEST_DATABASE_URL')
_RESERVED_AND_EXITED = 22
_LIMITS = BudgetLimits(8, 12, 30, 100)
_DEBIT = Cost(5, 10, 20)
pytestmark = pytest.mark.skipif(
    not TEST_DSN,
    reason='Defina CAE_TEST_DATABASE_URL em um banco descartável.',
)


@dataclass(frozen=True, slots=True)
class Attempt:
    job_id: int
    worker_id: int
    number: int


async def _seed_catalog(connection) -> tuple[UUID, UUID, UUID]:
    author, publisher, workspace, inspection, policy = (
        uuid4() for _ in range(5)
    )
    for user in (author, publisher):
        await connection.execute(
            """
            INSERT INTO cae_domain.users (id, username, password_digest)
            VALUES (%s, %s, %s)
            """,
            (user, f'budget-{user.hex}', bytes(48)),
        )
    await connection.execute(
        """
        INSERT INTO cae_domain.workspaces (id, name, owner_id)
        VALUES (%s, 'Contrato sintético', %s)
        """,
        (workspace, author),
    )
    await connection.execute(
        """
        INSERT INTO cae_domain.inspections (
            id, workspace_id, requested_by, version, idempotency_key,
            input_sha256, job_id
        ) VALUES (%s, %s, %s, 1, %s, %s, %s)
        """,
        (
            inspection,
            workspace,
            author,
            uuid4(),
            '0' * 64,
            -(inspection.int >> 66),
        ),
    )
    await connection.execute(
        """
        INSERT INTO cae_domain.focal_policies (
            id, workspace_id, author_id, title, instruction, source_text,
            valid_from, publisher_id, published_at
        ) VALUES (
            %s, %s, %s, 'Regra', 'Instrução', 'Fonte aprovada',
            CURRENT_DATE - 1, %s, now()
        )
        """,
        (policy, workspace, author, publisher),
    )
    return author, inspection, policy


async def _seed_run(pool, queue, worker_id: int) -> tuple[UUID, UUID, Attempt]:
    run_id = uuid4()
    async with pool.connection() as connection:
        author, inspection, policy = await _seed_catalog(connection)
        job_id = await queue.configure_task(
            'reviews.focal', queue='review-budget-test', connection=connection
        ).defer_async(run_id=str(run_id))
        await connection.execute(
            """
            INSERT INTO cae_domain.focal_runs (
                id, inspection_id, requested_by, policy_id, job_id,
                idempotency_key, scope, snapshot
            ) VALUES (%s, %s, %s, %s, %s, %s, '[]', '{}')
            """,
            (run_id, inspection, author, policy, job_id, uuid4()),
        )
        await connection.execute(
            """
            UPDATE cae_queue.procrastinate_jobs
            SET status = 'doing', worker_id = %s WHERE id = %s
            """,
            (worker_id, job_id),
        )
    return run_id, policy, Attempt(job_id, worker_id, 0)


async def _change_attempt(pool, attempt: Attempt, worker_id: int) -> Attempt:
    async with pool.connection() as connection:
        await connection.execute(
            """
            UPDATE cae_queue.procrastinate_jobs
            SET worker_id = %s, attempts = attempts + 1 WHERE id = %s
            """,
            (worker_id, attempt.job_id),
        )
    return Attempt(attempt.job_id, worker_id, attempt.number + 1)


def test_budget_persists_debits_and_reuses_ready_stage_after_process_exit():
    async def exercise():
        settings = Settings(database_url=TEST_DSN)
        await migrate(TEST_DSN, settings)
        queue = queue_app(TEST_DSN, settings)
        async with open_pool(TEST_DSN, settings) as pool, queue.open_async():
            manager = InspectionJobManager(queue.connector, settings)
            first_worker = await manager.register_worker()
            next_worker = await manager.register_worker()
            run_id, policy, first = await _seed_run(pool, queue, first_worker)
            await _exercise_recovery(pool, run_id, policy, first, next_worker)

    asyncio.run(exercise(), loop_factory=asyncio.SelectorEventLoop)


async def _exercise_recovery(pool, run_id, policy, first, next_worker):
    limits, debit = _LIMITS, _DEBIT
    before = ReviewBudget(pool, run_id, first, limits)
    key = (policy,)
    ready = await before.reserve('principal', debit, policy_ids=key)
    assert isinstance(ready, Reservation)
    await before.settle(
        ready, usage=Usage(2, 3, 4), result={'evidence': ['principal']}
    )
    unfinished = await _reserve_in_child(pool, run_id, policy, first)
    resumed = await _change_attempt(pool, first, next_worker)

    with pytest.raises(LostLease):
        await before.reserve('obsoleto', debit, policy_ids=key)
    with pytest.raises(LostLease):
        await before.settle(unfinished, usage=Usage(0, 0, 0), result={})

    after = ReviewBudget(pool, run_id, resumed, limits)
    assert await after.reserve('principal', debit, policy_ids=key) == (
        CachedResult({'evidence': ['principal']})
    )
    retry = await after.reserve('anexo', debit, policy_ids=key)
    assert isinstance(retry, Reservation)
    assert retry != unfinished
    with pytest.raises(BudgetExhausted):
        await after.reserve('global', Cost(1, 1, 1), policy_ids=key)
    await after.settle(retry, usage=Usage(), result=None)

    async with pool.connection() as connection:
        cursor = await connection.execute(
            'SELECT provider_attempts FROM cae_domain.focal_runs '
            'WHERE id = %s',
            (run_id,),
        )
        assert (await cursor.fetchone())['provider_attempts'] == len((
            ready,
            unfinished,
            retry,
        ))
        await connection.execute(
            'UPDATE cae_domain.focal_policies SET withdrawn_at = now() '
            'WHERE id = %s',
            (policy,),
        )
    with pytest.raises(SourceIneligible):
        await after.reserve('principal', debit, policy_ids=key)


async def _reserve_in_child(pool, run_id, policy, first) -> Reservation:
    # Encerra um processo distinto imediatamente após confirmar a reserva.
    # O teste espera o código de saída e inspeciona o débito no PostgreSQL.
    args = [
        sys.executable,
        '-B',
        str(Path(__file__).resolve()),
        str(run_id),
        str(policy),
        str(first.job_id),
        str(first.worker_id),
        str(first.number),
    ]
    child = await asyncio.to_thread(
        subprocess.run,
        args,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert child.returncode == _RESERVED_AND_EXITED, child.stderr
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT id, completed_at FROM cae_domain.review_provider_calls
            WHERE run_id = %s AND stage = 'anexo'
            """,
            (run_id,),
        )
        row = await cursor.fetchone()
        assert row is not None
        assert row['completed_at'] is None
    return Reservation(row['id'])


@pytest.mark.parametrize(
    'limits',
    [
        BudgetLimits(0, 10, 10, 10),
        BudgetLimits(1, 0, 10, 10),
        BudgetLimits(1, 10, 0, 10),
        BudgetLimits(1, 10, 10, 0),
        BudgetLimits(1, 10, 10, 10, datetime(2020, 1, 1, tzinfo=UTC)),
    ],
    ids=['calls', 'input', 'output', 'duration', 'deadline'],
)
def test_each_budget_limit_blocks_reservation(limits):
    async def exercise():
        settings = Settings(database_url=TEST_DSN)
        await migrate(TEST_DSN, settings)
        queue = queue_app(TEST_DSN, settings)
        async with open_pool(TEST_DSN, settings) as pool, queue.open_async():
            manager = InspectionJobManager(queue.connector, settings)
            worker = await manager.register_worker()
            run_id, policy, attempt = await _seed_run(pool, queue, worker)
            budget = ReviewBudget(pool, run_id, attempt, limits)
            with pytest.raises(BudgetExhausted):
                await budget.reserve(
                    'direta', Cost(1, 1, 1), policy_ids=(policy,)
                )

    asyncio.run(exercise(), loop_factory=asyncio.SelectorEventLoop)


async def _exit_after_reservation():
    run_id, policy, *attempt_ids = sys.argv[1:]
    settings = Settings(database_url=TEST_DSN)
    async with open_pool(TEST_DSN, settings) as pool:
        budget = ReviewBudget(
            pool, UUID(run_id), Attempt(*map(int, attempt_ids)), _LIMITS
        )
        reservation = await budget.reserve(
            'anexo', _DEBIT, policy_ids=(UUID(policy),)
        )
        assert isinstance(reservation, Reservation)
        os._exit(_RESERVED_AND_EXITED)


if __name__ == '__main__':
    asyncio.run(
        _exit_after_reservation(), loop_factory=asyncio.SelectorEventLoop
    )
