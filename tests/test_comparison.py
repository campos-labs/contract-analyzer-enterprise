"""Comparação exploratória sem inferência de autoria ou aprovação."""

from io import BytesIO

import pytest
from docx_helpers import (
    MAIN,
    OFFICE_REL,
    REL,
    W,
    make_parts,
    package_bytes,
    rewrite_body,
)

from contract_analyzer_enterprise.documents.comparison import compare


def _doc(*blocks, styles=''):
    buf = BytesIO()
    rewrite_body(buf, ''.join(blocks), styles=styles)
    return buf.getvalue()


def _p(text, props=''):
    return f'<w:p><w:r><w:rPr>{props}</w:rPr><w:t>{text}</w:t></w:r></w:p>'


def _kinds(result):
    return {item['kind'] for item in result['changes']}


_DEL = '<w:del w:id="1"><w:r><w:delText>45</w:delText></w:r></w:del>'
_INS = '<w:ins w:id="2"><w:r><w:t>30</w:t></w:r></w:ins>'
_SENT = _doc('<w:p>' + _DEL + _INS + '</w:p>')


@pytest.mark.parametrize(
    ('xml', 'expected'),
    [
        (_p('30'), 'Coincide com o envio'),
        (_p('45'), 'Coincide com a base'),
        (_p('35'), 'Texto'),
        (
            '<w:p>' + _DEL + '<w:r><w:t>30</w:t></w:r></w:p>',
            'Possível aceite parcial',
        ),
        ('<w:p>' + _INS + '</w:p>', 'Possível aceite parcial'),
    ],
)
def test_separate_review_state_from_proposed_text(xml, expected):
    result = compare(_SENT, _doc(xml), _doc(_p('45')))
    assert expected in _kinds(result)
    assert all(
        c['original'] == '45' and c['before'] == '30'
        for c in result['changes']
    )
    if 'parcial' in expected:
        assert result['limitations']


def test_text_structure_and_format_changes_coexist():
    amount = _p('30 dias', '<w:strike/>')
    table = f'<w:tbl><w:tr><w:tc>{amount}</w:tc></w:tr></w:tbl>'
    result = compare(_doc(_p('45 dias')), _doc(table))
    assert _kinds(result) == {'Texto', 'Estrutura', 'Formatação'}


def test_movement_and_paragraph_split_do_not_establish_lineage():
    doc = _doc(_p('A'), _p('B'), _p('C'))
    new = _doc(_p('B'), _p('C'), _p('A', '<w:b/>'))
    assert _kinds(compare(doc, new)) == {'Possível deslocamento', 'Formatação'}
    split = compare(_doc(_p('A B')), _doc(_p('A'), _p('B')))
    assert 'Possível divisão' in _kinds(split)
    assert split['limitations']
    repeated = compare(doc, _doc(_p('A'), _p('A'), _p('B'), _p('C')))
    assert 'Ambiguidade' in _kinds(repeated)
    assert repeated['limitations']


def test_inherited_style_change_and_fragmentation():
    p = _p('Multa', '<w:rStyle w:val="Filha"/>')
    styles = (
        '<w:style w:type="character" w:styleId="Filha">'
        '<w:basedOn w:val="Mae"/></w:style>'
        '<w:style w:type="character" w:styleId="Mae">'
        '<w:rPr><w:strike/></w:rPr></w:style>'
    )
    plain = _doc(p, styles=styles.replace('<w:strike/>', ''))
    assert _kinds(compare(plain, _doc(p, styles=styles))) == {'Formatação'}
    fragmented = _doc(
        '<w:p><w:r><w:t>Mul</w:t></w:r><w:r><w:t>ta</w:t></w:r></w:p>'
    )
    assert not compare(_doc(_p('Multa')), fragmented)['changes']


def _comment(done, body=None):
    parts = make_parts()
    ns = 'http://schemas.microsoft.com/office/'
    parts[MAIN] = parts[MAIN].replace(
        '<w:p/>',
        body
        or '<w:p><w:commentRangeStart w:id="0"/>'
        '<w:r><w:t>Multa</w:t></w:r><w:commentRangeEnd w:id="0"/>'
        '<w:r><w:commentReference w:id="0"/></w:r></w:p>',
    )
    parts['word/_rels/document.xml.rels'] = (
        f'<Relationships xmlns="{REL}"><Relationship Id="rId1" '
        f'Type="{OFFICE_REL}comments" Target="comments.xml"/>'
        f'<Relationship Id="rId2" '
        f'Type="{ns}2011/relationships/commentsExtended" '
        'Target="commentsExtended.xml"/></Relationships>'
    )
    parts['word/comments.xml'] = (
        f'<w:comments xmlns:w="{W}" xmlns:c="{ns}word/2010/wordml">'
        '<w:comment w:id="0" w:author="Ana"><w:p c:paraId="00000001">'
        '<w:r><w:t>Conferir</w:t></w:r></w:p></w:comment></w:comments>'
    )
    parts['word/commentsExtended.xml'] = (
        f'<c:commentsEx xmlns:c="{ns}word/2012/wordml">'
        f'<c:commentEx c:paraId="00000001" c:done="{done}"/></c:commentsEx>'
    )
    return package_bytes(parts)


