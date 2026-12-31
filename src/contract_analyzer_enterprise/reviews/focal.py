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
from . import continuity, workflow
from .context import Mode, annex_numbers
from .decisions import review_digest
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
    policy_id: UUID | None
    key: UUID
    units: tuple[str | None, ...]
    mode: Mode
    annexes: tuple[int, ...] = ()
    party: str | None = None


@dataclass(frozen=True, slots=True)
class Attempt:
    job_id: int
    worker_id: int
    number: int


async def schedule(
    pool, queue, command: FocalCommand, *, settings: Settings
) -> UUID:
    if command.mode not in {'focal', 'full'}:
        raise FocalConflict('Informe o modo FOCAL ou FULL.')
    if command.mode == 'full':
        if command.units or command.policy_id is not None:
            raise FocalConflict(
                'No FULL, o workspace define os documentos e regras.'
            )
    elif not command.units or command.policy_id is None:
        raise FocalConflict(
            'Selecione uma regra e os trechos da revisão focal.'
        )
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
            SELECT id, policy_id, scope, snapshot->>'mode' AS mode,
                   snapshot->>'party' AS party,
                   snapshot->'confirmed_annexes' AS annexes
            FROM cae_domain.focal_runs
            WHERE inspection_id = %s AND idempotency_key = %s
            """,
            (command.inspection_id, command.key),
        )
        scope = list(command.units)
        if previous := await cursor.fetchone():
            if (
                previous['policy_id'] != command.policy_id
                or previous['scope'] != scope
                or previous['mode'] != command.mode
                or previous['party'] != command.party
                or tuple(previous['annexes'] or ()) != command.annexes
            ):
                raise FocalConflict('Chave reutilizada em outra revisão.')
            return previous['id']
        if (
            not inspection['report']
            or inspection['version'] != inspection['current_version']
        ):
            raise FocalConflict('A inspeção corrente precisa estar concluída.')
        if command.mode == 'focal':
            _validate_scope(inspection['report'], scope)
        revisions = await workspaces._revisions(
            connection, command.inspection_id
        )
        snapshot = {
            'documents': [
                {**revision, 'id': str(revision['id'])}
                for revision in revisions
            ],
            'model': {**_MODEL, 'id': settings.gemini_model},
            'as_of': datetime.now(UTC).date().isoformat(),
        }
        _bind_annexes(snapshot, inspection['report'], command)
        await _check_adopted_annexes(
            connection, command.inspection_id, snapshot
        )
        snapshot['model']['input_byte_limit'] = (
            settings.review_input_byte_limit
        )
        snapshot.update(
            await _workflow_snapshot(
                connection, command, snapshot['as_of'], settings
            )
        )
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


async def _check_adopted_annexes(connection, inspection_id, snapshot):
    cursor = await connection.execute(
        """
        SELECT f.annex_number FROM cae_domain.return_adoptions a
        JOIN cae_domain.return_files f ON f.return_id=a.return_id
        WHERE a.inspection_id=%s AND f.position>0 ORDER BY f.position
        """,
        (inspection_id,),
    )
    expected = [row['annex_number'] for row in await cursor.fetchall()]
    if expected and expected != [
        d['annex_number'] for d in snapshot['documents'][1:]
    ]:
        raise FocalConflict(
            'Confira a numeração dos anexos da devolução adotada.'
        )


def _bind_annexes(snapshot, report, command):
    titles = [
        next(
            (
                view['text']
                for unit in entry['document']['units']
                if (view := unit['proposed_view'])
                and view['text'].strip()
                and view['complete']
            ),
            '',
        )
        for entry in report['documents'][1:]
    ]
    try:
        numbers = annex_numbers(titles, command.annexes)
    except ValueError as error:
        raise FocalConflict(str(error)) from error
    snapshot.update(party=command.party, confirmed_annexes=command.annexes)
    for row, number in zip(snapshot['documents'][1:], numbers, strict=True):
        row['annex_number'] = number


def _validate_scope(report: dict, scope: list[str | None]) -> None:
    documents = report['documents']
    if len(documents) != len(scope):
        raise FocalConflict('Selecione um trecho de cada documento.')
    if not scope[0]:
        raise FocalConflict('Selecione um trecho no contrato principal.')
    for entry, selected in zip(documents, scope, strict=True):
        if selected is None:
            continue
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
        SELECT id, title, instruction, source_text, valid_from, valid_until,
               author_id, publisher_id, published_at, withdrawn_at,
               rule_key, precedence, applicable_term, party,
               decision_authority, check_definition, policy_version
        FROM cae_domain.focal_policies
        WHERE workspace_id = %s AND id = %s
        """,
        (command.workspace_id, command.policy_id),
    )
    policy = await cursor.fetchone()
    if policy is None or policy['published_at'] is None:
        raise FocalConflict('Selecione uma versão publicada da regra.')
    return _freeze_policy(policy)


