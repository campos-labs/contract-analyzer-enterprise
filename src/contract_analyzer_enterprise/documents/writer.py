"""Materializa substituições autorizadas sem alterar o pacote original."""

import json
import re
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
from itertools import count
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from lxml import etree

from .anchors import Anchor, make_anchor
from .editing import enable_tracking
from .model import DocumentMap, Projection
from .negotiation import add_comments, read_xml, valid_comment
from .opc import PackageLimits, W
from .service import validate_document
from .word import map_document

_W = '{' + W + '}'
_DIRECT_TEXT = re.compile(
    r'/w:document\[1\]/w:body\[1\]'
    r'(?:/w:tbl\[\d+\]/w:tr\[\d+\]/w:tc\[\d+\])?'
    r'/w:p\[\d+\]/w:r\[\d+\]/w:t\[\d+\]'
)


class WriterError(ValueError):
    """O documento não pode ser gerado com as garantias exigidas."""


def editable(document: DocumentMap, anchor: Anchor) -> bool:
    unit = next((u for u in document.units if u.id == anchor.unit_id), None)
    if document.editing_blocker or not unit or not unit.proposed_view:
        return False
    groups = {
        s.edit_group
        for s in unit.proposed_view.segments
        if s.start < anchor.end and anchor.start < s.end
    }
    return (
        anchor.part == document.main_part
        and anchor.projection is Projection.PROPOSED
        and len(groups) == 1
        and None not in groups
        and all(
            _DIRECT_TEXT.fullmatch(s.locator) for s in anchor.source_slices
        )
        and not any(
            region.unit_id == anchor.unit_id
            and region.projection == anchor.projection
            and region.start < anchor.end
            and anchor.start < region.end
            for event in document.events
            for region in event.ranges
        )
    )


def valid_replacement(text: str) -> bool:
    return (
        isinstance(text, str)
        and bool(text.strip())
        and all(ch.isprintable() or ch in '\u00a0\u202f' for ch in text)
    )


def _approved(document, proposal):
    if document.editing_blocker:
        raise WriterError(document.editing_blocker)
    a = proposal['anchor']
    anchor = make_anchor(
        document, a['unit_id'], Projection.PROPOSED, a['start'], a['end']
    )
    after = proposal['after']
    content = {
        'operation': 'replace',
        'document_reference': proposal['document_reference'],
        'anchor': asdict(anchor),
        'after': after,
    }
    encoded = json.dumps(content, sort_keys=True)
    content['sha256'] = sha256(encoded.encode()).hexdigest()
    if json.dumps(content, sort_keys=True) != json.dumps(
        proposal, sort_keys=True
    ):
        raise WriterError('Proposta divergente da revisão ou do hash.')
    if (
        not editable(document, anchor)
        or after == anchor.text
        or not valid_replacement(after)
    ):
        raise WriterError('Intervalo ou redação sem suporte para edição.')
    return anchor, after


def _texts(document, projection):
    return {
        unit.id: view.text
        for unit in document.units
        if (view := getattr(unit, projection.value)) is not None
    }


def blocked_changes(
    document: DocumentMap, proposals: list[dict]
) -> dict[str, str]:
    blocked = {}
    for proposal in proposals:
        try:
            _approved(document, proposal)
        except (ValueError, KeyError, TypeError) as error:
            blocked[proposal['sha256']] = (
                str(error)
                if isinstance(error, WriterError)
                else 'Âncora incompatível.'
            )
    return blocked


def _plan(document, proposals, comments):
    if not proposals or len({p['document_reference'] for p in proposals}) != 1:
        raise WriterError('Selecione alterações de um único documento.')
    if comments.keys() - {p['sha256'] for p in proposals}:
        raise WriterError('Comentário sem alteração aprovada.')
    if not all(valid_comment(text) for text in comments.values()):
        raise WriterError('Comentário de negociação inválido.')
    edits = [
        (*_approved(document, p), comments.get(p['sha256'])) for p in proposals
    ]
    expected = _texts(document, Projection.PROPOSED)
    groups = defaultdict(list)
    limits = {}
    # Da direita para a esquerda: offsets sempre relativos ao original.
    for anchor, after, comment in sorted(edits, key=lambda e: -e[0].start):
        key = anchor.unit_id
        text = expected[key]
        if anchor.end > limits.get(key, len(text)):
            raise WriterError('Substituições sobrepostas.')
        limits[key] = anchor.start
        expected[key] = text[: anchor.start] + after + text[anchor.end :]
        for i, segment in enumerate(anchor.source_slices):
            groups[segment.locator].append((
                segment,
                (anchor.text, after, comment) if i == 0 else None,
            ))
    return expected, groups


