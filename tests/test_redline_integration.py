"""Publicação do redline a partir de decisões persistidas no PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http import HTTPStatus
from io import BytesIO
from threading import Barrier
from uuid import UUID, uuid4
from zipfile import ZipFile

import pytest
import test_decisions_integration as decisions
import test_persistence_integration as db
from docx_helpers import MAIN, NS, rewrite_body
from lxml import etree

from contract_analyzer_enterprise import identity
from contract_analyzer_enterprise.reviews import redlines
from contract_analyzer_enterprise.settings import Settings

pytestmark = [
    db.pytestmark,
    pytest.mark.parametrize('review', [db.INTEGRAL_PAYMENT], indirect=True),
]
dsn = db.dsn
database = db.database
review = decisions.review
_DENIED = {HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND}


def _generate(client, url, token, digest, key=None):
    return client.post(
        url,
        headers={**token, 'Idempotency-Key': key or str(uuid4())},
        json={'review_digest': digest},
    )


@pytest.fixture
def approved(review, dsn, tmp_path):
    path, owner, approver, _ = review
    url = path.removesuffix('/decisions') + '/redline'
    with db._api_client() as client:
        token = db._login(client, approver)
        for action in ('acknowledge', 'approve_change'):
            item = decisions._items(client, path)['responsavel']
            assert decisions._post(
                client, path, token, item, action
            ).is_success
        token = db._login(client, owner)
        digest = client.get(path).json()['review_digest']
        # Mesmo com uma aprovação, ainda falta resolver outro achado.
        assert (
            _generate(client, url, token, digest).status_code
            == HTTPStatus.CONFLICT
        )
        item = decisions._items(client, path)['revisor']
        assert decisions._post(client, path, token, item, 'dismiss').is_success
        with db._worker(dsn, tmp_path):
            decisions._wait_completion(client, path)
        yield client, url, token, digest


def _assert_redline(content):
    with ZipFile(BytesIO(content)) as package:
        root = etree.fromstring(package.read(MAIN))
        assert not any(
            b'Conferido na fonte.' in package.read(name)
            for name in package.namelist()
        )
    assert root.xpath('//w:del/w:r/w:delText/text()', namespaces=NS) == ['45']
    assert root.xpath('//w:ins/w:r/w:t/text()', namespaces=NS) == ['30']
    assert ''.join(root.xpath('//w:t/text()', namespaces=NS)) == (
        'Pagamento em 30 dias conforme §18 do Anexo I.'
    )


def _concurrent_publish(client, url, token, digest, key):
    barrier = Barrier(2)

    def publish():
        barrier.wait(timeout=10)
        return _generate(client, url, token, digest, key)

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(publish) for _ in range(2)]
        for future in futures:
            assert future.result().status_code == HTTPStatus.OK
    receipt = futures[0].result().json()
    assert receipt == futures[1].result().json()
    assert _generate(client, url, token, digest, key).json() == receipt
    return receipt


def _assert_originals(client, path, documents, tmp_path):
    workspace = path.split('/reviews/')[0]
    for i, doc in enumerate(documents):
        original = client.get(f'{workspace}/documents/{doc["id"]}/original')
        assert (
            original.content == (tmp_path / f'documento-{i}.docx').read_bytes()
        )


def test_publish_once_from_approved_change(approved, review, tmp_path):
    client, url, token, digest = approved
    path, _, approver, _ = review
    assert (
        _generate(client, url, token, '0' * 64).status_code
        == HTTPStatus.CONFLICT
    )
    before = client.get(path).json()
    key = str(uuid4())
    receipt = _concurrent_publish(client, url, token, digest, key)
    manifest = receipt['manifest']
    assert manifest['run_id'] == path.split('/')[-2]
    assert manifest['review_digest'] == digest
    assert manifest['sha256'] == receipt['sha256']
    assert manifest['documents'] == before['documents']
    (change,) = manifest['changes']
    item = decisions._items(client, path)['responsavel']['result']
    assert change['policy_id'] == item['policy_id']
    assert change['proposal_sha256'] == item['proposal']['sha256']
    download = f'{url}/{receipt["sha256"]}'
    response = client.get(download)
    assert response.status_code == HTTPStatus.OK
    assert sha256(response.content).hexdigest() == receipt['sha256']
    _assert_redline(response.content)
    assert client.get(path).json() == before
    _assert_originals(client, path, before['documents'], tmp_path)

    token = db._login(client, approver)
    assert _generate(client, url, token, digest, key).status_code in _DENIED
    assert client.get(download).status_code in _DENIED


@pytest.mark.parametrize('cause', ['source', 'authority', 'annex'])
def test_redline_revalidates_at_download_and_replay(
    approved, review, tmp_path, cause
):
    client, url, token, digest = approved
    path, owner, approver, publisher = review
    key = str(uuid4())
    receipt = _generate(client, url, token, digest, key).json()
    download = f'{url}/{receipt["sha256"]}'
    item = decisions._items(client, path)['responsavel']
    if cause == 'source':
        decisions._withdraw(client, publisher, item)
        token = db._login(client, owner)
    elif cause == 'authority':
        identity._assign_approver(
            Settings(), approver, UUID(path.split('/')[4]), False
        )
    else:
        # Mesmo principal, Anexo I alterado na segunda posição dos anexos.
        rewrite_body(
            tmp_path / 'documento-2.docx',
            '<w:p><w:r><w:t>Anexo I. Novo prazo.</w:t></w:r></w:p>',
        )
        response = client.post(
            path.split('/reviews/')[0] + '/documents',
            headers={**token, 'Idempotency-Key': str(uuid4())},
            data={'expected_version': '1'},
            files=[
                ('principal' if i == 0 else 'anexos', (p.name, p.read_bytes()))
                for i, p in enumerate(
                    sorted(tmp_path.glob('documento-*.docx'))
                )
            ],
        )
        assert response.is_success, response.text
        assert client.get(path).json()['stale']
    assert (
        _generate(client, url, token, digest, key).status_code
        == HTTPStatus.CONFLICT
    )
    assert client.get(download).status_code == HTTPStatus.CONFLICT
    assert (
        decisions._items(client, path)['responsavel']['history']
        == item['history']
    )


def test_revoke_during_render(approved, review, monkeypatch, tmp_path):
    client, url, token, digest = approved
    path, _, approver, _ = review
    render = redlines._render

    def revoke(*args):
        raw = render(*args)
        identity._assign_approver(
            Settings(), approver, UUID(path.split('/')[4]), False
        )
        return raw

    monkeypatch.setattr(redlines, '_render', revoke)
    response = _generate(client, url, token, digest)
    assert response.status_code == HTTPStatus.CONFLICT
    assert not (tmp_path / 'redlines').exists()


def test_recover_after_storage_before_commit(approved, monkeypatch, tmp_path):
    client, url, token, digest = approved
    key = str(uuid4())
    save = redlines.LocalDocumentStorage.save

    def crash(*args):
        save(*args)
        raise OSError('Simula queda após publicação')

    with monkeypatch.context() as patch:
        patch.setattr(redlines.LocalDocumentStorage, 'save', crash)
        assert (
            _generate(client, url, token, digest, key).status_code
            == HTTPStatus.CONFLICT
        )
    (file,) = (tmp_path / 'redlines').rglob('*.docx')
    content = file.read_bytes()
    download = f'{url}/{file.stem}'
    assert client.get(download).status_code == HTTPStatus.NOT_FOUND
    assert (
        _generate(client, url, token, digest, key).json()['sha256']
        == file.stem
    )
    assert client.get(download).content == content
    file.write_bytes(b'corrompido')
    assert client.get(download).status_code == HTTPStatus.CONFLICT
    assert (
        _generate(client, url, token, digest, key).status_code
        == HTTPStatus.CONFLICT
    )
    assert file.read_bytes() == b'corrompido'


def test_public_comment_bound_to_immutable_copy(approved, review):
    client, url, token, digest = approved
    path, _, approver, _ = review
    preview = client.get(url).json()
    assert preview['manifest'] is None
    assert preview['blocked'] == {}
    assert preview['comments'] == preview['revisions'] == 0
    item = decisions._items(client, path)['responsavel']
    key = item['result']['proposal']['sha256']
    headers = {**token, 'Idempotency-Key': str(uuid4())}

    def send(comments):
        return client.post(
            url,
            headers=headers,
            json=dict(review_digest=digest, comments=comments),
        )

    assert (
        send({'wrong': 'Externo'}).status_code
        == HTTPStatus.UNPROCESSABLE_ENTITY
    )
    assert send({key: ' '}).status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    comments = {key: 'Favor confirmar o prazo.'}
    receipt = send(comments).json()
    assert send(comments).json() == receipt
    assert send({key: 'Outra mensagem'}).status_code == HTTPStatus.CONFLICT
    assert send({}).status_code == HTTPStatus.CONFLICT
    manifest = client.get(url).json()['manifest']
    assert manifest == receipt['manifest']
    assert manifest['comments'] == comments
    content = client.get(url + '/' + receipt['sha256']).content
    _assert_redline(content)
    with ZipFile(BytesIO(content)) as package:
        assert comments[key].encode() in package.read('word/comments.xml')
    db._login(client, approver)
    assert client.get(url).status_code in _DENIED
