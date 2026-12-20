"""Contas locais, sessões e entrada HTTP autenticada da aplicação."""

import argparse
import json
import re
from dataclasses import dataclass
from getpass import getpass
from hashlib import scrypt, sha256
from hmac import digest
from secrets import compare_digest, token_bytes, token_urlsafe
from typing import Annotated, cast
from uuid import UUID, uuid4

import psycopg
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
)
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .settings import MAX_PASSWORD_LENGTH, Settings

router = APIRouter(prefix='/api/v1/auth', tags=['Identidade'])

MAX_LOGIN_BYTES = 4096
USERNAME = re.compile(r'[a-z0-9][a-z0-9._-]{2,63}')
SESSION_TOKEN = re.compile(r'[A-Za-z0-9_-]{43}')
SALT_SIZE = 16
DERIVED_SIZE = 32
AUTH_UNAVAILABLE = 'Autenticação indisponível.'
INVALID_CREDENTIALS = 'Credenciais inválidas.'
REQUIRES_SESSION = 'Sessão ausente ou inválida.'


class SessionInfo(BaseModel):
    user_id: UUID
    username: str
    csrf_token: str


@dataclass(frozen=True, slots=True)
class _Session:
    info: SessionInfo
    token_digest: bytes


def _pool(
    request: Request,
) -> AsyncConnectionPool[psycopg.AsyncConnection[DictRow]]:
    pool = getattr(request.app.state, 'pool', None)
    if pool is None:
        raise HTTPException(503, AUTH_UNAVAILABLE)
    return cast('AsyncConnectionPool[psycopg.AsyncConnection[DictRow]]', pool)


def _normalize_username(username: str) -> str:
    normalized = username.strip().lower()
    if not USERNAME.fullmatch(normalized):
        raise ValueError('Use 3 a 64 caracteres com letras, dígitos, ._-')
    return normalized


def _password_digest(password: bytes, salt: bytes) -> bytes:
    # scrypt N=2^16, r=8, p=2 usa cerca de 64 MiB por verificação.
    return salt + scrypt(
        password,
        salt=salt,
        n=2**16,
        r=8,
        p=2,
        dklen=DERIVED_SIZE,
        maxmem=128 * 1024 * 1024,
    )


def _check_password(password: bytes, stored: bytes | None) -> bool:
    # Mantém o custo de derivação quando a conta não existe ou está desativada.
    candidate = stored or bytes(SALT_SIZE + DERIVED_SIZE)
    derived = _password_digest(password, candidate[:SALT_SIZE])
    matches = compare_digest(candidate, derived)
    return stored is not None and matches


def _cookie_name(settings: Settings) -> str:
    return (
        '__Host-cae_session'
        if settings.session_cookie_secure
        else 'cae_session'
    )


def _session_token(request: Request) -> str | None:
    token = request.cookies.get(_cookie_name(request.app.state.settings))
    return token if token and SESSION_TOKEN.fullmatch(token) else None


def _token_digest(token: str) -> bytes:
    return sha256(token.encode('ascii')).digest()


def _session_info(token: str, user_id: UUID, username: str) -> SessionInfo:
    # O token CSRF devolvido ao cliente fica vinculado ao cookie desta sessão.
    csrf = digest(token.encode('ascii'), b'cae-csrf-v1', 'sha256').hex()
    return SessionInfo(user_id=user_id, username=username, csrf_token=csrf)


