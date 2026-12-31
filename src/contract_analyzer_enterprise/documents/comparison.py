"""Indícios de negociação. Nenhum alinhamento transfere decisões."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import zip_longest

from .comparison_styles import formatting
from .model import EventKind, Projection
from .opc import PackageLimits
from .service import validate_document
from .word import map_document
from .word_text import value, w

# Limitar o trabalho quadrático do alinhamento e o tamanho do relatório.
_MAX_BLOCKS = 1500
_MAX_CHANGES = 500
_MAX_TEXT = 3000
_CELL = re.compile(r'/w:(?:tbl|tr|tc)\[\d+\]')


@dataclass
class _Block:
    position: int
    text: str
    base: str
    structure: tuple
    style: tuple
    base_style: tuple
    revisions: list = field(default_factory=list)


def _resolved(package):
    # Sinal documental do Word. Nunca inferir aceite da proposta.
    ns = '{http://schemas.microsoft.com/office/word/2012/wordml}'
    pid = '{http://schemas.microsoft.com/office/word/2010/wordml}paraId'
    done = {
        item.get(ns + 'paraId')
        for rel in package.relationships
        if rel.source == package.main_part
        and rel.kind
        == 'http://schemas.microsoft.com/office/2011/relationships/commentsExtended'
        for item in package.trees.get(rel.target, ())
        if item.tag == ns + 'commentEx'
        and item.get(ns + 'done') in {'1', 'true'}
    }
    done.discard(None)
    comments = package.related_part(package.main_part, 'comments')
    return {
        value(c, 'id')
        for c in package.trees.get(comments, ())
        if c.tag == w('comment') and len(c) and c[-1].get(pid) in done
    }


def _read(raw, risks):
    revision, package = validate_document(raw, PackageLimits())
    document = map_document(package, revision)
    risks.update(item.code for item in document.limitations)
    units = [u for u in document.units if u.proposed_view and u.baseline_view]
    if len(units) > _MAX_BLOCKS:
        return None
    spans = formatting(package, risks)
    blocks = {}
    for pos, unit in enumerate(units, 1):
        old, new = unit.baseline_view, unit.proposed_view
        if not old.complete or not new.complete:
            risks.add('Projeção textual incompleta.')
        structure = (
            tuple(_CELL.findall(unit.locator)),
            unit.kind,
            unit.heading_level,
            unit.numbering_id,
            unit.numbering_level,
        )
        blocks[unit.id] = _Block(
            pos,
            new.text,
            old.text,
            structure,
            spans(unit, new),
            spans(unit, old),
        )
    return list(blocks.values()), _events(document, package, blocks)


def _events(document, package, blocks):
    messages = Counter()
    resolved = _resolved(package)
    for event in document.events:
        span = next(
            (r for r in event.ranges if r.projection == Projection.PROPOSED),
            None,
        )
        if not span and event.ranges:
            span = event.ranges[0]
        block = blocks.get(span.unit_id) if span else None
        if event.kind == EventKind.COMMENT:
            # Identificar a ocorrência no contexto, sem supor IDs estáveis.
            where = block.position if block else None
            context = ''
            if block:
                text = (
                    block.text
                    if span.projection == Projection.PROPOSED
                    else block.base
                )
                context = text[
                    span.start : span.start + min(160, span.end - span.start)
                ]
            messages[
                where, context, event.author, event.after, event.id in resolved
            ] += 1
        elif block:
            block.revisions.append((
                event.kind,
                event.before or event.after,
                span.start,
            ))
    return messages


@dataclass
class _Report:
    original: list
    changes: list = field(default_factory=list)
    risks: set = field(default_factory=set)

    def preview(self, text):
        if text and len(text) > _MAX_TEXT:
            self.risks.add(
                'Trecho abreviado. Consulte os documentos integrais.'
            )
            return text[:_MAX_TEXT] + '…'
        return text

    def add(self, kind, left, right, detail='', *, message=None):
        if len(self.changes) >= _MAX_CHANGES:
            self.risks.add(
                'Limite de diferenças atingido. Comparação parcial.'
            )
            return
        old = left[0].position if left else None
        new = right[0].position if right else None
        before, after = message or (None, None)
        initial = None
        if old and self.original and before is None:
            initial = '\n'.join(
                self.original[u.position - 1].text for u in left
            )
        self.changes.append(
            dict(
                kind=kind,
                previous_position=old,
                position=new,
                original=self.preview(initial),
                before=self.preview(
                    before
                    if before is not None
                    else '\n'.join(u.text for u in left)
                ),
                after=self.preview(
                    after
                    if after is not None
                    else '\n'.join(u.text for u in right)
                ),
                detail=self.preview(detail),
            )
        )

    def comments(self, left, right):
        for i in (0, 1):
            missing = (left[1] - right[1]) if not i else (right[1] - left[1])
            for (pos, quote, author, msg, done), count in missing.items():
                blocks = [(right if i else left)[0][pos - 1]] if pos else []
                detail = f'{author or "Sem autoria"} · {quote or "Sem trecho"}'
                if done:
                    detail += ' · Resolvido no Word'
                self.add(
                    'Comentário recebido'
                    if i
                    else 'Comentário ausente ou alterado',
                    [] if i else blocks,
                    blocks if i else [],
                    f'{count} × {detail}',
                    message=('', msg) if i else (msg, ''),
                )


def _revision(report, a, b):
    old = [k for k, _, _ in a.revisions]
    new = [k for k, _, _ in b.revisions]
    pair = [EventKind.DELETE, EventKind.INSERT]
    # Um par pode coexistir com outras revisões. Não concluir qual foi
    # aceite se apenas uma das duas contagens caiu.
    counts = [old.count(k) - new.count(k) for k in pair]
    if all(k in old for k in pair) and sorted(counts) == [0, 1] and new:
        report.risks.add('Possível aceite parcial. Conferir no Word.')
        kind = 'Possível aceite parcial'
    elif a.revisions and not b.revisions and b.text == a.text:
        kind = 'Coincide com o envio'
    elif a.revisions and not b.revisions and b.text == a.base:
        kind = 'Coincide com a base'
    elif a.revisions and a.revisions == b.revisions:
        kind = 'Revisão pendente'
    else:
        kind = 'Revisões do Word'
    report.add(
        kind, [a], [b], f'Base anterior «{a.base}» · Base recebida «{b.base}»'
    )


def _description(left, right):
    # Conservar a primeira diferença mesmo longe do começo do parágrafo.
    for old, new in zip_longest(left, right):
        if old != new:
            return (
                f'Primeira mudança (posição a partir de zero): {old} → {new}.'
            )
    return ''


def _paired(report, a, b):
    if a.structure != b.structure:
        report.add(
            'Estrutura', [a], [b], 'Conferir título, numeração ou célula.'
        )
    if a.style != b.style or (
        a.base == b.base and a.base_style != b.base_style
    ):
        left, right = (
            (a.style, b.style)
            if a.style != b.style
            else (a.base_style, b.base_style)
        )
        report.add('Formatação', [a], [b], _description(left, right))
    if a.revisions or b.revisions or (a.text == b.text and a.base != b.base):
        _revision(report, a, b)


def _region(report, left, right):
    if not left:
        report.add('Inclusão', left, right)
    elif not right:
        report.add('Exclusão', left, right)
    elif len(left) == len(right) == 1:
        report.add(
            'Texto', left, right, 'Conferir correspondência pela vizinhança.'
        )
        _paired(report, left[0], right[0])
    else:
        report.risks.add('Correspondência entre grupos exige conferência.')
        if {u.structure for u in left} != {u.structure for u in right}:
            report.add(
                'Estrutura', left, right, 'Grupo com estrutura distinta.'
            )
        if {u.style for u in left} != {u.style for u in right}:
            report.add(
                'Formatação', left, right, 'Grupo com aparência distinta.'
            )
        if any(u.revisions for u in left + right):
            report.add(
                'Revisões do Word', left, right, 'Conferir eventos no grupo.'
            )
        kind = 'Mudança composta'
        if ' '.join(u.text for u in left) == ' '.join(u.text for u in right):
            if len(left) == 1:
                kind = 'Possível divisão'
            elif len(right) == 1:
                kind = 'Possível fusão'
        report.add(
            kind,
            left,
            right,
            'Conferir também estrutura, revisões e formatação.',
        )


def _groups(blocks):
    groups = defaultdict(list)
    for block in blocks:
        groups[block.text].append(block)
    return groups


def _align(report, left, right):
    x, y = _groups(left), _groups(right)
    unique = {
        t
        for t in x.keys() & y.keys()
        if t.strip() and len(x[t]) == len(y[t]) == 1
    }
    seq = SequenceMatcher(
        None, [u.text for u in left], [u.text for u in right], autojunk=False
    )
    stable = {i + k for i, _, n in seq.get_matching_blocks() for k in range(n)}
    for text in dict.fromkeys([*x, *y]):
        aa, bb = x[text], y[text]
        if text in unique:
            a, b = aa[0], bb[0]
            if a.position - 1 not in stable:
                report.add('Possível deslocamento', aa, bb)
            _paired(report, a, b)
        elif aa != bb and (max(len(aa), len(bb)) > 1 or aa and bb):
            report.risks.add(
                'Blocos repetidos ou vazios sem correspondência segura.'
            )
            report.add(
                'Ambiguidade',
                aa,
                bb,
                'Conferir ocorrências e formatação no documento.',
            )
    for tag, i, k, j, n in seq.get_opcodes():
        if tag == 'equal':
            continue
        aa = [u for u in left[i:k] if u.text not in unique]
        bb = [u for u in right[j:n] if u.text not in unique]
        if aa or bb:
            _region(report, aa, bb)


def compare(
    sent: bytes, returned: bytes, original: bytes | None = None
) -> dict:
    """Comparar cópias, inclusive eventos sem alteração do texto proposto."""
    report = _Report([])
    a, b = _read(sent, report.risks), _read(returned, report.risks)
    if a is None or b is None:
        report.risks.add(
            f'Comparação indisponível acima de {_MAX_BLOCKS} blocos.'
        )
    else:
        if original is not None:
            # O Writer não insere nem desloca blocos. Só usar a ordem entre
            # original e saída verificada do Writer, nunca no retorno.
            base = _read(original, report.risks)
            if base and [(u.base, u.structure) for u in base[0]] == [
                (u.base, u.structure) for u in a[0]
            ]:
                report.original = base[0]
            else:
                report.risks.add(
                    'Original sem alinhamento seguro com o envio.'
                )
        _align(report, a[0], b[0])
        report.comments(a, b)
    return {'changes': report.changes, 'limitations': sorted(report.risks)}
