"""Entradas autenticadas para revisão focal e publicação de regras."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
)
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, StringConstraints

from .. import workspaces
from ..identity import require_mutation_user, require_user
from . import decision_routes, focal, redlines, return_routes
from .rule_checks import Checks


def _private(response: Response) -> None:
    response.headers['Cache-Control'] = 'private, no-store'


router = APIRouter(prefix='/api/v1', dependencies=[Depends(_private)])
router.include_router(decision_routes.router)
router.include_router(redlines.router)
router.include_router(return_routes.router)
Reader = Annotated[UUID, Depends(require_user)]
Writer = Annotated[UUID, Depends(require_mutation_user)]
UnitId = Annotated[
    str, StringConstraints(pattern=r'^u[0-9]{6,}$', max_length=20)
]
PolicyText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=3500),
]


class ReviewInput(BaseModel):
    party: Literal['contratante', 'contratada'] | None = None
    annexes: list[Annotated[int, Field(strict=True, ge=1, le=8)]] = Field(
        default_factory=list, max_length=8
    )
    inspection_id: UUID
    policy_id: UUID | None = None
    units: list[UnitId | None] = Field(default_factory=list, max_length=9)
    mode: Literal['focal', 'full']
    authorized_for_gemini: Literal[True]


class PolicyInput(BaseModel):
    party: Literal['contratante', 'contratada'] | None = None
    title: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
    ]
    instruction: PolicyText
    source_text: PolicyText
    valid_from: date
    valid_until: date | None = None
    rule_key: (
        Annotated[
            str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9_-]{0,79}$')
        ]
        | None
    ) = None
    precedence: int = Field(default=0, ge=0, le=1000)
    applicable_term: (
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True, min_length=1, max_length=200
            ),
        ]
        | None
    ) = None
    decision_authority: Literal['revisor', 'responsavel'] = 'revisor'
    check: Checks | None = None


@router.post('/workspaces/{workspace_id}/reviews', status_code=202)
async def start_review(
    request: Request,
    workspace_id: UUID,
    body: ReviewInput,
    user: Writer,
    idempotency_key: Annotated[UUID, Header()],
):
    state = request.app.state
    try:
        run_id = await focal.schedule(
            state.pool,
            state.queue,
            focal.FocalCommand(
                workspace_id,
                user,
                body.inspection_id,
                body.policy_id,
                idempotency_key,
                tuple(body.units),
                body.mode,
                tuple(body.annexes),
                body.party,
            ),
            settings=state.settings,
        )
    except workspaces.WorkspaceNotFound as error:
        raise HTTPException(
            404, 'Workspace ou inspeção inexistente.'
        ) from error
    except focal.FocalConflict as error:
        raise HTTPException(409, str(error)) from error
    return {'id': run_id}


@router.get('/workspaces/{workspace_id}/reviews')
async def list_reviews(request: Request, workspace_id: UUID, user: Reader):
    async with request.app.state.pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT r.id, i.version, coalesce(p.title, 'Revisão completa')
                   AS title, r.created_at, r.snapshot->>'mode' AS mode,
                   r.snapshot->>'party' AS party
            FROM cae_domain.focal_runs r
            JOIN cae_domain.inspections i ON i.id = r.inspection_id
            JOIN cae_domain.workspaces w ON w.id = i.workspace_id
            LEFT JOIN cae_domain.focal_policies p ON p.id = r.policy_id
            WHERE w.id = %s AND w.owner_id = %s
            ORDER BY r.created_at DESC, r.id LIMIT 50
            """,
            (workspace_id, user),
        )
        return await cursor.fetchall()


@router.get('/workspaces/{workspace_id}/reviews/{run_id}')
async def read_review(
    request: Request, workspace_id: UUID, run_id: UUID, user: Reader
):
    try:
        return await focal.read(
            request.app.state.pool, workspace_id, user, run_id
        )
    except workspaces.WorkspaceNotFound as error:
        raise HTTPException(404, 'Revisão inexistente.') from error


