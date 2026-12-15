"""Portal para o fluxo de revisão contratual."""

from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from starlette.staticfiles import StaticFiles

from .identity import require_user
from .reviews import focal
from .workspaces import WorkspaceNotFound

_ASSETS = Path(__file__).with_name('portal_assets')
_PRIVATE = {'Cache-Control': 'private, no-store'}
_REVIEW_STATES = {
    'queued': 'Na fila',
    'running': 'Em andamento',
    'complete': 'Concluída',
    'failed': 'Execução encerrada com falha',
}
templates = Jinja2Templates(directory=_ASSETS)
assets = StaticFiles(directory=_ASSETS / 'static')
router = APIRouter(include_in_schema=False)


@router.get('/portal')
async def portal(request: Request):
    return templates.TemplateResponse(request, 'index.html', headers=_PRIVATE)


@router.get('/portal/workspaces/{workspace_id}/reviews/{run_id}/status')
async def review_status(
    request: Request,
    workspace_id: UUID,
    run_id: UUID,
    user: Annotated[UUID, Depends(require_user)],
):
    try:
        row = await focal.read(
            request.app.state.pool, workspace_id, user, run_id
        )
    except WorkspaceNotFound as error:
        raise HTTPException(
            404, 'Revisão inexistente.', headers=_PRIVATE
        ) from error
    return templates.TemplateResponse(
        request,
        'review_status.html',
        {
            'status': row['status'],
            'label': _REVIEW_STATES[row['status']],
            'attempts': row['provider_attempts'],
        },
        headers=_PRIVATE,
    )
