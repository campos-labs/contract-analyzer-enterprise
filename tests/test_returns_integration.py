"""Devoluções autenticadas no PostgreSQL com o Writer e provedor controlado."""

import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from threading import Barrier
from uuid import uuid4

import pytest
import test_redline_integration as red
from docx_helpers import rewrite_body

from contract_analyzer_enterprise import workspaces

pytestmark = red.pytestmark
dsn = red.dsn
database = red.database
review = red.review
approved = red.approved
db = red.db


@pytest.fixture
def negotiation(approved):
    client, url, token, digest = approved
    manifest = red._generate(client, url, token, digest).json()['manifest']
    base = url.split('/reviews/')[0] + '/returns'
    return client, base, token, manifest


def _headers(token, key):
    return {**token, 'Idempotency-Key': key or str(uuid4())}


def _send(negotiation, raw, key=None, annex=None):
    client, base, token, manifest = negotiation
    files = {'principal': ('volta.docx', raw)}
    data = {'run_id': manifest['run_id']}
    if annex:
        data.update(replace_attachments='true', annex_numbers='1')
        files['attachments'] = ('anexo.docx', annex)
    return client.post(
        base, headers=_headers(token, key), data=data, files=files
    )


def _adopt(negotiation, item, v, *, key=None, confirm=False):
    client, base, token, _ = negotiation
    return client.post(
        f'{base}/{item}/adopt',
        headers=_headers(token, key),
        json={'expected_version': v, 'confirm_outdated': confirm},
    )


def _doc(tmp_path, text):
    path = tmp_path / 'retorno.docx'
    rewrite_body(path, f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>')
    return path.read_bytes()


def test_candidate_history_and_access(negotiation, review, tmp_path):
    client, base, token, manifest = negotiation
    path, _, approver, _ = review
    src = base + '/sources/' + manifest['run_id']
    sent = client.get(src + '/word')
    assert sent.headers['x-content-type-options'] == 'nosniff'
    red._assert_redline(sent.content)
    key = str(uuid4())
    raw = _doc(tmp_path, 'Pagamento em 35 dias.')
    receipt = _send(negotiation, raw, key)
    assert receipt.status_code == HTTPStatus.CREATED, receipt.text
    assert _send(negotiation, raw, key).json() == receipt.json()
    assert (
        _send(negotiation, sent.content, key).status_code
        == HTTPStatus.CONFLICT
    )
    item = receipt.json()['id']
    detail = f'{base}/{item}'
    assert client.get(detail + '/files/0').content == raw
    assert (
        client.get(detail + '/files/1').content
        == client.get(src + '/files/1').content
    )
    assert client.get(detail).json()['comparisons'][0]['changes']
    assert client.get(base).json()['current_version'] == manifest['version']
    assert (
        _adopt(negotiation, item, manifest['version']).status_code
        == HTTPStatus.ACCEPTED
    )
    assert client.get(src + '/word').content == sent.content
    assert client.get(base).json()['sources'][0]['manifest'] == manifest
    assert client.get(path).json()['stale']
    db._login(client, approver)
    for url in [
        base,
        detail,
        detail + '/files/0',
        src + '/files/0',
        src + '/word',
    ]:
        assert client.get(url).status_code == HTTPStatus.NOT_FOUND


def test_race_and_late_adoption(negotiation, tmp_path):
    client, base, _, manifest = negotiation
    version = manifest['version']
    ids = [
        _send(negotiation, _doc(tmp_path, s)).json()['id']
        for s in ['35 dias', '32 dias']
    ]
    keys = [str(uuid4()), str(uuid4())]
    barrier = Barrier(2)

    def race(i):
        barrier.wait(timeout=15)
        return _adopt(negotiation, ids[i], version, key=keys[i])

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(race, range(2)))
    assert sorted(r.status_code for r in responses) == [
        HTTPStatus.ACCEPTED,
        HTTPStatus.CONFLICT,
    ]
    i = next(i for i, r in enumerate(responses) if r.is_success)
    assert (
        _adopt(negotiation, ids[i], version, key=keys[i]).json()
        == responses[i].json()
    )
    late = ids[1 - i]
    row = client.get(f'{base}/{late}').json()
    assert any(g['current'] and g['changes'] for g in row['comparisons'])
    assert (
        _adopt(negotiation, late, version + 1).status_code
        == HTTPStatus.CONFLICT
    )
    assert _adopt(negotiation, late, version + 1, confirm=True).is_success
    assert (
        _adopt(negotiation, late, version + 2, confirm=True).status_code
        == HTTPStatus.CONFLICT
    )
    assert client.get(base).json()['current_version'] == version + 2


