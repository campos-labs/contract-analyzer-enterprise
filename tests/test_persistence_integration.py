"""Critérios da #11 contra PostgreSQL real e processos separados."""

import asyncio
import os
import subprocess
import sys
from contextlib import contextmanager
from hashlib import sha256
from http import HTTPStatus
from secrets import token_bytes
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
import pytest
from docx_helpers import ATTACHMENT, PRIMARY, rewrite_body
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command, interrupt
from procrastinate import PsycopgConnector
from procrastinate.jobs import Status
from psycopg import sql

from contract_analyzer_enterprise import identity, workspaces
from contract_analyzer_enterprise.app import app
from contract_analyzer_enterprise.database import (
    checkpoint_conninfo,
    open_pool,
)
from contract_analyzer_enterprise.jobs import (
    INSPECTION_QUEUE,
    MAX_ATTEMPTS,
    InspectionJobManager,
    queue_app,
)
from contract_analyzer_enterprise.migrate import migrate

TEST_DSN = os.getenv('CAE_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(
    not TEST_DSN,
    reason='Defina CAE_TEST_DATABASE_URL em um banco descartável.',
)
PASSWORD = 'uma-senha-sintetica-de-integracao'
BASE = '/api/v1/workspaces'


def _run(coroutine):
    return asyncio.run(coroutine, loop_factory=asyncio.SelectorEventLoop)


@pytest.fixture(scope='module')
def dsn():
    _run(migrate(TEST_DSN))
    _run(migrate(TEST_DSN))
    return TEST_DSN


@pytest.fixture
def database(dsn):
    with psycopg.connect(
        dsn, autocommit=True, options='-csearch_path=cae_queue,public'
    ) as connection:
        yield connection


def _account(database):
    username = f'review-{uuid4().hex}'
    hashed = identity._password_digest(PASSWORD.encode(), token_bytes(16))
    database.execute(
        'INSERT INTO cae_domain.users (id, username, password_digest) '
        'VALUES (%s, %s, %s)',
        (uuid4(), username, hashed),
    )
    return username


@pytest.fixture
def client(dsn, tmp_path, monkeypatch):
    monkeypatch.setenv('APP_DATABASE_URL', dsn)
    monkeypatch.setenv('APP_STORAGE_ROOT', str(tmp_path))
    monkeypatch.setenv('APP_SESSION_COOKIE_SECURE', 'true')
    with TestClient(
        app,
        base_url='https://testserver',
        backend_options={'loop_factory': asyncio.SelectorEventLoop},
        raise_server_exceptions=False,
        client=(f'test-{uuid4().hex}', 50000),
    ) as http:
        yield http


def _login(client, username):
    response = client.post(
        '/api/v1/auth/login',
        headers={'X-Login-Intent': 'login'},
        json={'username': username, 'password': PASSWORD},
    )
    assert response.status_code == HTTPStatus.OK, response.text
    cookie = response.headers['Set-Cookie']
    assert all(word in cookie for word in ('__Host-', 'HttpOnly', 'Secure'))
    return {'X-CSRF-Token': response.json()['csrf_token']}


def _create(client, headers):
    response = client.post(BASE, headers=headers, json={'name': 'Contrato'})
    assert response.status_code == HTTPStatus.CREATED, response.text
    return response.json()['id']


def _upload(client, path, headers, *, attachment=None):
    documents = [('principal', (PRIMARY.name, PRIMARY.read_bytes()))]
    if attachment is not None:
        documents.append(('anexos', (ATTACHMENT.name, attachment)))
    return client.post(
        f'{path}/documents',
        headers=headers,
        data={'expected_version': '0'},
        files=documents,
    )


def _job_state(database, workspace_id):
    return database.execute(
        """
        SELECT j.status::text, j.attempts, j.worker_id, i.report IS NOT NULL
        FROM cae_queue.procrastinate_jobs j
        JOIN cae_domain.inspections i ON i.job_id = j.id
        WHERE i.workspace_id = %s
        """,
        (workspace_id,),
    ).fetchone()


def _wait_job(database, workspace_id, status, worker):
    deadline = monotonic() + 40
    while monotonic() < deadline and worker.poll() is None:
        row = _job_state(database, workspace_id)
        if row is not None and row[0] == status:
            return row
        sleep(0.2)
    pytest.fail(f'Job não chegou a {status}. Worker: {worker.poll()}')


