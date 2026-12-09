"""Agendamento e execução do primeiro fluxo FOCAL."""

from asyncio import to_thread
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import httpx
from psycopg.types.json import Jsonb

from .. import workspaces
from ..documents.opc import PackageError
from ..documents.storage import StorageError
from ..jobs import enqueue_focal
from ..settings import Settings
from .gemini import GeminiAdapter, GeminiError
from .semantic import (
    PROMPT_VERSION,
    FocalRule,
    ScopedDocument,
    SourceSnapshot,
    evaluate_focal,
)

_MODEL = {
    'id': 'gemini-4-hydrogen',
    'thinking_level': 'MEDIUM',
    'timeout_seconds': 45,
    'max_output_tokens': 8192,
    'attempt_limit': 2,
    'input_byte_limit': 12_000,
    'prompt_version': PROMPT_VERSION,
}


class FocalConflict(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class FocalCommand:
    workspace_id: UUID
    user_id: UUID
    inspection_id: UUID
    policy_id: UUID
    key: UUID
    units: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Attempt:
    job_id: int
    worker_id: int
    number: int


async def schedule(pool, queue, command: FocalCommand) -> UUID:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT w.current_version, i.version, i.report
            FROM cae_domain.workspaces w
            JOIN cae_domain.inspections i ON i.workspace_id = w.id
            WHERE w.id = %s AND w.owner_id = %s AND i.id = %s
            FOR UPDATE OF w
            """,
            (command.workspace_id, command.user_id, command.inspection_id),
        )
        inspection = await cursor.fetchone()
        if inspection is None:
            raise workspaces.WorkspaceNotFound
        cursor = await connection.execute(
            """
            SELECT id, policy_id, scope FROM cae_domain.focal_runs
            WHERE inspection_id = %s AND idempotency_key = %s
            """,
            (command.inspection_id, command.key),
        )
        scope = list(command.units)
        if previous := await cursor.fetchone():
            if (
                previous['policy_id'] != command.policy_id
                or previous['scope'] != scope
            ):
                raise FocalConflict('Chave reutilizada em outra revisão.')
            return previous['id']
        if (
            not inspection['report']
            or inspection['version'] != inspection['current_version']
        ):
            raise FocalConflict('A inspeção corrente precisa estar concluída.')
        _validate_scope(inspection['report'], scope)
        policy = await _policy_snapshot(connection, command)
        revisions = await workspaces._revisions(
            connection, command.inspection_id
        )
        snapshot = {
            'documents': [
                {**revision, 'id': str(revision['id'])}
                for revision in revisions
            ],
            'policy': policy,
            'model': _MODEL,
            'as_of': datetime.now(UTC).date().isoformat(),
        }
        run_id = uuid4()
        job_id = await enqueue_focal(queue, connection, run_id)
        await connection.execute(
            """
            INSERT INTO cae_domain.focal_runs (
                id, inspection_id, requested_by, policy_id, job_id,
                idempotency_key, scope, snapshot
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                command.inspection_id,
                command.user_id,
                command.policy_id,
                job_id,
                command.key,
                Jsonb(scope),
                Jsonb(snapshot),
            ),
        )
        return run_id


def _validate_scope(report: dict, scope: list[str]) -> None:
    documents = report['documents']
    if len(documents) != len(scope):
        raise FocalConflict('Selecione um trecho de cada documento.')
    for entry, selected in zip(documents, scope, strict=True):
        if not any(
            unit['id'] == selected
            and (view := unit['proposed_view'])
            and view['complete']
            and view['text'].strip()
            for unit in entry['document']['units']
        ):
            raise FocalConflict(
                'Selecione somente trechos de leitura completa.'
            )


async def _policy_snapshot(connection, command: FocalCommand) -> dict:
    cursor = await connection.execute(
        """
        SELECT title, instruction, source_text, valid_from, valid_until,
               author_id, publisher_id, published_at, withdrawn_at
        FROM cae_domain.focal_policies
        WHERE workspace_id = %s AND id = %s
        """,
        (command.workspace_id, command.policy_id),
    )
    policy = await cursor.fetchone()
    if policy is None or policy['published_at'] is None:
        raise FocalConflict('Selecione uma versão publicada da regra.')
    return {
        key: value.isoformat()
        if isinstance(value, date)
        else str(value)
        if isinstance(value, UUID)
        else value
        for key, value in policy.items()
    }


async def _lock_run(connection, run_id, attempt):
    cursor = await connection.execute(
        """
        SELECT r.* FROM cae_domain.focal_runs r
        JOIN cae_queue.procrastinate_jobs j ON j.id = r.job_id
        WHERE r.id = %s AND r.result IS NULL AND j.id = %s
          AND j.status = 'doing' AND j.worker_id = %s AND j.attempts = %s
        FOR UPDATE OF j, r
        """,
        (run_id, attempt.job_id, attempt.worker_id, attempt.number),
    )
    return await cursor.fetchone()


class _ProviderUnavailable(RuntimeError):
    pass


class _SourceIneligible(RuntimeError):
    pass


