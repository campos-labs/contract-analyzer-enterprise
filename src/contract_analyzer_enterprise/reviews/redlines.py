"""Cópia de negociação imutável por revisão, separada da retomada humana."""

from asyncio import to_thread
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
)
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..documents.model import DocumentRevision, EventKind
from ..documents.negotiation import valid_comment
from ..documents.opc import PackageLimits
from ..documents.service import validate_document
from ..documents.storage import LocalDocumentStorage, StorageError
from ..documents.word import map_document
from ..documents.writer import WriterError, blocked_changes, build_redline
from .decision_routes import Reader, Writer, _authorized_run, _items
from .decisions import target_digest

router = APIRouter()
_PATH = '/workspaces/{workspace_id}/reviews/{run_id}/redline'


class Export(BaseModel):
    model_config = ConfigDict(extra='forbid')
    review_digest: str = Field(pattern=r'^[a-f0-9]{64}$')

    comments: dict[str, str] = Field(default_factory=dict, max_length=100)

    @field_validator('comments')
    @classmethod
    def validate_comments(cls, comments):
        if not all(valid_comment(text) for text in comments.values()):
            raise ValueError('Confira o texto dos comentários de negociação.')
        return comments


async def _approvals(connection, run, workspace_id, owner):
    cursor = await connection.execute(
        """
        SELECT d.id, d.policy_id, d.digest, d.role,
               u.active AND CASE WHEN d.role = 'reviewer'
                   THEN d.actor_id = %s ELSE EXISTS (
                       SELECT 1 FROM cae_domain.workspace_approvers a
                       WHERE a.workspace_id = %s AND a.user_id = d.actor_id
                   ) END AS authorized
        FROM cae_domain.human_decisions d
        JOIN cae_domain.users u ON u.id = d.actor_id
        WHERE d.run_id = %s AND d.action = 'approve_change'
          AND d.target = 'proposal'
        """,
        (owner, workspace_id, run['id']),
    )
    return {str(d['policy_id']): d for d in await cursor.fetchall()}


def _approved(items, run, decisions):
    changes, proposals = [], []
    primary = run['snapshot']['documents'][0]
    for item in items:
        if item['blocked'] or item['target']:
            raise HTTPException(
                409, item['blocked'] or 'Há decisões pendentes.'
            )
        if item['history'][-1]['action'] != 'approve_change':
            continue
        result = item['result']
        key = result['policy_id']
        decision = decisions.get(key)
        proposal = result['proposal']
        if (
            not decision
            or not decision['authorized']
            or decision['digest']
            != target_digest(run['review_digest'], key, 'proposal')
            or (
                decision['role'] == 'reviewer'
                and result['decision_authority'] != 'revisor'
            )
        ):
            raise HTTPException(409, 'Aprovação ou alçada inválida.')
        if (
            not proposal
            or proposal['document_reference'] != primary['id']
            or [event['action'] for event in item['history']]
            != ['acknowledge', 'approve_change']
        ):
            raise HTTPException(409, 'Proposta ou histórico inválido.')
        changes.append(
            dict(
                decision_id=decision['id'],
                policy_id=key,
                proposal_sha256=proposal['sha256'],
            )
        )
        proposals.append(proposal)
    if not proposals or len(proposals) != len(decisions):
        raise HTTPException(409, 'Nenhum conjunto de aprovações aplicável.')
    return changes, proposals


async def _plan(connection, workspace_id, run_id, user, *, writing=False):
    run = await _authorized_run(
        connection, workspace_id, run_id, user, writing=writing
    )
    if run['role'] != 'reviewer':
        raise HTTPException(403, 'Somente o proprietário pode exportar.')
    if run['status'] != 'completed' or run['stale']:
        raise HTTPException(409, 'Conclua as decisões da revisão corrente.')
    items = await _items(connection, run, workspace_id)
    decisions = await _approvals(connection, run, workspace_id, user)
    changes, proposals = _approved(items, run, decisions)
    plan = dict(
        schema_version=1,
        kind='redline',
        workspace_id=str(workspace_id),
        run_id=str(run_id),
        inspection_id=str(run['inspection_id']),
        version=run['version'],
        review_digest=run['review_digest'],
        documents=run['snapshot']['documents'],
        changes=changes,
    )
    cursor = await connection.execute(
        'SELECT manifest FROM cae_domain.redlines WHERE run_id=%s', (run_id,)
    )
    existing = await cursor.fetchone()
    manifest = existing['manifest'] if existing else None
    if manifest and any(manifest.get(k) != v for k, v in plan.items()):
        raise HTTPException(409, 'O manifesto diverge da revisão.')
    return plan, proposals, manifest


def _render(root, documents, proposals, comments):
    storage = LocalDocumentStorage(root)
    main = None
    for doc in documents:
        raw = storage.read(DocumentRevision(doc['sha256'], doc['byte_size']))
        if doc['position'] == 0:
            main = raw
    return build_redline(main, proposals, comments=comments)


