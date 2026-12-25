"""Regressões de substituição em cópia DOCX."""

import json
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
from docx_helpers import MAIN, NS, package_bytes, rewrite_body

from contract_analyzer_enterprise.documents.anchors import make_anchor
from contract_analyzer_enterprise.documents.model import Projection
from contract_analyzer_enterprise.documents.opc import PackageLimits
from contract_analyzer_enterprise.documents.service import validate_document
from contract_analyzer_enterprise.documents.word import map_document
from contract_analyzer_enterprise.documents.writer import (
    WriterError,
    build_redline,
)

SETTINGS = 'word/settings.xml'
BODY = (
    '<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Valor 20 e multa 10%.</w:t></w:r>'
    '<w:ins w:id="7" w:author="Fornecedor">'
    '<w:r><w:t>Anterior</w:t></w:r></w:ins></w:p>'
)


def _read(raw):
    revision, pkg = validate_document(raw, PackageLimits())
    return map_document(pkg, revision), pkg


@pytest.fixture
def raw(tmp_path):
    path = tmp_path / 'doc.docx'
    rewrite_body(path, BODY)
    return path.read_bytes()


def _proposal(raw, before, after):
    document, _ = _read(raw)
    unit = next(u for u in document.units if u.proposed_view)
    start = unit.proposed_view.text.index(before)
    anchor = make_anchor(
        document, unit.id, Projection.PROPOSED, start, start + len(before)
    )
    proposal = dict(
        operation='replace',
        document_reference='principal',
        anchor=asdict(anchor),
        after=after,
    )
    proposal['sha256'] = sha256(
        json.dumps(proposal, sort_keys=True).encode()
    ).hexdigest()
    return json.loads(json.dumps(proposal))


def test_multiple_changes_keep_original_offsets_format_and_previous_revision(
    raw,
):
    amount = _proposal(raw, '20', 'R$\u00a012.345,67')
    fine = _proposal(raw, '10%', '8%')
    result = build_redline(raw, [amount, fine])
    assert result == build_redline(raw, [fine, amount])
    document, pkg = _read(result)
    unit = document.units[0]
    assert unit.baseline_view.text == 'Valor 20 e multa 10%.'
    assert (
        unit.proposed_view.text
        == 'Valor R$\u00a012.345,67 e multa 8%.Anterior'
    )
    assert document.events[-1].author == 'Fornecedor'
    assert document.events[-1].id == '7'
    assert [e.before or e.after for e in document.events] == [
        '20',
        'R$\u00a012.345,67',
        '10%',
        '8%',
        'Anterior',
    ]
    assert len({e.id for e in document.events}) == len(document.events)
    assert pkg.trees[SETTINGS].find('w:trackRevisions', NS) is not None
    runs = pkg.trees[MAIN].findall('.//w:r', NS)
    assert all(run.find('w:rPr/w:b', NS) is not None for run in runs[:-1])
    with ZipFile(BytesIO(raw)) as original, ZipFile(BytesIO(result)) as copy:
        assert original.namelist() == copy.namelist()
        for name in original.namelist():
            if name not in {MAIN, SETTINGS}:
                assert original.read(name) == copy.read(name)


def test_overlaps_invalid_hash_or_earlier_revision_block_entire_batch(raw):
    change = _proposal(raw, '20', '25')
    for other in (
        _proposal(raw, 'Valor 20', 'Preço 25'),
        {**change, 'after': '15'},
        _proposal(raw, 'Anterior', 'Novo'),
    ):
        with pytest.raises(WriterError):
            build_redline(raw, [change, other])
    with pytest.raises(WriterError):
        build_redline(build_redline(raw, [change]), [change])


@pytest.mark.parametrize('text', ['', '\x00', '25\u202e', '  ', '20'])
def test_reject_unsafe_or_unchanged_text(raw, text):
    with pytest.raises(WriterError):
        build_redline(raw, [_proposal(raw, '20', text)])


def test_protected_document(raw):
    with ZipFile(BytesIO(raw)) as original:
        parts = {name: original.read(name) for name in original.namelist()}
    parts[SETTINGS] = parts[SETTINGS].replace(
        b'</w:settings>',
        b'<w:documentProtection w:edit="readOnly" w:enforcement="1"/>'
        b'</w:settings>',
    )
    protected = package_bytes(parts)
    with pytest.raises(WriterError, match='Proteção'):
        build_redline(protected, [_proposal(protected, '20', '22')])


def test_styled_table_cell_and_multiple_changes_over_shared_runs(tmp_path):
    path = tmp_path / 'tabela.docx'
    rewrite_body(
        path,
        '<w:tbl><w:tr><w:tc><w:p>'
        '<w:r><w:rPr><w:b/></w:rPr><w:t>R$\u00a04</w:t></w:r>'
        '<w:r><w:rPr><w:b/></w:rPr><w:t>5,00 e 1</w:t></w:r>'
        '<w:r><w:rPr><w:b/></w:rPr><w:t>0%.</w:t></w:r>'
        '</w:p></w:tc></w:tr></w:tbl>',
    )
    raw = path.read_bytes()
    price = _proposal(raw, '45,00', '30,00')
    tax = _proposal(raw, '10%', '20%')
    result = build_redline(raw, [tax, price])
    doc, pkg = _read(result)
    assert doc.units[-1].baseline_view.text == 'R$\u00a045,00 e 10%.'
    assert doc.units[-1].proposed_view.text == 'R$\u00a030,00 e 20%.'
    assert all(
        run.find('w:rPr/w:b', NS) is not None
        for run in pkg.trees[MAIN].findall('.//w:r', NS)
    )


@pytest.mark.parametrize('table', [False, True])
def test_split_amount_preserves_adjacent_deadlines(tmp_path, table):
    path = tmp_path / 'prazos.docx'
    body = (
        '<w:p><w:r><w:t>O pagamento passa de 18 para 2</w:t></w:r>'
        '<w:r><w:t>8 dias após o aceite.</w:t></w:r></w:p>'
    )
    if table:
        body = '<w:tbl><w:tr><w:tc>' + body + '</w:tc></w:tr></w:tbl>'
    rewrite_body(
        path, body + '<w:p><w:r><w:t>Suporte por 18 dias.</w:t></w:r></w:p>'
    )
    raw = path.read_bytes()
    proposal = _proposal(raw, '28', '21')
    result = build_redline(
        raw, [proposal], comments={proposal['sha256']: 'Conferir prazo.'}
    )
    document, pkg = _read(result)
    assert [
        unit.proposed_view.text
        for unit in document.units
        if unit.proposed_view
    ] == [
        'O pagamento passa de 18 para 21 dias após o aceite.',
        'Suporte por 18 dias.',
    ]
    assert pkg.trees[MAIN].find('.//w:del/w:r/w:delText', NS).text == '28'
    assert pkg.trees[MAIN].find('.//w:ins/w:r/w:t', NS).text == '21'