async def _reserve(pool, run_id, attempt) -> None:
    async with pool.connection() as connection:
        run = await _lock_run(connection, run_id, attempt)
        if run is None:
            raise _ProviderUnavailable('Tentativa perdeu a posse do job.')
        cursor = await connection.execute(
            """
            SELECT withdrawn_at, valid_from, valid_until,
                   (now() AT TIME ZONE 'UTC')::date AS today
            FROM cae_domain.focal_policies
            WHERE id = %s FOR SHARE
            """,
            (run['policy_id'],),
        )
        policy = await cursor.fetchone()
        today = policy['today']
        if (
            policy['withdrawn_at'] is not None
            or policy['valid_from'] > today
            or (policy['valid_until'] and policy['valid_until'] <= today)
        ):
            raise _SourceIneligible('Fonte inelegível antes do envio.')
        if (
            run['provider_attempts']
            >= run['snapshot']['model']['attempt_limit']
        ):
            raise _ProviderUnavailable(
                'Limite de tentativas do modelo atingido.'
            )
        await connection.execute(
            """
            UPDATE cae_domain.focal_runs
            SET provider_attempts = provider_attempts + 1 WHERE id = %s
            """,
            (run_id,),
        )


async def process(
    pool, settings: Settings, run_id: UUID, attempt: Attempt
) -> None:
    async with pool.connection() as connection:
        run = await _lock_run(connection, run_id, attempt)
    if run is None:
        return
    try:
        result = await _evaluate(pool, settings, run, attempt)
    except PackageError, StorageError, OSError:
        result = {
            'coverage': 'unavailable',
            'reason': 'Conjunto documental indisponível.',
        }
    async with pool.connection() as connection:
        if await _lock_run(connection, run_id, attempt) is not None:
            await connection.execute(
                'UPDATE cae_domain.focal_runs SET result = %s WHERE id = %s',
                (Jsonb(result), run_id),
            )


async def _evaluate(pool, settings, run, attempt) -> dict:
    snapshot = run['snapshot']
    model = snapshot['model']
    policy = snapshot['policy']
    reference = str(run['policy_id'])
    report = await to_thread(
        workspaces._inspect_revisions,
        settings.storage_root,
        snapshot['documents'],
    )
    documents = tuple(
        ScopedDocument(row['id'], doc.role, doc.document, (unit,))
        for row, doc, unit in zip(
            snapshot['documents'], report.documents, run['scope'], strict=True
        )
    )
    source = SourceSnapshot(
        reference,
        policy['source_text'],
        date.fromisoformat(policy['valid_from']),
        date.fromisoformat(policy['valid_until'])
        if policy['valid_until']
        else None,
        datetime.fromisoformat(policy['withdrawn_at']).date()
        if policy['withdrawn_at']
        else None,
    )
    usage = {}

    async def interpret(prompt, schema):
        key = settings.gemini_api_key
        if not key or not key.get_secret_value():
            raise _ProviderUnavailable(
                'Credencial Gemini indisponível no worker.'
            )
        if model['prompt_version'] != PROMPT_VERSION:
            raise _ProviderUnavailable(
                'Versão do prompt indisponível no worker.'
            )
        if len(prompt.encode('utf-8')) > model['input_byte_limit']:
            raise _ProviderUnavailable(
                'Recorte acima do limite de entrada desta rota.'
            )
        await _reserve(pool, run['id'], attempt)
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(retries=0), trust_env=False
        ) as client:
            response = await GeminiAdapter(
                client, key.get_secret_value()
            ).generate(
                model=model['id'],
                prompt=prompt,
                schema=schema,
                thinking_level=model['thinking_level'],
                timeout_seconds=model['timeout_seconds'],
                max_output_tokens=model['max_output_tokens'],
            )
        usage.update(
            model_version=response.model_version, tokens=asdict(response.usage)
        )
        return response.payload

    try:
        outcome = await evaluate_focal(
            FocalRule(reference, policy['instruction'], (reference,)),
            documents,
            (source,),
            as_of=date.fromisoformat(snapshot['as_of']),
            interpret=interpret,
        )
    except GeminiError as error:
        return {
            'coverage': 'unavailable',
            'reason': str(error),
            'model_version': error.model_version,
            'tokens': asdict(error.usage),
        }
    except _ProviderUnavailable as error:
        return {'coverage': 'unavailable', 'reason': str(error)}
    except _SourceIneligible as error:
        return {'coverage': 'insufficient_evidence', 'reason': str(error)}
    return {**asdict(outcome), **usage}


async def read(pool, workspace_id: UUID, user_id: UUID, run_id: UUID) -> dict:
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """
            SELECT r.id, r.provider_attempts, r.result, r.scope, i.version,
                   r.snapshot->'model' AS model,
                   r.snapshot->'documents' AS documents,
                   CASE WHEN r.result IS NOT NULL THEN 'complete'
                        WHEN j.status = 'todo' THEN 'queued'
                        WHEN j.status = 'doing' THEN 'running'
                        ELSE 'failed' END AS status
            FROM cae_domain.focal_runs r
            JOIN cae_domain.inspections i ON i.id = r.inspection_id
            JOIN cae_domain.workspaces w ON w.id = i.workspace_id
            LEFT JOIN cae_queue.procrastinate_jobs j ON j.id = r.job_id
            WHERE r.id = %s AND w.id = %s AND w.owner_id = %s
            """,
            (run_id, workspace_id, user_id),
        )
        row = await cursor.fetchone()
        if row is None:
            raise workspaces.WorkspaceNotFound
        return row
