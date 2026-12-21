"""Decisões reais pela API com PostgreSQL e provedor controlado."""

from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from threading import Barrier
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
import test_persistence_integration as db

from contract_analyzer_enterprise import identity, jobs
from contract_analyzer_enterprise.reviews import continuity, focal
from contract_analyzer_enterprise.settings import Settings

EXPECTED_CALLS = 2
pytestmark = db.pytestmark
dsn = db.dsn
database = db.database


def _prepare(client, database, publisher, directory, reviewer_source):
    owner = db._account(database)
    headers = db._login(client, owner)
    workspace = db._create(client, headers)
    path = f'{db.BASE}/{workspace}'
    inspection = db._reversed_upload(client, path, headers, directory)
    policies = []
    for authority in ('revisor', 'responsavel'):
        draft = client.post(
            path + '/policies',
            headers=headers,
            json={
                'title': 'Pagamento ' + authority,
                'instruction': 'Conferir pagamento.',
                'source_text': reviewer_source
                if authority == 'revisor'
                else 'Prazo máximo de 30 dias.',
                'valid_from': '2025-01-01',
                'decision_authority': authority,
            },
        )
        policies.append(draft.json()['id'])
    approval = db._login(client, publisher)
    for policy in policies:
        assert client.post(
            f'/api/v1/policy-publication/{policy}/publish', headers=approval
        ).is_success
    return owner, workspace, inspection


@pytest.fixture
def review(dsn, database, monkeypatch, tmp_path, request):
    publisher = db._account(database)
    monkeypatch.setenv('APP_DATABASE_URL', dsn)
    monkeypatch.setenv('APP_STORAGE_ROOT', str(tmp_path))
    monkeypatch.setenv('APP_REVIEW_PUBLISHER_USERNAME', publisher)
    monkeypatch.setenv('APP_GEMINI_API_KEY', 'synthetic-key')
    calls = []
    monkeypatch.setattr(
        focal.GeminiAdapter, 'generate', db._party_response(calls)
    )
    with db._api_client() as client:
        owner, workspace, inspection = _prepare(
            client,
            database,
            publisher,
            tmp_path,
            getattr(request, 'param', 'Prazo máximo de 30 dias.'),
        )
        with db._worker(dsn, tmp_path) as worker:
            db._wait_job(database, workspace, 'succeeded', worker)
        path = f'{db.BASE}/{workspace}'
        row = db._verify_review_status(
            client,
            path,
            db._login(client, owner),
            {
                'mode': 'full',
                'inspection_id': inspection,
                'authorized_for_gemini': True,
                'annexes': [2, 1],
            },
            lambda run_id: db._queue_and_process_review(
                dsn, Settings(), run_id
            ),
        )
    # Outra instância da API após o interrupt.
    approver = db._account(database)
    identity._assign_approver(Settings(), approver, UUID(workspace), True)
    assert len(calls) == EXPECTED_CALLS
    yield (
        f'{path}/reviews/{row["id"]}/decisions',
        owner,
        approver,
        publisher,
    )
    # Alguns cenários terminam após o upload ou o agendamento da retomada.
    # Não deixar a fila entregar esses jobs com o storage de outro teste.
    database.execute(
        """
        DELETE FROM cae_queue.procrastinate_jobs
        WHERE lock IN (%s, %s) AND status IN ('todo', 'doing')
        """,
        (f'inspection:{workspace}', f'decisions:{row["id"]}'),
    )


def _items(client, path):
    response = client.get(path)
    assert response.is_success, response.text
    return {
        i['result']['decision_authority']: i for i in response.json()['items']
    }


def _post(client, path, headers, item, action, **extra):
    key = extra.pop('key', None)
    return client.post(
        path,
        headers={**headers, 'Idempotency-Key': key or str(uuid4())},
        json={
            'action': action,
            'policy_id': item['result']['policy_id'],
            'digest': item['digest'],
            'justification': 'Conferido na fonte.',
            **extra,
        },
    )


def _wait_completion(client, path):
    deadline = monotonic() + 20
    while monotonic() < deadline:
        if client.get(path).json()['status'] == 'completed':
            return
        sleep(0.1)
    pytest.fail('A retomada não terminou.')


