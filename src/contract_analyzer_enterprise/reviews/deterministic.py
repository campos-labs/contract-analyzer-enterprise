"""Verificações reproduzíveis sobre âncoras e fontes congeladas."""

import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from hashlib import sha256
from typing import Literal

from .semantic import Coverage, Evidence

_MAX_INTEGER_DIGITS = 18
_MAX_CURRENCY_SCALE = 6
_CURRENCY = re.compile(r'[A-Z]{3}')
_LOCAL_AMOUNT = re.compile(
    r'(?P<currency>[A-Z]{3}|R\$)\s+'
    r'(?P<sign>-?)(?P<integer>[0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+)'
    r'(?:,(?P<fraction>[0-9]+))?'
)
_IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ./-]{0,63}')


@dataclass(frozen=True, slots=True)
class MoneyRule:
    expected_items: tuple[str, ...]
    currency: str
    scale: int
    tolerance: Decimal

    def __post_init__(self) -> None:
        if (
            not self.expected_items
            or any(not item.strip() for item in self.expected_items)
            or len(set(self.expected_items)) != len(self.expected_items)
        ):
            raise ValueError('A regra deve identificar cada parcela esperada.')
        if not _CURRENCY.fullmatch(self.currency):
            raise ValueError('Informe a moeda na regra.')
        if not 0 <= self.scale <= _MAX_CURRENCY_SCALE:
            raise ValueError('Escala monetária fora do intervalo suportado.')
        if not self.tolerance.is_finite() or self.tolerance < 0:
            raise ValueError('A tolerância deve ser finita e não negativa.')


@dataclass(frozen=True, slots=True)
class MoneyFact:
    item: str
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class MoneyOperand:
    item: str
    value: Decimal
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class MoneyResult:
    coverage: Coverage
    reason: str
    currency: str
    scale: int
    tolerance: Decimal
    declared: Decimal | None = None
    calculated: Decimal | None = None
    difference: Decimal | None = None
    total_evidence: Evidence | None = None
    operands: tuple[MoneyOperand, ...] = ()


def _parse_amount(text: str, rule: MoneyRule) -> Decimal:
    match = _LOCAL_AMOUNT.fullmatch(text.strip())
    if match is None:
        raise ValueError('Valor monetário ausente ou com formato ambíguo.')
    currency = match['currency']
    if ('BRL' if currency == 'R$' else currency) != rule.currency:
        raise ValueError('Moeda diferente da moeda prevista na regra.')
    integer = match['integer'].replace('.', '')
    fraction = match['fraction'] or ''
    if len(integer) > _MAX_INTEGER_DIGITS or len(fraction) != rule.scale:
        raise ValueError('Quantidade de dígitos ou escala monetária inválida.')
    coefficient = integer + (f'.{fraction}' if fraction else '')
    return Decimal(match['sign'] + coefficient)


def _location(evidence: Evidence) -> tuple:
    anchor = evidence.anchor
    return (
        evidence.document_reference,
        anchor.revision_sha256,
        anchor.unit_id,
        anchor.part,
        anchor.projection,
        anchor.start,
        anchor.end,
    )


def _operands(
    rule: MoneyRule, total: Evidence, items: tuple[MoneyFact, ...]
) -> tuple[Decimal, tuple[MoneyOperand, ...]]:
    indexed = {item.item: item.evidence for item in items}
    if len(indexed) != len(items) or set(indexed) != set(rule.expected_items):
        raise ValueError('A lista de parcelas está incompleta ou ambígua.')
    locations = sorted((
        _location(total),
        *(_location(item.evidence) for item in items),
    ))
    for previous, current in zip(locations, locations[1:], strict=False):
        if previous[:-2] == current[:-2] and previous[-1] > current[-2]:
            raise ValueError('Um mesmo trecho sustenta mais de um valor.')
    return _parse_amount(total.anchor.text, rule), tuple(
        MoneyOperand(
            key, _parse_amount(indexed[key].anchor.text, rule), indexed[key]
        )
        for key in rule.expected_items
    )


