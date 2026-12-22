"""Critérios da #11 contra PostgreSQL real e processos separados."""

import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http import HTTPStatus
from math import ceil
from secrets import token_bytes
from threading import Barrier, Event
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
from test_review_semantic import EXCEPTION, PAYMENT, POLICY, make_scope

from contract_analyzer_enterprise import identity, worker, workspaces
from contract_analyzer_enterprise.app import app
from contract_analyzer_enterprise.database import (
    checkpoint_conninfo,
    open_pool,
)
from contract_analyzer_enterprise.documents.storage import LocalDocumentStorage
from contract_analyzer_enterprise.jobs import (
    INSPECTION_QUEUE,
    InspectionJobManager,
    queue_app,
)
from contract_analyzer_enterprise.migrate import migrate
from contract_analyzer_enterprise.reviews import continuity, focal
from contract_analyzer_enterprise.reviews.gemini import (
    GeminiResponse,
    GeminiUsage,
)
from contract_analyzer_enterprise.settings import Settings
from contract_analyzer_enterprise.submission_originals import (
    SubmissionOriginals,
)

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
    settings = Settings(database_url=TEST_DSN)
    _run(migrate(TEST_DSN, settings))
    _run(migrate(TEST_DSN, settings))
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
    with _api_client() as http:
        yield http


def _api_client(address=None):
    return TestClient(
        app,
        base_url='https://testserver',
        backend_options={'loop_factory': asyncio.SelectorEventLoop},
        raise_server_exceptions=False,
        client=(address or f'test-{uuid4().hex}', 50000),
    )


def _login_response(client, username):
    return client.post(
        '/api/v1/auth/login',
        headers={'X-Login-Intent': 'login'},
        json={'username': username, 'password': PASSWORD},
    )


def _database_now(database):
    return database.execute('SELECT clock_timestamp()').fetchone()[0]


def _login_bucket(database, key):
    return database.execute(
        'SELECT attempts, expires_at FROM cae_domain.login_limits '
        'WHERE bucket = %s',
        (sha256(key.encode()).digest(),),
    ).fetchone()


def _assert_blocked_login(client, database, username, expires_at):
    before = _database_now(database)
    response = _login_response(client, username)
    after = _database_now(database)
    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    minimum = max(1, ceil((expires_at - after).total_seconds()))
    maximum = max(1, ceil((expires_at - before).total_seconds()))
    assert minimum <= int(response.headers['Retry-After']) <= maximum
    return response


def _login(client, username):
    response = _login_response(client, username)
    assert response.status_code == HTTPStatus.OK, response.text
    cookie = response.headers['Set-Cookie']
    assert all(word in cookie for word in ('__Host-', 'HttpOnly', 'Secure'))
    return {'X-CSRF-Token': response.json()['csrf_token']}


def _create(client, headers):
    response = client.post(BASE, headers=headers, json={'name': 'Contrato'})
    assert response.status_code == HTTPStatus.CREATED, response.text
    return response.json()['id']


def _upload(client, path, headers, *, attachment=None, principal=None):
    raw = PRIMARY.read_bytes() if principal is None else principal
    documents = [('principal', (PRIMARY.name, raw))]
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


def _original_path(storage_root, raw):
    return storage_root / 'originals' / f'{sha256(raw).hexdigest()}.docx'


def _distinct_docx(path):
    rewrite_body(path, f'<w:p><w:r><w:t>{uuid4()}</w:t></w:r></w:p>')
    return path.read_bytes()


@contextmanager
def _reject_submission_commit(database, workspace_id):
    database.execute("""
        CREATE FUNCTION cae_domain.test_fail_submission() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM cae_queue.procrastinate_jobs
                WHERE id = NEW.job_id
            ) THEN
                RAISE EXCEPTION 'job ausente na transação do comando';
            END IF;
            RAISE EXCEPTION 'falha controlada no commit do envio';
        END;
        $$
        """)
    try:
        database.execute(
            sql.SQL("""
            CREATE CONSTRAINT TRIGGER test_fail_submission
            AFTER INSERT ON cae_domain.inspections
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            WHEN (NEW.workspace_id = {})
            EXECUTE FUNCTION cae_domain.test_fail_submission()
            """).format(sql.Literal(workspace_id))
        )
        yield
    finally:
        database.execute(
            'DROP TRIGGER IF EXISTS test_fail_submission '
            'ON cae_domain.inspections'
        )
        database.execute('DROP FUNCTION cae_domain.test_fail_submission()')


def test_upload_validation_and_enqueue_rollback_leave_no_database_command(
    client, database, dsn, monkeypatch, tmp_path
):
    headers = _login(client, _account(database))
    retained = _create(client, headers)
    headers['Idempotency-Key'] = str(uuid4())
    assert _upload(client, f'{BASE}/{retained}', headers).status_code == (
        HTTPStatus.ACCEPTED
    )
    workspace_id = _create(client, headers)
    path = f'{BASE}/{workspace_id}'
    headers['Idempotency-Key'] = str(uuid4())
    invalid = _upload(client, path, headers, attachment=b'invalid')
    assert invalid.status_code == HTTPStatus.UNPROCESSABLE_CONTENT

    publish = SubmissionOriginals.publish
    was_published = False
    attachment = _distinct_docx(tmp_path / 'rollback.docx')
    exclusive = _original_path(tmp_path, attachment)

    async def record_publication(originals, connection):
        nonlocal was_published
        await publish(originals, connection)
        was_published = exclusive.read_bytes() == attachment

    monkeypatch.setattr(SubmissionOriginals, 'publish', record_publication)
    with _reject_submission_commit(database, workspace_id):
        assert (
            _upload(client, path, headers, attachment=attachment).status_code
            == HTTPStatus.INTERNAL_SERVER_ERROR
        )
    assert client.get(path).json()['current_version'] == 0
    assert was_published
    assert _job_state(database, workspace_id) is None
    row = database.execute(
        'SELECT id FROM cae_queue.procrastinate_jobs WHERE lock = %s',
        (f'inspection:{workspace_id}',),
    ).fetchone()
    assert row is None
    assert not exclusive.exists()
    assert _original_path(tmp_path, PRIMARY.read_bytes()).read_bytes() == (
        PRIMARY.read_bytes()
    )
    with _worker(dsn, tmp_path) as worker:
        assert _wait_job(database, retained, 'succeeded', worker)[3]


