from http import HTTPStatus
from secrets import token_bytes

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from contract_analyzer_enterprise import identity
from contract_analyzer_enterprise.settings import Settings


@pytest.fixture
def identity_client():
    app = FastAPI()
    app.state.settings = Settings()
    # Estas requisições devem ser recusadas antes de consultar o banco.
    app.state.pool = object()
    app.include_router(identity.router)
    with TestClient(app) as client:
        yield client


def test_password_verifier_uses_distinct_salts():
    password = b'example-passphrase-for-test'
    original = identity._password_digest(password, token_bytes(16))
    assert identity._password_digest(password, token_bytes(16)) != original
    assert identity._check_password(password, original)
    assert not identity._check_password(b'wrong-passphrase-for-test', original)
    assert not identity._check_password(password, None)


def test_login_requires_custom_header(identity_client):
    result = identity_client.post(
        '/api/v1/auth/login',
        json={'username': 'example', 'password': 'test'},
    )
    assert result.status_code == HTTPStatus.FORBIDDEN
    assert 'set-cookie' not in result.headers


def test_login_refuses_a_simple_form_request(identity_client):
    result = identity_client.post(
        '/api/v1/auth/login',
        headers={'X-Login-Intent': 'login'},
        data={'username': 'example', 'password': 'test'},
    )
    assert result.status_code == HTTPStatus.UNSUPPORTED_MEDIA_TYPE


@pytest.mark.parametrize(
    ('password', 'status'),
    [('unacceptable-length-' * 15, 401), ('oversize-' * 600, 413)],
)
def test_login_never_echoes_invalid_password(
    identity_client, password, status
):
    result = identity_client.post(
        '/api/v1/auth/login',
        headers={'X-Login-Intent': 'login'},
        json={'username': 'example', 'password': password},
    )
    assert result.status_code == status
    assert password not in result.text


def test_session_requires_a_valid_cookie(identity_client):
    identity_client.cookies.set('__Host-cae_session', 'not-a-session-token')
    result = identity_client.get('/api/v1/auth/session')
    assert result.status_code == HTTPStatus.UNAUTHORIZED


def test_create_user_rejects_password_below_configured_minimum(
    monkeypatch, capsys
):
    monkeypatch.setattr('sys.argv', ['identity', 'create-user', 'example'])
    monkeypatch.setenv('APP_DATABASE_URL', 'postgresql://unused')
    monkeypatch.setenv('APP_PASSWORD_MIN_LENGTH', '24')
    monkeypatch.setattr(
        identity, 'getpass', lambda _prompt: 'uma-senha-de-teste'
    )

    with pytest.raises(SystemExit) as error:
        identity.main()
    parser_error_exit = 2
    assert error.value.code == parser_error_exit
    assert '24 a 256 caracteres' in capsys.readouterr().err
