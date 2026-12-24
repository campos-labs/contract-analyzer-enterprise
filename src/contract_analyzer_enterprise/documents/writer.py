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
from .model import DocumentMap, Projection
from .opc import PackageLimits, W
from .service import validate_document
from .word import map_document

_W = '{' + W + '}'
_DIRECT_TEXT = re.compile(
    r'/w:document\[1\]/w:body\[1\]/w:p\[\d+\]/w:r\[\d+\]/w:t\[\d+\]'
)


class WriterError(ValueError):
    """O documento não pode ser gerado com as garantias exigidas."""


def editable(document: DocumentMap, anchor: Anchor) -> bool:
    return (
        anchor.part == document.main_part
        and anchor.projection is Projection.PROPOSED
        and len(anchor.source_slices) == 1
        and bool(_DIRECT_TEXT.fullmatch(anchor.source_slices[0].locator))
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


def _plan(document, proposals):
    if not proposals or len({p['document_reference'] for p in proposals}) != 1:
        raise WriterError('Selecione alterações de um único documento.')
    edits = [_approved(document, p) for p in proposals]
    expected = _texts(document, Projection.PROPOSED)
    groups = defaultdict(list)
    limits = {}
    # Da direita para a esquerda: offsets sempre relativos ao original.
    for anchor, after in sorted(edits, key=lambda e: -e[0].start):
        key = anchor.unit_id
        text = expected[key]
        if anchor.end > limits.get(key, len(text)):
            raise WriterError('Substituições sobrepostas.')
        limits[key] = anchor.start
        expected[key] = text[: anchor.start] + after + text[anchor.end :]
        (segment,) = anchor.source_slices
        groups[segment.locator].append((segment, anchor.text, after))
    return expected, groups


def _fragment(run, text, kind=None, identifier=None):
    copy = deepcopy(run)
    leaf = copy.find(_W + 't')
    leaf.text = text
    leaf.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
    if not kind:
        return copy
    if kind == 'del':
        leaf.tag = _W + 'delText'
    change = etree.Element(_W + kind)
    change.set(_W + 'author', 'Contract Analyzer Enterprise')
    change.set(_W + 'id', str(identifier))
    change.append(copy)
    return change


def _replace(leaf, edits, ids):
    run = leaf.getparent()
    if [child for child in run if child.tag != _W + 'rPr'] != [leaf]:
        raise WriterError('Trecho com estrutura de formatação complexa.')
    text = leaf.text
    pieces = []
    cursor = 0
    for segment, before, after in reversed(edits):
        if text[segment.start : segment.end] != before:
            raise WriterError('O texto no XML diverge da aprovação.')
        if cursor < segment.start:
            pieces.append(_fragment(run, text[cursor : segment.start]))
        pieces.append(_fragment(run, before, 'del', next(ids)))
        pieces.append(_fragment(run, after, 'ins', next(ids)))
        cursor = segment.end
    if cursor < len(text):
        pieces.append(_fragment(run, text[cursor:]))
    parent = run.getparent()
    index = parent.index(run)
    parent[index : index + 1] = pieces


def _tracking(settings):
    if (
        settings.tag != _W + 'settings'
        or settings.find('.//' + _W + 'writeProtection') is not None
        or any(
            node.get(_W + 'enforcement') not in {'0', 'false', 'off'}
            for node in settings.iter(_W + 'documentProtection')
        )
    ):
        raise WriterError('Proteção de edição ou configuração incompatível.')
    flags = list(settings.iter(_W + 'trackRevisions'))
    if not flags:
        # Ordem de CT_Settings nos documentos homologados.
        followers = {
            _W + name
            for name in (
                'doNotTrackMoves',
                'doNotTrackFormatting',
                'documentProtection',
                'autoFormatOverride',
                'styleLockTheme',
                'styleLockQFSet',
                'defaultTabStop',
            )
        }
        marker = next((el for el in settings if el.tag in followers), None)
        if marker is None:
            raise WriterError('Configuração de rastreamento sem suporte.')
        settings.insert(
            settings.index(marker), etree.Element(_W + 'trackRevisions')
        )
    elif len(flags) == 1 and flags[0].getparent() is settings:
        flags[0].set(_W + 'val', 'true')
    else:
        raise WriterError('Configuração de rastreamento ambígua.')


def _xml(source, name):
    # O leitor remove comentários XML e instruções de processamento.
    # Reabrir as partes já validadas para preservá-los na cópia.
    return etree.fromstring(
        source.read(name),
        etree.XMLParser(
            resolve_entities=False,
            load_dtd=False,
            no_network=True,
            collect_ids=False,
        ),
    )


def _render(source, package, groups):
    main = package.main_part
    settings = package.related_part(main, 'settings')
    if not settings or any(
        'digital-signature' in t for t in package.content_types.values()
    ):
        raise WriterError('Configurações ausentes ou documento assinado.')
    config = _xml(source, settings)
    _tracking(config)
    root = _xml(source, main)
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
    targets = []
    for path, edits in sorted(groups.items()):
        (leaf,) = root.getroottree().xpath(path, namespaces={'w': W})
        targets.append((leaf, edits))
    for leaf, edits in targets:
        _replace(leaf, edits, ids)
    changes = {main: root, settings: config}
    output = BytesIO()
    with ZipFile(output, 'w') as target:
        for info in source.infolist():
            name = info.filename
            data = (
                etree.tostring(
                    changes[name].getroottree(),
                    encoding='UTF-8',
                    xml_declaration=True,
                )
                if name in changes
                else source.read(info)
            )
            target.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    return output.getvalue()


def _build(raw, proposals):
    revision, package = validate_document(raw, PackageLimits())
    document = map_document(package, revision)
    expected, groups = _plan(document, proposals)
    with ZipFile(BytesIO(raw)) as source:
        result = _render(source, package, groups)
    revision, package = validate_document(result, PackageLimits())
    generated = map_document(package, revision)
    if _texts(generated, Projection.PROPOSED) != expected or _texts(
        generated, Projection.BASELINE
    ) != _texts(document, Projection.BASELINE):
        raise WriterError('A cópia diverge das projeções esperadas.')
    return result


def build_redline(raw: bytes, proposals: list[dict]) -> bytes:
    """Gerar cópia com revisões nativas. A autorização cabe ao domínio."""
    try:
        return _build(raw, proposals)
    except WriterError:
        raise
    except (ValueError, KeyError, TypeError, etree.LxmlError) as error:
        raise WriterError('Proposta ou documento incompatível.') from error
