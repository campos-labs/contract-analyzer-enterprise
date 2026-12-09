import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from contract_analyzer_enterprise import identity, portal, workspace_routes
from contract_analyzer_enterprise.database import open_pool
from contract_analyzer_enterprise.jobs import queue_app
from contract_analyzer_enterprise.reviews import routes as review_routes
from contract_analyzer_enterprise.settings import Settings

logger = logging.getLogger('contract_analyzer_enterprise')


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    app.state.settings = settings

    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter(
                '%(asctime)s %(levelname)s %(name)s: %(message)s'
            )
        )
        logger.addHandler(handler)

    logger.setLevel(settings.log_level)
    logger.propagate = False

    logger.info('Aplicação iniciada')
    app.state.password_checks = asyncio.Semaphore(
        settings.password_check_concurrency
    )
    app.state.upload_slots = asyncio.Semaphore(settings.upload_concurrency)
    app.state.pool = None
    app.state.queue = None

    try:
        if settings.database_url:
            app.state.queue = queue_app(settings.database_url, settings)
            async with open_pool(settings.database_url, settings) as pool:
                app.state.pool = pool
                yield
        else:
            yield
    finally:
        app.state.pool = None
        app.state.queue = None
        logger.info('Aplicação encerrada')


app = FastAPI(
    title='Contract Analyzer Enterprise',
    description='Revisão rastreável de contratos B2B com decisões humanas.',
    version='0.1.0',
    contact={'name': 'Campos Labs'},
    lifespan=lifespan,
)
app.include_router(identity.router)
app.include_router(workspace_routes.router)
app.include_router(review_routes.router)
app.include_router(portal.router)
app.mount('/portal-assets', portal.assets, name='portal-assets')


@app.get('/healthz', tags=['Healthz'])
async def healthz_check():
    return {'status': 'ok'}