@contextmanager
def _worker(dsn, directory):
    with (directory / f'worker-{uuid4()}.log').open('w+') as log:
        process = subprocess.Popen(
            [sys.executable, '-m', 'contract_analyzer_enterprise.worker'],
            env={
                **os.environ,
                'APP_DATABASE_URL': dsn,
                'APP_STORAGE_ROOT': str(directory),
            },
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            yield process
        except BaseException:
            log.seek(0)
            print(log.read())
            raise
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def test_workspace_inspection_recovers_after_only_worker_is_killed(
    client, database, dsn, tmp_path
):
    headers = _login(client, _account(database))
    assert (
        client.post(BASE, json={'name': 'Sem CSRF'}).status_code
        == HTTPStatus.FORBIDDEN
    )
    workspace_id = _create(client, headers)
    path = f'{BASE}/{workspace_id}'
    headers['Idempotency-Key'] = str(uuid4())
    attachment = ATTACHMENT.read_bytes()
    response = _upload(client, path, headers, attachment=attachment)
    assert response.status_code == HTTPStatus.ACCEPTED, response.text
    accepted = response.json()
    assert accepted['version'] == 1
    same = _upload(client, path, headers, attachment=attachment)
    assert same.status_code == HTTPStatus.ACCEPTED
    assert same.json() == accepted
    mismatch = _upload(client, path, headers)
    assert mismatch.status_code == HTTPStatus.CONFLICT

    # O lock existe só no teste e mantém a primeira tentativa em execução
    # enquanto matamos o processo. A API fica ociosa durante a recuperação.
    with psycopg.connect(dsn) as blocker:
        blocker.execute(
            'LOCK TABLE cae_domain.inspections IN ACCESS EXCLUSIVE MODE'
        )
        with _worker(dsn, tmp_path) as first:
            state = _wait_job_lease(database, workspace_id, first)
            assert state[0] == 'doing'
            first.kill()
            first.wait(timeout=10)

    with _worker(dsn, tmp_path) as restarted:
        status, attempts, worker_id, has_result = _wait_job(
            database, workspace_id, 'succeeded', restarted
        )
        assert (status, attempts, has_result) == ('succeeded', 2, True)
        assert worker_id is not None
        assert worker_id != state[1]
    _assert_originals_and_isolation(client, database, path, accepted, headers)


def _wait_job_lease(database, workspace_id, worker):
    deadline = monotonic() + 30
    while monotonic() < deadline and worker.poll() is None:
        row = database.execute(
            'SELECT status::text, worker_id FROM cae_queue.procrastinate_jobs '
            'WHERE lock = %s',
            (f'inspection:{workspace_id}',),
        ).fetchone()
        if row and row[1] is not None:
            return row
        sleep(0.2)
    pytest.fail(f'Job não iniciou. Worker: {worker.poll()}')


def _assert_originals_and_isolation(client, database, path, accepted, headers):
    inspection_url = f'{path}/inspections/{accepted["command_id"]}'
    response = client.get(inspection_url)
    assert response.status_code == HTTPStatus.OK
    inspected = response.json()
    assert inspected['status'] == 'complete'
    assert inspected['report']['schema_version'] == 1
    report = inspected['report']['documents']
    assert [document['role'] for document in report] == [
        'primary',
        'attachment',
    ]
    assert all(document['document']['units'] for document in report)
    originals = []
    for document, fixture in zip(
        inspected['documents'], (PRIMARY, ATTACHMENT), strict=True
    ):
        url = f'{path}/documents/{document["id"]}/original'
        raw = fixture.read_bytes()
        assert document['sha256'] == sha256(raw).hexdigest()
        assert client.get(url).content == raw
        originals.append(url)
    assert (
        client.post('/api/v1/auth/logout', headers=headers).status_code
        == HTTPStatus.NO_CONTENT
    )
    assert client.get(inspection_url).status_code == HTTPStatus.UNAUTHORIZED
    _login(client, _account(database))
    for url in [path, inspection_url, *originals]:
        assert client.get(url).status_code == HTTPStatus.NOT_FOUND


def test_upload_validation_and_enqueue_rollback_leave_no_database_command(
    client, database, monkeypatch
):
    headers = _login(client, _account(database))
    workspace_id = _create(client, headers)
    path = f'{BASE}/{workspace_id}'
    headers['Idempotency-Key'] = str(uuid4())
    invalid = _upload(client, path, headers, attachment=b'invalid')
    assert invalid.status_code == HTTPStatus.UNPROCESSABLE_CONTENT

    execute = psycopg.AsyncConnection.execute
    failure_seen = False

    async def execute_and_fail(connection, query, params=None, **kwargs):
        nonlocal failure_seen
        result = await execute(connection, query, params, **kwargs)
        if 'SET current_version' in str(query):
            pending = await execute(
                connection,
                """
                SELECT j.id FROM cae_domain.inspections i
                JOIN cae_queue.procrastinate_jobs j ON i.job_id = j.id
                WHERE i.workspace_id = %s
                """,
                (workspace_id,),
            )
            failure_seen = await pending.fetchone() is not None
            raise RuntimeError('falha controlada depois de gravar ambos')
        return result

    monkeypatch.setattr(psycopg.AsyncConnection, 'execute', execute_and_fail)
    assert (
        _upload(client, path, headers).status_code
        == HTTPStatus.INTERNAL_SERVER_ERROR
    )
    assert client.get(path).json()['current_version'] == 0
    assert failure_seen
    assert _job_state(database, workspace_id) is None
    row = database.execute(
        'SELECT id FROM cae_queue.procrastinate_jobs WHERE lock = %s',
        (f'inspection:{workspace_id}',),
    ).fetchone()
    assert row is None


def test_conflicted_and_truncated_uploads_do_not_publish_originals(
    client, database, tmp_path
):
    headers = _login(client, _account(database))
    workspace_id = _create(client, headers)
    path = f'{BASE}/{workspace_id}'
    headers['Idempotency-Key'] = str(uuid4())
    upload = client.build_request(
        'POST',
        f'{path}/documents',
        headers=headers,
        data={'expected_version': '0'},
        files=[
            ('principal', (PRIMARY.name, PRIMARY.read_bytes())),
            ('anexos', (ATTACHMENT.name, ATTACHMENT.read_bytes())),
        ],
    )
    upload_body = upload.read()
    incomplete = client.post(
        f'{path}/documents',
        headers={**headers, 'Content-Type': upload.headers['Content-Type']},
        content=upload_body[:-50],
    )
    assert incomplete.status_code == HTTPStatus.BAD_REQUEST
    assert not (tmp_path / 'originals').exists()

    assert _upload(client, path, headers).status_code == HTTPStatus.ACCEPTED
    other = tmp_path / 'other.docx'
    rewrite_body(
        other, '<w:p><w:r><w:t>Não deve ser gravado</w:t></w:r></w:p>'
    )
    raw = other.read_bytes()
    conflict = _upload(client, path, headers, attachment=raw)
    assert conflict.status_code == HTTPStatus.CONFLICT
    stale = _upload(
        client,
        path,
        {**headers, 'Idempotency-Key': str(uuid4())},
        attachment=raw,
    )
    assert stale.status_code == HTTPStatus.CONFLICT
    assert not (
        tmp_path / 'originals' / f'{sha256(raw).hexdigest()}.docx'
    ).exists()
    # Use a fila real para consumir este envio antes do próximo cenário.
    with _worker(TEST_DSN, tmp_path) as worker:
        assert _wait_job(database, workspace_id, 'succeeded', worker)[3]


def _queued_inspection(client, database):
    headers = _login(client, _account(database))
    workspace_id = _create(client, headers)
    headers['Idempotency-Key'] = str(uuid4())
    response = _upload(client, f'{BASE}/{workspace_id}', headers)
    assert response.status_code == HTTPStatus.ACCEPTED, response.text
    return workspace_id, response.json()['command_id']


def _ready_for_retry(database, job):
    database.execute(
        'UPDATE cae_queue.procrastinate_jobs '
        'SET scheduled_at = now() WHERE id = %s',
        (job.id,),
    )


@pytest.mark.parametrize(
    'published_before_recovery',
    [True, False],
    ids=['existing-report', 'no-report'],
)
def test_recovery_rejects_stale_worker_and_preserves_published_result(
    client, database, dsn, tmp_path, published_before_recovery
):
    workspace_id, command_id = _queued_inspection(client, database)

    async def exercise():
        queue = queue_app(dsn)
        connector = queue.connector
        assert isinstance(connector, PsycopgConnector)
        manager = InspectionJobManager(connector)
        async with open_pool(dsn) as pool, queue.open_async():
            old_worker = await manager.register_worker()
            first = await manager.fetch_job([INSPECTION_QUEUE], old_worker)
            if published_before_recovery:
                await _publish(pool, tmp_path, command_id, first)
            initial_timestamp = _report_timestamp(database, command_id)
            assert (initial_timestamp is not None) is published_before_recovery
            await manager.unregister_worker(old_worker)
            await manager.recover_abandoned_inspections()
            _ready_for_retry(database, first)

            new_worker = await manager.register_worker()
            current = await manager.fetch_job([INSPECTION_QUEUE], new_worker)
            assert current.id == first.id
            assert current.attempts == first.attempts + 1
            await _publish(pool, tmp_path, command_id, first)
            assert _report_timestamp(database, command_id) == initial_timestamp
            await manager.finish_job(first, Status.SUCCEEDED, False)
            assert _job_state(database, workspace_id)[0] == 'doing'
            await _publish(pool, tmp_path, command_id, current)
            published_at = _report_timestamp(database, command_id)
            assert published_at is not None
            if published_before_recovery:
                assert published_at == initial_timestamp
            await manager.finish_job(current, Status.SUCCEEDED, False)
            await manager.unregister_worker(new_worker)
            assert _report_timestamp(database, command_id) == published_at
            assert _job_state(database, workspace_id) == (
                'succeeded',
                2,
                None,
                True,
            )

    _run(exercise())


async def _publish(pool, storage, command_id, job):
    await workspaces.process_inspection(
        pool,
        storage,
        UUID(command_id),
        worker_id=job.worker_id,
        attempt=job.attempts,
    )


def _report_timestamp(database, command_id):
    return database.execute(
        'SELECT completed_at FROM cae_domain.inspections WHERE id = %s',
        (command_id,),
    ).fetchone()[0]


@contextmanager
def _fail_ack_on_commit(database, command_id):
    job_id = database.execute(
        'SELECT job_id FROM cae_domain.inspections WHERE id = %s',
        (command_id,),
    ).fetchone()[0]
    database.execute("""
        CREATE FUNCTION cae_queue.test_fail_ack() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'falha controlada no commit do ACK';
        END;
        $$
        """)
    try:
        database.execute(
            sql.SQL("""
            CREATE CONSTRAINT TRIGGER test_fail_ack
            AFTER UPDATE ON cae_queue.procrastinate_jobs
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            WHEN (NEW.id = {} AND NEW.status = 'succeeded')
            EXECUTE FUNCTION cae_queue.test_fail_ack()
            """).format(sql.Literal(job_id))
        )
        yield
    finally:
        database.execute(
            'DROP TRIGGER IF EXISTS test_fail_ack '
            'ON cae_queue.procrastinate_jobs'
        )
        database.execute('DROP FUNCTION cae_queue.test_fail_ack()')


def test_ack_commit_failure_stops_worker_and_next_worker_recovers(
    client, database, dsn, tmp_path
):
    workspace_id, command_id = _queued_inspection(client, database)
    with (
        _fail_ack_on_commit(database, command_id),
        _worker(dsn, tmp_path) as old,
    ):
        assert old.wait(timeout=30) != 0
        assert _job_state(database, workspace_id)[0] == 'doing'
        published_at = _report_timestamp(database, command_id)
        assert published_at is not None

    with _worker(dsn, tmp_path) as restarted:
        result = _wait_job(database, workspace_id, 'succeeded', restarted)
        assert result[:2] == ('succeeded', 2)
        assert _report_timestamp(database, command_id) == published_at


def test_repeated_abandonment_exhausts_retry_limit(client, database, dsn):
    workspace_id, command_id = _queued_inspection(client, database)

    async def exercise():
        queue = queue_app(dsn)
        connector = queue.connector
        assert isinstance(connector, PsycopgConnector)
        manager = InspectionJobManager(connector)
        async with queue.open_async():
            for expected in range(MAX_ATTEMPTS):
                worker = await manager.register_worker()
                job = await manager.fetch_job([INSPECTION_QUEUE], worker)
                assert job.task_kwargs['command_id'] == command_id
                assert job.attempts == expected
                await manager.unregister_worker(worker)
                await manager.recover_abandoned_inspections()
                _ready_for_retry(database, job)
            worker = await manager.register_worker()
            assert await manager.fetch_job([INSPECTION_QUEUE], worker) is None
            await manager.unregister_worker(worker)

    _run(exercise())
    assert _job_state(database, workspace_id) == (
        'failed',
        MAX_ATTEMPTS,
        None,
        False,
    )
    resource = f'{BASE}/{workspace_id}/inspections/{command_id}'
    assert client.get(resource).json()['status'] == 'failed'


def test_langgraph_checkpoint_resumes_in_new_connection(dsn):
    def decide(_state):
        return {'decision': interrupt('review')}

    builder = StateGraph(dict)
    builder.add_node('decide', decide)
    builder.add_edge(START, 'decide')
    config = {'configurable': {'thread_id': str(uuid4())}}

    async def pause_and_resume():
        conninfo = checkpoint_conninfo(dsn)
        async with AsyncPostgresSaver.from_conn_string(conninfo) as first:
            graph = builder.compile(checkpointer=first)
            state = await graph.ainvoke({}, config, durability='sync')
            assert state['__interrupt__'][0].value == 'review'
        async with AsyncPostgresSaver.from_conn_string(conninfo) as second:
            graph = builder.compile(checkpointer=second)
            state = await graph.ainvoke(
                Command(resume='accepted'), config, durability='sync'
            )
            assert state == {'decision': 'accepted'}

    _run(pause_and_resume())
