"""Decisões reais pela API com PostgreSQL e provedor controlado."""

from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from threading import Barrier
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
import test_persistence_integration as db

from contract_analyzer_enterprise import identity, jobs
from contract_analyzer_enterprise.reviews import focal
from contract_analyzer_enterprise.settings import Settings

EXPECTED_CALLS = 2
pytestmark = db.pytestmark
dsn = db.dsn
database = db.database


def _prepare(client, database, publisher, directory):
    owner = db._account(database)
    headers = db._login(client, owner)
    workspace = db._create(client, headers)
    path = f'{db.BASE}/{workspace}'
    inspection = db._reversed_upload(client, path, headers, directory)
    # Duas regras distintas propõem alterar o mesmo intervalo.
    policies = []
    for authority in ('revisor', 'responsavel'):
        draft = client.post(
            path + '/policies',
            headers=headers,
            json={
                'title': 'Pagamento ' + authority,
                'instruction': 'Conferir pagamento.',
                'source_text': 'Prazo máximo de 30 dias.',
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
def review(dsn, database, monkeypatch, tmp_path):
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
            client, database, publisher, tmp_path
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
    return (
        f'{path}/reviews/{row["id"]}/decisions',
        owner,
        approver,
        publisher,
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