def test_annex_only_and_rollback(negotiation, tmp_path, monkeypatch):
    client, base, _, manifest = negotiation
    raw = client.get(base + '/sources/' + manifest['run_id'] + '/word').content
    annex = _doc(tmp_path, 'Anexo I. Prazo em dias corridos.')
    item = _send(negotiation, raw, annex=annex).json()['id']
    detail = f'{base}/{item}'
    assert any(
        c['label'] == 'Anexo 1' and c['changes']
        for c in client.get(detail).json()['comparisons']
    )
    register = workspaces._register_inspection

    async def fail(*args):
        await register(*args)
        raise RuntimeError('após agendamento')

    with monkeypatch.context() as patch:
        patch.setattr(workspaces, '_register_inspection', fail)
        failed = _adopt(negotiation, item, manifest['version'])
        assert failed.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert client.get(detail).json()['adopted_version'] is None
    assert _adopt(negotiation, item, manifest['version']).is_success


def test_historical_download_requires_current_access(
    negotiation, review, database
):
    client, base, _, manifest = negotiation
    path, owner, _, publisher = review
    src = base + '/sources/' + manifest['run_id'] + '/word'
    sent = client.get(src)
    assert sent.is_success
    item = red.decisions._items(client, path)['responsavel']
    red.decisions._withdraw(client, publisher, item)
    db._login(client, owner)
    assert client.get(src).content == sent.content
    database.execute(
        'UPDATE cae_domain.users SET active=false WHERE username=%s', (owner,)
    )
    assert client.get(src).status_code == HTTPStatus.UNAUTHORIZED


def test_failed_compensation_preserves_storage_error(
    negotiation, tmp_path, monkeypatch, caplog
):
    async def fail_publish(*args):
        raise OSError('falha de publicação')

    async def fail_compensation(*args):
        raise RuntimeError('falha de limpeza')

    monkeypatch.setattr(
        workspaces.SubmissionOriginals, 'publish', fail_publish
    )
    monkeypatch.setattr(
        workspaces.SubmissionOriginals, 'compensate', fail_compensation
    )
    response = _send(negotiation, _doc(tmp_path, 'Prazo de 31 dias.'))
    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert 'Falha ao compensar' in caplog.text


def test_review_rechecks_adopted_annex_number(
    negotiation, tmp_path, database, dsn
):
    client, base, token, manifest = negotiation
    raw = _doc(tmp_path, 'Nova minuta')
    annex = _doc(tmp_path, 'Anexo Comercial')
    item = _send(negotiation, raw, annex=annex).json()['id']
    inspection = _adopt(negotiation, item, manifest['version']).json()[
        'command_id'
    ]
    with db._worker(dsn, tmp_path):
        deadline = time.monotonic() + 20
        while not db._report_timestamp(database, inspection):
            assert time.monotonic() < deadline
            time.sleep(0.2)

    def schedule():
        return client.post(
            base.removesuffix('/returns') + '/reviews',
            headers=_headers(token, None),
            json={
                'inspection_id': inspection,
                'authorized_for_gemini': True,
                'mode': 'full',
                'annexes': [4],
            },
        )

    response = schedule()
    assert response.status_code == HTTPStatus.CONFLICT
    assert 'numeração' in response.text
    database.execute(
        'UPDATE cae_domain.return_files SET annex_number=4 '
        'WHERE return_id=%s AND position=1',
        (item,),
    )
    response = schedule()
    assert response.status_code == HTTPStatus.CONFLICT
    assert 'divergente' in response.text
    assert not database.execute(
        'SELECT 1 FROM cae_domain.focal_runs WHERE inspection_id=%s',
        (inspection,),
    ).fetchone()
