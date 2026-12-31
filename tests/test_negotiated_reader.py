"""Revisões devolvidas pelo Word com marcadores e campos excluídos."""

import pytest
from docx_helpers import MAIN, OFFICE_REL, REL, W, make_parts, package_bytes
from lxml import etree

from contract_analyzer_enterprise.documents.model import EventKind, Projection
from contract_analyzer_enterprise.documents.opc import PackageLimits
from contract_analyzer_enterprise.documents.service import validate_document
from contract_analyzer_enterprise.documents.word import map_document


def _read(body, ids=()):
    parts = make_parts()
    parts[MAIN] = (
        f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
    )
    if ids:
        messages = ''.join(
            f'<w:comment w:id="{cid}"><w:p><w:r><w:t>Conferir prazo</w:t>'
            '</w:r></w:p></w:comment>'
            for cid in ids
        )
        parts['word/comments.xml'] = (
            f'<w:comments xmlns:w="{W}">{messages}</w:comments>'
        )
        parts['word/_rels/document.xml.rels'] = (
            f'<Relationships xmlns="{REL}">'
            f'<Relationship Id="rId1" Type="{OFFICE_REL}comments" '
            'Target="comments.xml"/></Relationships>'
        )
    revision, package = validate_document(
        package_bytes(parts), PackageLimits()
    )
    xml = etree.tostring(package.trees[MAIN])
    doc = map_document(package, revision)
    assert etree.tostring(package.trees[MAIN]) == xml
    return doc


START = '<w:commentRangeStart w:id="4"/>'
END = '<w:commentRangeEnd w:id="4"/>'
REF = '<w:r><w:rPr/><w:commentReference w:id="4"/></w:r>'
DAYS = '<w:r><w:delText>30</w:delText></w:r>'
REPLACEMENT = '<w:ins w:id="9"><w:r><w:t>35</w:t></w:r></w:ins>'
MESSAGE = f'{START}<w:del w:id="8">{DAYS}{END}{REF}</w:del>'


def test_comment_and_reply_stay_in_deleted_text():
    pair = (
        START
        + START.replace('4', '5')
        + '<w:del w:id="8">'
        + DAYS
        + END
        + REF
        + (END + REF).replace('4', '5')
        + '</w:del>'
    )
    doc = _read(f'<w:p>{REPLACEMENT}{pair}</w:p>', (4, 5))
    assert doc.textual_coverage_complete
    (unit,) = doc.units
    assert unit.proposed_view.text == '35'
    assert unit.baseline_view.text == '30'
    assert [(e.kind, e.before, e.after) for e in doc.events[:2]] == [
        (EventKind.INSERT, '', '35'),
        (EventKind.DELETE, '30', ''),
    ]
    assert [e.id for e in doc.events[2:]] == ['4', '5']
    for comment in doc.events[2:]:
        (span,) = comment.ranges
        assert span.projection is Projection.BASELINE
        assert unit.baseline_view.text[span.start : span.end] == '30'


@pytest.mark.parametrize('across', [True, False])
def test_deleted_marker_can_cross_paragraph_boundary(across):
    lead = '<w:r><w:t>Prazo</w:t></w:r>'
    if across:
        text = (
            f'<w:p>{START}{lead}</w:p>'
            f'<w:p><w:del w:id="8">{DAYS}{END}{REF}</w:del></w:p>'
        )
        expected = ['Prazo', '30']
    else:
        text = (
            f'<w:p><w:del w:id="8">{START}{DAYS}</w:del>{lead}{END}{REF}</w:p>'
        )
        expected = ['30Prazo']
    doc = _read(text, (4,))
    assert doc.textual_coverage_complete
    units = {u.id: u for u in doc.units}
    comment = next(e for e in doc.events if e.kind is EventKind.COMMENT)
    assert [
        units[r.unit_id].baseline_view.text[r.start : r.end]
        for r in comment.ranges
        if r.projection is Projection.BASELINE
    ] == expected
    assert [
        units[r.unit_id].proposed_view.text[r.start : r.end]
        for r in comment.ranges
        if r.projection is Projection.PROPOSED
    ] == ([] if across else ['Prazo'])