def _freeze_policy(policy: dict) -> dict:
    return {
        key: value.isoformat()
        if isinstance(value, date)
        else str(value)
        if isinstance(value, UUID)
        else value
        for key, value in policy.items()
    }


def _current_rules(
    policies: list[dict], as_of: str
) -> tuple[list[dict], list[dict]]:
    selected = []
    excluded = []
    groups = {}
    for row in policies:
        if (
            row['valid_from'] > as_of
            or row['valid_until']
            and row['valid_until'] <= as_of
        ):
            excluded.append({
                'id': row['id'],
                'title': row['title'],
                'reason': 'outside_validity',
            })
        else:
            groups.setdefault(
                (row['rule_key'] or row['id'], row.get('party')), []
            ).append(row)
    for versions in groups.values():
        priority = max(row['precedence'] for row in versions)
        highest = [row for row in versions if row['precedence'] == priority]
        if len(highest) == 1:
            selected.extend(highest)
        for row in versions:
            if row not in selected:
                reason = (
                    'precedence_conflict'
                    if row in highest
                    else 'lower_precedence'
                )
                excluded.append({
                    'id': row['id'],
                    'title': row['title'],
                    'reason': reason,
                })
    return selected, excluded


async def published_rules(connection, workspace_id, selector=None):
    cursor = await connection.execute(
        """
        SELECT id, title, instruction, source_text,
               valid_from, valid_until, author_id, publisher_id,
               published_at, withdrawn_at, rule_key, precedence,
               applicable_term, party, decision_authority,
               check_definition, policy_version
        FROM cae_domain.focal_policies
        WHERE workspace_id = %s AND published_at IS NOT NULL
          AND (%s::text IS NULL OR rule_key = %s)
        ORDER BY id
        """,
        (workspace_id, selector, selector),
    )
    return [_freeze_policy(row) for row in await cursor.fetchall()]


async def _workflow_snapshot(connection, command, as_of, settings: Settings):
    choice = (
        await _policy_snapshot(connection, command)
        if command.policy_id
        else None
    )
    selector = choice['rule_key'] if choice else None
    if choice and not selector:
        candidates = [choice]
    else:
        candidates = await published_rules(
            connection, command.workspace_id, selector
        )
    policies, excluded = _current_rules(candidates, as_of)
    if choice:
        # A precedência exige comparar versões, mas só a solicitada
        # pertence ao recorte, mesmo quando ela for inelegível.
        policies = [row for row in policies if row['id'] == choice['id']]
        excluded = [row for row in excluded if row['id'] == choice['id']]
    return {
        'mode': command.mode,
        'workflow_version': workflow.WORKFLOW_VERSION,
        'policies': policies,
        'not_evaluated_rules': excluded,
        'budget': {
            'max_calls': settings.review_max_calls,
            'max_input_tokens': (settings.review_input_byte_limit + 512)
            * settings.review_max_calls,
            'max_output_tokens': _MODEL['max_output_tokens']
            * settings.review_max_calls,
            'max_milliseconds': _MODEL['timeout_seconds']
            * 1000
            * settings.review_max_calls,
        },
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
        if run['snapshot'].get('mode'):
            result = await workflow.execute(pool, settings, run, attempt)
        else:
            # Apenas jobs aceitos antes de mode ser obrigatório.
            result = await _evaluate(pool, settings, run, attempt)
    except PackageError, StorageError, OSError:
        result = {
            'coverage': 'unavailable',
            'reason': 'Conjunto documental indisponível.',
        }
    async with pool.connection() as connection:
        if await _lock_run(connection, run_id, attempt) is not None:
            waiting = any(
                row['coverage'] == 'finding'
                for row in result.get('rule_results', [])
            )
            digest = review_digest(run, result) if waiting else None
            await connection.execute(
                """
                UPDATE cae_domain.focal_runs
                SET result = %s, review_digest = %s, continuity_status = %s
                WHERE id = %s
                """,
                (
                    Jsonb(result),
                    digest,
                    'waiting' if waiting else None,
                    run_id,
                ),
            )
            if waiting:
                await continuity.wait_for_decisions(connection, run_id)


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
                   r.snapshot->>'mode' AS mode,
                   r.snapshot->'model' AS model,
                   r.snapshot->'budget' AS budget,
                   r.snapshot->'documents' AS documents,
                   r.snapshot->>'party' AS party,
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
        if row['mode']:
            cursor = await connection.execute(
                """
                SELECT stage, job_attempt, input_tokens, output_tokens,
                       milliseconds, reserved_input_tokens,
                       reserved_output_tokens, reserved_milliseconds,
                       completed_at IS NOT NULL AS completed
                FROM cae_domain.review_provider_calls
                WHERE run_id = %s ORDER BY id
                """,
                (run_id,),
            )
            row['calls'] = await cursor.fetchall()
        return row
