"""Conexões PostgreSQL da aplicação e do armazenamento de checkpoints."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .settings import Settings


def checkpoint_conninfo(database_url: str) -> str:
    return make_conninfo(
        database_url, options='-csearch_path=cae_checkpoint,public'
    )


@asynccontextmanager
async def open_pool(
    database_url: str, settings: Settings
) -> AsyncIterator[AsyncConnectionPool]:
    # A conexão de negócio também precisa enxergar o schema da fila para
    # que o Procrastinate nunca precise abrir outra transação para defer.
    pool = AsyncConnectionPool(
        make_conninfo(database_url, options='-csearch_path=cae_queue,public'),
        kwargs={'row_factory': dict_row},
        open=False,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        timeout=settings.db_pool_acquire_timeout_seconds,
    )
    await pool.open()
    try:
        await pool.wait(timeout=settings.db_pool_startup_timeout_seconds)
        yield pool
    finally:
        await pool.close()