def test_out_of_order_authority_replay_overlap_and_recovery(
    review, dsn, tmp_path
):
    path, owner, approver, publisher = review
    with db._api_client() as client:
        db._login(client, publisher)
        assert client.get(path).status_code == HTTPStatus.NOT_FOUND
        assert client.get('/api/v1/decision-inbox').json() == []
        headers = db._login(client, owner)
        items = _items(client, path)
        restricted = items['responsavel']
        assert not restricted['actions']
        assert (
            _post(client, path, headers, restricted, 'acknowledge').status_code
            == HTTPStatus.FORBIDDEN
        )
        assert (
            _post(
                client, path, headers, items['revisor'], 'grant_exception'
            ).status_code
            == HTTPStatus.FORBIDDEN
        )
        approval = db._login(client, approver)
        assert (
            client.get('/api/v1/decision-inbox').json()[0]['run_id']
            == path.split('/')[-2]
        )
        assert (
            client.get(path.removesuffix('/decisions')).status_code
            == HTTPStatus.NOT_FOUND
        )
        assert (
            _post(
                client, path, approval, restricted, 'approve_change'
            ).status_code
            == HTTPStatus.CONFLICT
        )
        assert _post(
            client, path, approval, restricted, 'acknowledge'
        ).is_success
        change = _items(client, path)['responsavel']
        assert (
            _post(
                client,
                path,
                approval,
                change,
                'approve_change',
                after='90 dias',
            ).status_code
            == HTTPStatus.UNPROCESSABLE_ENTITY
        )
        assert (
            _post(
                client,
                path,
                approval,
                change,
                'approve_change',
                digest='a' * 64,
            ).status_code
            == HTTPStatus.CONFLICT
        )
        key = str(uuid4())
        first = _post(
            client, path, approval, change, 'approve_change', key=key
        )
        assert first.is_success
        assert (
            _post(
                client, path, approval, change, 'approve_change', key=key
            ).json()
            == first.json()
        )
        assert (
            _post(
                client, path, approval, change, 'reject_change', key=key
            ).status_code
            == HTTPStatus.CONFLICT
        )
        headers = db._login(client, owner)
        assert _post(
            client, path, headers, items['revisor'], 'acknowledge'
        ).is_success
        other = _items(client, path)['revisor']
        assert other['actions'] == ['reject_change']
        assert (
            _post(client, path, headers, other, 'approve_change').status_code
            == HTTPStatus.CONFLICT
        )
        assert client.get(path).json()['status'] == 'waiting'
        assert _post(client, path, headers, other, 'reject_change').is_success
        assert client.get(path).json()['status'] == 'resuming'
    with db._api_client() as client, db._worker(dsn, tmp_path):
        db._login(client, owner)
        _wait_completion(client, path)
        history = _items(client, path)['responsavel']['history']
        assert [d['action'] for d in history] == [
            'acknowledge',
            'approve_change',
        ]
        assert history[-1]['username'] == approver
        assert (
            client.get(path.removesuffix('/decisions')).json()[
                'provider_attempts'
            ]
            == EXPECTED_CALLS
        )
        _withdraw(client, publisher, restricted)
        db._login(client, approver)
        _assert_status(client, path, 'requires_review')
        assert history == _items(client, path)['responsavel']['history']
        _replace_documents(client, path, owner)
        assert client.get(path).json()['stale']
        assert history == _items(client, path)['responsavel']['history']


def _replace_documents(client, path, owner):
    headers = db._login(client, owner)
    response = client.post(
        path.split('/reviews/')[0] + '/documents',
        headers={**headers, 'Idempotency-Key': str(uuid4())},
        data={'expected_version': '1'},
        files={'principal': ('novo.docx', db.PRIMARY.read_bytes())},
    )
    assert response.is_success, response.text
    return headers


def test_new_documents_block_pending_decision(review):
    path, owner, _, _ = review
    with db._api_client() as client:
        db._login(client, owner)
        item = _items(client, path)['revisor']
        headers = _replace_documents(client, path, owner)
        response = _post(client, path, headers, item, 'acknowledge')
        assert response.status_code == HTTPStatus.CONFLICT
        assert not _items(client, path)['revisor']['actions']