LEAD = '<w:r><w:t>Prazo</w:t></w:r>'
OPEN = '<w:del w:id="8">'
CLOSE = '</w:del>'


@pytest.mark.parametrize(
    ('body', 'baseline', 'proposed'),
    [
        (START + LEAD + OPEN + DAYS + END + CLOSE + REF, 'Prazo30', 'Prazo'),
        (START + LEAD + OPEN + DAYS + END + REF + CLOSE, 'Prazo30', ''),
        (OPEN + START + DAYS + CLOSE + END + REF, '30', ''),
        (OPEN + START + DAYS + END + CLOSE + REF, '30', ''),
        (
            OPEN + START + DAYS + CLOSE + REPLACEMENT + LEAD + END + REF,
            '30Prazo',
            '35Prazo',
        ),
        (
            OPEN
            + START
            + DAYS
            + CLOSE
            + LEAD
            + '</w:p><w:p>'
            + LEAD
            + END
            + REF,
            '30PrazoPrazo',
            'PrazoPrazo',
        ),
    ],
)
def test_comment_scope_after_accepting_or_rejecting_deletion(
    body, baseline, proposed
):
    doc = _read(f'<w:p>{body}</w:p>', (4,))
    assert doc.textual_coverage_complete
    units = {u.id: u for u in doc.units}
    comment = next(e for e in doc.events if e.kind is EventKind.COMMENT)

    def scope(projection):
        return ''.join(
            getattr(units[r.unit_id], projection.value).text[r.start : r.end]
            for r in comment.ranges
            if r.projection is projection
        )

    assert scope(Projection.BASELINE) == baseline
    assert scope(Projection.PROPOSED) == proposed


@pytest.mark.parametrize(
    ('content', 'ids'),
    [
        (MESSAGE, ()),
        (MESSAGE, (4, 4)),
        (MESSAGE.replace(START, ''), (4,)),
        (MESSAGE.replace(END, ''), (4,)),
        (MESSAGE.replace(REF, REF.replace('4', '5')), (4,)),
        (MESSAGE + REF, (4,)),
        (MESSAGE.replace(END + REF, REF + END), (4,)),
        (
            MESSAGE.replace(
                REF, REF.replace('<w:rPr/>', '<w:delText>x</w:delText>')
            ),
            (4,),
        ),
        (MESSAGE.replace(DAYS, REPLACEMENT), (4,)),
    ],
)
def test_ambiguous_comment_deletion_remains_blocked(content, ids):
    doc = _read(f'<w:p>{content}</w:p>', ids)
    assert not doc.textual_coverage_complete
    assert 'unsupported_text_revision' in {x.code for x in doc.limitations}
    assert not any(e.ranges for e in doc.events)


def _marker(kind):
    return f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>'


BEGIN = _marker('begin')
SEPARATE = _marker('separate')
END_FIELD = _marker('end')
FIELD = BEGIN + SEPARATE + DAYS + END_FIELD


@pytest.mark.parametrize(
    ('field', 'sibling', 'outer', 'isolated'),
    [
        (FIELD, '', False, True),
        (FIELD * 2, '', False, True),
        (FIELD, '<w:r/>', False, False),
        (FIELD, '', True, False),
        (BEGIN + DAYS, '', False, False),
        (SEPARATE + DAYS + END_FIELD, '', False, False),
        (BEGIN + SEPARATE * 2 + END_FIELD, '', False, False),
        (BEGIN + FIELD + END_FIELD, '', False, False),
    ],
)
def test_only_isolate_closed_fields_inside_single_nested_deletion(
    field, sibling, outer, isolated
):
    marked = (
        f'<w:ins w:id="2"><w:del w:id="1">{field}</w:del>{sibling}</w:ins>'
    )
    if outer:
        marked = BEGIN + marked + END_FIELD
    text = '<w:p><w:r><w:t>Texto independente</w:t></w:r></w:p>'
    doc = _read(f'{text}<w:p>{marked}</w:p>{text}')
    assert not doc.textual_coverage_complete
    for unit in doc.units:
        expected = isolated and unit is not doc.units[1]
        assert unit.proposed_view.complete is expected
        assert unit.baseline_view.complete is expected
