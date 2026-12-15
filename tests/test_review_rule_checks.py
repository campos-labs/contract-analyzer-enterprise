import json
from dataclasses import replace
from datetime import date

import pytest
from docx_helpers import MAIN, W, make_parts, package_bytes
from pydantic import ValidationError

from contract_analyzer_enterprise.documents.model import DocumentRole
from contract_analyzer_enterprise.documents.opc import PackageLimits
from contract_analyzer_enterprise.documents.service import validate_document
from contract_analyzer_enterprise.documents.word import map_document
from contract_analyzer_enterprise.reviews.context import plan_scope
from contract_analyzer_enterprise.reviews.rule_checks import (
    CHECKS_ADAPTER,
    evaluate_check,
)
from contract_analyzer_enterprise.reviews.semantic import (
    Coverage,
    ScopedDocument,
)
from contract_analyzer_enterprise.reviews.workflow import (
    check_documents,
    term_locations,
)

TODAY = date(2026, 12, 10)


def _document(reference, role, *paragraphs):
    body = ''.join(
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' for text in paragraphs
    )
    return _mapped(reference, role, body)


def _mapped(reference, role, body):
    parts = make_parts()
    parts[MAIN] = (
        f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
    )
    revision, package = validate_document(
        package_bytes(parts), PackageLimits()
    )
    document = map_document(package, revision)
    return ScopedDocument(
        reference, role, document, tuple(unit.id for unit in document.units)
    )


def _target(text, *, position=0, unit='u000001'):
    return {'document_position': position, 'unit_id': unit, 'quote': text}


def _money_spec(*, quote='R$ 0,10'):
    return {
        'kind': 'money_total',
        'currency': 'BRL',
        'scale': 2,
        'tolerance': '0.00',
        'total': _target('R$ 0,31'),
        'items': [
            {'item': 'principal', 'target': _target(quote, unit='u000002')},
            {'item': 'anexo', 'target': _target('R$ 0,20', position=2)},
        ],
    }


def test_money_checks_exact_totals_and_retains_original_document_positions():
    spec = CHECKS_ADAPTER.validate_python(_money_spec())
    loading = CHECKS_ADAPTER.validate_json(CHECKS_ADAPTER.dump_json(spec))
    primary = _document(
        'principal',
        DocumentRole.PRIMARY,
        'Total R$ 0,31',
        'Parcela R$ 0,10',
    )
    attachment = _document(
        'anexo-2', DocumentRole.ATTACHMENT, 'Parcela R$ 0,20'
    )
    result = evaluate_check(loading, {0: primary, 2: attachment}, as_of=TODAY)

    assert result['coverage'] is Coverage.FINDING
    assert result['deterministic']['declared'] == '0.31'
    assert result['deterministic']['calculated'] == '0.30'
    assert result['deterministic']['difference'] == '0.01'
    assert {entry['document_reference'] for entry in result['evidence']} == {
        'principal',
        'anexo-2',
    }
    assert json.loads(json.dumps(result))['coverage'] == Coverage.FINDING


@pytest.mark.parametrize(
    ('paragraph', 'quote'),
    [
        ('Parcela R$ 0,20', 'R$ 0,10'),
        ('Parcela R$ 0,10 ou R$ 0,10', 'R$ 0,10'),
    ],
)
def test_money_blocks_missing_or_ambiguous_quote(paragraph, quote):
    spec = CHECKS_ADAPTER.validate_python(_money_spec(quote=quote))
    primary = _document(
        'principal', DocumentRole.PRIMARY, 'Total R$ 0,31', paragraph
    )
    attachment = _document(
        'anexo-2', DocumentRole.ATTACHMENT, 'Parcela R$ 0,20'
    )
    result = evaluate_check(spec, {0: primary, 2: attachment}, as_of=TODAY)
    assert result['coverage'] is Coverage.INSUFFICIENT_EVIDENCE
    assert result['evidence'] == []
    assert 'calculated' not in result['deterministic']


def test_money_blocks_document_not_in_scope_even_if_another_has_same_unit():
    spec = CHECKS_ADAPTER.validate_python(_money_spec())
    primary = _document(
        'principal', DocumentRole.PRIMARY, 'Total R$ 0,31', 'Parcela R$ 0,10'
    )
    other = _document(
        'outro anexo', DocumentRole.ATTACHMENT, 'Parcela R$ 0,20'
    )
    result = evaluate_check(spec, {0: primary, 1: other}, as_of=TODAY)
    assert result['coverage'] is Coverage.INSUFFICIENT_EVIDENCE
    assert result['evidence'] == []


