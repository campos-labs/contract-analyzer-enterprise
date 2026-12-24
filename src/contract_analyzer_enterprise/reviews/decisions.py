"""Identidade da revisão, decisões permitidas e conflito de intervalos."""

import json
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Action = Literal[
    'acknowledge',
    'dismiss',
    'grant_exception',
    'approve_change',
    'reject_change',
]


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    policy_id: UUID
    digest: str = Field(pattern=r'^[a-f0-9]{64}$')
    action: Action
    justification: str = Field(
        min_length=1, max_length=1500, pattern=r'^[^\x00]+$'
    )


def review_digest(run: dict, result: dict) -> str:
    # O resultado inclui as evidências e a operação completa, inclusive
    # os intervalos XML. Não confiar no hash da proposta recebido da UI.
    payload = [
        str(run['id']),
        str(run['inspection_id']),
        run['scope'],
        run['snapshot'],
        result,
    ]
    return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def next_target(result: dict, history: list[dict]) -> str | None:
    if not history:
        return 'finding'
    if result.get('proposal') and history[-1]['action'] == 'acknowledge':
        return 'proposal'
    return None


def overlaps(first: dict, second: dict) -> bool:
    a, b = first['anchor'], second['anchor']
    return (
        first['document_reference'] == second['document_reference']
        and all(a[k] == b[k] for k in ('part', 'unit_id', 'projection'))
        and a['start'] < b['end']
        and b['start'] < a['end']
    )


def target_digest(review_hash, policy_id, target):
    key = f'{review_hash}:{policy_id}:{target}'
    return sha256(key.encode()).hexdigest()


def decision_item(run, result, history, *, blocked, approved):
    target = next_target(result, history)
    warning = None
    actions = []
    approver = run['role'] == 'approver'
    allowed = approver or result['decision_authority'] == 'revisor'
    if target and allowed and not blocked and run['status'] == 'waiting':
        if target == 'finding':
            actions.extend(['acknowledge', 'dismiss'])
        else:
            if any(overlaps(result['proposal'], p) for p in approved):
                warning = 'Trecho já incluído em outra alteração aprovada.'
            else:
                actions.append('approve_change')
            actions.append('reject_change')
        if approver:
            actions.append('grant_exception')
    return {
        'result': result,
        'target': target,
        'digest': target_digest(
            run['review_digest'], result['policy_id'], target
        ),
        'actions': actions,
        'blocked': blocked,
        'warning': warning,
        'history': history,
    }
