"""Seleção explícita das unidades e resolução de remissões estruturadas."""

import re
from collections import deque
from dataclasses import dataclass, replace
from typing import Literal

from .semantic import ScopedDocument

Mode = Literal['full', 'focal']
Unit = tuple[str, str]

_ROMAN = ('I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII')
_ANNEX = re.compile(
    r'\banexo\s+([IVX]+|[0-9]+)\s*[,–-]?\s*'
    r'(?:§\s*|cláusula\s+)([0-9]+(?:\.[0-9]+)*)\b'
    r'|(?:§\s*|\bcláusula\s+)([0-9]+(?:\.[0-9]+)*)\s+do\s+'
    r'anexo\s+(\w+)\b',
    re.IGNORECASE,
)
# Sem marcador de seção, grupos de milhar seguidos de espaço podem
# indicar quantidades. Mantê-los no corpo evita cortar a cláusula.
_GROUPED_NUMBER = re.compile(r'^\s*[0-9]{1,3}(?:\.[0-9]{3})+(?=\s|$)')
_SECTION = re.compile(
    r'^\s*(?:§\s*|cláusula\s+|(?=\d+[.:–-]))'
    # Não retroceder de 1.000,00 para o suposto título "1.".
    r'([0-9]++(?:\.[0-9]++)*+)(?=[.\s:–-]|$)',
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Dependency:
    source: Unit
    reference: str
    target: Unit | None
    section: tuple[Unit, ...] = ()


@dataclass(frozen=True, slots=True)
class Scope:
    selected: tuple[Unit, ...]
    included: tuple[Unit, ...]
    not_evaluated: tuple[Unit, ...]
    dependencies: tuple[Dependency, ...]
    limitations: tuple[str, ...]


def _annex_index(label: str) -> int:
    if label.upper() in _ROMAN:
        return _ROMAN.index(label.upper()) + 1
    return int(label) if label in '12345678' and len(label) == 1 else 0


_TITLE = re.compile(r'^\s*anexo\s+([ivxlcdm]+|[0-9]+)\b', re.IGNORECASE)


def annex_numbers(
    headings: list[str], confirmed: tuple[int, ...]
) -> tuple[int, ...]:
    """Uma identificação por revisão, independente da ordem de upload."""
    if confirmed and len(confirmed) != len(headings):
        raise ValueError('Identifique todos os anexos.')
    numbers = []
    for index, title in enumerate(headings):
        match = _TITLE.match(title)
        declared = _annex_index(match[1]) if match else None
        number = confirmed[index] if confirmed else declared
        if number is None and len(headings) == 1:
            number = 1
        if not number or number in numbers or declared not in {None, number}:
            raise ValueError(
                'Anexo sem número, repetido ou incompatível com o título.'
            )
        numbers.append(number)
    return tuple(numbers)


def _sections(doc):
    # Tabelas pertencem à seção corrente. Números nas células não a encerram.
    cells = set()
    current = []
    for unit in doc.document.units:
        if unit.kind == 'cell' or unit.parent_id in cells:
            cells.add(unit.id)
        view = unit.proposed_view
        if not view:
            continue
        match = (
            view.complete
            and unit.id not in cells
            and not _ANNEX.match(view.text.lstrip())
            and not _GROUPED_NUMBER.match(view.text)
            and _SECTION.match(view.text)
        )
        if match:
            while current and not match[1].startswith(current[-1][0] + '.'):
                yield current.pop()
            current.append((match[1], []))
        if not view.complete or view.text.strip():
            for _, members in current:
                members.append((doc.reference, unit.id))
    yield from current


def _section_index(documents):
    sections = {}
    for doc in documents[1:]:
        for label, members in _sections(doc):
            sections.setdefault((doc.annex_number, label), []).append(
                tuple(members)
            )
    return sections


def _expand(
    texts: dict[Unit, str], selected: tuple[Unit, ...], sections: dict
):
    included = set(selected)
    pending = deque(selected)
    dependencies = []
    while pending:
        source = pending.popleft()
        for match in _ANNEX.finditer(texts[source]):
            number = _annex_index(match[1] or match[4])
            choices = sections.get((number, match[2] or match[3]), ())
            section = choices[0] if len(choices) == 1 else ()
            if any(key not in texts for key in section):
                section = ()
            target = section[0] if section else None
            dependencies.append(Dependency(source, match[0], target, section))
            for member in section:
                if member not in included:
                    included.add(member)
                    pending.append(member)
    return included, tuple(dependencies)


def plan_scope(documents: tuple[ScopedDocument, ...], mode: Mode) -> Scope:
    texts = {}
    unavailable = []
    limitations = []
    requested = {
        (doc.reference, unit) for doc in documents for unit in doc.unit_ids
    }
    for doc in documents:
        for unit in doc.document.units:
            view = unit.proposed_view
            if view is None:
                continue
            key = doc.reference, unit.id
            if not view.complete:
                unavailable.append(key)
            elif view.text.strip():
                texts[key] = view.text
        if mode == 'full' and not doc.document.textual_coverage_complete:
            limitations.append(f'{doc.reference}: leitura documental parcial.')
    if mode == 'full':
        requested = set(texts)
    elif requested - texts.keys():
        limitations.append('O recorte inclui trechos indisponíveis.')
    selected = tuple(key for key in texts if key in requested)
    included, dependencies = _expand(
        texts, selected, _section_index(documents)
    )
    if any(dependency.target is None for dependency in dependencies):
        limitations.append('Há remissões sem destino único verificável.')
    return Scope(
        selected,
        tuple(key for key in texts if key in included),
        tuple(key for key in texts if key not in included)
        + tuple(unavailable),
        dependencies,
        tuple(limitations),
    )


def select_units(
    documents: tuple[ScopedDocument, ...], units: tuple[Unit, ...]
) -> tuple[ScopedDocument, ...]:
    by_document: dict[str, list[str]] = {}
    for reference, unit in units:
        by_document.setdefault(reference, []).append(unit)
    return tuple(
        replace(doc, unit_ids=tuple(by_document[doc.reference]))
        for doc in documents
        if doc.reference in by_document
    )
