"""Entrada autenticada para envio e inspeção de conjuntos documentais."""

from asyncio import to_thread
from collections.abc import AsyncIterator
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
from pydantic import BaseModel, StringConstraints
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from . import workspaces
from .documents.opc import PackageError, PackageLimits
from .documents.service import MAX_ATTACHMENTS, MAX_TOTAL_INPUT_BYTES
from .documents.storage import LocalDocumentStorage, StorageError
from .identity import require_mutation_user, require_user
from .submission_originals import SubmissionOriginals

_DOCX = (
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
)
_MAX_REQUEST = MAX_TOTAL_INPUT_BYTES + 128 * 1024
_MAX_WORKSPACE_VERSION = 2_147_483_646
_NOT_FOUND = 'Recurso não encontrado no workspace.'


def _private(response: Response) -> None:
    response.headers['Cache-Control'] = 'private, no-store'


router = APIRouter(
    prefix='/api/v1/workspaces',
    tags=['Workspaces'],
    dependencies=[Depends(_private)],
)
_Reader = Annotated[UUID, Depends(require_user)]
_Writer = Annotated[UUID, Depends(require_mutation_user)]


class WorkspaceInput(BaseModel):
    name: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=120,
            pattern=r'^[^\x00-\x1f\x7f]+$',
        ),
    ]


class _UploadLimit(MultiPartException):
    pass


class _CompleteMultipart(MultiPartParser):
    complete = False

    def __init__(self, request: Request, *, negotiation: bool):
        super().__init__(
            request.headers,
            self._complete_stream(request),
            max_files=MAX_ATTACHMENTS + 1,
            max_fields=3 if negotiation else 1,
            max_part_size=64 if negotiation else 32,
        )

    def on_end(self) -> None:
        self.complete = True

    async def _complete_stream(self, request: Request) -> AsyncIterator[bytes]:
        async for chunk in _bounded_stream(request):
            yield chunk
        if not self.complete:
            # O parser fecha todos os spools, inclusive o da parte atual.
            raise MultiPartException('Envio multipart incompleto.')


async def _bounded_stream(request: Request) -> AsyncIterator[bytes]:
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > _MAX_REQUEST:
            raise _UploadLimit('Limite de tamanho do envio excedido.')
        yield chunk


async def parse_form(request: Request, *, negotiation=False) -> FormData:
    media_type = request.headers.get('content-type', '').partition(';')[0]
    if media_type.strip().lower() != 'multipart/form-data':
        raise HTTPException(415, 'Envie os arquivos como multipart/form-data.')
    try:
        return await _CompleteMultipart(
            request, negotiation=negotiation
        ).parse()
    except _UploadLimit as error:
        raise HTTPException(413, str(error)) from error
    except MultiPartException as error:
        raise HTTPException(400, 'Formulário inválido.') from error


def _read_version(form: FormData) -> int:
    value = form.get('expected_version')
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdecimal()
        or len(value) > len(str(_MAX_WORKSPACE_VERSION))
        or (version := int(value)) > _MAX_WORKSPACE_VERSION
    ):
        raise HTTPException(422, 'Informe uma versão esperada válida.')
    return version


async def read_files(form: FormData, *, negotiation=False) -> list[bytes]:
    allowed = (
        {
            'principal',
            'attachments',
            'run_id',
            'annex_numbers',
            'replace_attachments',
        }
        if negotiation
        else {'principal', 'anexos', 'expected_version'}
    )
    if set(form) - allowed:
        raise HTTPException(422, 'Campo de envio desconhecido.')
    principal = form.getlist('principal')
    if len(principal) != 1:
        raise HTTPException(422, 'Envie exatamente um DOCX principal.')
    files = []
    remaining = MAX_TOTAL_INPUT_BYTES
    for part in [
        *principal,
        *form.getlist('attachments' if negotiation else 'anexos'),
    ]:
        if (
            not isinstance(part, UploadFile)
            or not (part.filename or '').lower().endswith('.docx')
            or part.content_type
            not in {None, '', _DOCX, 'application/octet-stream'}
        ):
            raise HTTPException(422, 'Envie somente arquivos DOCX.')
        cap = min(PackageLimits().max_input_bytes, remaining)
        raw = await part.read(cap + 1)
        if len(raw) > cap:
            raise HTTPException(413, 'Limite de tamanho do DOCX excedido.')
        files.append(raw)
        remaining -= len(raw)
    return files