async def _read_session(request: Request) -> _Session:
    pool = _pool(request)
    token = _session_token(request)
    if token is None:
        raise HTTPException(401, REQUIRES_SESSION)
    token_digest = _token_digest(token)
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT u.id, u.username
              FROM cae_domain.sessions AS s
              JOIN cae_domain.users AS u ON u.id = s.user_id
             WHERE s.token_digest = %s AND s.expires_at > now() AND u.active
            """,
            (token_digest,),
        )
        user = await cursor.fetchone()
    if user is None:
        raise HTTPException(401, REQUIRES_SESSION)
    return _Session(
        info=_session_info(token, user['id'], user['username']),
        token_digest=token_digest,
    )


_ValidSession = Annotated[_Session, Depends(_read_session)]


def require_user(session: _ValidSession) -> UUID:
    return session.info.user_id


def _check_csrf(
    session: _ValidSession,
    x_csrf_token: Annotated[str | None, Header()] = None,
) -> _Session:
    supplied = (x_csrf_token or '').encode()
    if not compare_digest(supplied, session.info.csrf_token.encode()):
        raise HTTPException(403, 'Token CSRF ausente ou inválido.')
    return session


_MutationSession = Annotated[_Session, Depends(_check_csrf)]


def require_mutation_user(session: _MutationSession) -> UUID:
    return session.info.user_id


async def _credentials(request: Request) -> tuple[str, bytes]:
    media_type = request.headers.get('content-type', '')
    if media_type.partition(';')[0].strip().lower() != 'application/json':
        raise HTTPException(415, 'Envie as credenciais em JSON.')
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_LOGIN_BYTES:
            raise HTTPException(413, 'Credenciais excedem o limite.')
        raw.extend(chunk)
    try:
        return _parse_credentials(raw)
    except ValueError, RecursionError:
        raise HTTPException(401, INVALID_CREDENTIALS) from None


def _parse_credentials(raw: bytearray) -> tuple[str, bytes]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError
    username, password = data.get('username'), data.get('password')
    if (
        not isinstance(username, str)
        or not isinstance(password, str)
        or len(password) > MAX_PASSWORD_LENGTH
    ):
        raise ValueError
    return _normalize_username(username), password.encode()


async def _consume_login_attempt(
    connection: psycopg.AsyncConnection[DictRow],
    bucket: str,
    limit: int,
    window_seconds: int,
) -> int | None:
    bucket_digest = sha256(bucket.encode()).digest()
    cursor = await connection.execute(
        """
        INSERT INTO cae_domain.login_limits AS limits
               (bucket, attempts, expires_at)
        VALUES (%s, 1, now() + %s::double precision * interval '1 second')
        ON CONFLICT (bucket) DO UPDATE
        SET attempts = CASE WHEN limits.expires_at <= now()
                            THEN 1 ELSE limits.attempts + 1 END,
            expires_at = CASE WHEN limits.expires_at <= now()
                              THEN excluded.expires_at
                              ELSE limits.expires_at END
        WHERE limits.expires_at <= now() OR limits.attempts < %s
        RETURNING attempts
        """,
        (bucket_digest, window_seconds, limit),
    )
    if await cursor.fetchone() is not None:
        return None

    # O UPSERT mantém o registro bloqueado até o fim desta transação,
    # mesmo quando sua condição impede o incremento do contador.
    cursor = await connection.execute(
        """
        SELECT GREATEST(1, CEIL(EXTRACT(EPOCH FROM
                   (expires_at - clock_timestamp()))))::bigint AS retry_after
        FROM cae_domain.login_limits WHERE bucket = %s
        """,
        (bucket_digest,),
    )
    row = await cursor.fetchone()
    assert row is not None
    return row['retry_after']


async def _login_user(
    pool: AsyncConnectionPool[psycopg.AsyncConnection[DictRow]],
    username: str,
    address: str,
    settings: Settings,
) -> DictRow | None:
    window_seconds = settings.login_rate_limit_window_seconds
    async with pool.connection() as connection, connection.transaction():
        retry_after = await _consume_login_attempt(
            connection,
            f'address:{address}',
            settings.login_attempts_per_address,
            window_seconds,
        )
        if retry_after is None:
            retry_after = await _consume_login_attempt(
                connection,
                f'user:{username}',
                settings.login_attempts_per_user,
                window_seconds,
            )
        if retry_after is None:
            cursor = await connection.execute(
                """
                SELECT id, username, password_digest
                  FROM cae_domain.users
                 WHERE username = %s AND active
                """,
                (username,),
            )
            return await cursor.fetchone()
    raise HTTPException(
        429,
        'Limite de tentativas atingido.',
        headers={'Retry-After': str(retry_after)},
    )


async def _create_session(
    pool: AsyncConnectionPool[psycopg.AsyncConnection[DictRow]],
    user: DictRow,
    token: str,
    previous: str | None,
    duration_seconds: int,
) -> None:
    async with pool.connection() as connection, connection.transaction():
        cursor = await connection.execute(
            """
            INSERT INTO cae_domain.sessions (token_digest, user_id, expires_at)
            SELECT %s, id, now() + %s::double precision * interval '1 second'
              FROM cae_domain.users
             WHERE id = %s AND password_digest = %s AND active
            """,
            (
                _token_digest(token),
                duration_seconds,
                user['id'],
                user['password_digest'],
            ),
        )
        if not cursor.rowcount:
            raise HTTPException(401, INVALID_CREDENTIALS)
        if previous is not None:
            await connection.execute(
                'DELETE FROM cae_domain.sessions WHERE token_digest = %s',
                (_token_digest(previous),),
            )


@router.post(
    '/login',
    openapi_extra={
        'requestBody': {
            'required': True,
            'content': {
                'application/json': {
                    'schema': {
                        'type': 'object',
                        'required': ['username', 'password'],
                        'properties': {
                            'username': {'type': 'string'},
                            'password': {
                                'type': 'string',
                                'format': 'password',
                            },
                        },
                    },
                },
            },
        },
    },
)
async def login(
    request: Request,
    response: Response,
    x_login_intent: Annotated[str | None, Header()] = None,
) -> SessionInfo:
    pool = _pool(request)
    # Um formulário ou fetch cross-origin simples não pode enviar este header.
    if x_login_intent != 'login':
        raise HTTPException(403, 'Cabeçalho de login ausente ou inválido.')
    username, password = await _credentials(request)
    address = request.client.host if request.client else 'unknown'
    settings = request.app.state.settings
    user = await _login_user(pool, username, address, settings)
    stored = user['password_digest'] if user is not None else None
    async with request.app.state.password_checks:
        valid = await run_in_threadpool(_check_password, password, stored)
    if user is None or not valid:
        raise HTTPException(401, INVALID_CREDENTIALS)

    token = token_urlsafe(32)
    await _create_session(
        pool,
        user,
        token,
        _session_token(request),
        settings.session_duration_seconds,
    )
    response.headers['Cache-Control'] = 'no-store'
    response.set_cookie(
        key=_cookie_name(settings),
        value=token,
        max_age=settings.session_duration_seconds,
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite='lax',
    )
    return _session_info(token, user['id'], user['username'])


@router.get('/session')
def get_session(session: _ValidSession, response: Response) -> SessionInfo:
    response.headers['Cache-Control'] = 'no-store'
    return session.info


@router.post('/logout', status_code=204)
async def logout(request: Request, session: _MutationSession) -> Response:
    async with _pool(request).connection() as connection:
        await connection.execute(
            'DELETE FROM cae_domain.sessions WHERE token_digest = %s',
            (session.token_digest,),
        )
    settings = request.app.state.settings
    response = Response(status_code=204, headers={'Cache-Control': 'no-store'})
    response.delete_cookie(
        _cookie_name(settings),
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite='lax',
    )
    return response


def _assign_approver(settings, username, workspace, grant):
    with psycopg.connect(settings.database_url) as connection:
        row = connection.execute(
            """
            SELECT u.id FROM cae_domain.workspaces w
            JOIN cae_domain.users u ON u.username = %s
            WHERE w.id = %s AND w.owner_id <> u.id
            FOR UPDATE OF w
            """,
            (username, workspace),
        ).fetchone()
        if not row:
            raise SystemExit('Informe um workspace e uma conta distinta.')
        if grant:
            connection.execute(
                'INSERT INTO cae_domain.workspace_approvers '
                '(workspace_id, user_id) VALUES (%s, %s) '
                'ON CONFLICT DO NOTHING',
                (workspace, row[0]),
            )
        else:
            connection.execute(
                'DELETE FROM cae_domain.workspace_approvers '
                'WHERE workspace_id = %s AND user_id = %s',
                (workspace, row[0]),
            )


def main() -> None:
    parser = argparse.ArgumentParser(description='Provisionar conta local.')
    parser.add_argument(
        'command', choices=['create-user', 'grant-approver', 'revoke-approver']
    )
    parser.add_argument('username')
    parser.add_argument('workspace', nargs='?', type=UUID)
    args = parser.parse_args()
    if (args.command == 'create-user') == bool(args.workspace):
        parser.error(
            'Informe o workspace somente para atribuir ou revogar alçada.'
        )
    settings = Settings()
    if not settings.database_url:
        parser.error('Configure APP_DATABASE_URL.')
    try:
        username = _normalize_username(args.username)
    except ValueError as error:
        parser.error(str(error))
    if args.workspace:
        _assign_approver(
            settings,
            username,
            args.workspace,
            args.command == 'grant-approver',
        )
        print('Alçada atualizada.')
        return
    password = getpass('Senha: ')
    minimum = settings.password_min_length
    if not minimum <= len(password) <= MAX_PASSWORD_LENGTH:
        parser.error(
            f'A senha deve ter {minimum} a {MAX_PASSWORD_LENGTH} caracteres.'
        )
    if password != getpass('Confirme a senha: '):
        parser.error('As senhas não coincidem.')

    stored = _password_digest(password.encode(), token_bytes(SALT_SIZE))
    try:
        with psycopg.connect(settings.database_url) as connection:
            connection.execute(
                """
                INSERT INTO cae_domain.users (id, username, password_digest)
                VALUES (%s, %s, %s)
                """,
                (uuid4(), username, stored),
            )
    except psycopg.errors.UniqueViolation:
        parser.error('Nome de usuário já cadastrado.')
    except psycopg.Error:
        parser.error('Falha no banco. Confira a configuração e as migrações.')
    print(f'Conta criada: {username}')


if __name__ == '__main__':
    main()
