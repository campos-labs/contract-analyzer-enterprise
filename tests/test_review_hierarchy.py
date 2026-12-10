import asyncio
from datetime import date

from langgraph.checkpoint.memory import InMemorySaver

from contract_analyzer_enterprise.documents.model import (
    DocumentMap,
    DocumentRevision,
    DocumentRole,
    DocumentUnit,
    TextView,
    UnitKind,
)
from contract_analyzer_enterprise.reviews.context import plan_scope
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