def test_concurrent_submissions_publish_only_the_accepted_originals(
    client, database, dsn, monkeypatch, tmp_path
):
    headers = _login(client, _account(database))
    workspace_id = _create(client, headers)
    path = f'{BASE}/{workspace_id}'
    attachments = [
        _distinct_docx(tmp_path / 'first.docx'),
        _distinct_docx(tmp_path / 'second.docx'),
    ]
    preliminary = workspaces.check_submission
    both_checked = asyncio.Barrier(len(attachments))

    async def synchronize(pool, request, revisions):
        result = await preliminary(pool, request, revisions)
        assert result is None
        await asyncio.wait_for(both_checked.wait(), timeout=15)
        return result

    def submit(attachment):
        return _upload(
            client,
            path,
            {**headers, 'Idempotency-Key': str(uuid4())},
            attachment=attachment,
        )

    monkeypatch.setattr(workspaces, 'check_submission', synchronize)
    with ThreadPoolExecutor(len(attachments)) as uploads:
        responses = list(uploads.map(submit, attachments))
    assert sorted(response.status_code for response in responses) == [
        HTTPStatus.ACCEPTED,
        HTTPStatus.CONFLICT,
    ]
    for response, attachment in zip(responses, attachments, strict=True):
        original = _original_path(tmp_path, attachment)
        if response.status_code == HTTPStatus.ACCEPTED:
            assert original.read_bytes() == attachment
        else:
            assert not original.exists()
    assert _original_path(tmp_path, PRIMARY.read_bytes()).read_bytes() == (
        PRIMARY.read_bytes()
    )
    assert client.get(path).json()['current_version'] == 1
    with _worker(dsn, tmp_path) as worker:
        assert _wait_job(database, workspace_id, 'succeeded', worker)[3]


