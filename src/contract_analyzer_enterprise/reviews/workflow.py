"""Execução da revisão completa ou focal com estado durável por etapa."""

import json
import re
import unicodedata
from asyncio import to_thread
from dataclasses import asdict
from datetime import date, datetime
from math import ceil
from time import monotonic
from uuid import UUID

import httpx
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from .. import workspaces
from ..database import checkpoint_conninfo
from .budget import (
    BudgetExhausted,
    BudgetLimits,
    CachedResult,
    Cost,
    ReviewBudget,
    SourceIneligible,
    Usage,
)
from .context import plan_scope, select_units
from .gemini import GeminiAdapter, GeminiError
from .hierarchy import build_graph
from .rule_checks import CHECKS_ADAPTER, evaluate_check
from .semantic import (
    PROMPT_VERSION,
    FocalRule,
    ScopedDocument,
    SourceSnapshot,
    evaluate_focal,
)

WORKFLOW_VERSION = 3
MAX_STAGES = 18


class _Reuse(Exception):
    def __init__(self, result: dict):
        self.result = result


class _InputUnavailable(ValueError):
    pass


def _source(policy: dict) -> SourceSnapshot:
    until = policy['valid_until']
    withdrawn = policy['withdrawn_at']
    return SourceSnapshot(
        policy['id'],
        policy['source_text'],
        date.fromisoformat(policy['valid_from']),
        date.fromisoformat(until) if until else None,
        datetime.fromisoformat(withdrawn).date() if withdrawn else None,
    )


def _result(coverage: str, reason: str) -> dict:
    return {'coverage': coverage, 'reason': reason}


class _Stages:
    def __init__(self, run, budget, adapter, saver):
        self.party = run['snapshot'].get('party')
        self.model = run['snapshot']['model']
        self.as_of = date.fromisoformat(run['snapshot']['as_of'])
        self.budget = budget
        self.adapter = adapter
        self.saver = saver

    async def evaluate(self, stage, rule, documents, source):
        reservation = None
        usage = Usage(None, None, None)
        model_version = None

        async def interpret(prompt, schema):
            nonlocal reservation, usage, model_version
            model = self.model
            input_size = len(prompt.encode()) + len(
                json.dumps(schema).encode()
            )
            if input_size > model['input_byte_limit']:
                raise _InputUnavailable('A etapa excede o limite de contexto.')
            if self.adapter is None:
                raise _InputUnavailable(
                    'Credencial Gemini indisponível no worker.'
                )
            hold = await self.budget.reserve(
                f'{rule.reference}:{stage}',
                Cost(
                    input_size + 512,
                    model['max_output_tokens'],
                    model['timeout_seconds'] * 1000,
                ),
                policy_ids=(UUID(rule.reference),),
            )
            if isinstance(hold, CachedResult):
                raise _Reuse(hold.result)
            reservation = hold
            started = monotonic()
            try:
                response = await self.adapter.generate(
                    model=model['id'],
                    prompt=prompt,
                    schema=schema,
                    thinking_level=model['thinking_level'],
                    timeout_seconds=model['timeout_seconds'],
                    max_output_tokens=model['max_output_tokens'],
                )
            except GeminiError as error:
                model_version = error.model_version
                usage = Usage(
                    error.usage.input_tokens,
                    error.usage.output_tokens,
                    ceil((monotonic() - started) * 1000),
                )
                raise
            model_version = response.model_version
            usage = Usage(
                response.input_tokens,
                response.output_tokens,
                ceil((monotonic() - started) * 1000),
            )
            return response.payload

        try:
            outcome = await evaluate_focal(
                rule,
                documents,
                (source,),
                as_of=self.as_of,
                interpret=interpret,
            )
        except _Reuse as saved:
            return saved.result
        except (BudgetExhausted, _InputUnavailable) as error:
            return _result('unavailable', str(error))
        except SourceIneligible:
            return _result(
                'insufficient_evidence', 'Fonte inelegível antes da etapa.'
            )
        except GeminiError as error:
            result = _result('unavailable', str(error))
        else:
            result = asdict(outcome)
        result.update(model_version=model_version, usage=asdict(usage))
        if reservation is not None:
            validated = (
                result
                if result['coverage']
                in {
                    'compliant',
                    'finding',
                    'insufficient_evidence',
                }
                else None
            )
            await self.budget.settle(
                reservation, usage=usage, result=validated
            )
        return result


def _documents(snapshot, report, choices) -> tuple[ScopedDocument, ...]:
    return tuple(
        ScopedDocument(
            row['id'],
            mapped.role,
            mapped.document,
            (unit,) if unit else (),
            row.get('annex_number'),
        )
        for row, mapped, unit in zip(
            snapshot['documents'],
            report.documents,
            choices,
            strict=True,
        )
    )


def _normalized(text):
    return ' '.join(unicodedata.normalize('NFC', text).casefold().split())


def term_locations(term, scope, documents):
    # Busca auxiliar. Offsets e citações continuam na projeção original.
    pattern = re.compile(r'(?<!\w)' + re.escape(_normalized(term)) + r'(?!\w)')
    selected = set(scope.included)
    return [
        (doc.reference, unit.id)
        for doc in documents
        for unit in doc.document.units
        if (doc.reference, unit.id) in selected
        and unit.proposed_view
        and pattern.search(_normalized(unit.proposed_view.text))
    ]


