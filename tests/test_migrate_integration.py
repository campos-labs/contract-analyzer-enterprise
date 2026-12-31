"""Regressões de concorrência e interrupção em PostgreSQL descartável."""

import os
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from contract_analyzer_enterprise.migrate import MIGRATION_LOCK

_DSN = os.getenv('CAE_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(
    not _DSN, reason='Defina CAE_TEST_DATABASE_URL em banco descartável.'
)
_COMMAND = [sys.executable, '-m', 'contract_analyzer_enterprise.migrate']
_TIMEOUT = 30


def _env(dsn):
    return {**os.environ, 'APP_DATABASE_URL': dsn, 'PYTHONUTF8': '1'}


def _run(dsn):
    return subprocess.run(
        _COMMAND,
        env=_env(dsn),
        capture_output=True,
        encoding='utf-8',
        timeout=_TIMEOUT,
        check=False,
    )


def test_busy_migrator_refuses_and_can_retry():
    with psycopg.connect(_DSN, autocommit=True) as owner:
        owner.execute('SELECT pg_advisory_lock(%s)', (MIGRATION_LOCK,))
        busy = _run(_DSN)
        assert busy.returncode == 1
        assert 'Migração em andamento' in busy.stderr
        assert 'Traceback' not in busy.stderr
    assert _run(_DSN).returncode == 0


@pytest.fixture
def empty_database():
    # Isolar o cancelamento do DDL de todos os outros testes.
    name = 'cae_migration_' + uuid4().hex
    identifier = sql.Identifier(name)
    with psycopg.connect(_DSN, autocommit=True) as admin:
        if not admin.execute(
            'SELECT rolcreatedb OR rolsuper FROM pg_roles '
            'WHERE rolname = current_user'
        ).fetchone()[0]:
            pytest.skip('O teste de interrupção exige CREATEDB.')
        admin.execute(sql.SQL('CREATE DATABASE {}').format(identifier))
        try:
            yield make_conninfo(_DSN, dbname=name)
        finally:
            admin.execute(sql.SQL('DROP DATABASE {}').format(identifier))


def _wait_for_index(observer, blocker):
    deadline = monotonic() + _TIMEOUT
    while monotonic() < deadline:
        row = observer.execute(
            """
            SELECT pid FROM pg_stat_progress_create_index
            WHERE datname = current_database()
              AND phase = 'waiting for old snapshots'
              AND %s = ANY(pg_blocking_pids(pid))
            """,
            (blocker,),
        ).fetchone()
        if row:
            return row[0]
        sleep(0.05)
    pytest.fail('O índice concorrente não aguardou o snapshot de teste.')


def test_retry_recovers_interrupted_checkpoint_index(empty_database):
    dsn = empty_database
    with psycopg.connect(dsn, autocommit=True) as observer:
        with psycopg.connect(dsn) as gate:
            gate.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            gate.execute('SELECT count(*) FROM pg_class')
            with subprocess.Popen(
                _COMMAND, env=_env(dsn), stderr=subprocess.DEVNULL
            ) as owner:
                try:
                    pid = _wait_for_index(observer, gate.info.backend_pid)
                    busy = _run(dsn)
                    assert 'Migração em andamento' in busy.stderr
                    assert observer.execute(
                        'SELECT pg_cancel_backend(%s)', (pid,)
                    ).fetchone()[0]
                    assert owner.wait(timeout=_TIMEOUT) != 0
                finally:
                    if owner.poll() is None:
                        owner.kill()

        query = """
            SELECT c.relname, i.indisvalid FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            WHERE c.relnamespace = 'cae_checkpoint'::regnamespace
              AND NOT i.indisprimary
            """
        assert False in dict(observer.execute(query)).values()
        for _ in range(2):
            result = _run(dsn)
            assert result.returncode == 0, result.stderr
            assert dict(observer.execute(query)) == {
                'checkpoints_thread_id_idx': True,
                'checkpoint_blobs_thread_id_idx': True,
                'checkpoint_writes_thread_id_idx': True,
            }
            assert observer.execute(
                "SELECT to_regclass('cae_queue.procrastinate_jobs')"
            ).fetchone()[0]
            assert observer.execute(
                'SELECT count(*) = count(DISTINCT name) AND count(*) > 0 '
                'FROM cae_domain.migrations'
            ).fetchone()[0]
