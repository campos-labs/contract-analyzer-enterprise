import asyncio
import json
from dataclasses import replace
from datetime import date
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from docx_helpers import rewrite_body

from contract_analyzer_enterprise.documents.anchors import validate_anchor
from contract_analyzer_enterprise.documents.model import DocumentRole
from contract_analyzer_enterprise.documents.opc import PackageLimits
from contract_analyzer_enterprise.documents.service import validate_document
from contract_analyzer_enterprise.documents.word import map_document
from contract_analyzer_enterprise.reviews.semantic import (
    Coverage,
    FocalRule,
    ScopedDocument,
    SourceSnapshot,
    evaluate_focal,
)

PAYMENT = (
    'Para o Serviço A, o pagamento vence em 45 dias. '
    'Consulte também o Anexo I §2.'
)
EXCEPTION = 'Excepcionalmente, o Serviço {} poderá ser pago em até 45 dias.'
POLICY = 'O pagamento vence em 30 dias, salvo exceção contratual aplicável.'
TODAY = date(2026, 12, 8)
RULE = FocalRule(
    'payment-v1', 'Verifique o prazo para o Serviço A.', ('policy-v1',)
)
SOURCE = SourceSnapshot('policy-v1', POLICY, date(2026, 1, 1))


def _document(tmp_path, role, *paragraphs):
    path = tmp_path / f'{role}.docx'
    body = ''.join(
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' for text in paragraphs
    )
    rewrite_body(path, body)
    revision, package = validate_document(path.read_bytes(), PackageLimits())
    document = map_document(package, revision)
    return ScopedDocument(role.value, role, document, (document.units[0].id,))


def make_scope(tmp_path, service='B', payment=PAYMENT):
    return (
        _document(
            tmp_path, DocumentRole.PRIMARY, payment, 'Tema fora do recorte.'
        ),
        _document(
            tmp_path, DocumentRole.ATTACHMENT, EXCEPTION.format(service)
        ),
    )


def _response(documents, service='B'):
    principal, annex = documents
    return {
        'outcome': 'finding' if service == 'B' else 'compliant',
        'reason': f'A exceção se aplica ao Serviço {service}.',
        'citations': [
            {
                'document': principal.reference,
                'unit': principal.unit_ids[0],
                'text': PAYMENT,
            },
            {
                'document': annex.reference,
                'unit': annex.unit_ids[0],
                'text': EXCEPTION.format(service),
            },
        ],
        'sources': [{'source': SOURCE.reference, 'text': POLICY}],
        'replacement': {
            'target': {
                'document': principal.reference,
                'unit': principal.unit_ids[0],
                'text': '45 dias',
            },
            'after': '30 dias',
        }
        if service == 'B'
        else None,
    }


def _evaluate(documents, interpret, sources=(SOURCE,)):
    return asyncio.run(
        evaluate_focal(
            RULE, documents, sources, as_of=TODAY, interpret=interpret
        )
    )


@pytest.mark.parametrize(
    ('service', 'status'), [('A', Coverage.COMPLIANT), ('B', Coverage.FINDING)]
)
def test_focal_reconciles_both_documents_and_only_proposes_for_finding(
    tmp_path, service, status
):
    documents = make_scope(tmp_path, service)
    interpret = AsyncMock(
        return_value=json.dumps(_response(documents, service))
    )
    result = _evaluate(documents, interpret)
    interpret.assert_awaited_once()
    prompt, schema = interpret.await_args.args
    assert 'Tema fora do recorte' not in prompt
    assert schema['type'] == 'object'
    assert result.coverage == status
    principal, annex = result.evidence
    assert principal.anchor.text == PAYMENT
    assert annex.anchor.text == EXCEPTION.format(service)
    assert result.sources[0].text == POLICY
    if status == Coverage.COMPLIANT:
        assert result.proposal is None
        return
    assert result.proposal.operation == 'replace'
    assert result.proposal.anchor.text == '45 dias'
    assert result.proposal.after == '30 dias'
    assert (result.proposal.anchor.start, result.proposal.anchor.end) == (
        39,
        46,
    )
    assert validate_anchor(documents[0].document, result.proposal.anchor)
    assert len(bytes.fromhex(result.proposal.sha256)) == sha256().digest_size


@pytest.mark.parametrize(
    'sources', [(), (replace(SOURCE, withdrawn_on=TODAY),)]
)
def test_ineligible_source_uses_no_provider(tmp_path, sources):
    interpret = AsyncMock()
    result = _evaluate(make_scope(tmp_path), interpret, sources)
    assert result.coverage == Coverage.INSUFFICIENT_EVIDENCE
    interpret.assert_not_awaited()


def test_rejects_citation_from_unit_outside_focalmake_scope(tmp_path):
    documents = make_scope(tmp_path)
    payload = _response(documents)
    excluded = documents[0].document.units[1]
    payload['citations'][0]['unit'] = excluded.id
    payload['citations'][0]['text'] = 'Tema fora do recorte.'
    result = _evaluate(documents, AsyncMock(return_value=json.dumps(payload)))
    assert result.coverage == Coverage.INVALID_RESPONSE
    assert not result.evidence
    assert result.proposal is None


def test_rejects_conclusion_missing_annex_citation(tmp_path):
    documents = make_scope(tmp_path)
    payload = _response(documents)
    payload['citations'].pop()
    result = _evaluate(documents, AsyncMock(return_value=json.dumps(payload)))
    assert result.coverage == Coverage.INVALID_RESPONSE
    assert result.proposal is None


def test_ambiguous_edit_keeps_anchored_finding(tmp_path):
    documents = make_scope(
        tmp_path, payment=f'{PAYMENT} O prazo de 45 dias é fixo.'
    )
    result = _evaluate(
        documents, AsyncMock(return_value=json.dumps(_response(documents)))
    )
    assert result.coverage == Coverage.FINDING
    assert len(result.evidence) == len(documents)
    assert result.proposal is None
    assert result.proposal_limitation
