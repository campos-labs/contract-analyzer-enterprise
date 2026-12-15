from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext

import pytest

from contract_analyzer_enterprise.documents.anchors import Anchor, XmlSlice
from contract_analyzer_enterprise.documents.model import Projection
from contract_analyzer_enterprise.reviews.deterministic import (
    MoneyFact,
    MoneyRule,
    RegistryRecord,
    RegistrySnapshot,
    reconcile_total,
    verify_registry,
)
from contract_analyzer_enterprise.reviews.semantic import Coverage, Evidence

TODAY = date(2026, 12, 10)
RULE = MoneyRule(('base', 'serviço', 'desconto'), 'BRL', 2, Decimal('0.01'))


def _evidence(unit, text):
    location = f'/word/document.xml/w:p[{unit}]/w:r/w:t'
    anchor = Anchor(
        '1' * 64,
        'word/document.xml',
        unit,
        Projection.PROPOSED,
        0,
        len(text),
        text,
        (XmlSlice(location, 0, len(text)),),
    )
    return Evidence('principal', anchor)


def _items():
    return (
        MoneyFact('serviço', _evidence('u2', 'R$ 0,20')),
        MoneyFact('desconto', _evidence('u3', 'BRL -0,10')),
        MoneyFact('base', _evidence('u1', 'R$ 1.000,10')),
    )


@pytest.mark.parametrize(
    ('total', 'difference', 'coverage'),
    [
        ('R$ 1.000,20', Decimal('0.00'), Coverage.COMPLIANT),
        ('R$ 1.000,21', Decimal('0.01'), Coverage.COMPLIANT),
        ('R$ 1.000,18', Decimal('-0.02'), Coverage.FINDING),
    ],
)
def test_reconcile_checks_all_anchored_amounts(total, difference, coverage):
    total_evidence = _evidence('u4', total)
    with localcontext() as ambient:
        ambient.prec = 3
        result = reconcile_total(RULE, total_evidence, _items())
    assert result.coverage == coverage
    assert result.calculated == Decimal('1000.20')
    assert result.declared == Decimal(
        total.split()[1].replace('.', '').replace(',', '.')
    )
    assert result.difference == difference
    assert result.currency == RULE.currency
    assert result.scale == RULE.scale
    assert result.tolerance == RULE.tolerance
    assert result.total_evidence == total_evidence
    assert tuple(item.item for item in result.operands) == RULE.expected_items
    assert {item.evidence for item in result.operands} == {
        item.evidence for item in _items()
    }


@pytest.mark.parametrize(
    'items',
    [
        _items()[:2],
        (*_items(), _items()[0]),
        (*_items()[:2], MoneyFact('outra', _items()[2].evidence)),
        (*_items()[:2], MoneyFact('base', _items()[0].evidence)),
    ],
)
def test_reconcile_refuses_partial_or_ambiguous_line_sets(items):
    total = _evidence('u4', 'R$ 1.000,20')
    result = reconcile_total(RULE, total, items)
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    assert result.calculated is None
    assert result.operands == ()


@pytest.mark.parametrize(
    'bad_total',
    [
        '',
        'R$ 10.00',
        'R$ 12,3',
        'R$ 10,001',
        'R$ 1,00 ou R$ 2,00',
        'USD 10,00',
    ],
)
def test_reconcile_refuses_unknown_format_scale_or_currency(bad_total):
    result = reconcile_total(RULE, _evidence('u4', bad_total), _items())
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    assert result.calculated is None


def test_reconcile_requires_declared_total_anchor():
    result = reconcile_total(RULE, None, _items())
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    assert result.calculated is None


def test_reconcile_refuses_reusing_total_as_a_line():
    result = reconcile_total(RULE, _items()[0].evidence, _items())
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    assert result.calculated is None


def test_reconcile_refuses_overlapping_anchors_with_different_boundaries():
    items = _items()
    operand = items[0].evidence
    overlapping = replace(
        operand, anchor=replace(operand.anchor, end=operand.anchor.end + 1)
    )
    result = reconcile_total(RULE, overlapping, items)
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    assert result.calculated is None


def _snapshot():
    return RegistrySnapshot(
        'cadastro-homologado',
        '2026-12-r1',
        date(2026, 12, 1),
        (
            RegistryRecord('1122330001', 'active'),
            RegistryRecord('4455660001', 'inactive'),
        ),
        approved=True,
        valid_until=date(2027, 1, 1),
    )


@pytest.mark.parametrize(
    ('identifier', 'status', 'coverage'),
    [
        ('11.2233/0001', 'active', Coverage.COMPLIANT),
        ('44.5566/0001', 'inactive', Coverage.FINDING),
    ],
)
def test_registry_exposes_revision_and_eligibility_with_result(
    identifier, status, coverage
):
    snapshot = _snapshot()
    evidence = _evidence('u4', identifier)
    result = verify_registry(evidence, snapshot, as_of=TODAY)
    assert result.coverage == coverage
    assert result.evidence == evidence
    assert result.record is not None
    assert result.record.status == status
    assert result.source is not None
    assert result.source.reference == snapshot.reference
    assert result.source.version == snapshot.version
    assert result.source.valid_from == snapshot.valid_from
    assert result.source.valid_until == snapshot.valid_until
    edited = replace(
        snapshot, records=(RegistryRecord('1122330001', 'inactive'),)
    )
    edited_source = verify_registry(evidence, edited, as_of=TODAY).source
    assert edited_source is not None
    assert edited_source.sha256 != result.source.sha256


@pytest.mark.parametrize(
    'snapshot',
    [
        None,
        replace(_snapshot(), approved=False),
        replace(_snapshot(), valid_from=date(2026, 12, 11)),
        replace(_snapshot(), valid_until=TODAY),
        replace(_snapshot(), withdrawn_on=TODAY),
    ],
)
def test_registry_requires_current_approved_snapshot(snapshot):
    result = verify_registry(
        _evidence('u4', '1122330001'), snapshot, as_of=TODAY
    )
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    assert result.record is None
    assert result.source is None


def test_registry_does_not_conclude_status_when_identifier_is_missing():
    result = verify_registry(
        _evidence('u4', '9988770001'), _snapshot(), as_of=TODAY
    )
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    assert result.record is None
    assert result.source is not None


def test_registry_does_not_conclude_status_on_ambiguous_rows():
    snapshot = _snapshot()
    records = (*snapshot.records, RegistryRecord('11.2233/0001', 'inactive'))
    result = verify_registry(
        _evidence('u4', '1122330001'),
        replace(snapshot, records=records),
        as_of=TODAY,
    )
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    assert result.record is None
