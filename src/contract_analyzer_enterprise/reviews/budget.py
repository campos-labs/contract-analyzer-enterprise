"""Reserva e contabilização de chamadas da revisão no PostgreSQL."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from psycopg.types.json import Jsonb


class BudgetExhausted(RuntimeError):
    """A revisão não tem saldo suficiente para iniciar a chamada."""


class LostLease(RuntimeError):
    """A tentativa atual perdeu a posse da tarefa."""


class SourceIneligible(RuntimeError):
    """Uma fonte dependente ficou indisponível para a avaliação."""


class AttemptOwner(Protocol):
    @property
    def job_id(self) -> int: ...

    @property
    def worker_id(self) -> int: ...

    @property
    def number(self) -> int: ...


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    max_calls: int
    max_input_tokens: int
    max_output_tokens: int
    max_milliseconds: int
    deadline: datetime | None = None


@dataclass(frozen=True, slots=True)
class Cost:
    input_tokens: int
    output_tokens: int
    milliseconds: int


@dataclass(frozen=True, slots=True)
class Usage:
    # Sem contagem confiável, o débito conservador permanece.
    input_tokens: int | None = None
    output_tokens: int | None = None
    milliseconds: int | None = None


@dataclass(frozen=True, slots=True)
class Reservation:
    id: int


@dataclass(frozen=True, slots=True)
class CachedResult:
    result: dict


async def lock_run(connection, run_id: UUID, attempt: AttemptOwner):
    cursor = await connection.execute(
        """
        SELECT r.* FROM cae_domain.focal_runs r
        JOIN cae_queue.procrastinate_jobs j ON j.id = r.job_id
        WHERE r.id = %s AND r.result IS NULL AND j.id = %s
          AND j.status = 'doing' AND j.worker_id = %s AND j.attempts = %s
        FOR UPDATE OF j, r
        """,
        (run_id, attempt.job_id, attempt.worker_id, attempt.number),
    )
    return await cursor.fetchone()


async def _check_sources(connection, inspection_id, policy_ids) -> None:
    cursor = await connection.execute(
        """
        SELECT p.id
        FROM cae_domain.focal_policies p
        JOIN cae_domain.inspections i ON i.workspace_id = p.workspace_id
        WHERE i.id = %s AND p.id = ANY(%s::uuid[])
          AND p.published_at IS NOT NULL AND p.withdrawn_at IS NULL
          AND p.valid_from <= (clock_timestamp() AT TIME ZONE 'UTC')::date
          AND (p.valid_until IS NULL
               OR p.valid_until > (clock_timestamp() AT TIME ZONE 'UTC')::date)
        ORDER BY p.id FOR SHARE OF p
        """,
        (inspection_id, list(policy_ids)),
    )
    if {row['id'] for row in await cursor.fetchall()} != set(policy_ids):
        raise SourceIneligible('Fonte inelegível antes do envio.')


class ReviewBudget:
    def __init__(
        self, pool, run_id: UUID, attempt: AttemptOwner, limits: BudgetLimits
    ) -> None:
        self.pool = pool
        self.run_id = run_id
        self.attempt = attempt
        self.limits = limits

    async def require_sources(self, policy_ids: tuple[UUID, ...]) -> None:
        async with self.pool.connection() as connection:
            run = await self._owned_run(connection)
            await _check_sources(connection, run['inspection_id'], policy_ids)

    async def reserve(
        self,
        stage: str,
        cost: Cost,
        *,
        policy_ids: tuple[UUID, ...],
    ) -> Reservation | CachedResult:
        policies = tuple(sorted(set(policy_ids)))
        async with self.pool.connection() as connection:
            run = await self._owned_run(connection)
            await _check_sources(connection, run['inspection_id'], policies)
            cursor = await connection.execute(
                """
                SELECT result FROM cae_domain.review_provider_calls
                WHERE run_id = %s AND stage = %s AND result IS NOT NULL
                  AND policy_ids = %s::uuid[]
                ORDER BY id DESC LIMIT 1
                """,
                (self.run_id, stage, list(policies)),
            )
            if completed := await cursor.fetchone():
                return CachedResult(completed['result'])
            await self._check_limit(connection, run['provider_attempts'], cost)
            cursor = await connection.execute(
                """
                INSERT INTO cae_domain.review_provider_calls (
                    run_id, stage, policy_ids, worker_id, job_attempt,
                    reserved_input_tokens, reserved_output_tokens,
                    reserved_milliseconds
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    self.run_id,
                    stage,
                    list(policies),
                    self.attempt.worker_id,
                    self.attempt.number,
                    cost.input_tokens,
                    cost.output_tokens,
                    cost.milliseconds,
                ),
            )
            row = await cursor.fetchone()
            await connection.execute(
                """
                UPDATE cae_domain.focal_runs
                SET provider_attempts = provider_attempts + 1 WHERE id = %s
                """,
                (self.run_id,),
            )
            return Reservation(row['id'])

    async def settle(
        self,
        reservation: Reservation,
        *,
        usage: Usage,
        result: dict | None,
    ) -> None:
        async with self.pool.connection() as connection:
            await self._owned_run(connection)
            cursor = await connection.execute(
                """
                UPDATE cae_domain.review_provider_calls
                SET completed_at = clock_timestamp(),
                    input_tokens = %s, output_tokens = %s, milliseconds = %s,
                    result = %s
                WHERE id = %s AND run_id = %s AND completed_at IS NULL
                  AND worker_id = %s AND job_attempt = %s
                """,
                (
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.milliseconds,
                    Jsonb(result) if result is not None else None,
                    reservation.id,
                    self.run_id,
                    self.attempt.worker_id,
                    self.attempt.number,
                ),
            )
            if cursor.rowcount != 1:
                raise LostLease('Reserva indisponível para esta tentativa.')

    async def _owned_run(self, connection):
        run = await lock_run(connection, self.run_id, self.attempt)
        if run is None:
            raise LostLease('Tentativa perdeu a posse do job.')
        return run

    async def _check_limit(self, connection, already_started: int, cost: Cost):
        cursor = await connection.execute(
            """
            SELECT clock_timestamp() AS now,
                   COALESCE(SUM(COALESCE(input_tokens, reserved_input_tokens)),
                            0) AS input,
                   COALESCE(
                       SUM(COALESCE(output_tokens, reserved_output_tokens)), 0
                   ) AS output,
                   COALESCE(SUM(COALESCE(milliseconds, reserved_milliseconds)),
                            0) AS elapsed
            FROM cae_domain.review_provider_calls WHERE run_id = %s
            """,
            (self.run_id,),
        )
        spent = await cursor.fetchone()
        limits = self.limits
        if (
            already_started >= limits.max_calls
            or spent['input'] + cost.input_tokens > limits.max_input_tokens
            or spent['output'] + cost.output_tokens > limits.max_output_tokens
            or spent['elapsed'] + cost.milliseconds > limits.max_milliseconds
        ):
            raise BudgetExhausted('Orçamento do modelo esgotado.')
        if limits.deadline is not None:
            remaining = limits.deadline - spent['now']
            if remaining.total_seconds() * 1000 < cost.milliseconds:
                raise BudgetExhausted('Prazo da revisão esgotado.')
