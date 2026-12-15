"""Materializa e dimensiona o piloto sintético sem acessar o Gemini."""

import argparse
import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import materialize_review_eval as materializer

from contract_analyzer_enterprise.documents.model import DocumentRole
from contract_analyzer_enterprise.documents.opc import PackageLimits
from contract_analyzer_enterprise.documents.service import validate_document
from contract_analyzer_enterprise.documents.word import map_document
from contract_analyzer_enterprise.reviews import focal
from contract_analyzer_enterprise.reviews.context import (
    annex_numbers,
    plan_scope,
)
from contract_analyzer_enterprise.reviews.hierarchy import build_graph
from contract_analyzer_enterprise.reviews.semantic import (
    FocalRule,
    ScopedDocument,
    SourceSnapshot,
    request_size,
)
from contract_analyzer_enterprise.reviews.workflow import WORKFLOW_VERSION
from contract_analyzer_enterprise.settings import Settings

BASE = Path(__file__).resolve().parents[1] / 'tests/fixtures/review_evaluation'
FOCAL = 'capacity_exception_mismatch'
FULL = 'document_delivery_exception_coherent'
HYDROGEN = 'gemini-4-hydrogen'
NEON = 'gemini-4-neon'
RATES = {
    HYDROGEN: (Decimal('1.5'), Decimal('7.5')),
    NEON: (Decimal(3), Decimal(15)),
}
FOCAL_CEILING = Decimal('0.30')
PILOT_CEILING = Decimal('1.20')
MODEL_PARAMETERS = focal._MODEL


def cost(model: str, input_tokens: int, output_tokens: int) -> Decimal:
    input_rate, output_rate = RATES[model]
    return (
        input_tokens * input_rate + output_tokens * output_rate
    ) / 1_000_000


def _materialize(root: Path, manifest: str, case_id: str) -> dict:
    fixture = json.loads((BASE / manifest).read_text(encoding='utf-8'))
    case = next(case for case in fixture['cases'] if case['id'] == case_id)
    materializer._write_case(root / case_id, case, case['input'], fixture)
    return case['expected']


def _load_documents(folder, inputs):
    selections = {
        row['document']: row['unit']
        for row in inputs['run'].get('selected', ())
    }
    aliases = {}
    documents = []
    for index, entry in enumerate(inputs['documents']):
        alias = entry['id']
        revision, package = validate_document(
            (folder / entry['path']).read_bytes(), PackageLimits()
        )
        document = map_document(package, revision)
        units = {
            label: document.units[number - 1].id
            for label, number in entry['unit_paragraphs'].items()
        }
        reference = str(uuid5(NAMESPACE_URL, alias))
        aliases[alias] = (reference, units)
        role = DocumentRole.ATTACHMENT if index else DocumentRole.PRIMARY
        selected = (units[selections[alias]],) if alias in selections else ()
        documents.append(ScopedDocument(reference, role, document, selected))

    numbers = annex_numbers(
        [
            next(
                (
                    u.proposed_view.text
                    for u in d.document.units
                    if u.proposed_view and u.proposed_view.text.strip()
                ),
                '',
            )
            for d in documents[1:]
        ],
        (),
    )
    return (
        documents[0],
        *(
            replace(d, annex_number=n)
            for d, n in zip(documents[1:], numbers, strict=True)
        ),
    ), aliases


def _frozen_rule(inputs: dict) -> tuple[FocalRule, SourceSnapshot]:
    (definition,) = inputs['rules']
    reference = str(uuid5(NAMESPACE_URL, definition['id']))
    (source,) = (
        source
        for source in inputs['sources']
        if source['id'] in definition['required_sources']
        and source['status'] == 'published'
    )
    frozen = SourceSnapshot(
        reference,
        source['text'],
        date.fromisoformat(source['valid_from']),
        date.fromisoformat(source['valid_until'])
        if source['valid_until']
        else None,
    )
    return FocalRule(
        reference, definition['instruction'], (reference,)
    ), frozen


def _verify_topology(mode: str, steps: list[dict], expected: dict) -> None:
    if mode == 'focal':
        if [step['id'] for step in steps] != ['direct']:
            raise ValueError('FOCAL precisa caber em uma etapa direta.')
        return
    topology = [
        {'id': step['id'], 'documents': step['documents']} for step in steps
    ]
    if topology != expected['stages']:
        raise ValueError('A divisão mudou em relação ao gabarito do piloto.')