@router.post('/workspaces/{workspace_id}/policies', status_code=201)
async def draft_policy(
    request: Request, workspace_id: UUID, body: PolicyInput, user: Writer
):
    if body.valid_until and body.valid_until <= body.valid_from:
        raise HTTPException(
            422, 'O fim da vigência deve ser posterior ao início.'
        )
    async with request.app.state.pool.connection() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO cae_domain.focal_policies (
                id, workspace_id, author_id, title, instruction, source_text,
                valid_from, valid_until, rule_key, precedence,
                applicable_term, party, decision_authority, check_definition
            )
            SELECT %s, w.id, w.owner_id, %s, %s, %s, %s, %s,
                   %s, %s, %s, %s, %s, %s
            FROM cae_domain.workspaces w WHERE w.id = %s AND w.owner_id = %s
            RETURNING id
            """,
            (
                uuid4(),
                body.title,
                body.instruction,
                body.source_text,
                body.valid_from,
                body.valid_until,
                body.rule_key,
                body.precedence,
                body.applicable_term,
                body.party,
                body.decision_authority,
                Jsonb(body.check.model_dump(mode='json'))
                if body.check
                else None,
                workspace_id,
                user,
            ),
        )
        if (row := await cursor.fetchone()) is None:
            raise HTTPException(404, 'Workspace inexistente.')
        return row


@router.get('/workspaces/{workspace_id}/policies')
async def list_policies(request: Request, workspace_id: UUID, user: Reader):
    async with request.app.state.pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT p.id, p.title, p.published_at, p.withdrawn_at, p.party
            FROM cae_domain.focal_policies p
            JOIN cae_domain.workspaces w ON w.id = p.workspace_id
            WHERE w.id = %s AND w.owner_id = %s
            ORDER BY p.valid_from DESC, p.id LIMIT 100
            """,
            (workspace_id, user),
        )
        return await cursor.fetchall()


async def _publisher(connection, user: UUID, username: str | None) -> None:
    cursor = await connection.execute(
        'SELECT 1 FROM cae_domain.users '
        'WHERE id = %s AND username = %s AND active',
        (user, username),
    )
    if await cursor.fetchone() is None:
        raise HTTPException(403, 'A conta não tem alçada de publicação.')


@router.get('/policy-publication')
async def publication(request: Request, user: Reader):
    state = request.app.state
    async with state.pool.connection() as connection:
        await _publisher(
            connection, user, state.settings.review_publisher_username
        )
        cursor = await connection.execute(
            """
            SELECT p.id, p.title, p.instruction, p.source_text, p.valid_from,
                   p.valid_until, p.published_at, w.name AS workspace,
                   p.rule_key, p.precedence, p.decision_authority,
                   p.applicable_term, p.party, p.check_definition
            FROM cae_domain.focal_policies p
            JOIN cae_domain.workspaces w ON w.id = p.workspace_id
            WHERE p.withdrawn_at IS NULL AND p.author_id <> %s
            ORDER BY p.published_at NULLS FIRST, p.id LIMIT 100
            """,
            (user,),
        )
        return await cursor.fetchall()


@router.post('/policy-publication/{policy_id}/{action}', status_code=204)
async def change_publication(
    request: Request,
    policy_id: UUID,
    action: Literal['publish', 'withdraw'],
    user: Writer,
):
    state = request.app.state
    async with state.pool.connection() as connection:
        await _publisher(
            connection, user, state.settings.review_publisher_username
        )
        # Mesma ordem de locks da decisão. Uma publicação concorrente
        # não pode trocar a precedência durante a validação de alçada.
        await connection.execute(
            'SELECT id FROM cae_domain.workspaces WHERE id = '
            '(SELECT workspace_id FROM cae_domain.focal_policies '
            'WHERE id = %s) '
            'FOR UPDATE',
            (policy_id,),
        )
        if action == 'publish':
            result = await connection.execute(
                """
                UPDATE cae_domain.focal_policies
                SET published_at = now(), publisher_id = %s
                WHERE id = %s AND published_at IS NULL AND author_id <> %s
                """,
                (user, policy_id, user),
            )
        else:
            result = await connection.execute(
                """
                UPDATE cae_domain.focal_policies SET withdrawn_at = now()
                WHERE id = %s AND published_at IS NOT NULL
                  AND withdrawn_at IS NULL
                """,
                (policy_id,),
            )
        if result.rowcount != 1:
            raise HTTPException(409, 'Ação indisponível para esta versão.')
