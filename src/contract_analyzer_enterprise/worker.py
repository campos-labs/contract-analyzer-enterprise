"""Processo de inspeção documental e recuperação de trabalhos pendentes."""

import asyncio
import logging
import sys
from uuid import UUID

from procrastinate import JobContext, PsycopgConnector, RetryStrategy
from procrastinate.exceptions import JobAborted
from psycopg import OperationalError
from psycopg_pool import PoolTimeout

from .database import open_pool
from .jobs import (
    CONTINUITY_TASK,
    FOCAL_TASK,
    INSPECTION_QUEUE,
    INSPECTION_TASK,
    InspectionJobManager,
    queue_app,
)
from .reviews import continuity, focal
from .settings import Settings
from .workspaces import process_inspection


def _inspection_retry(settings: Settings) -> RetryStrategy | bool:
    if settings.inspection_max_attempts == 1:
        return False
    return RetryStrategy(
        max_attempts=settings.inspection_max_attempts - 1,
        wait=settings.inspection_retry_delay_seconds,
        retry_exceptions=(
            OperationalError,
            PoolTimeout,
            TimeoutError,
            BlockingIOError,
            JobAborted,
        ),
    )


async def _recover_forever(
    manager: InspectionJobManager, interval_seconds: int
) -> None:
    while True:
        await manager.recover_abandoned_inspections()
        await asyncio.sleep(interval_seconds)


async def run_worker(settings: Settings) -> None:
    database_url = settings.database_url
    if not database_url:
        raise ValueError('APP_DATABASE_URL é obrigatória para o worker')

    app = queue_app(database_url, settings)
    connector = app.connector
    assert isinstance(connector, PsycopgConnector)
    manager = InspectionJobManager(connector, settings)
    app.job_manager = manager

    async with open_pool(database_url, settings) as pool, app.open_async():

        @app.task(
            name=INSPECTION_TASK,
            queue=INSPECTION_QUEUE,
            pass_context=True,
            retry=_inspection_retry(settings),
        )
        async def inspect(context: JobContext, command_id: str) -> None:
            worker_id = context.job.worker_id
            assert worker_id is not None
            try:
                await process_inspection(
                    pool,
                    settings.storage_root,
                    UUID(command_id),
                    worker_id=worker_id,
                    attempt=context.job.attempts,
                )
            except asyncio.CancelledError:
                if context.should_abort():
                    raise JobAborted from None
                raise

        @app.task(
            name=FOCAL_TASK,
            queue=INSPECTION_QUEUE,
            pass_context=True,
            retry=_inspection_retry(settings),
        )
        async def review(context: JobContext, run_id: str) -> None:
            job = context.job
            assert job.worker_id is not None
            try:
                await focal.process(
                    pool,
                    settings,
                    UUID(run_id),
                    focal.Attempt(job.id, job.worker_id, job.attempts),
                )
            except asyncio.CancelledError:
                if context.should_abort():
                    raise JobAborted from None
                raise

        @app.task(
            name=CONTINUITY_TASK,
            queue=INSPECTION_QUEUE,
            pass_context=True,
            retry=_inspection_retry(settings),
        )
        async def resume(context: JobContext, run_id: str) -> None:
            job = context.job
            assert job.worker_id is not None
            try:
                await continuity.process(
                    pool,
                    UUID(run_id),
                    focal.Attempt(job.id, job.worker_id, job.attempts),
                )
            except asyncio.CancelledError:
                if context.should_abort():
                    raise JobAborted from None
                raise

        async with asyncio.TaskGroup() as group:
            reaper = group.create_task(
                _recover_forever(
                    manager, settings.worker_reaper_interval_seconds
                )
            )
            supervisor = group.create_task(manager.supervise_transitions())
            try:
                await app.run_worker_async(
                    queues=[INSPECTION_QUEUE],
                    concurrency=settings.worker_concurrency,
                    update_heartbeat_interval=settings.worker_heartbeat_interval_seconds,
                    stalled_worker_timeout=settings.worker_stalled_after_seconds,
                    fetch_job_polling_interval=settings.worker_fetch_poll_interval_seconds,
                    shutdown_graceful_timeout=25,
                )
            finally:
                reaper.cancel()
                supervisor.cancel()


def main() -> None:
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level, format='%(levelname)s %(name)s %(message)s'
    )
    # O driver assíncrono Psycopg usa Selector no Windows.
    loop_factory = (
        asyncio.SelectorEventLoop if sys.platform == 'win32' else None
    )
    asyncio.run(run_worker(settings), loop_factory=loop_factory)


if __name__ == '__main__':
    main()
