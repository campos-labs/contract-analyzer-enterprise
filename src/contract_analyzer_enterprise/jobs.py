"""Despacho transacional e recuperação da fila de inspeções."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from procrastinate import App, PsycopgConnector
from procrastinate.jobs import Job, Status
from procrastinate.manager import JobManager
from psycopg import AsyncConnection

from .settings import Settings

INSPECTION_QUEUE = 'documents'
INSPECTION_TASK = 'documents.inspect'
FOCAL_TASK = 'reviews.focal'
CONTINUITY_TASK = 'reviews.resume'

_FINISH_JOB = 'SELECT procrastinate_finish_job_v1(%s, %s, %s)'
_RETRY_JOB = 'SELECT procrastinate_retry_job_v2(%s, %s, %s, %s, %s)'
logger = logging.getLogger(__name__)


def queue_app(database_url: str, settings: Settings) -> App:
    return App(
        connector=PsycopgConnector(
            conninfo=database_url,
            min_size=settings.queue_pool_min_size,
            max_size=settings.queue_pool_max_size,
            timeout=settings.queue_pool_acquire_timeout_seconds,
            kwargs={
                'options': '-c search_path=cae_queue,public',
                'application_name': 'cae-queue',
            },
        )
    )


async def enqueue_inspection(
    app: App,
    connection: AsyncConnection,
    command_id: UUID,
    workspace_id: UUID,
) -> int:
    return await app.configure_task(
        INSPECTION_TASK,
        queue=INSPECTION_QUEUE,
        lock=f'inspection:{workspace_id}',
        connection=connection,
    ).defer_async(command_id=str(command_id))


async def enqueue_focal(
    app: App, connection: AsyncConnection, run_id: UUID
) -> int:
    return await app.configure_task(
        FOCAL_TASK, queue=INSPECTION_QUEUE, connection=connection
    ).defer_async(run_id=str(run_id))


async def enqueue_continuity(
    app: App, connection: AsyncConnection, run_id: UUID
) -> int:
    return await app.configure_task(
        CONTINUITY_TASK,
        queue=INSPECTION_QUEUE,
        lock=f'decisions:{run_id}',
        connection=connection,
    ).defer_async(run_id=str(run_id))


class InspectionJobManager(JobManager):
    """Só permite que o dono da tentativa confirme ou reagende o job."""

    def __init__(self, connector: PsycopgConnector, settings: Settings):
        super().__init__(connector)
        self.psycopg_connector = connector
        self.settings = settings
        self._transition_failure = asyncio.get_running_loop().create_future()

    async def supervise_transitions(self) -> None:
        error = await self._transition_failure
        # Um worker saudável sem tarefa local poderia manter o job em doing
        # para sempre. Encerra o processo para o supervisor retomar o lease.
        raise RuntimeError('Falha ao persistir transição da fila.') from error

    async def finish_job(
        self, job: Job, status: Status, delete_job: bool
    ) -> None:
        await self._transition(
            job, _FINISH_JOB, (job.id, status.value, delete_job)
        )

    async def retry_job(
        self,
        job: Job,
        retry_at: datetime | None = None,
        priority: int | None = None,
        queue: str | None = None,
        lock: str | None = None,
    ) -> None:
        await self._transition(
            job,
            _RETRY_JOB,
            (job.id, retry_at or datetime.now(UTC), priority, queue, lock),
        )

    async def _transition(
        self, job: Job, statement: str, params: tuple[object, ...]
    ) -> None:
        try:
            async with self.psycopg_connector.pool.connection() as connection:
                if await self._lock_attempt(connection, job):
                    await connection.execute(statement, params)
        except Exception as error:
            if not self._transition_failure.done():
                self._transition_failure.set_result(error)
            raise

    @staticmethod
    async def _lock_attempt(connection: AsyncConnection, job: Job) -> bool:
        cursor = await connection.execute(
            """
            SELECT id FROM procrastinate_jobs
            WHERE id = %s AND status = 'doing'
              AND worker_id = %s AND attempts = %s
            FOR UPDATE
            """,
            (job.id, job.worker_id, job.attempts),
        )
        if await cursor.fetchone() is not None:
            return True
        logger.warning(
            'Confirmação ignorada após perda da tentativa do job %s', job.id
        )
        return False

    async def recover_abandoned_inspections(self) -> None:
        # O FK da fila coloca worker_id em NULL ao remover um heartbeat
        # expirado. Só então a recuperação pode adquirir o job.
        await self.prune_stalled_workers(
            self.settings.worker_stalled_after_seconds
        )
        recovered = []
        async with self.psycopg_connector.pool.connection() as connection:
            cursor = await connection.execute(
                """
                SELECT id, attempts FROM procrastinate_jobs
                WHERE queue_name = %s AND task_name IN (%s, %s, %s)
                  AND status = 'doing' AND worker_id IS NULL
                ORDER BY id LIMIT 32
                FOR UPDATE SKIP LOCKED
                """,
                (
                    INSPECTION_QUEUE,
                    INSPECTION_TASK,
                    FOCAL_TASK,
                    CONTINUITY_TASK,
                ),
            )
            for job_id, attempts in await cursor.fetchall():
                exhausted = (
                    attempts + 1 >= self.settings.inspection_max_attempts
                )
                if exhausted:
                    await connection.execute(
                        _FINISH_JOB, (job_id, 'failed', False)
                    )
                else:
                    retry_at = datetime.now(UTC) + timedelta(
                        seconds=self.settings.inspection_retry_delay_seconds
                    )
                    await connection.execute(
                        _RETRY_JOB, (job_id, retry_at, None, None, None)
                    )
                recovered.append((job_id, exhausted))
        for job_id, exhausted in recovered:
            logger.warning(
                'Job %s abandonado. %s.',
                job_id,
                'Limite de tentativas atingido' if exhausted else 'Reagendado',
            )
