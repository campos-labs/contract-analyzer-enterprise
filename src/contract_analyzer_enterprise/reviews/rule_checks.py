"""Avalia verificações estruturadas no recorte congelado da revisão."""

from collections.abc import Mapping
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

from ..documents.anchors import AnchorError, make_anchor
from ..documents.model import Projection
from .deterministic import (
    MoneyFact,
    MoneyRule,
    RegistryRecord,
    RegistrySnapshot,
    reconcile_total,
    verify_registry,
)
from .semantic import Coverage, Evidence, ScopedDocument, _unique_start

_Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
_Quote = Annotated[str, StringConstraints(min_length=1, max_length=4000)]


class _CheckInput(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class DocumentQuote(_CheckInput):
    # 0 = principal, 1..8 = número contratual do anexo.
    document_position: int = Field(ge=0, le=8, strict=True)
    unit_id: _Label
    quote: _Quote


class _MoneyItem(_CheckInput):
    item: _Label
    target: DocumentQuote


class MoneyCheck(_CheckInput):
    kind: Literal['money_total']
    currency: Annotated[str, StringConstraints(pattern=r'^[A-Z]{3}$')]
    scale: int = Field(ge=0, le=6, strict=True)
    tolerance: Decimal = Field(ge=0, max_digits=24, decimal_places=6)
    total: DocumentQuote
    items: tuple[_MoneyItem, ...] = Field(min_length=1, max_length=1000)

    @field_validator('tolerance', mode='before')
    @classmethod
    def _exact_tolerance(cls, value: object) -> object:
        if not isinstance(value, (Decimal, str)) and type(value) is not int:
            raise ValueError(
                'Informe a tolerância como texto decimal ou inteiro.'
            )
        return value

    @model_validator(mode='after')
    def _distinct_items(self):
        if len({entry.item for entry in self.items}) != len(self.items):
            raise ValueError(
                'A regra deve identificar cada parcela uma única vez.'
            )
        return self


class _RegistryRow(_CheckInput):
    identifier: _Label
    status: Literal['active', 'inactive']


class _RegistrySource(_CheckInput):
    reference: _Label
    version: _Label
    valid_from: date
    valid_until: date | None = None
    withdrawn_on: date | None = None
    records: tuple[_RegistryRow, ...] = Field(min_length=1, max_length=1000)

    @model_validator(mode='after')
    def _valid_period(self):
        if (
            self.valid_until is not None
            and self.valid_until <= self.valid_from
        ):
            raise ValueError('O fim da vigência deve ser posterior ao início.')
        return self


class RegistryCheck(_CheckInput):
    kind: Literal['registry']
    target: DocumentQuote
    snapshot: _RegistrySource


Checks = Annotated[MoneyCheck | RegistryCheck, Field(discriminator='kind')]
CHECKS_ADAPTER = TypeAdapter(Checks)


def _resolve(
    target: DocumentQuote, documents: Mapping[int, ScopedDocument]
) -> Evidence:
    entry = documents.get(target.document_position)
    if entry is None or target.unit_id not in entry.unit_ids:
        raise AnchorError('Trecho necessário fora do recorte congelado.')
    unit = next(
        (unit for unit in entry.document.units if unit.id == target.unit_id),
        None,
    )
    if (
        unit is None
        or not unit.proposed_view
        or not unit.proposed_view.complete
    ):
        raise AnchorError('Trecho necessário sem leitura completa.')
    start = _unique_start(unit.proposed_view.text, target.quote)
    anchor = make_anchor(
        entry.document,
        target.unit_id,
        Projection.PROPOSED,
        start,
        start + len(target.quote),
    )
    return Evidence(entry.reference, anchor)


def _money(check: MoneyCheck, documents: Mapping[int, ScopedDocument]) -> dict:
    declared = _resolve(check.total, documents)
    items = tuple(
        MoneyFact(item.item, _resolve(item.target, documents))
        for item in check.items
    )
    rule = MoneyRule(
        tuple(item.item for item in check.items),
        check.currency,
        check.scale,
        check.tolerance,
    )
    result = reconcile_total(rule, declared, items)
    return {
        'coverage': result.coverage,
        'reason': result.reason,
        'evidence': [
            asdict(declared),
            *(asdict(item.evidence) for item in items),
        ],
        'deterministic': {
            'kind': check.kind,
            'currency': result.currency,
            'scale': result.scale,
            'tolerance': str(result.tolerance),
            'declared': str(result.declared)
            if result.declared is not None
            else None,
            'calculated': str(result.calculated)
            if result.calculated is not None
            else None,
            'difference': str(result.difference)
            if result.difference is not None
            else None,
            'operands': [
                {
                    'item': operand.item,
                    'value': str(operand.value),
                    'evidence': asdict(operand.evidence),
                }
                for operand in result.operands
            ],
        },
    }


def _registry(
    check: RegistryCheck, documents: Mapping[int, ScopedDocument], as_of: date
) -> dict:
    evidence = _resolve(check.target, documents)
    source = check.snapshot
    # Este payload só entra no fluxo como parte de uma regra publicada.
    snapshot = RegistrySnapshot(
        source.reference,
        source.version,
        source.valid_from,
        tuple(
            RegistryRecord(row.identifier, row.status)
            for row in source.records
        ),
        approved=True,
        valid_until=source.valid_until,
        withdrawn_on=source.withdrawn_on,
    )
    result = verify_registry(evidence, snapshot, as_of=as_of)
    provenance = result.source
    return {
        'coverage': result.coverage,
        'reason': result.reason,
        'evidence': [asdict(evidence)],
        'deterministic': {
            'kind': check.kind,
            'record': asdict(result.record)
            if result.record is not None
            else None,
            'source': {
                'reference': provenance.reference,
                'version': provenance.version,
                'sha256': provenance.sha256,
                'valid_from': provenance.valid_from.isoformat(),
                'valid_until': (
                    provenance.valid_until.isoformat()
                    if provenance.valid_until
                    else None
                ),
            }
            if provenance is not None
            else None,
        },
    }


def evaluate_check(
    check: Checks, documents: Mapping[int, ScopedDocument], *, as_of: date
) -> dict:
    """Avalia a regra publicada usando a numeração contratual congelada."""
    try:
        return (
            _money(check, documents)
            if isinstance(check, MoneyCheck)
            else _registry(check, documents, as_of)
        )
    except AnchorError as error:
        return {
            'coverage': Coverage.INSUFFICIENT_EVIDENCE,
            'reason': str(error),
            'evidence': [],
            'deterministic': {'kind': check.kind},
        }
