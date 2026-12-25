"""Comentários externos opcionais vinculados à alteração aprovada."""

from io import BytesIO
from zipfile import ZipFile

import pytest
import test_writer as writer
from docx_helpers import MAIN, NS, package_bytes, rewrite_body
from lxml import etree

from contract_analyzer_enterprise.documents.model import EventKind
from contract_analyzer_enterprise.documents.writer import (
    WriterError,
    build_redline,
)


@pytest.fixture
def principal(tmp_path):
    path = tmp_path / 'prazo.docx'
    rewrite_body(
        path,
        '<w:p><w:r><w:t>Pagamento em 45 dias e multa de 2%.</w:t></w:r></w:p>',
    )
    return path.read_bytes()


def _comments(raw):
    document, _ = writer._read(raw)
    assert not document.limitations
    return {
        event.after: {
            span.projection: getattr(
                document.units[0], span.projection.value
            ).text[span.start : span.end]
            for span in event.ranges
        }
        for event in document.events
        if event.kind is EventKind.COMMENT
    }


def test_anchor_encloses_both_versions_and_preserves_literal_text(principal):
    prazo = writer._proposal(principal, '45', '30')
    multa = writer._proposal(principal, '2%', '1%')
    text = 'Confirmar <prazo> & valor de R$\u00a045.'
    comments = {prazo['sha256']: text, multa['sha256']: 'Confirmar multa.'}
    raw = build_redline(principal, [prazo, multa], comments=comments)
    assert raw == build_redline(principal, [multa, prazo], comments=comments)
    assert _comments(raw) == {
        text: {'baseline_view': '45', 'proposed_view': '30'},
        'Confirmar multa.': {'baseline_view': '2%', 'proposed_view': '1%'},
    }
    _, package = writer._read(raw)
    assert package.related_part(MAIN, 'comments') == 'word/comments.xml'
    root = package.trees[MAIN]
    starts = root.findall('.//w:commentRangeStart', NS)
    assert len(starts) == len(comments)
    for start in starts:
        deletion = start.getnext()
        insertion = deletion.getnext()
        end = insertion.getnext()
        assert etree.QName(deletion).localname == 'del'
        assert etree.QName(insertion).localname == 'ins'
        assert etree.QName(end).localname == 'commentRangeEnd'
        assert start.attrib == end.attrib


def test_append_without_duplicating_part_or_replacing_previous(principal):
    prazo = writer._proposal(principal, '45', '30')
    first = build_redline(principal, [prazo], comments={prazo['sha256']: 'A'})
    multa = writer._proposal(first, '2%', '1%')
    second = build_redline(first, [multa], comments={multa['sha256']: 'B'})
    assert _comments(second) == {
        'A': {'baseline_view': '45', 'proposed_view': '30'},
        'B': {'baseline_view': '2%', 'proposed_view': '1%'},
    }
    with ZipFile(BytesIO(first)) as one, ZipFile(BytesIO(second)) as two:
        assert one.namelist() == two.namelist()
        for name in one.namelist():
            if name not in {MAIN, 'word/comments.xml', 'word/settings.xml'}:
                assert one.read(name) == two.read(name)


def test_comment_requires_explicit_proposal_and_valid_text(principal):
    prazo = writer._proposal(principal, '45', '30')
    assert not _comments(build_redline(principal, [prazo]))
    for text in (None, '', '   ', 'A\rB', 'A\x00', 'A\u202e', 'x' * 1001):
        with pytest.raises(WriterError):
            build_redline(principal, [prazo], comments={prazo['sha256']: text})
    with pytest.raises(WriterError):
        build_redline(principal, [prazo], comments={'0' * 64: 'Outro alvo.'})


def test_no_overwriting_unrelated_part(principal):
    with ZipFile(BytesIO(principal)) as source:
        parts = {k: source.read(k) for k in source.namelist()}
    parts['word/comments.xml'] = b'<other/>'
    raw = package_bytes(parts)
    prazo = writer._proposal(raw, '45', '30')
    with pytest.raises(WriterError):
        build_redline(raw, [prazo], comments={prazo['sha256']: 'A'})


def test_deleted_field_does_not_detach_comment_in_other_paragraph(principal):
    change = writer._proposal(principal, '45', '30')
    raw = build_redline(
        principal, [change], comments={change['sha256']: 'Aprovado.'}
    )
    with ZipFile(BytesIO(raw)) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    body = etree.fromstring(parts[MAIN])
    field = etree.fromstring(
        f'<w:p xmlns:w="{NS["w"]}"><w:del w:id="501" w:author="Teste">'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:delInstrText>DATE</w:delInstrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        '</w:del></w:p>'
    )
    body.find('.//w:p', NS).addprevious(field)
    parts[MAIN] = etree.tostring(body)
    doc, _ = writer._read(package_bytes(parts))
    assert not doc.textual_coverage_complete
    (comment,) = [ev for ev in doc.events if ev.kind == EventKind.COMMENT]
    assert {span.projection for span in comment.ranges} == {
        'baseline_view',
        'proposed_view',
    }
    assert {span.unit_id for span in comment.ranges} == {doc.units[1].id}
