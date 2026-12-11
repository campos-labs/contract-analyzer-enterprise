"""Portal para o fluxo de revisão contratual."""

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates
from starlette.staticfiles import StaticFiles

_ASSETS = Path(__file__).with_name('portal_assets')
templates = Jinja2Templates(directory=_ASSETS)
assets = StaticFiles(directory=_ASSETS / 'static')
router = APIRouter(include_in_schema=False)


@router.get('/portal')
async def portal(request: Request):
    return templates.TemplateResponse(
        request, 'index.html', headers={'Cache-Control': 'private, no-store'}
    )