def _advisory_waiter(database):
    return database.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_locks
            WHERE locktype = 'advisory' AND NOT granted
              AND database = (SELECT oid FROM pg_database
                              WHERE datname = current_database())
        )
        """
    ).fetchone()[0]


def test_later_attachment_failure_preserves_original_used_by_inflight_upload(
    client, database, dsn, monkeypatch, tmp_path
):
    headers = _login(client, _account(database))
    failing, accepted = _create(client, headers), _create(client, headers)
    new_attachment = tmp_path / 'exclusive.docx'
    exclusive = _distinct_docx(new_attachment)
    unavailable = ATTACHMENT.read_bytes()
    shared = _distinct_docx(tmp_path / 'shared.docx')
    rollback_started = Event()
    concurrent_published = asyncio.Event()
    save = LocalDocumentStorage.save
    publish = SubmissionOriginals.publish
    compensate = SubmissionOriginals.compensate

    def fail_late(storage, revision, raw, **kwargs):
        if raw == unavailable:
            assert _original_path(tmp_path, shared).read_bytes() == shared
            assert (
                _original_path(tmp_path, exclusive).read_bytes() == exclusive
            )
            raise OSError('falha controlada ao gravar anexo posterior')
        return save(storage, revision, raw, **kwargs)

    async def wait_for_writer(originals, pool):
        if len(originals.revisions) > 1:
            rollback_started.set()
            await asyncio.wait_for(concurrent_published.wait(), timeout=15)
        await compensate(originals, pool)

    async def hold_concurrent_commit(originals, connection):
        await publish(originals, connection)
        if len(originals.revisions) == 1:
            concurrent_published.set()
            async with asyncio.timeout(15):
                while not await asyncio.to_thread(_advisory_waiter, database):
                    await asyncio.sleep(0.025)

    monkeypatch.setattr(LocalDocumentStorage, 'save', fail_late)
    monkeypatch.setattr(SubmissionOriginals, 'publish', hold_concurrent_commit)
    monkeypatch.setattr(SubmissionOriginals, 'compensate', wait_for_writer)
    files = [
        ('principal', (PRIMARY.name, shared)),
        ('anexos', (new_attachment.name, exclusive)),
        ('anexos', (ATTACHMENT.name, unavailable)),
    ]
    with ThreadPoolExecutor(2) as uploads:
        rejected = uploads.submit(
            client.post,
            f'{BASE}/{failing}/documents',
            headers={**headers, 'Idempotency-Key': str(uuid4())},
            data={'expected_version': '0'},
            files=files,
        )
        assert rollback_started.wait(timeout=15)
        winner = _upload(
            client,
            f'{BASE}/{accepted}',
            {**headers, 'Idempotency-Key': str(uuid4())},
            principal=shared,
        )
        assert winner.status_code == HTTPStatus.ACCEPTED, winner.text
        assert rejected.result(timeout=15).status_code == (
            HTTPStatus.SERVICE_UNAVAILABLE
        )
    assert _job_state(database, failing) is None
    assert not _original_path(tmp_path, exclusive).exists()
    assert not _original_path(tmp_path, unavailable).exists()
    assert _original_path(tmp_path, shared).read_bytes() == shared
    with _worker(dsn, tmp_path) as worker:
        assert _wait_job(database, accepted, 'succeeded', worker)[3]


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
        queue = queue_app(dsn, app.state.settings)
        connector = queue.connector
        assert isinstance(connector, PsycopgConnector)
        manager = InspectionJobManager(connector, app.state.settings)
        async with (
            open_pool(dsn, app.state.settings) as pool,
            queue.open_async(),
        ):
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


@pytest.mark.parametrize('policy', [(3, 5), (2, 0), (1, 0)])
def test_repeated_abandonment_exhausts_retry_limit(
    client, database, dsn, monkeypatch, policy
):
    attempt_budget, delay_seconds = policy
    monkeypatch.setenv('APP_INSPECTION_MAX_ATTEMPTS', str(attempt_budget))
    monkeypatch.setenv(
        'APP_INSPECTION_RETRY_DELAY_SECONDS', str(delay_seconds)
    )
    monkeypatch.setenv('APP_WORKER_STALLED_AFTER_SECONDS', '60')
    settings = Settings(database_url=dsn)
    workspace_id, command_id = _queued_inspection(client, database)

    async def exercise():
        queue = queue_app(dsn, settings)
        connector = queue.connector
        assert isinstance(connector, PsycopgConnector)
        manager = InspectionJobManager(connector, settings)
        async with queue.open_async():
            for expected in range(attempt_budget):
                worker = await manager.register_worker()
                job = await manager.fetch_job([INSPECTION_QUEUE], worker)
                assert job.task_kwargs['command_id'] == command_id
                assert job.attempts == expected
                database.execute(
                    'UPDATE cae_queue.procrastinate_workers '
                    "SET last_heartbeat = now() - interval '30 seconds' "
                    'WHERE id = %s',
                    (worker,),
                )
                await manager.recover_abandoned_inspections()
                assert _job_state(database, workspace_id)[2] == worker
                database.execute(
                    'UPDATE cae_queue.procrastinate_workers '
                    "SET last_heartbeat = now() - interval '70 seconds' "
                    'WHERE id = %s',
                    (worker,),
                )
                before = datetime.now(UTC)
                await manager.recover_abandoned_inspections()
                after = datetime.now(UTC)
                if expected + 1 < attempt_budget:
                    scheduled_at = database.execute(
                        'SELECT scheduled_at '
                        'FROM cae_queue.procrastinate_jobs WHERE id = %s',
                        (job.id,),
                    ).fetchone()[0]
                    delay = timedelta(seconds=delay_seconds)
                    assert before + delay <= scheduled_at <= after + delay
                _ready_for_retry(database, job)
            worker = await manager.register_worker()
            assert await manager.fetch_job([INSPECTION_QUEUE], worker) is None
            await manager.unregister_worker(worker)

    _run(exercise())
    assert _job_state(database, workspace_id) == (
        'failed',
        attempt_budget,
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


def test_decision_checkpoint_rolls_back_with_worker_transaction(dsn):
    run_id = uuid4()
    job_id = 123
    config = {'configurable': {'thread_id': f'decisions:{run_id}'}}

    async def saved():
        async with AsyncPostgresSaver.from_conn_string(
            checkpoint_conninfo(dsn)
        ) as saver:
            return await saver.aget_tuple(config)

    async def advance(*, resume=False, fail=False):
        async with await psycopg.AsyncConnection.connect(dsn) as connection:
            if resume:
                await continuity._resume(connection, run_id, job_id)
            else:
                await continuity.wait_for_decisions(connection, run_id)
            if fail:
                # Falha após a escrita do checkpoint e antes do commit.
                raise RuntimeError('interrupção')

    async def exercise():
        with pytest.raises(RuntimeError, match='interrupção'):
            await advance(fail=True)
        assert await saved() is None
        with pytest.raises(RuntimeError, match='Checkpoint de espera'):
            await advance(resume=True)
        await advance()
        waiting = await saved()
        assert waiting.checkpoint['channel_values']['run_id'] == str(run_id)
        with pytest.raises(RuntimeError, match='interrupção'):
            await advance(resume=True, fail=True)
        after = await saved()
        assert after.checkpoint == waiting.checkpoint
        assert after.pending_writes == waiting.pending_writes

        await advance(resume=True)
        final = await saved()
        assert final.checkpoint['channel_values']['resume_job_id'] == job_id

    _run(exercise())


def test_session_override_preserves_existing_sessions_and_passwords(
    client, database, monkeypatch
):
    username = _account(database)
    original = _login_response(client, username)
    assert original.status_code == HTTPStatus.OK
    cookie_name = '__Host-cae_session'
    old_token = original.cookies[cookie_name]
    monkeypatch.setenv('APP_SESSION_DURATION_SECONDS', '120')
    monkeypatch.setenv('APP_PASSWORD_MIN_LENGTH', str(len(PASSWORD) + 1))

    with _api_client() as configured:
        retained = configured.get(
            '/api/v1/auth/session',
            headers={'Cookie': f'{cookie_name}={old_token}'},
        )
        assert retained.status_code == HTTPStatus.OK
        before = datetime.now(UTC)
        response = _login_response(configured, username)
        after = datetime.now(UTC)
        assert response.status_code == HTTPStatus.OK
        assert 'Max-Age=120' in response.headers['set-cookie']

    tokens = [old_token, response.cookies[cookie_name]]
    expirations = [
        database.execute(
            'SELECT expires_at FROM cae_domain.sessions '
            'WHERE token_digest = %s',
            (sha256(token.encode()).digest(),),
        ).fetchone()[0]
        for token in tokens
    ]
    duration = timedelta(seconds=120)
    assert before + duration <= expirations[1] <= after + duration
    assert expirations[0] > expirations[1]


@pytest.mark.parametrize('limited_bucket', ['address', 'user'])
def test_login_overrides_renew_expired_bucket(
    client, database, monkeypatch, limited_bucket
):
    username = _account(database)
    other = _account(database)
    monkeypatch.setenv('APP_LOGIN_RATE_LIMIT_WINDOW_SECONDS', '47')
    monkeypatch.setenv(
        'APP_LOGIN_ATTEMPTS_PER_ADDRESS',
        '1' if limited_bucket == 'address' else '3',
    )
    monkeypatch.setenv(
        'APP_LOGIN_ATTEMPTS_PER_USER', '1' if limited_bucket == 'user' else '3'
    )

    # Expand the coverage to the address shared by two distinct accounts.
    next_username = other if limited_bucket == 'address' else username
    address = f'test-{uuid4().hex}'
    with _api_client(address) as configured:
        before = _database_now(database)
        assert (
            _login_response(configured, username).status_code == HTTPStatus.OK
        )
        after = _database_now(database)
        key = (
            f'address:{address}'
            if limited_bucket == 'address'
            else f'user:{username}'
        )
        digest = sha256(key.encode()).digest()
        expiry = database.execute(
            'SELECT expires_at FROM cae_domain.login_limits WHERE bucket = %s',
            (digest,),
        ).fetchone()[0]
        duration = timedelta(seconds=47)
        assert before + duration <= expiry <= after + duration
        _assert_blocked_login(configured, database, next_username, expiry)
        database.execute(
            'UPDATE cae_domain.login_limits '
            "SET expires_at = now() - interval '1 second' "
            'WHERE bucket = %s',
            (digest,),
        )
        renewal_before = _database_now(database)
        assert (
            _login_response(configured, next_username).status_code
            == HTTPStatus.OK
        )
        renewal_after = _database_now(database)
        attempts, renewed_expiry = _login_bucket(database, key)
        assert attempts == 1
        assert (
            renewal_before + duration
            <= renewed_expiry
            <= renewal_after + duration
        )


@pytest.mark.parametrize('limited_bucket', ['address', 'user'])
def test_reduced_login_window_preserves_active_bucket(
    client, database, monkeypatch, limited_bucket
):
    username = _account(database)
    address = f'test-{uuid4().hex}'
    monkeypatch.setenv('APP_LOGIN_RATE_LIMIT_WINDOW_SECONDS', '300')
    monkeypatch.setenv(
        'APP_LOGIN_ATTEMPTS_PER_ADDRESS',
        '1' if limited_bucket == 'address' else '3',
    )
    monkeypatch.setenv(
        'APP_LOGIN_ATTEMPTS_PER_USER', '1' if limited_bucket == 'user' else '3'
    )
    with _api_client(address) as configured:
        assert (
            _login_response(configured, username).status_code == HTTPStatus.OK
        )

    key = (
        f'address:{address}'
        if limited_bucket == 'address'
        else f'user:{username}'
    )
    expiry = database.execute(
        'UPDATE cae_domain.login_limits '
        "SET expires_at = clock_timestamp() + interval '180 seconds' "
        'WHERE bucket = %s RETURNING expires_at',
        (sha256(key.encode()).digest(),),
    ).fetchone()[0]
    monkeypatch.setenv('APP_LOGIN_RATE_LIMIT_WINDOW_SECONDS', '60')
    with _api_client(address) as configured:
        _assert_blocked_login(configured, database, username, expiry)

    assert _login_bucket(database, key) == (1, expiry)
    assert _login_bucket(database, f'user:{username}')[0] == 1
    expected_address_attempts = 1 if limited_bucket == 'address' else 2
    assert (
        _login_bucket(database, f'address:{address}')[0]
        == expected_address_attempts
    )


def test_login_retry_after_supports_windows_beyond_int32(
    client, database, monkeypatch
):
    username = _account(database)
    window = 2**31 + 60
    address = f'test-{uuid4().hex}'
    monkeypatch.setenv('APP_LOGIN_RATE_LIMIT_WINDOW_SECONDS', str(window))
    monkeypatch.setenv('APP_LOGIN_ATTEMPTS_PER_ADDRESS', '1')
    with _api_client(address) as configured:
        assert (
            _login_response(configured, username).status_code == HTTPStatus.OK
        )
        expiry = _login_bucket(database, f'address:{address}')[1]
        blocked = _assert_blocked_login(configured, database, username, expiry)

    assert int(blocked.headers['Retry-After']) > 2**31 - 1


@pytest.mark.parametrize('limited_bucket', ['address', 'user'])
def test_concurrent_logins_respect_bucket_quotas(
    client, database, monkeypatch, limited_bucket
):
    quota, requests = 2, 6
    username = _account(database)
    usernames = (
        [username, _account(database)] * (requests // 2)
        if limited_bucket == 'address'
        else [username] * requests
    )
    address = f'test-{uuid4().hex}'
    monkeypatch.setenv(
        'APP_LOGIN_ATTEMPTS_PER_ADDRESS',
        str(quota if limited_bucket == 'address' else requests),
    )
    monkeypatch.setenv(
        'APP_LOGIN_ATTEMPTS_PER_USER',
        str(quota if limited_bucket == 'user' else requests),
    )
    barrier = Barrier(requests)
    with _api_client(address) as configured:

        def login_concurrently(account):
            barrier.wait(timeout=10)
            return _login_response(configured, account).status_code

        with ThreadPoolExecutor(requests) as executor:
            statuses = list(executor.map(login_concurrently, usernames))

    assert statuses.count(HTTPStatus.OK) == quota
    assert statuses.count(HTTPStatus.TOO_MANY_REQUESTS) == requests - quota
    address_attempts = quota if limited_bucket == 'address' else requests
    assert _login_bucket(database, f'address:{address}')[0] == address_attempts
    consumed = [
        _login_bucket(database, f'user:{account}')
        for account in set(usernames)
    ]
    assert sum(row[0] for row in consumed if row is not None) == quota


def test_provisioning_accepts_configured_password_minimum(
    client, database, monkeypatch
):
    username = f'provision-{uuid4().hex}'
    password = 'a' * 24
    monkeypatch.setenv('APP_PASSWORD_MIN_LENGTH', str(len(password)))
    monkeypatch.setattr('sys.argv', ['identity', 'create-user', username])
    monkeypatch.setattr(identity, 'getpass', lambda _prompt: password)

    identity.main()

    stored = database.execute(
        'SELECT password_digest FROM cae_domain.users WHERE username = %s',
        (username,),
    ).fetchone()[0]
    assert identity._check_password(password.encode(), stored)


def _queue_and_process_review(dsn, settings, run_id):
    async def execute():
        queue = queue_app(dsn, settings)
        manager = InspectionJobManager(queue.connector, settings)
        async with open_pool(dsn, settings) as pool, queue.open_async():
            worker_id = await manager.register_worker()
            job = await manager.fetch_job([INSPECTION_QUEUE], worker_id)
            assert job.task_kwargs == {'run_id': run_id}
            stale = focal.Attempt(job.id, worker_id, job.attempts + 1)
            await focal.process(pool, settings, UUID(run_id), stale)
            await focal.process(
                pool,
                settings,
                UUID(run_id),
                focal.Attempt(job.id, worker_id, job.attempts),
            )
            await manager.finish_job(job, Status.SUCCEEDED, False)
            await manager.unregister_worker(worker_id)

    _run(execute())


def _controlled_focal_provider(calls):
    async def generate(_self, *, prompt, **_options):
        calls.append(prompt)
        data = json.loads(prompt.split('\n', 1)[1])
        primary, annex = data['units']
        assert primary['text'] == PAYMENT
        assert annex['text'] == '§2. ' + EXCEPTION.format('B')
        source_id, text = next(iter(data['sources'].items()))
        payload = {
            'outcome': 'finding',
            'reason': 'A exceção vale para o Serviço B.',
            'citations': [primary, annex],
            'sources': [{'source': source_id, 'text': text}],
            'replacement': {
                'target': {**primary, 'text': '45 dias'},
                'after': '30 dias',
            },
        }
        return GeminiResponse(json.dumps(payload), 'controlled', GeminiUsage())

    return generate


def _draft_payment_rule(client, path, headers):
    response = client.post(
        f'{path}/policies',
        headers=headers,
        json={
            'title': 'Prazo de pagamento',
            'instruction': 'Verifique o Serviço A.',
            'source_text': POLICY,
            'valid_from': '2026-01-01',
        },
    )
    assert response.status_code == HTTPStatus.CREATED, response.text
    return response.json()['id']


def _review_after_inspection(client, path, body, headers, dsn):
    request_headers = {**headers, 'Idempotency-Key': str(uuid4())}
    response = client.post(
        f'{path}/reviews', headers=request_headers, json=body
    )
    assert response.status_code == HTTPStatus.ACCEPTED, response.text
    run = response.json()['id']
    assert client.post(
        f'{path}/reviews',
        headers=request_headers,
        json=body,
    ).json() == {'id': run}
    _queue_and_process_review(dsn, Settings(), run)
    return client.get(f'{path}/reviews/{run}').json()


def test_focal_review_journey_with_separate_publisher(
    dsn, database, monkeypatch, tmp_path
):
    owner, publisher = _account(database), _account(database)
    monkeypatch.setenv('APP_DATABASE_URL', dsn)
    monkeypatch.setenv('APP_STORAGE_ROOT', str(tmp_path))
    monkeypatch.setenv('APP_SESSION_COOKIE_SECURE', 'true')
    monkeypatch.setenv('APP_REVIEW_PUBLISHER_USERNAME', publisher)
    monkeypatch.setenv('APP_GEMINI_API_KEY', 'synthetic-local-key')
    make_scope(tmp_path)
    # O fluxo atual resolve a remissão do principal ao Anexo I §2.
    rewrite_body(
        tmp_path / 'attachment.docx',
        f'<w:p><w:r><w:t>§2. {EXCEPTION.format("B")}</w:t></w:r></w:p>',
    )
    calls = []
    monkeypatch.setattr(
        focal.GeminiAdapter, 'generate', _controlled_focal_provider(calls)
    )

    with _api_client() as client:
        assert 'portal-assets/portal.js' in client.get('/portal').text
        assert client.get('/portal-assets/portal.js').is_success
        headers = _login(client, owner)
        workspace = _create(client, headers)
        path = f'{BASE}/{workspace}'
        policy = _draft_payment_rule(client, path, headers)
        publication = f'/api/v1/policy-publication/{policy}'
        assert (
            client.post(f'{publication}/publish', headers=headers).status_code
            == HTTPStatus.FORBIDDEN
        )
        assert client.post(
            f'{publication}/publish', headers=_login(client, publisher)
        ).is_success

        headers = _login(client, owner)
        upload = _upload(
            client,
            path,
            {**headers, 'Idempotency-Key': str(uuid4())},
            principal=(tmp_path / 'primary.docx').read_bytes(),
            attachment=(tmp_path / 'attachment.docx').read_bytes(),
        )
        assert upload.status_code == HTTPStatus.ACCEPTED, upload.text
        with _worker(dsn, tmp_path) as worker:
            assert _wait_job(database, workspace, 'succeeded', worker)[3]
        body = {
            'inspection_id': upload.json()['command_id'],
            'policy_id': policy,
            'units': ['u000001', 'u000001'],
            'authorized_for_gemini': True,
        }
        legacy = client.post(
            f'{path}/reviews',
            headers={**headers, 'Idempotency-Key': str(uuid4())},
            json=body,
        )
        assert legacy.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        body.update(mode='focal', annexes=[1])
        result = _review_after_inspection(client, path, body, headers, dsn)
        assert result['provider_attempts'] == len(calls) == 1
        assert result['result']['coverage'] == 'finding'
        decisions = client.get(
            f'{path}/reviews/{result["id"]}/decisions'
        ).json()
        assert decisions['status'] == 'waiting'
        assert (
            decisions['items'][0]['result']['proposal']['after'] == '30 dias'
        )
        assert client.get(f'{path}/reviews').json()[0]['id'] == result['id']

        assert client.post(
            f'{publication}/withdraw', headers=_login(client, publisher)
        ).is_success
        assert (
            client.get(f'{path}/reviews/{result["id"]}').status_code
            == HTTPStatus.NOT_FOUND
        )
        headers = _login(client, owner)
        blocked = _review_after_inspection(client, path, body, headers, dsn)
        assert blocked['provider_attempts'] == 0
        assert blocked['result']['coverage'] == 'partial'
        assert (
            blocked['result']['rule_results'][0]['coverage']
            == 'insufficient_evidence'
        )
        assert len(calls) == 1


def test_full_review_freezes_rules_and_checks_real_postgres_checkpoint(
    dsn, database, monkeypatch, tmp_path
):
    owner, publisher = _account(database), _account(database)
    monkeypatch.setenv('APP_DATABASE_URL', dsn)
    monkeypatch.setenv('APP_STORAGE_ROOT', str(tmp_path))
    monkeypatch.setenv('APP_REVIEW_PUBLISHER_USERNAME', publisher)
    monkeypatch.setenv('APP_GEMINI_API_KEY', 'synthetic-key')
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def generate(_self, *, prompt, **_options):
        calls.append(prompt)
        entered.set()
        await release.wait()
        payload = json.loads(prompt.split('\n', 1)[1])
        reference, source = next(iter(payload['sources'].items()))
        return GeminiResponse(
            json.dumps({
                'outcome': 'compliant',
                'reason': 'Regra atendida.',
                'citations': [payload['units'][0]],
                'sources': [{'source': reference, 'text': source}],
            }),
            'controlled',
            GeminiUsage(input_tokens=200, candidate_tokens=80),
        )

    monkeypatch.setattr(focal.GeminiAdapter, 'generate', generate)
    with _api_client() as client:
        headers = _login(client, owner)
        workspace = _create(client, headers)
        path = f'{BASE}/{workspace}'
        _publish_full_test_rules(client, path, headers, publisher)
        headers = _login(client, owner)
        document = tmp_path / 'principal-full.docx'
        rewrite_body(
            document, '<w:p><w:r><w:t>Prazo de 30 dias.</w:t></w:r></w:p>'
        )
        upload = _upload(
            client,
            path,
            {**headers, 'Idempotency-Key': str(uuid4())},
            principal=document.read_bytes(),
        )
        assert upload.status_code == HTTPStatus.ACCEPTED, upload.text
        with _worker(dsn, tmp_path) as worker:
            assert _wait_job(database, workspace, 'succeeded', worker)[3]
        body = {
            'mode': 'full',
            'inspection_id': upload.json()['command_id'],
            'authorized_for_gemini': True,
        }

        def drive_worker(run_id):
            _run(_verify_heartbeat(dsn, run_id, entered, release))

        result = _verify_review_status(
            client, path, headers, body, drive_worker
        )
        assert result['mode'] == 'full'
        assert result['provider_attempts'] == len(calls) == 1
        outcome = result['result']
        assert outcome['coverage'] == 'compliant'
        assert [row['title'] for row in outcome['rule_results']] == [
            'Versão vigente'
        ]
        assert outcome['rule_results'][0]['route'] == 'direct'
        assert (
            outcome['not_evaluated_rules'][0]['reason'] == 'lower_precedence'
        )
        assert len(outcome['scope']['included']) == 1


def _verify_review_status(client, path, headers, body, drive_worker):
    response = client.post(
        f'{path}/reviews',
        headers={**headers, 'Idempotency-Key': str(uuid4())},
        json=body,
    )
    assert response.status_code == HTTPStatus.ACCEPTED, response.text
    run_id = response.json()['id']
    portal_path = path.removeprefix('/api/v1')
    status_path = f'/portal{portal_path}/reviews/{run_id}/status'
    queued = client.get(status_path)
    assert queued.status_code == HTTPStatus.OK
    assert queued.headers['Cache-Control'] == 'private, no-store'
    assert 'Na fila' in queued.text
    drive_worker(run_id)
    assert 'Concluída' in client.get(status_path).text
    return client.get(f'{path}/reviews/{run_id}').json()


async def _verify_heartbeat(dsn, run_id, entered, release):
    settings = Settings(worker_heartbeat_interval_seconds=1)
    running = asyncio.create_task(worker.run_worker(settings))
    try:
        async with (
            asyncio.timeout(15),
            await psycopg.AsyncConnection.connect(dsn, autocommit=True) as db,
        ):
            await entered.wait()

            async def heartbeat():
                cursor = await db.execute(
                    """
                    SELECT w.last_heartbeat
                    FROM cae_queue.procrastinate_workers w
                    JOIN cae_queue.procrastinate_jobs j ON j.worker_id = w.id
                    JOIN cae_domain.focal_runs r ON r.job_id = j.id
                    WHERE r.id = %s AND j.status = 'doing'
                    """,
                    (run_id,),
                )
                row = await cursor.fetchone()
                assert row is not None
                return row[0]

            initial = await heartbeat()
            while await heartbeat() <= initial:
                await asyncio.sleep(0.1)
            release.set()
            while True:
                cursor = await db.execute(
                    'SELECT result IS NOT NULL FROM cae_domain.focal_runs '
                    'WHERE id = %s',
                    (run_id,),
                )
                if (await cursor.fetchone())[0]:
                    break
                await asyncio.sleep(0.1)
    finally:
        release.set()
        running.cancel()
        with suppress(asyncio.CancelledError):
            await running


def _publish_full_test_rules(client, path, headers, publisher):
    ids = []
    for priority, title in enumerate(['Versão anterior', 'Versão vigente']):
        proposal = client.post(
            f'{path}/policies',
            headers=headers,
            json={
                'title': title,
                'instruction': 'Verificar o prazo.',
                'source_text': POLICY,
                'valid_from': '2026-01-01',
                'rule_key': 'prazo',
                'precedence': priority,
            },
        )
        assert proposal.status_code == HTTPStatus.CREATED, proposal.text
        ids.append(proposal.json()['id'])
    publisher_headers = _login(client, publisher)
    for policy_id in ids:
        assert client.post(
            f'/api/v1/policy-publication/{policy_id}/publish',
            headers=publisher_headers,
        ).is_success


_HIERARCHICAL_CLAUSE = (
    'O pagamento do Serviço A vence em 45 dias, conforme Anexo I §2.'
)
_HIERARCHICAL_EXCEPTION = (
    '§2. O prazo de 45 dias é permitido para o Serviço A.'
)
_HIERARCHICAL_EVIDENCE = (_HIERARCHICAL_CLAUSE, _HIERARCHICAL_EXCEPTION)
_INTERRUPTED_CONSOLIDATION = 'Consolidação interrompida após a reserva.'


def _hierarchical_documents(directory):
    principal = directory / 'principal-hierarquia.docx'
    annex = directory / 'anexo-hierarquia.docx'
    primary_padding = 'Expediente de arquivamento. ' * 360
    annex_padding = 'Nota de formatação do índice. ' * 350
    rewrite_body(
        principal,
        f'<w:p><w:r><w:t>{_HIERARCHICAL_CLAUSE}</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t>{primary_padding}</w:t></w:r></w:p>',
    )
    rewrite_body(
        annex,
        f'<w:p><w:r><w:t>{annex_padding}</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t>{_HIERARCHICAL_EXCEPTION}</w:t></w:r></w:p>',
    )
    return principal.read_bytes(), annex.read_bytes()


def _controlled_hierarchical_provider(prompts):
    interrupted = False

    async def generate(_self, *, prompt, **_options):
        nonlocal interrupted
        payload = json.loads(prompt.split('\n', 1)[1])
        units = payload['units']
        prompts.append([unit['text'] for unit in units])
        citations = [
            unit for unit in units if unit['text'] in _HIERARCHICAL_EVIDENCE
        ]
        # O provedor de teste só conclui quando recebe os dois originais.
        global_stage = len(citations) == len(_HIERARCHICAL_EVIDENCE)
        if global_stage and not interrupted:
            interrupted = True
            raise RuntimeError(_INTERRUPTED_CONSOLIDATION)
        source, exact_text = next(iter(payload['sources'].items()))
        return GeminiResponse(
            json.dumps({
                'outcome': 'compliant'
                if global_stage
                else 'insufficient_evidence',
                'reason': 'A exceção autoriza os 45 dias.'
                if global_stage
                else 'Falta o outro documento neste bloco.',
                'citations': citations,
                'sources': [{'source': source, 'text': exact_text}],
            }),
            'controlled',
            GeminiUsage(input_tokens=200, candidate_tokens=80),
        )

    return generate


async def _hierarchy_checkpoint(dsn, run_id, job, policy_id):
    thread = ':'.join(
        map(str, (run_id, job.worker_id, job.attempts, policy_id))
    )
    async with AsyncPostgresSaver.from_conn_string(
        checkpoint_conninfo(dsn)
    ) as saver:
        saved = await saver.aget_tuple({'configurable': {'thread_id': thread}})
    assert saved is not None
    return saved.checkpoint['channel_values']


async def _resume_full_review(dsn, run_id, policy_id):
    settings = Settings()
    queue = queue_app(dsn, settings)
    manager = InspectionJobManager(queue.connector, settings)
    async with open_pool(dsn, settings) as pool, queue.open_async():
        first_worker = await manager.register_worker()
        first = await manager.fetch_job([INSPECTION_QUEUE], first_worker)
        assert first.task_kwargs == {'run_id': run_id}
        with pytest.raises(RuntimeError, match=_INTERRUPTED_CONSOLIDATION):
            await focal.process(
                pool,
                settings,
                UUID(run_id),
                focal.Attempt(first.id, first_worker, first.attempts),
            )
        first_state = await _hierarchy_checkpoint(
            dsn, run_id, first, policy_id
        )
        assert first_state['done'] == len(_HIERARCHICAL_EVIDENCE)
        assert len(first_state['cited']) == len(_HIERARCHICAL_EVIDENCE)
        assert 'result' not in first_state
        await manager.retry_job(first)
        await manager.unregister_worker(first_worker)

        next_worker = await manager.register_worker()
        async with asyncio.timeout(5):
            while not (
                resumed := await manager.fetch_job(
                    [INSPECTION_QUEUE], next_worker
                )
            ):
                await asyncio.sleep(0.01)
        assert resumed.id == first.id
        assert resumed.attempts == first.attempts + 1
        await focal.process(
            pool,
            settings,
            UUID(run_id),
            focal.Attempt(resumed.id, next_worker, resumed.attempts),
        )
        await manager.finish_job(resumed, Status.SUCCEEDED, False)
        await manager.unregister_worker(next_worker)
        return await _hierarchy_checkpoint(dsn, run_id, resumed, policy_id)


def _start_hierarchical_review(client, path, headers, inspection_id):
    response = client.post(
        f'{path}/reviews',
        headers={**headers, 'Idempotency-Key': str(uuid4())},
        json={
            'mode': 'full',
            'inspection_id': inspection_id,
            'authorized_for_gemini': True,
        },
    )
    assert response.status_code == HTTPStatus.ACCEPTED, response.text
    return response.json()['id']


def _assert_resumed_review(review, checkpoint, prompts):
    principal, annex, interrupted, resumed = prompts
    assert _HIERARCHICAL_CLAUSE in principal
    assert _HIERARCHICAL_EXCEPTION not in principal
    assert _HIERARCHICAL_EXCEPTION in annex
    assert _HIERARCHICAL_CLAUSE not in annex
    assert (
        interrupted
        == resumed
        == [_HIERARCHICAL_CLAUSE, _HIERARCHICAL_EXCEPTION]
    )
    assert review['status'] == 'complete'
    assert review['provider_attempts'] == len(prompts)
    assert review['result']['coverage'] == 'compliant'
    rule = review['result']['rule_results'][0]
    assert rule['route'] == 'hierarchical'
    assert rule['blocks'] == len((principal, annex))
    assert [
        citation['anchor']['text'] for citation in rule['evidence']
    ] == resumed
    assert rule['original_units_in_consolidation'] == [
        [citation['document_reference'], citation['anchor']['unit_id']]
        for citation in rule['evidence']
    ]
    assert rule['proposal'] is None
    assert checkpoint['result']['coverage'] == rule['coverage']
    assert (
        json.loads(json.dumps(checkpoint['result']['evidence']))
        == (rule['evidence'])
    )
    assert [
        (call['stage'].split(':')[-1], call['job_attempt'], call['completed'])
        for call in review['calls']
    ] == [
        ('block-0', 0, True),
        ('block-1', 0, True),
        ('global', 0, False),
        ('global', 1, True),
    ]


def test_full_hierarchy_resumes_with_postgres_and_original_citations(
    dsn, database, monkeypatch, tmp_path
):
    owner, publisher = _account(database), _account(database)
    monkeypatch.setenv('APP_DATABASE_URL', dsn)
    monkeypatch.setenv('APP_STORAGE_ROOT', str(tmp_path))
    monkeypatch.setenv('APP_REVIEW_PUBLISHER_USERNAME', publisher)
    monkeypatch.setenv('APP_GEMINI_API_KEY', 'synthetic-key')
    monkeypatch.setenv('APP_REVIEW_INPUT_BYTE_LIMIT', '18000')
    prompts = []
    monkeypatch.setattr(
        focal.GeminiAdapter,
        'generate',
        _controlled_hierarchical_provider(prompts),
    )
    with _api_client() as client:
        headers = _login(client, owner)
        workspace = _create(client, headers)
        path = f'{BASE}/{workspace}'
        policy_id = _draft_payment_rule(client, path, headers)
        publication = f'/api/v1/policy-publication/{policy_id}'
        assert client.post(
            f'{publication}/publish', headers=_login(client, publisher)
        ).is_success
        headers = _login(client, owner)
        principal, annex = _hierarchical_documents(tmp_path)
        upload = _upload(
            client,
            path,
            {**headers, 'Idempotency-Key': str(uuid4())},
            principal=principal,
            attachment=annex,
        )
        assert upload.status_code == HTTPStatus.ACCEPTED, upload.text
        with _worker(dsn, tmp_path) as inspecting:
            assert _wait_job(database, workspace, 'succeeded', inspecting)[3]
        run_id = _start_hierarchical_review(
            client, path, headers, upload.json()['command_id']
        )
        checkpoint = _run(_resume_full_review(dsn, run_id, policy_id))
        response = client.get(f'{path}/reviews/{run_id}')
        assert response.status_code == HTTPStatus.OK, response.text
        _assert_resumed_review(response.json(), checkpoint, prompts)


def _publish_party_rules(client, path, headers, publisher, rules):
    policies = []
    for party, limit, priority in rules:
        draft = client.post(
            f'{path}/policies',
            headers=headers,
            json={
                'title': f'Pagamento · {party or "geral"}',
                'precedence': priority,
                'rule_key': 'pagamento',
                'party': party,
                'instruction': 'Verifique o prazo e a presença de penalidade.',
                'applicable_term': 'multa',
                'source_text': f'Prazo {limit} dias.',
                'valid_from': '2026-01-01',
            },
        )
        assert draft.is_success, draft.text
        policies.append(draft.json()['id'])
    approval = _login(client, publisher)
    for policy in policies:
        assert client.post(
            f'/api/v1/policy-publication/{policy}/publish', headers=approval
        ).is_success

    return policies


INTEGRAL_PAYMENT = 'Exigir pagamento integral.'


def _party_response(calls):
    async def generate(_self, *, prompt, **_options):
        data = json.loads(prompt.split('\n', 1)[1])
        calls.append(data)
        policy, source = next(iter(data['sources'].items()))
        principal, *others, body = data['units']
        assert data['annex_numbers'][body['document']] == 1
        extra = [
            unit for unit in others if unit['document'] != body['document']
        ]
        assert 'penalidade pecuniária' in body['text']
        if source == INTEGRAL_PAYMENT:
            reason = 'Falta explicitar o pagamento integral.'
            before, after = 'Pagamento', 'Pagamento integral'
        elif 'máximo' in source:
            reason = 'O prazo excede 30 dias.'
            before, after = '45 dias', '30 dias'
        else:
            reason = 'O prazo supera o mínimo.'
            before = after = None
        return GeminiResponse(
            json.dumps({
                'outcome': 'finding' if before else 'compliant',
                'reason': reason,
                'citations': [principal, *extra, body],
                'sources': [{'source': policy, 'text': source}],
                'replacement': {
                    'target': {**principal, 'text': before},
                    'after': after,
                }
                if before
                else None,
            }),
            'controlled',
            GeminiUsage(input_tokens=200, candidate_tokens=80),
        )

    return generate


def _reversed_upload(client, path, headers, directory):
    files = []
    for index, lines in enumerate([
        ['Pagamento em 45 dias conforme §18 do Anexo I.'],
        ['Anexo II. Garantias.'],
        ['Anexo I. Condições.', '§18. A penalidade pecuniária está prevista.'],
    ]):
        file = directory / f'documento-{index}.docx'
        rewrite_body(
            file,
            ''.join(
                f'<w:p><w:r><w:t>{line}</w:t></w:r></w:p>' for line in lines
            ),
        )
        files.append((
            'anexos' if index else 'principal',
            (file.name, file.read_bytes()),
        ))
    response = client.post(
        f'{path}/documents',
        headers={**headers, 'Idempotency-Key': str(uuid4())},
        data={'expected_version': '0'},
        files=files,
    )
    assert response.is_success, response.text
    return response.json()['command_id']


def test_party_and_annexes_are_frozen_and_search_does_not_skip_rules(
    dsn, database, monkeypatch, tmp_path
):
    owner, publisher = _account(database), _account(database)
    monkeypatch.setenv('APP_DATABASE_URL', dsn)
    monkeypatch.setenv('APP_STORAGE_ROOT', str(tmp_path))
    monkeypatch.setenv('APP_REVIEW_PUBLISHER_USERNAME', publisher)
    monkeypatch.setenv('APP_GEMINI_API_KEY', 'synthetic-key')
    calls = []
    monkeypatch.setattr(
        focal.GeminiAdapter, 'generate', _party_response(calls)
    )
    with _api_client() as client:
        headers = _login(client, owner)
        workspace = _create(client, headers)
        path = f'{BASE}/{workspace}'
        buyer, seller = _publish_party_rules(
            client,
            path,
            headers,
            publisher,
            [
                ('contratante', 'mínimo de 40', 1),
                ('contratada', 'máximo de 30', 1),
            ],
        )

        headers = _login(client, owner)
        inspection = _reversed_upload(client, path, headers, tmp_path)
        with _worker(dsn, tmp_path) as worker:
            assert _wait_job(database, workspace, 'succeeded', worker)[3]
        for party, expected in [
            (None, 'partial'),
            ('contratante', 'compliant'),
            ('contratada', 'finding'),
        ]:
            body = {
                'mode': 'full',
                'party': party,
                'inspection_id': inspection,
                'authorized_for_gemini': True,
                'annexes': [2, 1],
            }
            row = _verify_review_status(
                client,
                path,
                headers,
                body,
                lambda run_id: _queue_and_process_review(
                    dsn, Settings(), run_id
                ),
            )
            assert row['party'] == party
            assert row['result']['coverage'] == expected
            assert row['provider_attempts'] == int(bool(party))
            assert [doc['annex_number'] for doc in row['documents'][1:]] == [
                2,
                1,
            ]
            assert all(
                not item['locations'] for item in row['result']['rule_results']
            )
        assert [call['rule']['instruction'].split()[-1] for call in calls] == [
            'contratante.',
            'contratada.',
        ]

        general, older = _publish_party_rules(
            client,
            path,
            headers,
            publisher,
            [(None, 'mínimo de 10', 0), ('contratada', 'máximo de 60', 0)],
        )
        headers = _login(client, owner)
        for selected, expected, targets in [
            (buyer, 'not_applicable', []),
            (seller, 'finding', [seller]),
            (older, 'insufficient_evidence', []),
            (None, 'finding', [seller, general]),
        ]:
            calls.clear()
            body = {
                'mode': 'focal' if selected else 'full',
                'party': 'contratada',
                'inspection_id': inspection,
                'authorized_for_gemini': True,
                'policy_id': selected,
                'units': ['u000001', None, None] if selected else [],
            }
            row = _verify_review_status(
                client,
                path,
                headers,
                body,
                lambda run_id: _queue_and_process_review(
                    dsn, Settings(), run_id
                ),
            )
            result = row['result']
            assert row['provider_attempts'] == len(calls) == len(targets)
            assert {call['rule']['reference'] for call in calls} == set(
                targets
            )
            assert result['coverage'] == expected
            if selected:
                assert all(
                    r['policy_id'] == selected for r in result['rule_results']
                )
                assert all(
                    r['id'] == selected for r in result['not_evaluated_rules']
                )