async def _submission(
    request: Request, workspace_id: UUID, user: UUID, key: UUID
) -> dict:
    state = request.app.state
    # Autoriza antes de ler o corpo multipart ou abrir arquivos.
    await workspaces.get_workspace(state.pool, workspace_id, user)
    async with state.upload_slots:
        form = await parse_form(request)
        try:
            version = _read_version(form)
            raw_files = await read_files(form)
        finally:
            await form.close()
        revisions = await to_thread(workspaces.validate_originals, raw_files)
        submission = workspaces.InspectionRequest(
            workspace_id, user, version, key
        )
        existing = await workspaces.check_submission(
            state.pool, submission, revisions
        )
        if existing is not None:
            return existing
        originals = SubmissionOriginals(
            LocalDocumentStorage(state.settings.storage_root),
            raw_files,
            revisions,
        )
        return await workspaces.schedule_inspection(
            state.pool, state.queue, submission, originals
        )


@router.post('', status_code=201)
async def create(
    request: Request, form: WorkspaceInput, user: _Writer
) -> dict:
    return await workspaces.create_workspace(
        request.app.state.pool, user, form.name
    )


@router.get('')
async def list_owned(request: Request, user: _Reader) -> list[dict]:
    return await workspaces.list_workspaces(request.app.state.pool, user)


@router.get('/{workspace_id}')
async def read(request: Request, workspace_id: UUID, user: _Reader) -> dict:
    try:
        return await workspaces.get_workspace(
            request.app.state.pool, workspace_id, user
        )
    except workspaces.WorkspaceNotFound as error:
        raise HTTPException(404, _NOT_FOUND) from error


@router.post(
    '/{workspace_id}/documents',
    status_code=202,
    openapi_extra={
        'requestBody': {
            'required': True,
            'content': {
                'multipart/form-data': {
                    'schema': {
                        'type': 'object',
                        'required': ['principal', 'expected_version'],
                        'properties': {
                            'principal': {
                                'type': 'string',
                                'format': 'binary',
                            },
                            'anexos': {
                                'type': 'array',
                                'items': {
                                    'type': 'string',
                                    'format': 'binary',
                                },
                                'maxItems': MAX_ATTACHMENTS,
                            },
                            'expected_version': {
                                'type': 'integer',
                                'minimum': 0,
                            },
                        },
                    }
                }
            },
        }
    },
)
async def upload(
    request: Request,
    workspace_id: UUID,
    user: _Writer,
    idempotency_key: Annotated[UUID, Header()],
) -> dict:
    try:
        return await _submission(request, workspace_id, user, idempotency_key)
    except workspaces.WorkspaceNotFound as error:
        raise HTTPException(404, _NOT_FOUND) from error
    except workspaces.WorkspaceConflict as error:
        raise HTTPException(409, str(error)) from error
    except PackageError as error:
        raise HTTPException(422, str(error)) from error
    except (StorageError, OSError) as error:
        raise HTTPException(503, 'Armazenamento indisponível.') from error


@router.get('/{workspace_id}/inspections/{command_id}')
async def inspection(
    request: Request, workspace_id: UUID, command_id: UUID, user: _Reader
) -> dict:
    try:
        return await workspaces.get_inspection(
            request.app.state.pool, workspace_id, user, command_id
        )
    except workspaces.WorkspaceNotFound as error:
        raise HTTPException(404, _NOT_FOUND) from error


@router.get('/{workspace_id}/documents/{revision_id}/original')
async def original(
    request: Request, workspace_id: UUID, revision_id: UUID, user: _Reader
) -> Response:
    state = request.app.state
    try:
        revision = await workspaces.get_revision(
            state.pool, workspace_id, user, revision_id
        )
        storage = LocalDocumentStorage(state.settings.storage_root)
        raw = await to_thread(storage.read, revision)
    except workspaces.WorkspaceNotFound as error:
        raise HTTPException(404, _NOT_FOUND) from error
    except (StorageError, OSError) as error:
        raise HTTPException(503, 'Original indisponível.') from error
    return Response(
        raw,
        media_type=_DOCX,
        headers={
            'Content-Disposition': (
                f'attachment; filename="{revision_id}.docx"'
            ),
            'Cache-Control': 'private, no-store',
            'X-Content-Type-Options': 'nosniff',
        },
    )
