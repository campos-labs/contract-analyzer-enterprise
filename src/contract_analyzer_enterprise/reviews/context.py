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
    r'(?:§\s*|cláusula\s+)([0-9]+(?:\.[0-9]+)*)\b',
    re.IGNORECASE,
)
_SECTION = re.compile(
    r'^\s*(?:§\s*|cláusula\s+)?([0-9]+(?:\.[0-9]+)*)(?=[.\s:–-]|$)',
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Dependency:
    source: Unit
    reference: str
    target: Unit | None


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


def _section_index(documents: tuple[ScopedDocument, ...]) -> dict:
    sections = {}
    for index, doc in enumerate(documents):
        if index == 0:
            continue
        for unit in doc.document.units:
            view = unit.proposed_view
            if view and view.complete and (match := _SECTION.match(view.text)):
                key = index, match[1]
                sections.setdefault(key, []).append((doc.reference, unit.id))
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
            choices = sections.get((_annex_index(match[1]), match[2]), ())
            target = choices[0] if len(choices) == 1 else None
            dependencies.append(Dependency(source, match[0], target))
            if target is not None and target not in included:
                included.add(target)
                pending.append(target)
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
        if mode == 'full' and not doc.document.coverage_complete:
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
