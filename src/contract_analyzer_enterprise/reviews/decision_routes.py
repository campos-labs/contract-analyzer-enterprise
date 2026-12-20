"""Leitura e comandos de decisão sobre resultados imutáveis."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from .. import jobs, workspaces
from ..identity import require_mutation_user, require_user
from . import focal
from .decisions import Decision, decision_item, next_target, review_digest

router = APIRouter()
Reader = Annotated[UUID, Depends(require_user)]
Writer = Annotated[UUID, Depends(require_mutation_user)]
_PATH = '/workspaces/{workspace_id}/reviews/{run_id}/decisions'


@router.get('/decision-inbox')
async def inbox(request: Request, user: Reader):
    async with request.app.state.pool.connection() as connection:
        rows = await connection.execute(
            """
            SELECT w.id AS workspace_id, w.name AS workspace, r.id AS run_id,
                   i.version, r.snapshot->>'party' AS party, r.created_at,
                   r.continuity_status AS status,
                   i.version <> w.current_version AS stale
            FROM cae_domain.workspace_approvers a
            JOIN cae_domain.workspaces w ON w.id = a.workspace_id
            JOIN cae_domain.inspections i ON i.workspace_id = w.id
            JOIN cae_domain.focal_runs r ON r.inspection_id = i.id
            WHERE a.user_id = %s AND r.continuity_status IS NOT NULL
            ORDER BY i.version <> w.current_version,
                     r.continuity_status <> 'waiting', r.created_at DESC
            """,
            (user,),
        )
        return await rows.fetchall()


async def _authorized_run(connection, workspace_id, run_id, user):
    # O mesmo lock serializa troca de documentos, publicação de regras e
    # concessão/revogação de acesso. Releia permissões após a espera.
    await connection.execute(
        'SELECT id FROM cae_domain.workspaces WHERE id = %s FOR UPDATE',
        (workspace_id,),
    )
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
               CASE WHEN r.continuity_status = 'resuming'
                     AND j.status NOT IN ('todo','doing') THEN 'failed'
                    ELSE r.continuity_status END AS status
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
        ) FOR UPDATE OF r
        """,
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
    current, _ = focal._current_rules(
        await focal.published_rules(connection, workspace_id), today
    )
    eligible = {p['id']: p for p in current}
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
    approved = [
        row['proposal']
        for row in findings
        if any(
            event['action'] == 'approve_change'
            for event in histories[row['policy_id']]
        )
    ]
    items = []
    for result in findings:
        key = result['policy_id']
        policy = frozen[key]
        item = decision_item(
            run,
            result,
            histories[key],
            blocked=_blocked(run, policy, eligible.get(key), today),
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
            'version': run['version'],
            'party': run['snapshot'].get('party'),
            'documents': run['snapshot']['documents'],
            'status': run['status'],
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
        run = await _authorized_run(connection, workspace_id, run_id, user)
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
        if not any(next_target(i['result'], i['history']) for i in items):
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