def test_concurrent_exception_and_rollback(review, monkeypatch, database):
    path, owner, approver, _ = review
    with db._api_client() as client:
        headers = db._login(client, owner)
        first = _items(client, path)['revisor']
        assert _post(client, path, headers, first, 'dismiss').is_success
        headers = db._login(client, approver)
        item = _items(client, path)['responsavel']
        enqueue = jobs.enqueue_continuity

        async def fail(*args):
            await enqueue(*args)
            raise RuntimeError('Falha após enqueue')

        with monkeypatch.context() as patch:
            patch.setattr(jobs, 'enqueue_continuity', fail)
            assert (
                _post(
                    client, path, headers, item, 'grant_exception'
                ).status_code
                == HTTPStatus.INTERNAL_SERVER_ERROR
            )
        assert not _items(client, path)['responsavel']['history']
        second = db._account(database)
        identity._assign_approver(
            Settings(), second, UUID(path.split('/')[4]), True
        )
        barrier = Barrier(2)

        def session(username):
            client.cookies.clear()
            token = db._login(client, username)
            return {
                **token,
                'Cookie': '; '.join(
                    f'{k}={v}' for k, v in client.cookies.items()
                ),
            }

        sessions = [session(approver), session(second)]

        def decide(token):
            barrier.wait(timeout=10)
            return _post(
                client, path, token, item, 'grant_exception'
            ).status_code

        with ThreadPoolExecutor(2) as executor:
            statuses = list(executor.map(decide, sessions))
        assert sorted(statuses) == [HTTPStatus.ACCEPTED, HTTPStatus.CONFLICT]
        assert (
            database.execute(
                'SELECT count(*) FROM procrastinate_jobs '
                "WHERE task_name='reviews.resume' "
                "AND args->>'run_id'=%s",
                (path.split('/')[-2],),
            ).fetchone()[0]
            == 1
        )


def test_revoked_grant_source_and_tampered_result(review, database):
    path, owner, approver, publisher = review
    with db._api_client() as client:
        token = db._login(client, approver)
        item = _items(client, path)['responsavel']
        identity._assign_approver(
            Settings(), approver, UUID(path.split('/')[4]), False
        )
        assert (
            _post(client, path, token, item, 'dismiss').status_code
            == HTTPStatus.NOT_FOUND
        )
        db._login(client, owner)
        assert (
            'Sem responsável' in _items(client, path)['responsavel']['warning']
        )
        token = db._login(client, publisher)
        policy = item['result']['policy_id']
        assert client.post(
            f'/api/v1/policy-publication/{policy}/withdraw', headers=token
        ).is_success
        identity._assign_approver(
            Settings(), approver, UUID(path.split('/')[4]), True
        )
        token = db._login(client, approver)
        assert (
            _post(client, path, token, item, 'dismiss').status_code
            == HTTPStatus.CONFLICT
        )
        headers = db._login(client, owner)
        current = _items(client, path)
        assert current['responsavel']['blocked']
        assert current['revisor']['actions']
        database.execute(
            """UPDATE cae_domain.focal_runs
               SET result=jsonb_set(result,'{rule_results,0,proposal,after}',
                   to_jsonb('90 dias'::text))
               WHERE id=%s""",
            (path.split('/')[-2],),
        )
        assert (
            _post(
                client, path, headers, current['revisor'], 'dismiss'
            ).status_code
            == HTTPStatus.CONFLICT
        )


def _assert_status(client, path, expected):
    detail = client.get(path).json()
    inbox = client.get('/api/v1/decision-inbox').json()
    entry = next(row for row in inbox if row['run_id'] == path.split('/')[-2])
    assert (detail['status'], entry['status']) == (expected, expected)


def _withdraw(client, publisher, item):
    policy = item['result']['policy_id']
    assert client.post(
        f'/api/v1/policy-publication/{policy}/withdraw',
        headers=db._login(client, publisher),
    ).is_success


def _no_resume(database, path):
    assert database.execute(
        'SELECT continuity_job_id FROM cae_domain.focal_runs WHERE id=%s',
        (path.split('/')[-2],),
    ).fetchone() == (None,)


def test_blocked_finding_allows_independent_decision(review, database):
    path, _, approver, publisher = review
    with db._api_client() as client:
        db._login(client, approver)
        with ThreadPoolExecutor(1) as executor, database.transaction():
            database.execute(
                'SELECT id FROM cae_domain.workspaces WHERE id=%s FOR UPDATE',
                (path.split('/')[4],),
            )
            database.execute(
                'SELECT id FROM cae_domain.focal_runs WHERE id=%s FOR UPDATE',
                (path.split('/')[-2],),
            )
            items = executor.submit(_items, client, path).result(timeout=5)
        _withdraw(client, publisher, items['responsavel'])
        token = db._login(client, approver)
        _assert_status(client, path, 'requires_review')
        assert _items(client, path)['revisor']['actions']
        assert _post(
            client, path, token, items['revisor'], 'dismiss'
        ).is_success
        _no_resume(database, path)
        _assert_status(client, path, 'requires_review')


def _approve_and_withdraw(client, path, approver, publisher):
    token = db._login(client, approver)
    for action in ('acknowledge', 'approve_change'):
        first = _items(client, path)['responsavel']
        assert _post(client, path, token, first, action).is_success
    _withdraw(client, publisher, first)


