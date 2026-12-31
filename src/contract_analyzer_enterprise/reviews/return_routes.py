"""Recebimento, conferência e adoção explícita de cópias negociadas."""

from asyncio import to_thread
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
from pydantic import BaseModel, ConfigDict, Field

from .. import workspace_routes, workspaces
from ..documents.comparison import compare
from ..documents.opc import PackageError, PackageLimits
from ..documents.service import MAX_TOTAL_INPUT_BYTES, validate_document
from ..documents.storage import LocalDocumentStorage, StorageError
from ..documents.word import map_document
from ..submission_originals import SubmissionOriginals
from . import returns
from .context import annex_numbers
from .decision_routes import Reader, Writer

router = APIRouter(prefix='/workspaces/{workspace_id}/returns')
Key = Annotated[UUID, Header(alias='Idempotency-Key')]


class Adoption(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    expected_version: int = Field(ge=1, le=2_147_483_646)
    confirm_outdated: bool = False


@router.get('')
async def history(request: Request, workspace_id: UUID, user: Reader):
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'
        )
        return dict(
            current_version=await returns.owner(conn, workspace_id, user),
            sources=await returns.sources(conn, workspace_id),
            returns=await returns.receipts(conn, workspace_id),
        )


def _read(root, doc):
    try:
        return LocalDocumentStorage(root).read(returns.revision(doc))
    except (StorageError, OSError) as error:
        raise HTTPException(409, 'Arquivo ausente ou corrompido.') from error


def _download(root, doc, name):
    return Response(
        _read(root, doc),
        media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        headers={
            'Content-Disposition': f'attachment; filename="{name}.docx"',
            'Cache-Control': 'private, no-store',
            'X-Content-Type-Options': 'nosniff',
        },
    )


async def _source(state, w, user, run_id):
    async with state.pool.connection() as conn:
        await returns.owner(conn, w, user)
        return await returns.sources(conn, w, run_id)


@router.get('/sources/{run_id}/word')
async def historical(
    request: Request, workspace_id: UUID, run_id: UUID, user: Reader
):
    state = request.app.state
    source = await _source(state, workspace_id, user, run_id)
    return await to_thread(
        _download,
        state.settings.storage_root / 'redlines',
        source['manifest'],
        f'historico-v{source["version"]}-{run_id}',
    )


def _at(docs, position):
    if not 0 <= position < len(docs):
        raise HTTPException(404, 'Arquivo não encontrado.')
    return docs[position]


@router.get('/sources/{run_id}/files/{position}')
async def original(
    request: Request,
    workspace_id: UUID,
    run_id: UUID,
    position: int,
    user: Reader,
):
    state = request.app.state
    source = await _source(state, workspace_id, user, run_id)
    return await to_thread(
        _download,
        state.settings.storage_root,
        _at(source['manifest']['documents'], position),
        f'original-{run_id}-{position}',
    )


@router.get('/{receipt_id}/files/{position}')
async def received(
    request: Request,
    workspace_id: UUID,
    receipt_id: UUID,
    position: int,
    user: Reader,
):
    state = request.app.state
    async with state.pool.connection() as conn:
        await returns.owner(conn, workspace_id, user)
        receipt = await returns.receipts(conn, workspace_id, receipt_id)
        source = await returns.sources(conn, workspace_id, receipt['run_id'])
        docs = await returns.bound_files(conn, receipt, source)
    return await to_thread(
        _download,
        state.settings.storage_root,
        _at(docs, position),
        f'devolucao-{receipt_id}-{position}',
    )


def _title(raw):
    rev, pkg = validate_document(raw, PackageLimits())
    doc = map_document(pkg, rev)
    return next(
        (
            v.text
            for u in doc.units
            if (v := u.proposed_view) and v.complete and v.text.strip()
        ),
        '',
    )


def _prepare(root, raw, source, replace, numbers):
    if not replace:
        raw.extend(_read(root, d) for d in source['manifest']['documents'][1:])
        numbers = source['annex_numbers']
    if sum(map(len, raw)) > MAX_TOTAL_INPUT_BYTES:
        raise HTTPException(413, 'Conjunto excede o limite de envio.')
    if len(numbers) != len(raw) - 1:
        raise HTTPException(422, 'Identifique todos os anexos.')
    revisions = workspaces.validate_originals(raw)
    annex_numbers([_title(b) for b in raw[1:]], tuple(numbers))
    return SubmissionOriginals(
        LocalDocumentStorage(root), raw, revisions
    ), numbers


