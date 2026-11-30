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
    HEARTBEAT_SECONDS,
    INSPECTION_QUEUE,
    INSPECTION_TASK,
    MAX_ATTEMPTS,
    REAPER_INTERVAL_SECONDS,
    RETRY_DELAY_SECONDS,
    STALLED_AFTER_SECONDS,
    InspectionJobManager,
    queue_app,
)
from .settings import Settings
from .workspaces import process_inspection


async def _recover_forever(manager: InspectionJobManager) -> None:
    while True:
        await manager.recover_abandoned_inspections()
        await asyncio.sleep(REAPER_INTERVAL_SECONDS)


async def run_worker(settings: Settings) -> None:
    database_url = settings.database_url
    if not database_url:
        raise ValueError('APP_DATABASE_URL é obrigatória para o worker')

    app = queue_app(database_url)
    connector = app.connector
    assert isinstance(connector, PsycopgConnector)
    manager = InspectionJobManager(connector)
    app.job_manager = manager

    async with open_pool(database_url) as pool, app.open_async():

        @app.task(
            name=INSPECTION_TASK,
            queue=INSPECTION_QUEUE,
            pass_context=True,
            retry=RetryStrategy(
                max_attempts=MAX_ATTEMPTS - 1,
                wait=RETRY_DELAY_SECONDS,
                retry_exceptions=(
                    OperationalError,
                    PoolTimeout,
                    TimeoutError,
                    BlockingIOError,
                    JobAborted,
                ),
            ),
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

        async with asyncio.TaskGroup() as group:
            reaper = group.create_task(_recover_forever(manager))
            supervisor = group.create_task(manager.supervise_transitions())
            try:
                await app.run_worker_async(
                    queues=[INSPECTION_QUEUE],
                    concurrency=1,
                    update_heartbeat_interval=HEARTBEAT_SECONDS,
                    stalled_worker_timeout=STALLED_AFTER_SECONDS,
                    fetch_job_polling_interval=1,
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
