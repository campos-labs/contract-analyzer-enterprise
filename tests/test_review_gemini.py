import asyncio
import json

import httpx
import pytest

from contract_analyzer_enterprise.reviews.gemini import (
    GeminiAdapter,
    GeminiError,
    GeminiFailure,
)

_API_KEY = 'synthetic-model-key'
_PROMPT = 'Texto sintético reservado ao teste'
_SCHEMA = {'type': 'object', 'properties': {'review': {'type': 'string'}}}
_MODEL = 'gemini-4-hydrogen'
_TIMEOUT_SECONDS = 1.0


def _generate(handler, *, timeout_seconds=_TIMEOUT_SECONDS):
    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as client:
            return await GeminiAdapter(client, _API_KEY).generate(
                model=_MODEL,
                prompt=_PROMPT,
                schema=_SCHEMA,
                timeout_seconds=timeout_seconds,
                max_output_tokens=800,
                thinking_level='MEDIUM',
            )

    return asyncio.run(exercise())


def test_gemini_sends_one_schema_request_and_accounts_for_thinking():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                'modelVersion': 'gemini-4-hydrogen-2026-11-12',
                'usageMetadata': {
                    'promptTokenCount': 50,
                    'cachedContentTokenCount': 30,
                    'candidatesTokenCount': 20,
                    'thoughtsTokenCount': 100,
                    'totalTokenCount': 170,
                },
                'candidates': [
                    {
                        'finishReason': 'STOP',
                        'content': {
                            'parts': [
                                {'text': 'internal', 'thought': True},
                                {'text': '{"review":'},
                                {'text': '"supported"}'},
                            ],
                        },
                    },
                ],
            },
        )

    result = _generate(handler)

    [request] = requests
    assert request.method == 'POST'
    assert request.url == (
        'https://generativelanguage.googleapis.com/v1beta/models/'
        'gemini-4-hydrogen:generateContent'
    )
    assert request.headers['x-goog-api-key'] == _API_KEY
    assert json.loads(request.content) == {
        'contents': [{'role': 'user', 'parts': [{'text': _PROMPT}]}],
        'generationConfig': {
            'candidateCount': 1,
            'maxOutputTokens': 800,
            'responseMimeType': 'application/json',
            'responseJsonSchema': _SCHEMA,
            'thinkingConfig': {'thinkingLevel': 'MEDIUM'},
        },
    }
    assert result.payload == '{"review":"supported"}'
    assert result.model_version == 'gemini-4-hydrogen-2026-11-12'
    assert (
        result.input_tokens,
        result.output_tokens,
        result.usage.cached_tokens,
        result.usage.total_tokens,
    ) == (50, 120, 30, 170)


@pytest.mark.parametrize('status_code', [302, 429, 503])
def test_gemini_does_not_redirect_or_retry_and_masks_error_body(status_code):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            status_code,
            text=f'{_API_KEY} {_PROMPT}',
            headers={'Location': 'https://redirect.invalid'},
        )

    with pytest.raises(GeminiError) as raised:
        _generate(handler)

    assert raised.value.failure == GeminiFailure.HTTP
    assert raised.value.status_code == status_code
    assert _API_KEY not in str(raised.value)
    assert _PROMPT not in str(raised.value)
    assert len(requests) == 1


@pytest.mark.parametrize(
    ('body', 'failure'),
    [
        (
            {'candidates': [{'finishReason': 'MAX_TOKENS'}]},
            GeminiFailure.TRUNCATED,
        ),
        (
            {'candidates': [{'finishReason': 'SAFETY'}]},
            GeminiFailure.BLOCKED,
        ),
        (
            {'promptFeedback': {'blockReason': 'SAFETY'}},
            GeminiFailure.BLOCKED,
        ),
        (
            {'candidates': [{'finishReason': 'STOP'}]},
            GeminiFailure.INVALID_RESPONSE,
        ),
        ({}, GeminiFailure.INVALID_RESPONSE),
    ],
)
def test_gemini_distinguishes_nonanswers_and_carries_reported_usage(
    body, failure
):
    def handler(_request):
        return httpx.Response(
            200,
            json={
                **body,
                'modelVersion': _MODEL,
                'usageMetadata': {
                    'promptTokenCount': 50,
                    'thoughtsTokenCount': 90,
                },
            },
        )

    with pytest.raises(GeminiError) as raised:
        _generate(handler)

    assert raised.value.failure == failure
    assert raised.value.model_version == _MODEL
    assert (
        raised.value.usage.input_tokens,
        raised.value.usage.output_tokens,
    ) == (50, 90)


def test_gemini_rejects_invalid_response_metadata_without_showing_payload():
    def handler(_request):
        return httpx.Response(
            200, json={'usageMetadata': {'promptTokenCount': _PROMPT}}
        )

    with pytest.raises(GeminiError) as raised:
        _generate(handler)

    assert raised.value.failure == GeminiFailure.INVALID_RESPONSE
    assert _PROMPT not in str(raised.value)
    assert raised.value.__suppress_context__


def test_gemini_absolute_timeout_cancels_request():
    cancelled = False

    async def handler(_request):
        nonlocal cancelled
        try:
            await asyncio.Future()
        finally:
            cancelled = True

    with pytest.raises(GeminiError) as raised:
        _generate(handler, timeout_seconds=0.05)

    assert cancelled
    assert raised.value.failure == GeminiFailure.TIMEOUT


def test_gemini_masks_transport_errors():
    def handler(request):
        raise httpx.ConnectError(f'{_API_KEY} {_PROMPT}', request=request)

    with pytest.raises(GeminiError) as raised:
        _generate(handler)

    assert raised.value.failure == GeminiFailure.TRANSPORT
    assert _API_KEY not in str(raised.value)
    assert _PROMPT not in str(raised.value)
    assert raised.value.__suppress_context__
