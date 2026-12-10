import json
from datetime import date

import pytest
from docx_helpers import MAIN, W, make_parts, package_bytes
from pydantic import ValidationError

from contract_analyzer_enterprise.documents.model import DocumentRole
from contract_analyzer_enterprise.documents.opc import PackageLimits
from contract_analyzer_enterprise.documents.service import validate_document
from contract_analyzer_enterprise.documents.word import map_document
from contract_analyzer_enterprise.reviews.rule_checks import (
    CHECKS_ADAPTER,
    evaluate_check,
)
from contract_analyzer_enterprise.reviews.semantic import (
    Coverage,
    ScopedDocument,
)

TODAY = date(2026, 12, 10)


def _document(reference, role, *paragraphs):
    body = ''.join(
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' for text in paragraphs
    )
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