def check_documents(scope, documents):
    # Só alvos explícitos, completos e sem dependências incertas.
    blocked = {link.source for link in scope.dependencies if not link.target}
    while True:
        parents = {
            link.source
            for link in scope.dependencies
            if blocked.intersection(link.section)
        }
        if parents <= blocked:
            break
        blocked.update(parents)
    allowed = tuple(key for key in scope.included if key not in blocked)
    return {
        0 if doc.role == 'primary' else doc.annex_number: doc
        for doc in select_units(documents, allowed)
        if doc.role == 'primary' or doc.annex_number
    }


def _restriction(stages, scope, policy):
    if policy.get('policy_version') == 1 and (
        policy['applicable_term'] or policy['check_definition']
    ):
        return _result(
            'insufficient_evidence',
            'Revise e republique a regra com busca e numeração contratuais.',
        )
    if party := policy.get('party'):
        if not stages.party:
            return _result(
                'insufficient_evidence', 'Informe a parte representada.'
            )
        if stages.party != party:
            return _result(
                'not_applicable', f'Regra exclusiva da parte {party}.'
            )
    if scope.limitations and policy['check_definition'] is None:
        return _result(
            'insufficient_evidence', 'O escopo tem limitações verificáveis.'
        )
    if not _source(policy).eligible(stages.as_of):
        return _result(
            'insufficient_evidence', 'Fonte obrigatória inelegível.'
        )
    return None


async def _rule_result(stages, scope, documents, policy, config):
    if restriction := _restriction(stages, scope, policy):
        return restriction
    source = _source(policy)
    if policy['check_definition'] is not None:
        try:
            await stages.budget.require_sources((UUID(source.reference),))
        except SourceIneligible:
            return _result(
                'insufficient_evidence',
                'Fonte inelegível antes da verificação.',
            )
        scoped_by_position = check_documents(scope, documents)
        check = CHECKS_ADAPTER.validate_python(policy['check_definition'])
        return evaluate_check(check, scoped_by_position, as_of=stages.as_of)
    instruction = policy['instruction']
    if stages.party:
        instruction += f' Parte representada: {stages.party}.'
    rule = FocalRule(source.reference, instruction, (source.reference,))

    async def evaluate(stage, stage_rule, selected):
        return await stages.evaluate(stage, stage_rule, selected, source)

    graph = build_graph(
        rule,
        (source,),
        documents,
        scope,
        evaluate,
        input_limit=stages.model['input_byte_limit'],
        block_limit=MAX_STAGES - 1,
        checkpointer=stages.saver,
    )
    output = await graph.ainvoke({}, config, durability='sync')
    return output['result']


async def execute(pool, settings, run, attempt) -> dict:
    snapshot = run['snapshot']
    model = snapshot['model']
    if (
        snapshot['workflow_version'] != WORKFLOW_VERSION
        or model['prompt_version'] != PROMPT_VERSION
    ):
        return _result(
            'unavailable', 'Versão do fluxo ou do prompt indisponível.'
        )
    report = await to_thread(
        workspaces._inspect_revisions,
        settings.storage_root,
        snapshot['documents'],
    )
    choices = run['scope'] or [None] * len(report.documents)
    documents = _documents(snapshot, report, choices)
    scope = plan_scope(documents, snapshot['mode'])
    budget = ReviewBudget(
        pool, run['id'], attempt, BudgetLimits(**snapshot['budget'])
    )
    key = settings.gemini_api_key
    policies = snapshot['policies']
    outcomes = []
    async with (
        AsyncPostgresSaver.from_conn_string(
            checkpoint_conninfo(settings.database_url)
        ) as saver,
        httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(retries=0), trust_env=False
        ) as client,
    ):
        stages = _Stages(
            run,
            budget,
            GeminiAdapter(client, key.get_secret_value()) if key else None,
            saver,
        )
        for policy in policies:
            # A tentativa pode perder a fila enquanto ainda tem CPU/HTTP.
            # Checkpoints são isolados por tentativa; o ledger validado
            # permite recuperar apenas resultados de etapas com posse válida.
            thread_id = ':'.join(
                map(
                    str,
                    (
                        run['id'],
                        attempt.worker_id,
                        attempt.number,
                        policy['id'],
                    ),
                )
            )
            config = {
                'configurable': {'thread_id': thread_id},
                'recursion_limit': 32,
            }
            result = await _rule_result(
                stages, scope, documents, policy, config
            )
            if term := policy['applicable_term']:
                result = {
                    **result,
                    'search_term': term,
                    'locations': term_locations(term, scope, documents),
                }
            authority = policy['decision_authority']
            outcomes.append({
                **result,
                'policy_id': policy['id'],
                'title': policy['title'],
                'decision_authority': authority
                if result['coverage'] == 'finding'
                else None,
                'decision_reason': 'Divergência requer decisão humana.'
                if result['coverage'] == 'finding'
                else None,
            })
    return {
        'coverage': 'partial'
        if scope.limitations
        else _coverage(outcomes, snapshot['not_evaluated_rules']),
        'rule_results': outcomes,
        'scope': asdict(scope),
        'not_evaluated_rules': snapshot['not_evaluated_rules'],
    }


def _coverage(outcomes: list[dict], excluded: list[dict]) -> str:
    states = {row['coverage'] for row in outcomes}
    if states & {
        'unavailable',
        'invalid_response',
        'insufficient_evidence',
    } or any(row['reason'] == 'precedence_conflict' for row in excluded):
        return 'partial'
    if states == {'not_applicable'}:
        return 'not_applicable'
    if 'finding' in states:
        return 'finding'
    return 'compliant' if 'compliant' in states else 'insufficient_evidence'