def _fragment(run, child):
    copy = etree.Element(run.tag, run.attrib)
    props = run.find(_W + 'rPr')
    if props is not None:
        copy.append(deepcopy(props))
    copy.append(child)
    return copy


def _text(run, text, kind=None, identifier=None):
    leaf = etree.Element(_W + ('delText' if kind == 'del' else 't'))
    leaf.text = text
    leaf.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
    copy = _fragment(run, leaf)
    if not kind:
        return copy
    change = etree.Element(_W + kind)
    change.set(_W + 'author', 'Contract Analyzer Enterprise')
    change.set(_W + 'id', str(identifier))
    change.append(copy)
    return change


def _replace(run, targets, ids, pairs):
    # O primeiro fragmento emite o par completo. Os demais retiram
    # somente a parte abrangida, sem consumir nós adjacentes.
    pieces = []
    for leaf in run:
        if leaf.tag == _W + 'rPr':
            continue
        if leaf not in targets:
            pieces.append(_fragment(run, deepcopy(leaf)))
            continue
        cursor = 0
        text = leaf.text
        for segment, change in reversed(targets[leaf]):
            if cursor < segment.start:
                pieces.append(_text(run, text[cursor : segment.start]))
            if change:
                before, after, comment = change
                deletion = _text(run, before, 'del', next(ids))
                insertion = _text(run, after, 'ins', next(ids))
                pieces.extend([deletion, insertion])
                if comment is not None:
                    pairs.append((deletion, insertion, comment))
            cursor = segment.end
        if cursor < len(text):
            pieces.append(_text(run, text[cursor:]))
    parent = run.getparent()
    index = parent.index(run)
    parent[index : index + 1] = pieces


def _render(source, package, groups):
    main = package.main_part
    settings = package.related_part(main, 'settings')
    config = read_xml(source, settings)
    enable_tracking(config)
    root = read_xml(source, main)
    ids = count(
        1
        + max(
            (
                int(i)
                for e in root.iter()
                if (i := e.get(_W + 'id', '')).isdigit()
            ),
            default=0,
        )
    )
    # Resolver tudo antes de inserir novos runs e deslocar os localizadores.
    targets = {}
    for path, edits in groups.items():
        (leaf,) = root.getroottree().xpath(path, namespaces={'w': W})
        targets.setdefault(leaf.getparent(), {})[leaf] = edits
    pairs = []
    for run in [r for r in root.iter(_W + 'r') if r in targets]:
        _replace(run, targets[run], ids, pairs)
    changes = {main: root, settings: config}
    if pairs:
        add_comments(source, package, changes, pairs)
    output = BytesIO()
    with ZipFile(output, 'w') as target:
        for name in dict.fromkeys([*source.namelist(), *changes]):
            data = (
                etree.tostring(
                    changes[name].getroottree(),
                    encoding='UTF-8',
                    xml_declaration=True,
                )
                if name in changes
                else source.read(name)
            )
            target.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    return output.getvalue()


def _build(raw, proposals, comments):
    revision, package = validate_document(raw, PackageLimits())
    document = map_document(package, revision)
    expected, groups = _plan(document, proposals, comments)
    with ZipFile(BytesIO(raw)) as source:
        result = _render(source, package, groups)
    revision, package = validate_document(result, PackageLimits())
    generated = map_document(package, revision)
    if _texts(generated, Projection.PROPOSED) != expected or _texts(
        generated, Projection.BASELINE
    ) != _texts(document, Projection.BASELINE):
        raise WriterError('A cópia diverge das projeções esperadas.')
    return result


def build_redline(
    raw: bytes,
    proposals: list[dict],
    *,
    comments: dict[str, str] | None = None,
) -> bytes:
    """Gerar cópia com revisões nativas. A autorização cabe ao domínio."""
    try:
        return _build(raw, proposals, comments or {})
    except WriterError:
        raise
    except (ValueError, KeyError, TypeError, etree.LxmlError) as error:
        raise WriterError('Proposta ou documento incompatível.') from error