async def _plan_case(folder: Path, expected: dict) -> dict:
    inputs = json.loads((folder / 'input.json').read_text(encoding='utf-8'))
    bounded_mode = inputs['run']['mode']
    limit = inputs['run'].get(
        'input_byte_limit',
        Settings.model_fields['review_input_byte_limit'].default,
    )
    documents, aliases = _load_documents(folder, inputs)
    scope = plan_scope(documents, bounded_mode)
    rule, frozen = _frozen_rule(inputs)
    if (
        not frozen.eligible(date.fromisoformat(inputs['as_of']))
        or scope.limitations
    ):
        raise ValueError(
            'Fixture contém fonte inelegível ou recorte incompleto.'
        )
    expected_units = {
        (aliases[row['document']][0], aliases[row['document']][1][row['unit']])
        for row in expected['evaluations'][0]['evidence']
    }
    alias_by_id = {ref: key for key, (ref, _units) in aliases.items()}
    steps = []

    async def trace(stage, stage_rule, subset):
        included = {
            (doc.reference, unit) for doc in subset for unit in doc.unit_ids
        }
        size = request_size(stage_rule, subset, (frozen,))
        if size > limit:
            raise ValueError('Uma etapa excede o limite do piloto.')
        steps.append({
            'id': stage,
            'documents': [alias_by_id[doc.reference] for doc in subset],
            'input_bytes': size,
        })
        return {
            'coverage': 'insufficient_evidence',
            'evidence': [
                {'document_reference': doc, 'anchor': {'unit_id': unit}}
                for doc, unit in sorted(expected_units & included)
            ],
        }

    graph = build_graph(
        rule,
        (frozen,),
        documents,
        scope,
        trace,
        input_limit=limit,
        block_limit=2,
        checkpointer=None,
    )
    result = (await graph.ainvoke({}))['result']
    _verify_topology(bounded_mode, steps, expected)
    return {
        'case': folder.name,
        'mode': bounded_mode,
        'as_of': inputs['as_of'],
        'route': result['route'],
        'input_byte_limit': limit,
        'stages': steps,
        'max_calls_per_model': len(steps),
        'sha256': {
            item.name: hashlib.sha256(item.read_bytes()).hexdigest()
            for item in sorted(folder.iterdir())
        },
    }


async def prepare(root: Path) -> dict:
    root.mkdir(parents=True)
    cases = []
    for manifest, case in (('cases.json', FOCAL), ('pilot_full.json', FULL)):
        expected = _materialize(root, manifest, case)
        cases.append(await _plan_case(root / case, expected))
    reservations = {}
    for case in cases:
        maximum = sum(
            cost(
                model,
                case['input_byte_limit'] + 512,
                MODEL_PARAMETERS['max_output_tokens'],
            )
            * case['max_calls_per_model']
            for model in RATES
        )
        reservations[case['case']] = maximum
    total = sum(reservations.values(), Decimal(0))
    if reservations[FOCAL] > FOCAL_CEILING or total > PILOT_CEILING:
        raise ValueError(
            'A estimativa excede o teto antes de qualquer chamada paga.'
        )
    return {
        'models': list(RATES),
        'workflow_version': WORKFLOW_VERSION,
        'prompt_version': MODEL_PARAMETERS['prompt_version'],
        'timeout_seconds': MODEL_PARAMETERS['timeout_seconds'],
        'output_tokens': MODEL_PARAMETERS['max_output_tokens'],
        'thinking_level': MODEL_PARAMETERS['thinking_level'],
        'input_reserve_margin': 512,
        'automatic_retries': 0,
        'cases': cases,
        'estimated_reservations_usd': {
            case: str(value) for case, value in reservations.items()
        },
        'estimated_total_usd': str(total),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    plan = asyncio.run(prepare(args.output))
    encoded = json.dumps(plan, ensure_ascii=False, indent=2) + '\n'
    (args.output / 'plan.json').write_text(encoded, encoding='utf-8')
    print(encoded)


if __name__ == '__main__':
    main()