def _preview(root, primary, proposals):
    raw = LocalDocumentStorage(root).read(
        DocumentRevision(primary['sha256'], primary['byte_size'])
    )
    revision, package = validate_document(raw, PackageLimits())
    document = map_document(package, revision)
    comments = sum(e.kind == EventKind.COMMENT for e in document.events)
    return dict(
        blocked=blocked_changes(document, proposals),
        comments=comments,
        unanchored=sum(
            e.kind == EventKind.COMMENT and not e.ranges
            for e in document.events
        ),
        partial_text=not document.textual_coverage_complete,
        revisions=len(document.events) - comments,
        partial=not document.coverage_complete,
    )


@router.get(_PATH)
async def preview(
    request: Request, workspace_id: UUID, run_id: UUID, user: Reader
):
    state = request.app.state
    async with state.pool.connection() as connection:
        plan, proposals, manifest = await _plan(
            connection, workspace_id, run_id, user
        )
    try:
        async with state.upload_slots:
            inventory = await to_thread(
                _preview,
                state.settings.storage_root,
                plan['documents'][0],
                proposals,
            )
    except (OSError, StorageError, ValueError) as exc:
        raise HTTPException(409, 'Confira o documento principal.') from exc
    if manifest:
        await _read(
            LocalDocumentStorage(state.settings.storage_root / 'redlines'),
            manifest,
        )
    return {
        **inventory,
        'manifest': manifest,
        'review_digest': plan['review_digest'],
    }


def _check_comments(manifest, comments):
    if manifest and manifest.get('comments', {}) != comments:
        raise HTTPException(409, 'Já existe outra cópia. Atualize a revisão.')


async def _read(store, manifest):
    try:
        return await to_thread(
            store.read,
            DocumentRevision(manifest['sha256'], manifest['byte_size']),
        )
    except (OSError, StorageError) as exc:
        raise HTTPException(409, 'Cópia ausente ou corrompida.') from exc


def _command(body: Export, idempotency_key: Annotated[UUID, Header()]):
    return body, idempotency_key


@router.post(_PATH)
async def export(
    request: Request,
    workspace_id: UUID,
    run_id: UUID,
    user: Writer,
    command: Annotated[tuple[Export, UUID], Depends(_command)],
):
    body, idempotency_key = command
    state = request.app.state
    root = state.settings.storage_root
    store = LocalDocumentStorage(root / 'redlines')
    async with state.pool.connection() as connection:
        plan, proposals, manifest = await _plan(
            connection, workspace_id, run_id, user
        )
        if plan['review_digest'] != body.review_digest:
            raise HTTPException(409, 'Atualize a revisão antes de exportar.')
    # Construir fora da transação. A revisão tem um único redline, mesmo
    # com chaves diferentes ou perda da resposta depois do commit.
    if body.comments.keys() - {p['sha256'] for p in proposals}:
        raise HTTPException(422, 'Comentário sem alteração aprovada.')
    _check_comments(manifest, body.comments)
    if not manifest:
        try:
            async with state.upload_slots:
                raw = await to_thread(
                    _render, root, plan['documents'], proposals, body.comments
                )
        except (WriterError, StorageError, OSError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, WriterError)
                else 'Confira os arquivos originais.'
            )
            raise HTTPException(409, reason) from exc
        revision = DocumentRevision(sha256(raw).hexdigest(), len(raw))
        async with state.pool.connection() as connection:
            current, _, manifest = await _plan(
                connection, workspace_id, run_id, user, writing=True
            )
            if current != plan:
                raise HTTPException(409, 'As condições da revisão mudaram.')
            _check_comments(manifest, body.comments)
            if not manifest:
                manifest = dict(
                    plan,
                    comments=body.comments,
                    sha256=revision.sha256,
                    byte_size=revision.byte_size,
                )
                try:
                    await to_thread(store.save, revision, raw)
                except (OSError, StorageError) as exc:
                    raise HTTPException(
                        409, 'Falha ao publicar a cópia.'
                    ) from exc
                await connection.execute(
                    """
                    INSERT INTO cae_domain.redlines
                        (run_id, requested_by, idempotency_key, manifest)
                    VALUES (%s,%s,%s,%s)
                    """,
                    (run_id, user, idempotency_key, Jsonb(manifest)),
                )
    await _read(store, manifest)
    return {'sha256': manifest['sha256'], 'manifest': manifest}


@router.get(_PATH + '/{digest}')
async def download(
    request: Request,
    workspace_id: UUID,
    run_id: UUID,
    digest: str,
    user: Reader,
):
    state = request.app.state
    async with state.pool.connection() as connection:
        _, _, manifest = await _plan(connection, workspace_id, run_id, user)
        if not manifest or digest != manifest['sha256']:
            raise HTTPException(404, 'Cópia indisponível.')
    raw = await _read(
        LocalDocumentStorage(state.settings.storage_root / 'redlines'),
        manifest,
    )
    return Response(
        raw,
        media_type=(
            'application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document'
        ),
        headers={
            'Content-Disposition': f'attachment; filename="rev-{run_id}.docx"',
            'Cache-Control': 'private, no-store',
        },
    )
