"""Aceites parciais por operação, sem inferência de autoria no Word."""

import pytest
import test_comparison as sample

from contract_analyzer_enterprise.documents.comparison import compare


def _text(text):
    return f'<w:r><w:t>{text}</w:t></w:r>'


def _change(uid, before, after):
    delete = (
        f'<w:del w:id="{uid}"><w:r><w:delText>{before}</w:delText>'
        '</w:r></w:del>'
    )
    insert = f'<w:ins w:id="{uid + 1}">{_text(after)}</w:ins>'
    return delete, insert


_DEL_A, _INS_A = _change(1, '45', '30')
_DEL_B, _INS_B = _change(3, '10', '15')
_A = _DEL_A + _INS_A
_B = _DEL_B + _INS_B
_SINGLE = _change(5, 'foi', 'pendente')[1]
_PARTIAL = 'Possível aceite parcial'


def _clause(payment, penalty, extra=''):
    return (
        '<w:p>'
        + _text('Pagamento em ')
        + payment
        + _text(' dias. Multa de ')
        + penalty
        + _text('%.')
        + extra
        + '</w:p>'
    )


@pytest.mark.parametrize(
    ('payment', 'penalty', 'other'),
    [
        (_DEL_A + _text('30'), _INS_B, ''),
        (_DEL_A + _text('30'), _DEL_B + _text('15'), ''),
        (_text('30'), _INS_B, ''),
        (_INS_A, _B, ''),
        (_A, _DEL_B + _text('15'), _SINGLE),
        (_A, _INS_B, ''.join(_change(5, 'SP', 'RJ'))),
    ],
)
def test_partially_resolved_pairs(payment, penalty, other):
    result = compare(
        sample._doc(_clause(_A, _B)),
        sample._doc(_clause(payment, penalty, other)),
    )
    assert _PARTIAL in sample._kinds(result)
    assert any(_PARTIAL in risk for risk in result['limitations'])


def test_two_partial_pairs_in_rewritten_group():
    result = compare(
        sample._doc(_clause(_A, _B), sample._p('Remessa de 20 itens')),
        sample._doc(
            _clause(_DEL_A + _text('30'), _INS_B, _text(' Confirmar.')),
            sample._p('Remessa de 25 itens'),
        ),
    )
    assert 'Mudança composta' in sample._kinds(result)
    assert any(_PARTIAL in risk for risk in result['limitations'])


def test_independent_revisions_and_variable_widths():
    deletion, insertion = _change(7, 'quarenta e cinco', '30')
    original = sample._doc(_clause(deletion + insertion, _B, _SINGLE))
    resolved = sample._doc(_clause(_text('30'), _B, _SINGLE))
    assert _PARTIAL not in sample._kinds(compare(original, resolved))
    partial = sample._doc(_clause(_text('30'), _INS_B, _SINGLE))
    assert _PARTIAL in sample._kinds(compare(original, partial))


def test_separate_deletion_and_insertion_do_not_form_pair():
    original = sample._doc(_clause(_DEL_A, _INS_B))
    result = compare(original, sample._doc(_clause('', _INS_B)))
    assert _PARTIAL not in sample._kinds(result)
