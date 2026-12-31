"""WordprocessingML names and read-only text projection."""

from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from lxml import etree

from .model import (
    DocumentEvent,
    EventKind,
    EventRange,
    Limitation,
    Projection,
    TextSegment,
    TextView,
)

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
ALTERNATE_CONTENT = (
    '{http://schemas.openxmlformats.org/markup-compatibility/2006}'
    'AlternateContent'
)
ALTERNATE_PROPERTIES = 'unsupported_alternate_properties'


def has_alternate_content(node: etree._Element) -> bool:
    return next(node.iter(ALTERNATE_CONTENT), None) is not None


def w(local: str) -> str:
    return f'{{{W}}}{local}'


def value(node: etree._Element | None, name: str = 'val') -> str | None:
    return node.get(w(name)) if node is not None else None


def children(
    node: etree._Element, path: str
) -> Iterator[tuple[etree._Element, str]]:
    """XPath with per-QName ordinals, counted once in document order."""
    counts: Counter[str] = Counter()
    position = 0
    for child in node:
        if not isinstance(child.tag, str):
            continue
        position += 1
        counts[child.tag] += 1
        if child.tag.startswith(f'{{{W}}}'):
            local = etree.QName(child).localname
            yield child, f'{path}/w:{local}[{counts[child.tag]}]'
        else:
            yield child, f'{path}/*[{position}]'


def w_names(names: str) -> frozenset[str]:
    return frozenset(map(w, names.split()))


# Property elements are not projected. These markers alter the structure or
# record a revision that this feature cannot reverse.
STRUCTURAL_REVISIONS = w_names(
    'cellIns cellDel cellMerge numberingChange numberChange pPrChange '
    'rPrChange tblPrChange tblGridChange trPrChange tcPrChange '
    'sectPrChange tblPrExChange ins del moveFrom moveTo'
)
RANGE_MARKERS = w_names('commentRangeStart commentRangeEnd commentReference')
TEXT_REVISIONS = w_names('ins del')
MOVES = w_names(
    'moveFrom moveTo moveFromRangeStart moveFromRangeEnd '
    'moveToRangeStart moveToRangeEnd'
)
HARMLESS_MARKERS = w_names('bookmarkStart bookmarkEnd proofErr annotationRef')
MAX_ACTIVE_COMMENTS = 32
MAX_COMMENT_SPANS = 50_000
RUN_SEPARATORS = {
    w('tab'): '\t',
    w('cr'): '\n',
    w('noBreakHyphen'): '\u2011',
    w('softHyphen'): '\u00ad',
}
RUN_TEXT = w_names('t delText tab br cr noBreakHyphen softHyphen')
RENDERED_PAGE_BREAK = w('lastRenderedPageBreak')


@dataclass(slots=True)
class _Projection:
    segments: list[TextSegment] = field(default_factory=list)
    offset: int = 0
    complete: bool = True

    def append(self, text: str, path: str, group: int | None) -> None:
        if text:
            end = self.offset + len(text)
            self.segments.append(
                TextSegment(self.offset, end, path, text, group)
            )
            self.offset = end

    def view(self, *, complete: bool) -> TextView:
        return TextView(
            ''.join(segment.text for segment in self.segments),
            tuple(self.segments),
            complete and self.complete,
        )


@dataclass(slots=True)
class _CommentRange:
    starts: int = 0
    ends: int = 0
    references: int = 0
    spans: list[EventRange] = field(default_factory=list)
    invalid: bool = False


def _marker_parent(marker: etree._Element) -> etree._Element | None:
    """Local do marcador, admitindo referências apenas em runs próprios."""
    parent = marker.getparent()
    if len(marker) or parent is None:
        return None
    if marker.tag == w('commentReference'):
        if parent.tag != w('r') or marker.getnext() is not None:
            return None
        props = marker.getprevious()
        if props is not None and (
            props.tag != w('rPr') or props.getprevious() is not None
        ):
            return None
        parent = parent.getparent()
    return parent


@dataclass(frozen=True, slots=True)
class _DeletedMarkers:
    validated: frozenset[str] = frozenset()
    references: frozenset[str] = frozenset()


def deleted_comment_markers(
    body: etree._Element, comments: etree._Element | None
) -> _DeletedMarkers:
    """Validar a sequência de marcadores da parte antes de ler exclusões."""
    if comments is None or comments.tag != w('comments'):
        return _DeletedMarkers()
    counts = Counter(value(c, 'id') for c in comments.findall(w('comment')))
    order = (
        w('commentRangeStart'),
        w('commentRangeEnd'),
        w('commentReference'),
    )
    stages: Counter[str] = Counter()
    deleted = set()
    references = set()
    for marker in body.iter(*order):
        cid = value(marker, 'id')
        if not cid or not cid.isdecimal() or counts[cid] != 1:
            continue
        parent = _marker_parent(marker)
        if parent is not None and parent.tag == w('del'):
            deleted.add(cid)
            if marker.tag == w('commentReference'):
                references.add(cid)
            parent = parent.getparent()
        step = stages[cid]
        if (
            parent is None
            or parent.tag != w('p')
            or not 0 <= step < len(order)
            or marker.tag != order[step]
        ):
            stages[cid] = -1
        else:
            stages[cid] += 1
    valid = frozenset(cid for cid in deleted if stages[cid] == len(order))
    return _DeletedMarkers(valid, valid & references)


