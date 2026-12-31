import asyncio
from dataclasses import replace
from datetime import date

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from contract_analyzer_enterprise.documents.model import (
    DocumentMap,
    DocumentRevision,
    DocumentRole,
    DocumentUnit,
    TextView,
    UnitKind,
)
from contract_analyzer_enterprise.reviews import workflow
from contract_analyzer_enterprise.reviews.context import (
    annex_numbers,
    plan_scope,
)
from contract_analyzer_enterprise.reviews.hierarchy import build_graph
from contract_analyzer_enterprise.reviews.semantic import (
    FocalRule,
    ScopedDocument,
    SourceSnapshot,
)

RULE = FocalRule('r1', 'Avalie o prazo.', ('r1',))
SOURCES = (SourceSnapshot('r1', 'Prazo de 30 dias.', date(2026, 1, 1)),)


def _doc(role, *texts, selected=()):
    units = tuple(
        DocumentUnit(
            f'u{index}',
            'word/document.xml',
            f'/p/{index}',
            UnitKind.PARAGRAPH,
            proposed_view=TextView(text, ()),
        )
        for index, text in enumerate(texts, start=1)
    )
    return ScopedDocument(
        str(role),
        role,
        DocumentMap(
            DocumentRevision('a' * 64, 10), 'word/document.xml', (), units
        ),
        selected,
        1 if role == DocumentRole.ATTACHMENT else None,
    )


def test_focal_expands_transitive_annex_references():
    documents = (
        _doc(
            DocumentRole.PRIMARY,
            'Prazo conforme Anexo I §2.',
            selected=('u1',),
        ),
        _doc(DocumentRole.ATTACHMENT, '§1 Ruído.', '§2 Ver Anexo II §3.'),
        ScopedDocument(
            'annex-2',
            DocumentRole.ATTACHMENT,
            _doc(DocumentRole.ATTACHMENT, '§3 Exceção vigente.').document,
            (),
            2,
        ),
    )
    scope = plan_scope(documents, 'focal')
    assert scope.included == (
        ('primary', 'u1'),
        ('attachment', 'u2'),
        ('annex-2', 'u1'),
    )
    assert scope.not_evaluated == (('attachment', 'u1'),)
    assert [link.target for link in scope.dependencies] == [
        ('attachment', 'u2'),
        ('annex-2', 'u1'),
    ]
    assert not scope.limitations


def test_ambiguous_section_is_a_limit_not_an_expansion():
    documents = (
        _doc(
            DocumentRole.PRIMARY,
            'Prazo conforme Anexo I §2.',
            selected=('u1',),
        ),
        _doc(DocumentRole.ATTACHMENT, '§2 Primeiro.', '§2 Segundo.'),
    )
    scope = plan_scope(documents, 'focal')
    assert scope.dependencies[0].target is None
    assert scope.limitations
    assert scope.included == scope.selected


def _long_documents():
    return (
        _doc(
            DocumentRole.PRIMARY,
            'Prazo de 45 dias conforme Anexo I §2.',
            'x' * 2500,
        ),
        _doc(
            DocumentRole.ATTACHMENT,
            'y' * 2500,
            '§2 A exceção vale para o Serviço B.',
        ),
    )


def test_hierarchical_consolidation_reads_original_units_only():
    documents = _long_documents()
    calls = []

    async def evaluate(stage, _rule, subset):
        units = {
            (entry.reference, unit.id): unit.proposed_view.text
            for entry in subset
            for unit in entry.document.units
            if unit.id in entry.unit_ids
        }
        calls.append((stage, units))
        evidence = [
            {'document_reference': document, 'anchor': {'unit_id': unit}}
            for (document, unit), text in units.items()
            if 'Prazo' in text or 'exceção' in text
        ]
        return {
            'coverage': 'finding'
            if stage == 'global'
            else 'insufficient_evidence',
            'evidence': evidence,
        }

    graph = build_graph(
        RULE,
        SOURCES,
        documents,
        plan_scope(documents, 'full'),
        evaluate,
        input_limit=6000,
        block_limit=5,
        checkpointer=InMemorySaver(),
    )
    result = asyncio.run(
        graph.ainvoke({}, {'configurable': {'thread_id': 'hierarchy'}})
    )
    assert result['result']['coverage'] == 'finding'
    assert result['result']['route'] == 'hierarchical'
    assert calls[-1] == (
        'global',
        {
            ('primary', 'u1'): 'Prazo de 45 dias conforme Anexo I §2.',
            ('attachment', 'u2'): '§2 A exceção vale para o Serviço B.',
        },
    )


def test_invalid_local_result_cannot_reach_global_stage():
    documents = _long_documents()
    calls = []

    async def evaluate(stage, _rule, _subset):
        calls.append(stage)
        return {'coverage': 'invalid_response'}

    graph = build_graph(
        RULE,
        SOURCES,
        documents,
        plan_scope(documents, 'full'),
        evaluate,
        input_limit=6000,
        block_limit=5,
        checkpointer=InMemorySaver(),
    )
    result = asyncio.run(
        graph.ainvoke({}, {'configurable': {'thread_id': 'invalid'}})
    )
    assert result['result']['coverage'] == 'invalid_response'
    assert calls == ['block-0']


