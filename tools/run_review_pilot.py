"""Executa o piloto congelado em um PostgreSQL local e descartável."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from secrets import token_bytes, token_urlsafe
from time import monotonic, sleep
from urllib.parse import urlparse
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from plan_review_pilot import (
    BASE,
    FOCAL,
    FOCAL_CEILING,
    HYDROGEN,
    NEON,
    PILOT_CEILING,
    cost,
    prepare,
)

from contract_analyzer_enterprise import identity
from contract_analyzer_enterprise.app import app
from contract_analyzer_enterprise.migrate import migrate
from contract_analyzer_enterprise.settings import Settings


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def _line(stream, value: dict) -> None:
    stream.write(json.dumps(value, ensure_ascii=False) + '\n')
    stream.flush()
    os.fsync(stream.fileno())


class PilotLedger:
    """Debita o máximo estimado da revisão antes de enfileirar o job."""

    def __init__(self, ceiling: Decimal, stream) -> None:
        self.ceiling = min(ceiling, PILOT_CEILING)
        self.stream = stream
        self.spent = Decimal(0)
        self.focal = Decimal(0)
        self.started = set()

    def reserve(self, case: dict, model: str, plan: dict) -> Decimal:
        key = case['case'], model
        amount = (
            cost(
                model,
                case['input_byte_limit'] + plan['input_reserve_margin'],
                plan['output_tokens'],
            )
            * case['max_calls_per_model']
        )
        focal = self.focal + (amount if case['case'] == FOCAL else Decimal(0))
        if (
            key in self.started
            or self.spent + amount > self.ceiling
            or focal > FOCAL_CEILING
        ):
            raise ValueError('Repetição ou teto de custo do piloto atingido.')
        _line(
            self.stream,
            {'case': key[0], 'model': model, 'reserved_usd': str(amount)},
        )
        self.started.add(key)
        self.spent += amount
        self.focal = focal
        return amount


def _request(client, method: str, path: str, **kwargs):
    response = client.request(method, '/api/v1' + path, **kwargs)
    response.raise_for_status()
    return response.json() if response.content else None


def _login(client, username: str, password: str) -> dict:
    session = _request(
        client,
        'POST',
        '/auth/login',
        headers={'X-Login-Intent': 'login'},
        json={'username': username, 'password': password},
    )
    return {'X-CSRF-Token': session['csrf_token']}


def _wait(client, url: str, seconds: int) -> dict:
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        status = _request(client, 'GET', url)
        if status['status'] not in {'queued', 'running'}:
            return status
        sleep(0.35)
    raise TimeoutError('A execução não terminou dentro da janela do piloto.')


@dataclass(frozen=True, slots=True)
class PilotCase:
    path: str
    body: dict
    aliases: dict
    inputs: dict


def _publish_rule(client, path, actors, inputs):
    author, publisher, password = actors
    (rule,) = inputs['rules']
    (source,) = [
        item
        for item in inputs['sources']
        if item['id'] in rule['required_sources']
    ]
    headers = _login(client, author, password)
    policy = _request(
        client,
        'POST',
        path + '/policies',
        headers=headers,
        json={
            'title': rule['id'],
            'rule_key': rule['id'].lower(),
            'instruction': rule['instruction'],
            'source_text': source['text'],
            'valid_from': source['valid_from'],
            'valid_until': source['valid_until'],
        },
    )
    _request(
        client,
        'POST',
        f'/policy-publication/{policy["id"]}/publish',
        headers=_login(client, publisher, password),
    )
    return policy['id']


def _stage_case(client, folder, actors) -> PilotCase:
    author, _, password = actors
    inputs = _json(folder / 'input.json')
    workspace = _request(
        client,
        'POST',
        '/workspaces',
        headers=_login(client, author, password),
        json={'name': inputs['case_id']},
    )
    path = f'/workspaces/{workspace["id"]}'
    policy = _publish_rule(client, path, actors, inputs)
    headers = _login(client, author, password)
    files = [
        (
            'anexos' if index else 'principal',
            (row['path'], (folder / row['path']).read_bytes()),
        )
        for index, row in enumerate(inputs['documents'])
    ]
    upload = _request(
        client,
        'POST',
        path + '/documents',
        headers={**headers, 'Idempotency-Key': str(uuid4())},
        data={'expected_version': '0'},
        files=files,
    )
    inspection = _wait(
        client, path + '/inspections/' + upload['command_id'], 60
    )
    if inspection['status'] != 'complete':
        raise RuntimeError('A inspeção do piloto falhou antes da revisão.')
    aliases, selection = _units(inputs, inspection)
    mode = inputs['run']['mode']
    body = {
        'mode': mode,
        'inspection_id': upload['command_id'],
        'authorized_for_gemini': True,
    }
    if mode == 'focal':
        body.update(policy_id=policy, units=selection)
    return PilotCase(path, body, aliases, inputs)


def _units(inputs, inspection):
    wanted = {
        row['document']: row['unit']
        for row in inputs['run'].get('selected', ())
    }
    aliases = {}
    selection = []
    for index, entry in enumerate(inputs['documents']):
        alias = entry['id']
        units = inspection['report']['documents'][index]['document']['units']
        unit_ids = {
            key: units[value - 1]['id']
            for key, value in entry['unit_paragraphs'].items()
        }
        aliases[alias] = (inspection['documents'][index]['id'], unit_ids)
        selection.append(unit_ids[wanted[alias]] if alias in wanted else None)
    return aliases, selection


def _compare(case: PilotCase, run: dict) -> dict:
    manifest = (
        'cases.json' if case.inputs['case_id'] == FOCAL else 'pilot_full.json'
    )
    definition = next(
        row
        for row in _json(BASE / manifest)['cases']
        if row['id'] == case.inputs['case_id']
    )
    (expected,) = definition['expected']['evaluations']
    results = (run.get('result') or {}).get('rule_results') or []
    actual = results[0] if results else {}
    evidence = actual.get('evidence', [])
    missing = []
    for quote in expected.get('evidence', ()):
        document, units = case.aliases[quote['document']]
        if not any(
            row['document_reference'] == document
            and row['anchor']['unit_id'] == units[quote['unit']]
            and quote['quote'] in row['anchor']['text']
            for row in evidence
        ):
            missing.append(quote)
    current_sources = {
        row['id']: sha256(row['text'].encode()).hexdigest()
        for row in case.inputs['sources']
        if row['status'] == 'published'
    }
    missing_sources = [
        row
        for row in expected.get('source_versions', ())
        if not any(
            citation['sha256'] == current_sources.get(row['id'])
            for citation in actual.get('sources', ())
        )
    ]
    return {
        'expected': expected,
        'actual': actual,
        'missing_anchors': missing,
        'missing_sources': missing_sources,
        'edit_matches': _edit_matches(
            case, expected.get('required_edit'), actual.get('proposal')
        ),
    }


def _edit_matches(
    case: PilotCase, target: dict | None, proposal: dict | None
) -> bool:
    if target is None or proposal is None:
        return target is None and proposal is None
    document, units = case.aliases[target['document']]
    anchor = proposal['anchor']
    return (
        proposal['operation'] == target['operation']
        and proposal['document_reference'] == document
        and anchor['unit_id'] == units[target['unit']]
        and anchor['text'].count(target['before']) == 1
        and proposal['after']
        == anchor['text'].replace(target['before'], target['after'], 1)
    )


def _review(client, settings, config, staged, model) -> dict:
    app.state.settings = settings.model_copy(
        update={
            'gemini_model': model,
            'review_input_byte_limit': config['input_byte_limit'],
            'review_max_calls': config['max_calls_per_model'],
        }
    )
    # Reuse a sessão do revisor após a publicação. O token é próprio do cookie.
    session = _request(client, 'GET', '/auth/session')
    started = monotonic()
    run = _request(
        client,
        'POST',
        staged.path + '/reviews',
        json=staged.body,
        headers={
            'X-CSRF-Token': session['csrf_token'],
            'Idempotency-Key': str(uuid4()),
        },
    )
    result = _wait(client, staged.path + '/reviews/' + run['id'], 210)
    details = _compare(staged, result)
    calls = result['calls']
    available = [
        call
        for call in calls
        if call['input_tokens'] is not None
        and call['output_tokens'] is not None
    ]
    recorded = sum(
        (
            cost(model, call['input_tokens'], call['output_tokens'])
            for call in available
        ),
        Decimal(0),
    )
    return {
        'case': config['case'],
        'requested_model': model,
        'workspace_path': staged.path,
        'run_id': run['id'],
        'status': result['status'],
        'model_configuration': result['model'],
        'seconds': round(monotonic() - started, 3),
        'calls': calls,
        'recorded_usd': str(recorded),
        'usage_unknown': len(calls) - len(available),
        **details,
    }


def _database_setup(url: str):
    parsed = urlparse(url)
    if parsed.hostname not in {
        '127.0.0.1',
        'localhost',
    } or not parsed.path.startswith('/cae19_pilot_'):
        raise ValueError(
            'Use um banco descartável local com prefixo cae19_pilot_.'
        )
    if not any(
        os.getenv(name)
        for name in ('APP_GEMINI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY')
    ):
        raise ValueError('Configure a credencial Gemini para esta rodada.')
    with psycopg.connect(url) as db:
        if db.execute("SELECT to_regnamespace('cae_domain')").fetchone()[0]:
            raise ValueError('A rodada precisa de um banco novo.')
    return 'piloto-revisor', 'piloto-publicador', token_urlsafe(24)


def _worker_env() -> dict:
    key = next(
        os.environ[name]
        for name in ('APP_GEMINI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY')
        if os.getenv(name)
    )
    return {
        **os.environ,
        'APP_GEMINI_API_KEY': key,
        'APP_WORKER_CONCURRENCY': '1',
    }


def run(root: Path, ceiling: Decimal) -> None:
    url = os.environ['CAE19_PILOT_DATABASE_URL']
    actors = _database_setup(url)
    plan = asyncio.run(prepare(root))
    (root / 'plan.json').write_text(
        json.dumps(plan, indent=2), encoding='utf-8'
    )
    if (
        not ceiling.is_finite()
        or Decimal(plan['estimated_total_usd']) > ceiling
    ):
        raise ValueError('A rodada excede o valor aprovado.')
    os.environ.update(
        APP_DATABASE_URL=url,
        APP_STORAGE_ROOT=str(root.resolve() / 'storage'),
        APP_REVIEW_PUBLISHER_USERNAME=actors[1],
        APP_SESSION_COOKIE_SECURE='false',
        APP_INSPECTION_MAX_ATTEMPTS='1',
    )
    settings = Settings()
    asyncio.run(migrate(url, settings), loop_factory=asyncio.SelectorEventLoop)
    with psycopg.connect(url) as db:
        for name in actors[:2]:
            db.execute(
                'INSERT INTO cae_domain.users(id, username, password_digest) '
                'VALUES (%s, %s, %s)',
                (
                    uuid4(),
                    name,
                    identity._password_digest(
                        actors[2].encode(), token_bytes(16)
                    ),
                ),
            )
    with ExitStack() as stack:
        client = stack.enter_context(
            TestClient(
                app,
                backend_options={'loop_factory': asyncio.SelectorEventLoop},
            )
        )
        report = stack.enter_context(
            (root / 'results.jsonl').open('x', encoding='utf-8')
        )
        meter = PilotLedger(
            ceiling,
            stack.enter_context(
                (root / 'ledger.jsonl').open('x', encoding='utf-8')
            ),
        )
        log = stack.enter_context((root / 'worker.log').open('xb'))
        worker = stack.enter_context(
            subprocess.Popen(
                [
                    sys.executable,
                    '-B',
                    '-m',
                    'contract_analyzer_enterprise.worker',
                ],
                env=_worker_env(),
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        )
        stack.callback(worker.terminate)
        cases = [
            (config, _stage_case(client, root / config['case'], actors))
            for config in plan['cases']
        ]
        for config, staged in cases:
            ordered = (
                (HYDROGEN, NEON)
                if config['case'] == FOCAL
                else (NEON, HYDROGEN)
            )
            for model in ordered:
                reserve = meter.reserve(config, model, plan)
                result = _review(client, settings, config, staged, model)
                _line(report, result)
                print(
                    config['case'],
                    model,
                    result['actual'].get('coverage'),
                    flush=True,
                )
                if Decimal(result['recorded_usd']) > reserve:
                    raise ValueError(
                        'Consumo informado excedeu a reserva do piloto.'
                    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--approved-usd', type=Decimal, required=True)
    args = parser.parse_args()
    run(args.output, args.approved_usd)


if __name__ == '__main__':
    main()