@dataclass(slots=True)
class CommentRanges:
    records: dict[str, _CommentRange] = field(default_factory=dict)
    active: set[str] = field(default_factory=set)
    remaining_spans: int = MAX_COMMENT_SPANS
    deleted: _DeletedMarkers = _DeletedMarkers()

    def gap(self) -> None:
        for comment_id in self.active:
            self.records[comment_id].invalid = True


@dataclass(slots=True)
class ParagraphText:
    part: str
    unit_id: str
    comments: CommentRanges
    events: list[DocumentEvent]
    limitations: set[Limitation]
    complete: bool = True
    run_limitation: Callable[[etree._Element], str | None] | None = None
    projections: dict[Projection, _Projection] = field(
        default_factory=lambda: {
            projection: _Projection() for projection in Projection
        }
    )
    local_comment_starts: dict[str, tuple[int, int]] = field(
        default_factory=dict
    )

    edit_group: int = 0

    def read(
        self, paragraph: etree._Element, path: str
    ) -> tuple[TextView, TextView]:
        self.local_comment_starts.update({
            comment_id: (0, 0) for comment_id in self.comments.active
        })
        self._content(paragraph, path)
        for comment_id in sorted(self.comments.active):
            self._capture(comment_id)
        return tuple(
            self.projections[p].view(complete=self.complete)
            for p in (Projection.PROPOSED, Projection.BASELINE)
        )

    def _gap(
        self, code: str, path: str, projection: Projection | None = None
    ) -> None:
        if projection is None:
            self.complete = False
        else:
            self.projections[projection].complete = False
        self.limitations.add(Limitation(code, self.part, path))
        self.comments.gap()

    def _offsets(self) -> tuple[int, int]:
        return (
            self.projections[Projection.PROPOSED].offset,
            self.projections[Projection.BASELINE].offset,
        )

    def _capture(self, comment_id: str) -> None:
        record = self.comments.records[comment_id]
        if not self.complete:
            record.invalid = True
        starts = self.local_comment_starts.pop(comment_id, None)
        if starts is None:
            record.invalid = True
            return
        for projection, start, end in zip(
            (Projection.PROPOSED, Projection.BASELINE),
            starts,
            self._offsets(),
            strict=True,
        ):
            # Com a referência viva, o Word conserva o trecho sobrevivente
            # mesmo se um dos delimitadores estiver na exclusão.
            if (
                projection is Projection.PROPOSED
                and comment_id in self.comments.deleted.references
            ):
                continue
            if start < end:
                if not self.comments.remaining_spans:
                    record.invalid = True
                    self.limitations.add(
                        Limitation('comment_span_limit', self.part)
                    )
                    return
                record.spans.append(
                    EventRange(self.unit_id, projection, start, end)
                )
                self.comments.remaining_spans -= 1

    def _comment(self, node: etree._Element, path: str) -> None:
        comment_id = value(node, 'id')
        if comment_id is None:
            self.limitations.add(
                Limitation('invalid_comment_range', self.part, path)
            )
            return
        record = self.comments.records.setdefault(comment_id, _CommentRange())
        if not self.complete:
            record.invalid = True
        if node.tag == w('commentRangeStart'):
            record.starts += 1
            if comment_id in self.comments.active:
                record.invalid = True
            elif len(self.comments.active) >= MAX_ACTIVE_COMMENTS:
                record.invalid = True
                self.limitations.add(
                    Limitation('active_comment_limit', self.part, path)
                )
                return
            self.comments.active.add(comment_id)
            self.local_comment_starts[comment_id] = self._offsets()
        elif node.tag == w('commentRangeEnd'):
            record.ends += 1
            if comment_id not in self.comments.active:
                record.invalid = True
                return
            self._capture(comment_id)
            self.comments.active.remove(comment_id)
        else:
            record.references += 1

    def _content(self, node: etree._Element, path: str) -> None:
        # Somente texto consecutivo com propriedades idênticas pode
        # compartilhar a formatação de uma substituição.
        previous = None
        for child, child_path in children(node, path):
            if child.tag != w('r'):
                previous = None
            if child.tag == w('r'):
                props = child.find(w('rPr'))
                style = (
                    etree.tostring(props, with_tail=False)
                    if props is not None
                    else b''
                )
                if previous != style:
                    self.edit_group += 1
                previous = style
                self._run(child, child_path)
            elif child.tag == w('pPr') and node.tag == w('p'):
                self._properties(child, child_path)
            elif child.tag == w('hyperlink') and node.tag == w('p'):
                self._content(child, child_path)
            elif child.tag in TEXT_REVISIONS and node.tag == w('p'):
                self._revision(child, child_path)
            elif child.tag in RANGE_MARKERS:
                self._comment(child, child_path)
            elif child.tag in MOVES:
                self._gap('unsupported_move', child_path)
            elif child.tag not in HARMLESS_MARKERS:
                self._gap('unsupported_paragraph_content', child_path)

    def _properties(
        self,
        node: etree._Element,
        path: str,
        projection: Projection | None = None,
    ) -> None:
        if has_alternate_content(node):
            self._gap(ALTERNATE_PROPERTIES, path, projection)
        if any(
            child.tag in STRUCTURAL_REVISIONS
            for child in node.iterdescendants()
        ):
            self._gap('unsupported_structural_revision', path)

    def _run(
        self,
        node: etree._Element,
        path: str,
        *,
        revision: Projection | None = None,
    ) -> None:
        start = self._offsets()
        for child, child_path in children(node, path):
            if child.tag not in {w('rPr'), w('t')}:
                self.edit_group += 1
            if child.tag in RUN_TEXT:
                self._leaf(child, child_path, revision)
            elif child.tag == RENDERED_PAGE_BREAK and not len(child):
                # Paginação calculada pelo Word não faz parte do texto.
                continue
            elif child.tag == w('rPr'):
                self._properties(child, child_path, revision)
            elif child.tag == w('commentReference'):
                self._comment(child, child_path)
            elif child.tag in MOVES:
                self._gap('unsupported_move', child_path)
            elif child.tag not in HARMLESS_MARKERS:
                self._gap('unsupported_run_content', child_path)
        if (
            self.run_limitation is not None
            and self._offsets() != start
            and (code := self.run_limitation(node))
        ):
            self._gap(code, path, revision)

    def _leaf(
        self,
        node: etree._Element,
        path: str,
        revision: Projection | None,
    ) -> None:
        if len(node):
            self._gap('unsupported_text_node', path)
            return
        if node.tag == w('delText') and revision is not Projection.BASELINE:
            self._gap('unpaired_deleted_text', path)
            return
        if node.tag == w('t') and revision is Projection.BASELINE:
            self._gap('unsupported_revision_content', path)
            return
        if node.tag == w('br') and value(node, 'type') not in {
            None,
            'textWrapping',
        }:
            self._gap('unsupported_break', path)
            return
        text = RUN_SEPARATORS.get(
            node.tag, '\n' if node.tag == w('br') else node.text or ''
        )
        for projection, builder in self.projections.items():
            if revision is None or projection is revision:
                group = (
                    self.edit_group
                    if node.tag == w('t') and revision is None
                    else None
                )
                builder.append(text, path, group)

    def _revision(self, node: etree._Element, path: str) -> None:
        word_id = value(node, 'id')
        if word_id is None or not _supports_text_revision(
            node, self.comments.deleted.validated
        ):
            self._gap('unsupported_text_revision', path)
            return
        deleted = node.tag == w('del')
        projection = Projection.BASELINE if deleted else Projection.PROPOSED
        builder = self.projections[projection]
        start, first_segment = builder.offset, len(builder.segments)
        for run, run_path in children(node, path):
            if run.tag == w('r'):
                self._run(run, run_path, revision=projection)
            else:
                self._comment(run, run_path)
        end = builder.offset
        text = ''.join(
            segment.text for segment in builder.segments[first_segment:]
        )
        self.events.append(
            DocumentEvent(
                kind=EventKind.DELETE if deleted else EventKind.INSERT,
                id=word_id,
                part=self.part,
                locator=path,
                author=value(node, 'author'),
                date=value(node, 'date'),
                before=text if deleted else '',
                after='' if deleted else text,
                ranges=(
                    (EventRange(self.unit_id, projection, start, end),)
                    if start < end
                    else ()
                ),
            )
        )


def _supports_text_revision(
    node: etree._Element, deleted_ids: frozenset[str]
) -> bool:
    """Support only direct inline run changes with understood children."""
    text_tag = w('delText') if node.tag == w('del') else w('t')
    permissible = {
        text_tag,
        w('rPr'),
        w('br'),
        RENDERED_PAGE_BREAK,
        *RUN_SEPARATORS,
    }

    def marker(child: etree._Element) -> bool:
        return (
            node.tag == w('del')
            and child.tag in RANGE_MARKERS
            and value(child, 'id') in deleted_ids
        )

    for run in node:
        if marker(run):
            continue
        if run.tag != w('r'):
            return False
        for child in run:
            if child.tag not in permissible and not marker(child):
                return False
            if len(child) and (
                child.tag != w('rPr')
                or any(
                    descendant.tag in STRUCTURAL_REVISIONS
                    for descendant in child.iterdescendants()
                )
            ):
                return False
            if child.tag == w('br') and value(child, 'type') not in {
                None,
                'textWrapping',
            }:
                return False
    return bool(len(node))
