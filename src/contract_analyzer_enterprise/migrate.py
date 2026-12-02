"""Instala as migrações da aplicação em um processo separado."""

import asyncio
from importlib.resources import files

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from .database import checkpoint_conninfo
from .jobs import queue_app
from .settings import Settings

_MIGRATION_LOCK = 1100646


async def _domain(connection: psycopg.AsyncConnection) -> None:
    await connection.execute('CREATE SCHEMA IF NOT EXISTS cae_domain')
    await connection.execute("""
        CREATE TABLE IF NOT EXISTS cae_domain.migrations (
            name text PRIMARY KEY,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
        """)
    cursor = await connection.execute('SELECT name FROM cae_domain.migrations')
    applied = {name for (name,) in await cursor.fetchall()}
    migration_dir = files('contract_analyzer_enterprise').joinpath(
        'migrations'
    )
    for migration in sorted(
        migration_dir.iterdir(), key=lambda item: item.name
    ):
        if not migration.name.endswith('.sql') or migration.name in applied:
            continue
        async with connection.transaction():
            await connection.execute(migration.read_text(encoding='utf-8'))
            await connection.execute(
                'INSERT INTO cae_domain.migrations (name) VALUES (%s)',
                (migration.name,),
            )


async def migrate(database_url: str, settings: Settings) -> None:
    async with await psycopg.AsyncConnection.connect(
        database_url, autocommit=True
    ) as connection:
        # A conexão mantém o lock até o fim da migração dos três schemas.
        await connection.execute(
            'SELECT pg_advisory_lock(%s)', (_MIGRATION_LOCK,)
        )
        await _domain(connection)
        await connection.execute('CREATE SCHEMA IF NOT EXISTS cae_queue')
        cursor = await connection.execute(
            "SELECT to_regclass('cae_queue.procrastinate_jobs')"
        )
        if (await cursor.fetchone())[0] is None:
            queue = queue_app(database_url, settings)
            async with queue.open_async():
                await queue.schema_manager.apply_schema_async()
        await connection.execute('CREATE SCHEMA IF NOT EXISTS cae_checkpoint')
        async with AsyncPostgresSaver.from_conn_string(
            checkpoint_conninfo(database_url)
        ) as saver:
            await saver.setup()


def main() -> None:
    settings = Settings()
    if not (database_url := settings.database_url):
        raise SystemExit('Configure APP_DATABASE_URL para executar migrações.')
    asyncio.run(
        migrate(database_url, settings), loop_factory=asyncio.SelectorEventLoop
    )
    print('Migrações aplicadas.')


if __name__ == '__main__':
    main()
