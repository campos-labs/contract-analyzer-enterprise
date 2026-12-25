"""Comentários externos vinculados à exclusão e à inserção no Word."""

from itertools import count
from pathlib import PurePosixPath

from lxml import etree

from .opc import CONTENT_TYPES, OFFICE_REL, REL, TYPES, W

_W = '{' + W + '}'
_COMMENTS_TYPE = (
    'application/vnd.openxmlformats-officedocument.'
    'wordprocessingml.comments+xml'
)
_LIMIT = 1000


def valid_comment(text: str) -> bool:
    return (
        isinstance(text, str)
        and len(text) <= _LIMIT
        and bool(text.strip())
        and all(ch.isprintable() or ch in '\u00a0\u202f' for ch in text)
    )


def read_xml(source, name):
    # Reabrir somente partes já validadas. O leitor de análise descarta
    # comentários XML e instruções de processamento que a cópia deve manter.
    return etree.fromstring(
        source.read(name),
        etree.XMLParser(
            resolve_entities=False,
            load_dtd=False,
            no_network=True,
            collect_ids=False,
        ),
    )


def _comments_part(source, package, changes):
    name = package.related_part(package.main_part, 'comments')
    if name:
        root = read_xml(source, name)
        if (
            package.content_types[name] != _COMMENTS_TYPE
            or root.tag != _W + 'comments'
        ):
            raise ValueError('Parte de comentários incompatível.')
        changes[name] = root
        return root

    main = PurePosixPath(package.main_part)
    name = str(main.with_name('comments.xml'))
    if (
        name in package.names
        or _COMMENTS_TYPE in package.content_types.values()
    ):
        raise ValueError('Parte de comentários sem vínculo.')
    path = str(main.parent / '_rels' / (main.name + '.rels'))
    rels = changes[path] = read_xml(source, path)
    used = {node.get('Id') for node in rels}
    etree.SubElement(
        rels,
        f'{{{REL}}}Relationship',
        Id=next(f'rId{i}' for i in count(1) if f'rId{i}' not in used),
        Type=OFFICE_REL + 'comments',
        Target='comments.xml',
    )
    types = changes[CONTENT_TYPES] = read_xml(source, CONTENT_TYPES)
    etree.SubElement(
        types,
        f'{{{TYPES}}}Override',
        PartName='/' + name,
        ContentType=_COMMENTS_TYPE,
    )
    changes[name] = etree.Element(_W + 'comments', nsmap={'w': W})
    return changes[name]


def _anchor(deletion, insertion, identifier):
    # O Word descarta um comentário limitado à inserção quando ela é rejeitada.
    if deletion.getnext() is not insertion:
        raise ValueError('Intervalo da alteração ambíguo.')
    attrs = {_W + 'id': identifier}
    deletion.addprevious(etree.Element(_W + 'commentRangeStart', attrs))
    end = etree.Element(_W + 'commentRangeEnd', attrs)
    insertion.addnext(end)
    run = etree.Element(_W + 'r')
    etree.SubElement(run, _W + 'commentReference', attrs)
    end.addnext(run)


def add_comments(source, package, changes, pairs):
    """Adicionar apenas as mensagens destinadas à contraparte."""
    comments = _comments_part(source, package, changes)
    used = {
        int(value)
        for root in (changes[package.main_part], comments)
        for node in root.iter()
        if (value := node.get(_W + 'id', '')).isdecimal()
    }
    ids = (str(i) for i in count() if i not in used)
    for deletion, insertion, text in pairs:
        identifier = next(ids)
        _anchor(deletion, insertion, identifier)
        item = etree.SubElement(comments, _W + 'comment')
        item.set(_W + 'id', identifier)
        item.set(_W + 'author', 'Contract Analyzer Enterprise')
        paragraph = etree.SubElement(item, _W + 'p')
        label = etree.SubElement(paragraph, _W + 'r')
        etree.SubElement(label, _W + 'annotationRef')
        run = etree.SubElement(paragraph, _W + 'r')
        leaf = etree.SubElement(run, _W + 't')
        leaf.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
        leaf.text = text
