"""Rotas de avaliação com resultados intermediários verificáveis."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .context import Scope, Unit, select_units
from .semantic import FocalRule, ScopedDocument, SourceSnapshot, request_size

_USABLE = {'compliant', 'finding', 'insufficient_evidence'}
Stage = Callable[
    [str, FocalRule, tuple[ScopedDocument, ...]],
    Awaitable[dict],
]


class ReviewState(TypedDict, total=False):
    done: int
    cited: list[list[str]]
    result: dict


def _insufficient(reason: str) -> dict:
    return {'coverage': 'insufficient_evidence', 'reason': reason}


def _index_units(documents: tuple[ScopedDocument, ...]) -> dict[Unit, int]:
    return {
        (doc.reference, unit.id): len(unit.proposed_view.text.encode()) + 80
        for doc in documents
        for unit in doc.document.units
        if unit.proposed_view
    }


def _blocks(
    units: tuple[Unit, ...],
    sizes: dict[Unit, int],
    remaining: int,
) -> list[tuple[Unit, ...]]:
    # Custos incluem cabeçalho e escapamento. O envio confere de novo o
    # corpo serializado para cada bloco, inclusive na consolidação.
    blocks = []
    current: list[Unit] = []
    used = 0
    for unit in units:
        cost = sizes[unit]
        if cost > remaining:
            return []
        if current and used + cost > remaining:
            blocks.append(tuple(current))
            current, used = [], 0
        current.append(unit)
        used += cost
    if current:
        blocks.append(tuple(current))
    return blocks


def _consolidation_units(
    scope: Scope, citations: list[list[str]]
) -> tuple[Unit, ...]:
    selected = {(document, unit) for document, unit in citations}
    # Um trecho relevante leva junto as remissões explícitas que o sustentam.
    references = {}
    for dependency in scope.dependencies:
        if dependency.target is not None:
            references.setdefault(dependency.source, []).append(
                dependency.target
            )
            references.setdefault(dependency.target, []).append(
                dependency.source
            )
    pending = list(selected)
    while pending:
        for target in references.get(pending.pop(), ()):
            if target not in selected:
                selected.add(target)
                pending.append(target)
    return tuple(unit for unit in scope.included if unit in selected)


def build_graph(  # noqa: PLR0913
    rule: FocalRule,
    sources: tuple[SourceSnapshot, ...],
    documents: tuple[ScopedDocument, ...],
    scope: Scope,
    evaluate: Stage,
    *,
    input_limit: int,
    block_limit: int,
    checkpointer,
):
    scoped = select_units(documents, scope.included)
    use_direct = request_size(rule, scoped, sources) <= input_limit
    local_rule = replace(
        rule,
        instruction=rule.instruction + ' Identifique trechos relevantes neste '
        'bloco. Cite trechos literais úteis mesmo se faltar contexto para '
        'concluir. Gere apenas evidências locais, sem propor alterações.',
    )
    remaining = input_limit - request_size(local_rule, (), sources) - 256
    blocks = (
        []
        if use_direct
        else _blocks(scope.included, _index_units(documents), remaining)
    )

    async def direct(_state: ReviewState) -> ReviewState:
        if not scope.included or scope.limitations:
            return {
                'result': _insufficient(
                    'Há trechos ou remissões sem leitura verificável.'
                )
            }
        result = await evaluate('direct', rule, scoped)
        return {'result': {**result, 'route': 'direct'}}

    async def local(state: ReviewState) -> ReviewState:
        index = state.get('done', 0)
        if scope.limitations or not blocks or len(blocks) > block_limit:
            return {
                'result': _insufficient(
                    'O recorte tem limitações ou excede a rota hierárquica.'
                )
            }
        subset = select_units(documents, blocks[index])
        if request_size(local_rule, subset, sources) > input_limit:
            return {
                'result': _insufficient('Um bloco excede o limite de entrada.')
            }
        result = await evaluate(f'block-{index}', local_rule, subset)
        if result['coverage'] not in _USABLE:
            return {
                'result': {
                    **result,
                    'route': 'hierarchical',
                    'stopped_at': f'block-{index}',
                }
            }
        citations = [
            [item['document_reference'], item['anchor']['unit_id']]
            for item in result.get('evidence', ())
        ]
        return {'done': index + 1, 'cited': state.get('cited', []) + citations}

    def next_step(state: ReviewState) -> str:
        if state.get('result') is not None:
            return END
        return 'global' if state['done'] == len(blocks) else 'local'

    async def consolidate(state: ReviewState) -> ReviewState:
        units = _consolidation_units(scope, state['cited'])
        subset = select_units(documents, units)
        counts = {
            'blocks': state['done'],
            'original_units_in_consolidation': units,
        }
        if not subset or request_size(rule, subset, sources) > input_limit:
            result = _insufficient(
                'Evidências insuficientes ou acima do limite global.'
            )
        else:
            result = await evaluate('global', rule, subset)
        return {'result': {**result, 'route': 'hierarchical', **counts}}

    builder = StateGraph(ReviewState)
    builder.add_node('direct', direct)
    builder.add_node('local', local)
    builder.add_node('global', consolidate)
    builder.add_edge(START, 'direct' if use_direct else 'local')
    builder.add_conditional_edges(
        'local', next_step, {'local': 'local', 'global': 'global', END: END}
    )
    builder.add_edge('direct', END)
    builder.add_edge('global', END)
    return builder.compile(checkpointer=checkpointer)