def test_comment_resolution_and_disappearance_keep_context():
    sent = _comment(0)
    result = compare(sent, _comment(1))
    assert any('Resolvido no Word' in c['detail'] for c in result['changes'])
    gone = compare(sent, _doc(_p('Multa')))
    [item] = [c for c in gone['changes'] if 'Comentário' in c['kind']]
    assert item['before'] == 'Conferir'
    assert 'Multa' in item['detail']
    assert not item['after']


def test_limits_are_explicit():
    large = _doc(_p('A') * 1501)
    assert compare(large, large)['limitations']
    result = compare(_doc(_p('A' * 3100)), _doc(_p('B')))
    assert result['limitations']
    assert result['changes'][0]['before'].endswith('…')


def test_unaligned_group_preserves_secondary_signals():
    before = _doc(_p('Entrega'), _p('Multa'))
    new = _p('Multa de 10%', '<w:b/>')
    after = _doc(
        _p('Prazo'), f'<w:tbl><w:tr><w:tc>{new}</w:tc></w:tr></w:tbl>'
    )
    assert _kinds(compare(before, after)) == {
        'Mudança composta',
        'Estrutura',
        'Formatação',
    }


def test_preserved_revisions_are_not_differences():
    result = compare(_SENT, _SENT)
    assert result['changes'] == []
    assert [c['kind'] for c in result['pending']] == ['Revisão pendente']


def _deadline(second=False, prefix='', first='30 dias'):
    def run(text, marked):
        value = f'<w:r><w:t>{text}</w:t></w:r>'
        if not marked:
            return value
        return (
            '<w:commentRangeStart w:id="0"/>'
            + value
            + '<w:commentRangeEnd w:id="0"/>'
            '<w:r><w:commentReference w:id="0"/></w:r>'
        )

    return _comment(
        0,
        prefix
        + '<w:p>'
        + run('Entrega em ', False)
        + run(first, not second)
        + run('. Pagamento em ', False)
        + run('30 dias', second)
        + '</w:p>',
    )


def test_comment_tracks_aligned_block_and_exact_occurrence():
    sent = _deadline()
    inserted = compare(sent, _deadline(prefix=_p('Novo')))
    assert _kinds(inserted) == {'Inclusão'}
    changed = compare(sent, _deadline(second=True))
    assert _kinds(changed) == {
        'Comentário ausente ou alterado',
        'Comentário recebido',
    }
    before, after = changed['changes']
    assert 'caracteres 12 a 18' in before['detail']
    assert 'caracteres 34 a 40' in after['detail']


def test_unique_comment_anchor_survives_edit_before_quote():
    assert _kinds(
        compare(
            _deadline(True, first='45 dias'), _deadline(True, first='5 dias')
        )
    ) == {'Texto'}


def test_shifted_labels_and_blank_blocks_keep_format_checks():
    blocks = [_p('Nome'), _p(''), _p('Nome'), _p('')]
    sent = _doc(*blocks)
    result = compare(sent, _doc(_p('Novo'), *blocks))
    assert _kinds(result) == {'Inclusão'}
    assert not result['limitations']
    assert 'Ambiguidade' in _kinds(compare(sent, _doc(*blocks, _p('Nome'))))
    blocks[2] = _p('Nome', '<w:b/>')
    assert _kinds(compare(sent, _doc(_p('Novo'), *blocks))) == {
        'Inclusão',
        'Formatação',
    }


def test_moved_end_of_comment_spanning_two_blocks():
    def clause(extra):
        end = (
            '<w:commentRangeEnd w:id="0"/>'
            '<w:r><w:commentReference w:id="0"/></w:r>'
        )
        qualifier = '<w:r><w:t> úteis</w:t></w:r>'
        return _comment(
            0,
            '<w:p><w:commentRangeStart w:id="0"/>'
            '<w:r><w:t>Pagamento</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>30 dias</w:t></w:r>'
            + (qualifier + end if extra else end + qualifier)
            + '</w:p>',
        )

    changed = compare(clause(False), clause(True))
    assert _kinds(changed) == {
        'Comentário ausente ou alterado',
        'Comentário recebido',
    }
    assert 'bloco 2' in changed['changes'][0]['detail']