@pytest.mark.parametrize('mode', ['full', 'focal'])
@pytest.mark.parametrize('route', ['direct', 'hierarchical'])
@pytest.mark.parametrize(
    'interruption',
    [
        '§3 do Anexo II também se aplica.',
        'Cláusula 3 do Anexo II define a exceção.',
        '1.000,00 reais por mês.',
        '1.500 unidades mensais.',
        '18.1. Preço do serviço.',
    ],
)
@pytest.mark.parametrize('cite', ['primary', 'attachment'])
def test_section_beyond_header_reaches_final_stage(
    mode, route, interruption, cite
):
    principal = _doc(
        DocumentRole.PRIMARY,
        'Ver §18 do Anexo I.',
        'x' * 2200,
        'y' * 2200,
        selected=('u1', 'u2', 'u3'),
    )
    annex = _doc(
        DocumentRole.ATTACHMENT,
        '§18. Prazo',
        interruption,
        'Prazo de 30 dias.',
        '18.1 Exceções',
        '§19. Outro assunto',
    )
    other = replace(
        _doc(DocumentRole.ATTACHMENT, '§18. Prazo de 90 dias.', '§3. Exceção'),
        reference='other',
        annex_number=2,
    )
    documents = (principal, other, annex)
    scope = plan_scope(documents, mode)
    assert not scope.limitations
    assert scope.dependencies[0].section == tuple(
        ('attachment', f'u{i}') for i in (1, 2, 3, 4)
    )
    seen = []

    async def evaluate(stage, _rule, subset):
        if stage in {'direct', 'global'}:
            seen.extend(
                (doc.reference, unit)
                for doc in subset
                for unit in doc.unit_ids
            )
        return {
            'coverage': 'insufficient_evidence',
            'evidence': [
                {
                    'document_reference': doc.reference,
                    'anchor': {'unit_id': 'u1'},
                }
                for doc in subset
                if doc.reference == cite and 'u1' in doc.unit_ids
            ],
        }

    graph = build_graph(
        RULE,
        SOURCES,
        documents,
        scope,
        evaluate,
        input_limit=16000 if route == 'direct' else 5900,
        block_limit=8,
        checkpointer=InMemorySaver(),
    )
    result = asyncio.run(
        graph.ainvoke({}, {'configurable': {'thread_id': 'section'}})
    )['result']
    assert result['route'] == route
    assert ('attachment', 'u3') in seen
    if 'Anexo II' in interruption:
        assert ('other', 'u2') in seen
    assert ('primary', 'u1') in seen
    if mode == 'focal' or route == 'hierarchical':
        assert ('other', 'u1') not in seen
        assert ('attachment', 'u5') not in seen


def test_numbering_requires_unique_non_contradictory_labels():
    assert annex_numbers(['Anexo II. B', 'Anexo I. A'], ()) == (2, 1)
    assert annex_numbers(['Anexo Técnico', 'Anexo Comercial'], (2, 1)) == (
        2,
        1,
    )
    assert annex_numbers(['B', 'A'], (2, 1)) == (2, 1)
    for labels, confirmation in [
        (['A', 'B'], ()),
        (['Anexo I', 'Anexo I'], ()),
        (['Anexo II'], (1,)),
        (['Anexo IX'], (1,)),
        (['Anexo 0'], (1,)),
    ]:
        with pytest.raises(ValueError, match='Anexo'):
            annex_numbers(labels, confirmation)


@pytest.mark.parametrize('version', [1, 2, 3, 4, 5])
def test_old_checkpoint_cannot_run_a_different_plan(version):
    snapshot = {'workflow_version': version, 'model': {}}
    result = asyncio.run(
        workflow.execute(None, None, {'snapshot': snapshot}, None)
    )
    assert result['coverage'] == 'unavailable'


def test_legacy_terms_require_republication_before_any_provider_call():
    rule = {'policy_version': 1, 'applicable_term': 'multa'}
    result = asyncio.run(workflow._rule_result(None, None, (), rule, {}))
    assert result['coverage'] == 'insufficient_evidence'
    assert 'republique' in result['reason']


def test_unresolved_descriptive_reference_does_not_cut_off_section():
    docs = (
        _doc(DocumentRole.PRIMARY, 'Anexo I §18', selected=('u1',)),
        _doc(
            DocumentRole.ATTACHMENT,
            '§18. Prazo',
            '§3 do Anexo Técnico se aplica.',
            'Prazo de 30 dias.',
        ),
    )
    scope = plan_scope(docs, 'focal')
    assert ('attachment', 'u3') in scope.included
    assert scope.dependencies[-1].target is None
    assert scope.limitations


@pytest.mark.parametrize('title', ['18.1 Preço', '18.1. Preço', '§18.1 Preço'])
def test_numbered_subsection_keeps_quantities_until_sibling(title):
    primary = _doc(DocumentRole.PRIMARY, 'Anexo I §18.1.', selected=('u1',))
    annex = _doc(
        DocumentRole.ATTACHMENT,
        '§18. Escopo',
        title,
        '1.500.000 unidades anuais.',
        'Prazo de 30 dias.',
        '18.2 Exclusões',
    )
    scope = plan_scope((primary, annex), 'focal')
    assert not scope.limitations
    assert scope.included == (
        ('primary', 'u1'),
        ('attachment', 'u2'),
        ('attachment', 'u3'),
        ('attachment', 'u4'),
    )


def test_thousands_require_explicit_section_marker_for_lookup():
    primary = _doc(DocumentRole.PRIMARY, 'Anexo I §1.500.', selected=('u1',))
    quantity = _doc(DocumentRole.ATTACHMENT, '1.500 unidades mensais.')
    assert plan_scope((primary, quantity), 'focal').limitations
    explicit = _doc(
        DocumentRole.ATTACHMENT, '§1.500. Capacidade', 'Prazo de 30 dias.'
    )
    assert ('attachment', 'u2') in plan_scope(
        (primary, explicit), 'focal'
    ).included