async def _form(request):
    form = await workspace_routes.parse_form(request, negotiation=True)
    try:
        if any(len(form.getlist(k)) > 1 for k in form if k != 'attachments'):
            raise HTTPException(422, 'Campo repetido.')
        raw = await workspace_routes.read_files(form, negotiation=True)
        flag = form.get('replace_attachments', 'false')
        value = form.get('annex_numbers', '')
        if flag not in {'true', 'false'} or not isinstance(value, str):
            raise HTTPException(422, 'Opção de anexos inválida.')
        numbers = value.split(',') if value else []
        if any(n not in '12345678' or len(n) != 1 for n in numbers):
            raise HTTPException(422, 'Identifique os anexos de 1 a 8.')
        if flag == 'false' and (numbers or len(raw) > 1):
            raise HTTPException(422, 'Confirme a substituição dos anexos.')
        return (
            UUID(str(form.get('run_id'))),
            raw,
            flag == 'true',
            list(map(int, numbers)),
        )
    finally:
        await form.close()


@router.post('', status_code=201)
async def receive(
    request: Request, workspace_id: UUID, user: Writer, key: Key
):
    state = request.app.state
    async with state.pool.connection() as conn:
        await returns.owner(conn, workspace_id, user)
    async with state.upload_slots:
        try:
            run_id, raw, replace, numbers = await _form(request)
            source = await _source(state, workspace_id, user, run_id)
            originals, numbers = await to_thread(
                _prepare,
                state.settings.storage_root,
                raw,
                source,
                replace,
                numbers,
            )
            return await returns.receive(
                state.pool,
                workspace_id,
                user,
                returns.Receipt(key, source, originals, numbers),
            )
        except (PackageError, ValueError) as error:
            raise HTTPException(
                422, 'Confira origem, arquivos e numeração dos anexos.'
            ) from error
        except OSError as error:
            raise HTTPException(503, 'Armazenamento indisponível.') from error


def _annexes(root, left, right, current):
    def indexed(docs):
        return {d['annex_number']: d for d in docs[1:]}

    if any(not d.get('annex_number') for d in left[1:]):
        yield dict(
            label='Anexos atuais',
            current=current,
            changes=[],
            limitations=[
                'Numeração atual não confirmada. Confira os originais.'
            ],
        )
        return
    a, b = indexed(left), indexed(right)
    for n in sorted(a.keys() | b.keys()):
        if n in a and n in b:
            if a[n]['sha256'] == b[n]['sha256']:
                continue
            result = compare(_read(root, a[n]), _read(root, b[n]))
        else:
            result = dict(
                changes=[
                    dict(
                        kind='Anexo removido' if n in a else 'Anexo incluído',
                        before='Presente' if n in a else 'Ausente',
                        after='Presente' if n in b else 'Ausente',
                        original=None,
                        detail='Confira o arquivo integral.',
                    )
                ],
                limitations=[],
            )
        yield dict(label=f'Anexo {n}', current=current, **result)


def _compare(root, manifest, docs, active):
    sent = manifest['documents']
    raw = _read(root, docs[0])
    primary = compare(
        _read(root / 'redlines', manifest), raw, _read(root, sent[0])
    )
    results = [
        dict(label='Principal', current=False, **primary),
        *_annexes(root, sent, docs, False),
    ]
    if active:
        results.append(
            dict(
                label='Principal',
                current=True,
                **compare(_read(root, active[0]), raw),
            )
        )
        results.extend(_annexes(root, active, docs, True))
    return results


@router.get('/{receipt_id}')
async def detail(
    request: Request, workspace_id: UUID, receipt_id: UUID, user: Reader
):
    state = request.app.state
    async with state.pool.connection() as conn:
        await conn.execute(
            'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'
        )
        version = await returns.owner(conn, workspace_id, user)
        item = await returns.receipts(conn, workspace_id, receipt_id)
        source = await returns.sources(conn, workspace_id, item['run_id'])
        docs = await returns.bound_files(conn, item, source)
        active = (
            await returns.current_files(conn, workspace_id, version)
            if item['version'] != version
            else []
        )
    async with state.upload_slots:
        comparisons = await to_thread(
            _compare,
            state.settings.storage_root,
            source['manifest'],
            docs,
            active,
        )
    return dict(
        **item,
        current_version=version,
        file_count=len(docs),
        comparisons=comparisons,
    )


def _adoption(workspace_id: UUID, user: Writer, key: Key, body: Adoption):
    request = workspaces.InspectionRequest(
        workspace_id, user, body.expected_version, key
    )
    return request, body.confirm_outdated


@router.post('/{receipt_id}/adopt', status_code=202)
async def adopt(
    request: Request,
    receipt_id: UUID,
    args: Annotated[
        tuple[workspaces.InspectionRequest, bool], Depends(_adoption)
    ],
):
    command, confirm = args
    try:
        async with request.app.state.upload_slots:
            return await returns.adopt(
                request.app.state, command, receipt_id, confirm
            )
    except workspaces.WorkspaceConflict as error:
        raise HTTPException(409, str(error)) from error
    except workspaces.WorkspaceNotFound as error:
        raise HTTPException(404, 'Workspace indisponível.') from error
