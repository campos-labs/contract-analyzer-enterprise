"""Instala as migrações da aplicação em um processo separado."""

import asyncio
from importlib.resources import files

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import sql

from .database import checkpoint_conninfo
from .jobs import queue_app
from .settings import Settings

MIGRATION_LOCK = 1100646
# Índices concorrentes instalados por langgraph-checkpoint-postgres 3.2.1.
_CHECKPOINT_TABLES = ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes')


class MigrationError(RuntimeError):
    """Migração não concluída, com orientação para o operador."""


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


async def _check_indexes(connection: psycopg.AsyncConnection) -> None:
    # CREATE INDEX CONCURRENTLY interrompido pode deixar um índice inválido.
    # O IF NOT EXISTS do saver verifica apenas o nome na próxima execução.
    for table in _CHECKPOINT_TABLES:
        name = f'{table}_thread_id_idx'
        cursor = await connection.execute(
            """
            SELECT indisvalid FROM pg_index
            WHERE indexrelid = to_regclass(%s) AND indrelid = to_regclass(%s)
            """,
            (f'cae_checkpoint.{name}', f'cae_checkpoint.{table}'),
        )
        row = await cursor.fetchone()
        if row is None:
            raise MigrationError(
                f'Índice {name} ausente ou incompatível. Confira o schema '
                'cae_checkpoint antes de repetir a migração.'
            )
        if not row[0]:
            # Durante a inicialização, antes de liberar API e worker.
            async with connection.transaction():
                await connection.execute("SET LOCAL lock_timeout = '5s'")
                await connection.execute(
                    sql.SQL('REINDEX INDEX {}').format(
                        sql.Identifier('cae_checkpoint', name)
                    )
                )


async def migrate(database_url: str, settings: Settings) -> None:
    async with await psycopg.AsyncConnection.connect(
        database_url, autocommit=True
    ) as connection:
        # Aguardar dentro do SELECT retém um snapshot que pode bloquear
        # o CREATE INDEX CONCURRENTLY do saver em outra conexão.
        cursor = await connection.execute(
            'SELECT pg_try_advisory_lock(%s)', (MIGRATION_LOCK,)
        )
        if not (await cursor.fetchone())[0]:
            raise MigrationError(
                'Migração em andamento. Aguarde o término e tente novamente.'
            )
        # A sessão mantém o lock dos três schemas até a desconexão.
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
        try:
            await _check_indexes(connection)
        except psycopg.errors.LockNotAvailable as error:
            raise MigrationError(
                'Índice ocupado. Pause os escritores e repita a migração.'
            ) from error


def main() -> None:
    settings = Settings()
    if not (database_url := settings.database_url):
        raise SystemExit('Configure APP_DATABASE_URL para executar migrações.')
    try:
        asyncio.run(
            migrate(database_url, settings),
            loop_factory=asyncio.SelectorEventLoop,
        )
    except MigrationError as error:
        raise SystemExit(str(error)) from None
    print('Migrações aplicadas.')


if __name__ == '__main__':
    main()