def test_published_check_rejects_float_tolerance_and_repeated_item_name():
    data = _money_spec()
    with pytest.raises(ValidationError, match='tolerância'):
        CHECKS_ADAPTER.validate_python({**data, 'tolerance': 0.01})
    first, second = data['items']
    second['item'] = first['item']
    with pytest.raises(ValidationError, match='parcela'):
        CHECKS_ADAPTER.validate_python(data)


@pytest.mark.parametrize(
    ('valid_until', 'coverage'),
    [
        ('2027-01-01', Coverage.FINDING),
        ('2026-12-10', Coverage.INSUFFICIENT_EVIDENCE),
    ],
)
def test_registry_uses_snapshot_validity_and_exposes_version(
    valid_until, coverage
):
    spec = CHECKS_ADAPTER.validate_python({
        'kind': 'registry',
        'target': _target('11.2233/0001'),
        'snapshot': {
            'reference': 'cadastro-sintético',
            'version': 'r2',
            'valid_from': '2026-01-01',
            'valid_until': valid_until,
            'records': [{'identifier': '1122330001', 'status': 'inactive'}],
        },
    })
    document = _document(
        'principal', DocumentRole.PRIMARY, 'Cadastro 11.2233/0001'
    )
    result = evaluate_check(spec, {0: document}, as_of=TODAY)
    assert result['coverage'] is coverage
    source = result['deterministic']['source']
    if coverage is Coverage.FINDING:
        assert source['version'] == 'r2'
        assert source['valid_until'] == valid_until
    else:
        assert source is None


def test_search_terms_never_change_original_projection():
    text = 'Subcontratada paga em 12\u00a0horas sem inadimple\u0302ncia.'
    documents = (_document('p', DocumentRole.PRIMARY, text),)
    scope = plan_scope(documents, 'full')
    assert not term_locations('contratada', scope, documents)
    for term in ('12 horas', 'INADIMPLÊNCIA'):
        assert term_locations(term, scope, documents) == [('p', 'u000001')]
    assert documents[0].document.units[0].proposed_view.text == text


@pytest.mark.parametrize('reverse', [True, False])
def test_independent_checks_keep_logical_targets_despite_missing_annex(
    reverse,
):
    primary = _document(
        'p',
        DocumentRole.PRIMARY,
        'Total R$ 0,31',
        'Parcela R$ 0,10',
        'Prazo conforme Anexo III §9.',
    )
    first = replace(
        _document('a', DocumentRole.ATTACHMENT, 'Cadastro 11.2233/0001'),
        annex_number=1,
    )
    second = replace(
        _document('b', DocumentRole.ATTACHMENT, 'R$ 0,20'), annex_number=2
    )
    documents = (
        (primary, second, first) if reverse else (primary, first, second)
    )
    scope = plan_scope(documents, 'full')
    assert scope.limitations
    targets = check_documents(scope, documents)
    assert 'u000003' not in targets[0].unit_ids
    amount = evaluate_check(
        CHECKS_ADAPTER.validate_python(_money_spec()), targets, as_of=TODAY
    )
    assert amount['deterministic']['calculated'] == '0.30'
    assert amount['evidence'][-1]['document_reference'] == 'b'
    spec = CHECKS_ADAPTER.validate_python({
        'kind': 'registry',
        'target': _target('11.2233/0001', position=1),
        'snapshot': {
            'reference': 'cadastro',
            'version': '1',
            'valid_from': '2026-01-01',
            'records': [{'identifier': '1122330001', 'status': 'active'}],
        },
    })
    registry = evaluate_check(spec, targets, as_of=TODAY)
    assert registry['coverage'] == 'compliant'
    assert registry['evidence'][0]['document_reference'] == 'a'


def test_table_cell_is_not_a_section_boundary_and_references_expand():
    primary = _document('p', DocumentRole.PRIMARY, 'Conforme Anexo I §18.')
    raw = (
        '<w:p><w:r><w:t>§18. Preços</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>19. Parcela</w:t></w:r></w:p>'
        '</w:tc></w:tr></w:tbl>'
        '<w:p><w:r><w:t>30 dias conforme Anexo II §1.</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>§19. Outra seção</w:t></w:r></w:p>'
    )
    first = replace(
        _mapped('a', DocumentRole.ATTACHMENT, raw), unit_ids=(), annex_number=1
    )
    second = replace(
        _document('b', DocumentRole.ATTACHMENT, '§1. Exceção'),
        unit_ids=(),
        annex_number=2,
    )
    scope = plan_scope((primary, second, first), 'focal')
    assert not scope.limitations
    assert ('b', 'u000001') in scope.included
    assert [
        unit.proposed_view.text
        for unit in first.document.units
        if ('a', unit.id) in scope.included
    ] == ['§18. Preços', '19. Parcela', '30 dias conforme Anexo II §1.']
