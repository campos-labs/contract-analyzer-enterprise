"""Metadados de conversa e cobertura textual são dimensões distintas."""

import pytest
from docx_helpers import (
    MAIN,
    REL,
    W,
    inspect_primary,
    make_parts,
    package_bytes,
)

from contract_analyzer_enterprise.documents.model import DocumentRole
from contract_analyzer_enterprise.reviews.context import plan_scope
from contract_analyzer_enterprise.reviews.semantic import ScopedDocument

_OFFICE = 'http://schemas.microsoft.com/office/'
_NS = _OFFICE + 'word/2012/wordml'


def _scope(tmp_path, content, story=None, *, people=False):
    parts = make_parts()
    parts[MAIN] = parts[MAIN].replace(
        '<w:p/>', '<w:p><w:r><w:t>Pagamento em 30 dias.</w:t></w:r></w:p>'
    )
    parts['word/_rels/document.xml.rels'] = (
        f'<Relationships xmlns="{REL}"><Relationship Id="rId1" '
        f'Type="{_OFFICE}2011/relationships/commentsExtended" '
        'Target="commentsExtended.xml"/></Relationships>'
    )
    parts['word/commentsExtended.xml'] = (
        f'<c:commentsEx xmlns:c="{_NS}" xmlns:w="{W}">{content}</c:commentsEx>'
    )
    if people:
        rels = 'word/_rels/document.xml.rels'
        parts[rels] = parts[rels].replace(
            'relationships/commentsExtended', 'relationships/people'
        )
        parts['word/commentsExtended.xml'] = (
            f'<c:people xmlns:c="{_NS}">{content}</c:people>'
        )
    if story:
        parts['word/story.xml'] = (
            f'<w:{story} xmlns:w="{W}"><w:p><w:r><w:t>Exceção</w:t>'
            f'</w:r></w:p></w:{story}>'
        )
    path = tmp_path / 'minuta.docx'
    path.write_bytes(package_bytes(parts))
    doc = inspect_primary(tmp_path, path)
    assert not doc.coverage_complete
    primary = ScopedDocument('p', DocumentRole.PRIMARY, doc, ())
    return doc, plan_scope((primary,), 'full')


def test_full_reads_body_with_uninterpreted_thread_status(tmp_path):
    doc, scope = _scope(
        tmp_path, '<c:commentEx c:paraId="313253AB" c:done="1"/>'
    )
    assert doc.textual_coverage_complete
    assert not scope.limitations
    assert scope.included == (('p', doc.units[0].id),)


@pytest.mark.parametrize(
    'content',
    [
        '<c:commentEx>Prazo</c:commentEx>',
        '<c:commentEx/>30 dias',
        '<c:commentEx><w:t>Exceção</w:t></c:commentEx>',
        '<c:commentEx c:unknown="1"/>',
        '<c:unknown/>',
    ],
)
def test_full_blocks_unknown_comment_extensions(tmp_path, content):
    doc, scope = _scope(tmp_path, content)
    assert not doc.textual_coverage_complete
    assert scope.limitations


@pytest.mark.parametrize('story', ['hdr', 'ftr', 'footnotes', 'endnotes'])
def test_known_metadata_never_masks_unread_stories(tmp_path, story):
    doc, scope = _scope(tmp_path, '<c:commentEx c:paraId="313253AB"/>', story)
    assert not doc.textual_coverage_complete
    assert scope.limitations


@pytest.mark.parametrize('extra', ['', '30 dias', '<c:unknown/>'])
def test_reply_authors_are_metadata_only_without_other_content(
    tmp_path, extra
):
    doc, scope = _scope(
        tmp_path,
        '<c:person c:author="Equipe">'
        '<c:presenceInfo c:providerId="P" c:userId="1"/>'
        + extra
        + '</c:person>',
        people=True,
    )
    assert doc.textual_coverage_complete == (not extra)
    assert bool(scope.limitations) == bool(extra)