def reconcile_total(
    rule: MoneyRule, total: Evidence | None, items: tuple[MoneyFact, ...]
) -> MoneyResult:
    """Confere o total após validar todas as parcelas ancoradas."""
    try:
        if total is None:
            raise ValueError('Total declarado sem evidência.')
        declared, operands = _operands(rule, total, items)
    except ValueError as error:
        return MoneyResult(
            Coverage.INSUFFICIENT_EVIDENCE,
            str(error),
            rule.currency,
            rule.scale,
            rule.tolerance,
        )
    precision = _MAX_INTEGER_DIGITS + rule.scale + len(str(len(operands) + 1))
    with localcontext(Context(prec=precision)):
        calculated = sum((operand.value for operand in operands), Decimal(0))
        difference = declared - calculated
        exceeded = abs(difference) > rule.tolerance
    return MoneyResult(
        Coverage.FINDING if exceeded else Coverage.COMPLIANT,
        'Total diverge além da tolerância.'
        if exceeded
        else 'Total dentro da tolerância.',
        rule.currency,
        rule.scale,
        rule.tolerance,
        declared,
        calculated,
        difference,
        total,
        operands,
    )


@dataclass(frozen=True, slots=True)
class RegistryRecord:
    identifier: str
    status: Literal['active', 'inactive']


@dataclass(frozen=True, slots=True)
class RegistrySnapshot:
    reference: str
    version: str
    valid_from: date
    records: tuple[RegistryRecord, ...]
    approved: bool = False
    valid_until: date | None = None
    withdrawn_on: date | None = None

    def eligible(self, on: date) -> bool:
        return (
            self.approved
            and bool(self.reference.strip())
            and bool(self.version.strip())
            and self.valid_from <= on
            and (self.valid_until is None or on < self.valid_until)
            and (self.withdrawn_on is None or on < self.withdrawn_on)
        )


@dataclass(frozen=True, slots=True)
class RegistryProvenance:
    reference: str
    version: str
    sha256: str
    valid_from: date
    valid_until: date | None


@dataclass(frozen=True, slots=True)
class RegistryResult:
    coverage: Coverage
    reason: str
    evidence: Evidence
    record: RegistryRecord | None = None
    source: RegistryProvenance | None = None


def _canonical_identifier(raw: str) -> str | None:
    # Normaliza somente separadores de apresentação. O formato isolado
    # não estabelece situação cadastral.
    text = raw.strip()
    if not _IDENTIFIER.fullmatch(text):
        return None
    return text.translate(str.maketrans('', '', ' ./-')).upper()


def _registry_provenance(snapshot: RegistrySnapshot) -> RegistryProvenance:
    content = json.dumps(
        sorted(
            (record.identifier, record.status) for record in snapshot.records
        ),
        ensure_ascii=False,
        separators=(',', ':'),
    ).encode()
    return RegistryProvenance(
        snapshot.reference,
        snapshot.version,
        sha256(content).hexdigest(),
        snapshot.valid_from,
        snapshot.valid_until,
    )


def verify_registry(
    identifier: Evidence, snapshot: RegistrySnapshot | None, *, as_of: date
) -> RegistryResult:
    """Consulta uma versão homologada do cadastro na data da execução."""
    if snapshot is None or not snapshot.eligible(as_of):
        return RegistryResult(
            Coverage.INSUFFICIENT_EVIDENCE,
            'Fonte cadastral homologada e vigente indisponível.',
            identifier,
        )
    source = _registry_provenance(snapshot)
    key = _canonical_identifier(identifier.anchor.text)
    matches = [
        record
        for record in snapshot.records
        if key and _canonical_identifier(record.identifier) == key
    ]
    if len(matches) != 1 or matches[0].status not in {'active', 'inactive'}:
        return RegistryResult(
            Coverage.INSUFFICIENT_EVIDENCE,
            'Identificador ausente ou ambíguo na versão consultada.',
            identifier,
            source=source,
        )
    record = matches[0]
    return RegistryResult(
        Coverage.COMPLIANT if record.status == 'active' else Coverage.FINDING,
        'Situação ativa na fonte homologada.'
        if record.status == 'active'
        else 'Situação inativa na fonte homologada.',
        identifier,
        record,
        source,
    )
