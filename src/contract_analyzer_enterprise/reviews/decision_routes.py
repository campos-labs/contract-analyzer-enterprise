"""Leitura e comandos de decisão sobre resultados imutáveis."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from .. import jobs, workspaces
from ..identity import require_mutation_user, require_user
from . import focal
from .decisions import (
    Decision,
    decision_item,
    next_target,
    overlaps,
    review_digest,
)

router = APIRouter()
Reader = Annotated[UUID, Depends(require_user)]
Writer = Annotated[UUID, Depends(require_mutation_user)]
_PATH = '/workspaces/{workspace_id}/reviews/{run_id}/decisions'
_READ_SNAPSHOT = 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'


def _effective_status(run, *, blocked):
    # O checkpoint registra o fim da espera, não a vigência das decisões.
    if run['status'] == 'resuming' and run['job_status'] not in {
        'todo',
        'doing',
    }:
        return 'failed'
    if blocked:
        return 'requires_review'
    return run['status']


async def _eligible(connection, workspace_id, today):
    current, _ = focal._current_rules(
        await focal.published_rules(connection, workspace_id), today
    )
    return {p['id']: p for p in current}


@router.get('/decision-inbox')
async def inbox(request: Request, user: Reader):
    async with request.app.state.pool.connection() as connection:
        await connection.execute(_READ_SNAPSHOT)
        rows = await connection.execute(
            """
            SELECT w.id AS workspace_id, w.name AS workspace, r.id AS run_id,
                   i.version, r.snapshot->>'party' AS party, r.created_at,
                   r.continuity_status AS status, j.status AS job_status,
                   ARRAY(
                       SELECT item->>'policy_id'
                       FROM jsonb_array_elements(r.result->'rule_results') item
                       WHERE item->>'coverage' = 'finding'
                   ) AS finding_ids, r.snapshot->'policies' AS policies,
                   i.version <> w.current_version AS stale
            FROM cae_domain.workspace_approvers a
            JOIN cae_domain.workspaces w ON w.id = a.workspace_id
            JOIN cae_domain.inspections i ON i.workspace_id = w.id
            JOIN cae_domain.focal_runs r ON r.inspection_id = i.id
            LEFT JOIN cae_queue.procrastinate_jobs j
              ON j.id = r.continuity_job_id
            WHERE a.user_id = %s AND r.continuity_status IS NOT NULL
            ORDER BY i.version <> w.current_version,
                     r.continuity_status <> 'waiting', r.created_at DESC
            """,
            (user,),
        )
        entries = await rows.fetchall()
        today = datetime.now(UTC).date().isoformat()
        by_workspace = {}
        for row in entries:
            workspace_id = row['workspace_id']
            if workspace_id not in by_workspace:
                by_workspace[workspace_id] = await _eligible(
                    connection, workspace_id, today
                )
            eligible = by_workspace[workspace_id]
            frozen = {p['id']: p for p in row.pop('policies')}
            blocked = any(
                _blocked(row, frozen[key], eligible.get(key), today)
                for key in row.pop('finding_ids')
            )
            row['status'] = _effective_status(row, blocked=blocked)
            del row['job_status']
        return entries


async def _authorized_run(
    connection, workspace_id, run_id, user, *, writing=False
):
    if writing:
        # Serializa documentos, políticas e permissões antes de reler a alçada.
        await connection.execute(
            'SELECT id FROM cae_domain.workspaces WHERE id = %s FOR UPDATE',
            (workspace_id,),
        )
    else:
        await connection.execute(_READ_SNAPSHOT)
    cursor = await connection.execute(
        """
        SELECT r.id, r.inspection_id, r.snapshot, r.result, r.scope,
               r.review_digest, i.version, w.name AS workspace,
               EXISTS (
                   SELECT 1 FROM cae_domain.workspace_approvers a
                   JOIN cae_domain.users account ON account.id = a.user_id
                   WHERE a.workspace_id = w.id AND account.active
               ) AS has_approver,
               i.version <> w.current_version AS stale, u.username,
               CASE WHEN w.owner_id = u.id THEN 'reviewer'
                    ELSE 'approver' END AS role,
               r.continuity_status AS status, j.status AS job_status
        FROM cae_domain.focal_runs r
        JOIN cae_domain.inspections i ON i.id = r.inspection_id
        JOIN cae_domain.workspaces w ON w.id = i.workspace_id
        JOIN cae_domain.users u ON u.id = %s AND u.active
        LEFT JOIN cae_queue.procrastinate_jobs j ON j.id = r.continuity_job_id
        WHERE w.id = %s AND r.id = %s AND (
            w.owner_id = u.id OR (r.continuity_status IS NOT NULL AND EXISTS (
                SELECT 1 FROM cae_domain.workspace_approvers a
                WHERE a.workspace_id = w.id AND a.user_id = u.id
            ))
        )
        """
        + (' FOR UPDATE OF r' if writing else ''),
        (user, workspace_id, run_id),
    )
    run = await cursor.fetchone()
    if not run:
        raise HTTPException(404, 'Revisão inexistente.')
    if (
        run['status']
        and review_digest(run, run['result']) != run['review_digest']
    ):
        raise HTTPException(409, 'Resultado incompatível com a revisão.')
    return run


async def _current_documents(connection, run):
    revisions = await workspaces._revisions(connection, run['inspection_id'])
    frozen = run['snapshot']['documents']
    return len(revisions) == len(frozen) and all(
        all(
            doc[key] == value
            for key, value in {**row, 'id': str(row['id'])}.items()
        )
        for doc, row in zip(frozen, revisions, strict=True)
    )


def _blocked(run, policy, current, today):
    if run['stale']:
        return 'Os documentos mudaram. Consulte a revisão corrente.'
    if policy != current or policy['withdrawn_at']:
        return 'Regra ou fonte inelegível. Solicite nova revisão.'
    check = policy['check_definition'] or {}
    source = check.get('snapshot', {})
    if any(
        source.get(field) and source[field] <= today
        for field in ('valid_until', 'withdrawn_on')
    ):
        return 'Fonte cadastral indisponível. Solicite nova revisão.'
    return None


async def _items(connection, run, workspace_id):
    if not run['status']:
        return []
    run['stale'] = run['stale'] or not await _current_documents(
        connection, run
    )
    today = datetime.now(UTC).date().isoformat()
    eligible = await _eligible(connection, workspace_id, today)
    frozen = {p['id']: p for p in run['snapshot']['policies']}
    cursor = await connection.execute(
        """
        SELECT policy_id, username, role, action, justification, created_at
        FROM cae_domain.human_decisions WHERE run_id = %s ORDER BY id
        """,
        (run['id'],),
    )
    histories = defaultdict(list)
    for event in await cursor.fetchall():
        histories[str(event['policy_id'])].append(event)
    findings = [
        row
        for row in run['result']['rule_results']
        if row['coverage'] == 'finding'
    ]
    blocks = {}
    approved = []
    invalidated = []
    for row in findings:
        key = row['policy_id']
        blocks[key] = _blocked(run, frozen[key], eligible.get(key), today)
        if any(
            event['action'] == 'approve_change' for event in histories[key]
        ):
            if blocks[key]:
                invalidated.append(row['proposal'])
            else:
                approved.append(row['proposal'])
    items = []
    for result in findings:
        key = result['policy_id']
        policy = frozen[key]
        blocked = blocks[key]
        if (
            not blocked
            and next_target(result, histories[key]) == 'proposal'
            and any(
                overlaps(result['proposal'], other) for other in invalidated
            )
        ):
            blocked = (
                'Há sobreposição com uma aprovação que perdeu a validade. '
                'Solicite nova revisão.'
            )
        item = decision_item(
            run,
            result,
            histories[key],
            blocked=blocked,
            approved=approved,
        )
        if (
            item['target']
            and not item['actions']
            and not run['has_approver']
            and not item['blocked']
        ):
            item['warning'] = (
                'Sem responsável ativo. Solicite a atribuição ao operador.'
            )
        items.append({
            **item,
            'instruction': policy['instruction'],
            'source_text': policy['source_text'],
        })
    return items


@router.get(_PATH)
async def decisions(
    request: Request, workspace_id: UUID, run_id: UUID, user: Reader
):
    async with request.app.state.pool.connection() as connection:
        run = await _authorized_run(connection, workspace_id, run_id, user)
        items = await _items(connection, run, workspace_id)
        return {
            'workspace': run['workspace'],
            'review_digest': run['review_digest'],
            'version': run['version'],
            'party': run['snapshot'].get('party'),
            'documents': run['snapshot']['documents'],
            'status': _effective_status(
                run, blocked=any(i['blocked'] for i in items)
            ),
            'stale': run['stale'],
            'items': items,
        }


async def _previous(connection, run_id, user, key, body):
    cursor = await connection.execute(
        """
        SELECT id, actor_id, policy_id, digest, action, justification
        FROM cae_domain.human_decisions
        WHERE run_id = %s AND idempotency_key = %s
        """,
        (run_id, key),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    receipt = {'id': row.pop('id')}
    if row != {'actor_id': user, **body.model_dump()}:
        raise HTTPException(409, 'Chave reutilizada com outra decisão.')
    return receipt


def _validate(items, body, run):
    item = next(
        (i for i in items if i['result']['policy_id'] == str(body.policy_id)),
        None,
    )
    if not item or item['digest'] != body.digest or item['blocked']:
        raise HTTPException(409, 'Decisão indisponível. Atualize a revisão.')
    if run['role'] != 'approver' and (
        item['result']['decision_authority'] != 'revisor'
        or body.action == 'grant_exception'
    ):
        raise HTTPException(403, 'A decisão exige alçada do responsável.')
    if body.action not in item['actions']:
        raise HTTPException(409, 'Ação incompatível com a pendência.')
    return item


def _command(
    body: Decision, idempotency_key: Annotated[UUID, Header()]
) -> tuple[Decision, UUID]:
    return body, idempotency_key


@router.post(_PATH, status_code=202)
async def decide(
    request: Request,
    workspace_id: UUID,
    run_id: UUID,
    user: Writer,
    command: Annotated[tuple[Decision, UUID], Depends(_command)],
):
    body, idempotency_key = command
    state = request.app.state
    async with state.pool.connection() as connection:
        run = await _authorized_run(
            connection, workspace_id, run_id, user, writing=True
        )
        if prior := await _previous(
            connection, run_id, user, idempotency_key, body
        ):
            return prior
        items = await _items(connection, run, workspace_id)
        item = _validate(items, body, run)
        cursor = await connection.execute(
            """
            INSERT INTO cae_domain.human_decisions (
                run_id, policy_id, actor_id, username, role,
                action, target, digest, justification, idempotency_key
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
            """,
            (
                run_id,
                body.policy_id,
                user,
                run['username'],
                run['role'],
                body.action,
                item['target'],
                body.digest,
                body.justification,
                idempotency_key,
            ),
        )
        receipt = await cursor.fetchone()
        item['history'].append({'action': body.action})
        if not any(
            i['blocked'] or next_target(i['result'], i['history'])
            for i in items
        ):
            job_id = await jobs.enqueue_continuity(
                state.queue, connection, run_id
            )
            await connection.execute(
                """
                UPDATE cae_domain.focal_runs SET continuity_status='resuming',
                    continuity_job_id=%s WHERE id=%s
                """,
                (job_id, run_id),
            )
        return receipt