@pytest.mark.parametrize('action', ['acknowledge', 'dismiss'])
def test_withdrawn_approval_cannot_complete(review, database, action):
    path, _, approver, publisher = review
    with db._api_client() as client:
        _approve_and_withdraw(client, path, approver, publisher)
        token = db._login(client, approver)
        other = _items(client, path)['revisor']
        assert _post(client, path, token, other, action).is_success
        if action == 'acknowledge':
            conflict = _items(client, path)['revisor']
            assert not conflict['actions']
            assert 'sobreposição' in conflict['blocked']
        _no_resume(database, path)
        _assert_status(client, path, 'requires_review')
        assert (
            _items(client, path)['responsavel']['history'][-1]['action']
            == 'approve_change'
        )


@pytest.mark.parametrize('review', [db.INTEGRAL_PAYMENT], indirect=True)
def test_independent_change_after_withdrawal(review, database):
    path, owner, approver, publisher = review
    with db._api_client() as client:
        _approve_and_withdraw(client, path, approver, publisher)

        token = db._login(client, owner)
        items = _items(client, path)
        deadline = items['responsavel']['result']['proposal']['anchor']
        payment = items['revisor']['result']['proposal']['anchor']
        assert deadline['unit_id'] == payment['unit_id']
        assert payment['end'] <= deadline['start']
        for action in ('acknowledge', 'approve_change'):
            item = _items(client, path)['revisor']
            assert action in item['actions']
            assert _post(client, path, token, item, action).is_success

        db._login(client, approver)
        items = _items(client, path)
        assert items['responsavel']['blocked']
        assert not items['revisor']['blocked']
        for item in items.values():
            assert item['history'][-1]['action'] == 'approve_change'
        _no_resume(database, path)
        _assert_status(client, path, 'requires_review')


def test_terminal_and_missing_job_are_visible(review, database):
    path, _, approver, _ = review
    with db._api_client() as client:
        token = db._login(client, approver)
        for item in _items(client, path).values():
            assert _post(client, path, token, item, 'dismiss').is_success
        _assert_status(client, path, 'resuming')
        job = database.execute(
            'SELECT continuity_job_id FROM cae_domain.focal_runs WHERE id=%s',
            (path.split('/')[-2],),
        ).fetchone()
        database.execute(
            "UPDATE procrastinate_jobs SET status='failed' WHERE id=%s", job
        )
        _assert_status(client, path, 'failed')
        database.execute('DELETE FROM procrastinate_jobs WHERE id=%s', job)
        _assert_status(client, path, 'failed')


async def _replay_resume(dsn, run_id, database):
    settings = Settings()
    queue = jobs.queue_app(dsn, settings)
    manager = jobs.InspectionJobManager(queue.connector, settings)
    async with db.open_pool(dsn, settings) as pool, queue.open_async():
        worker = await manager.register_worker()
        job = await manager.fetch_job([jobs.INSPECTION_QUEUE], worker)
        assert job.task_kwargs == {'run_id': str(run_id)}
        attempt = focal.Attempt(job.id, worker, job.attempts)
        stale = focal.Attempt(job.id, worker, job.attempts + 1)
        query = (
            'SELECT continuity_status, provider_attempts '
            'FROM cae_domain.focal_runs WHERE id=%s'
        )
        await continuity.process(pool, run_id, stale)
        assert database.execute(query, (run_id,)).fetchone() == (
            'resuming',
            EXPECTED_CALLS,
        )
        # Reentrega após o commit e antes da confirmação do job.
        for _ in range(2):
            await continuity.process(pool, run_id, attempt)
            assert database.execute(query, (run_id,)).fetchone() == (
                'completed',
                EXPECTED_CALLS,
            )
        await manager.finish_job(job, db.Status.SUCCEEDED, False)
        await manager.unregister_worker(worker)


def test_withdrawal_between_enqueue_and_resume(review, database, dsn):
    path, _, approver, publisher = review
    with db._api_client() as client:
        token = db._login(client, approver)
        for item in _items(client, path).values():
            assert _post(client, path, token, item, 'dismiss').is_success
        _assert_status(client, path, 'resuming')
        _withdraw(client, publisher, _items(client, path)['responsavel'])
        db._login(client, approver)
        _assert_status(client, path, 'requires_review')
        db._run(_replay_resume(dsn, UUID(path.split('/')[-2]), database))
        _assert_status(client, path, 'requires_review')
