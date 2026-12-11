"""Transporte assíncrono da Gemini Developer API, sem repetição automática."""

import asyncio
import re
from dataclasses import dataclass
from enum import StrEnum

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

_MODEL_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}')
_MODELS_URL = 'https://generativelanguage.googleapis.com/v1beta/models'
_BLOCKED_FINISH_REASONS = {
    'BLOCKLIST',
    'IMAGE_PROHIBITED_CONTENT',
    'IMAGE_SAFETY',
    'PROHIBITED_CONTENT',
    'RECITATION',
    'SAFETY',
    'SPII',
}


@dataclass(frozen=True, slots=True)
class GeminiUsage:
    input_tokens: int | None = None
    cached_tokens: int | None = None
    candidate_tokens: int | None = None
    thought_tokens: int | None = None
    total_tokens: int | None = None

    @property
    def output_tokens(self) -> int | None:
        if self.candidate_tokens is None and self.thought_tokens is None:
            return None
        return (self.candidate_tokens or 0) + (self.thought_tokens or 0)


@dataclass(frozen=True, slots=True)
class GeminiResponse:
    payload: str
    model_version: str | None
    usage: GeminiUsage

    @property
    def input_tokens(self) -> int | None:
        return self.usage.input_tokens

    @property
    def output_tokens(self) -> int | None:
        return self.usage.output_tokens


class GeminiFailure(StrEnum):
    TIMEOUT = 'prazo excedido'
    TRANSPORT = 'falha de conexão'
    HTTP = 'falha HTTP'
    INVALID_RESPONSE = 'resposta inválida'
    TRUNCATED = 'resposta truncada'
    BLOCKED = 'resposta bloqueada'


class GeminiError(RuntimeError):
    def __init__(
        self,
        failure: GeminiFailure,
        *,
        status_code: int | None = None,
        model_version: str | None = None,
        usage: GeminiUsage = GeminiUsage(),
    ) -> None:
        message = f'Falha no Gemini ({failure.value})'
        if status_code is not None:
            message += f' HTTP {status_code}'
        super().__init__(message)
        self.failure = failure
        self.status_code = status_code
        self.model_version = model_version
        self.usage = usage


class _APIModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, strict=True)


class _UsageMetadata(_APIModel):
    prompt_token_count: int | None = Field(default=None, ge=0)
    cached_content_token_count: int | None = Field(default=None, ge=0)
    candidates_token_count: int | None = Field(default=None, ge=0)
    thoughts_token_count: int | None = Field(default=None, ge=0)
    total_token_count: int | None = Field(default=None, ge=0)

    def accounting(self) -> GeminiUsage:
        return GeminiUsage(
            input_tokens=self.prompt_token_count,
            cached_tokens=self.cached_content_token_count,
            candidate_tokens=self.candidates_token_count,
            thought_tokens=self.thoughts_token_count,
            total_tokens=self.total_token_count,
        )


class _Part(_APIModel):
    text: str = ''
    thought: bool = False


class _Content(_APIModel):
    parts: list[_Part] = Field(default_factory=list)


class _Candidate(_APIModel):
    finish_reason: str | None = None
    content: _Content = Field(default_factory=_Content)


class _PromptFeedback(_APIModel):
    block_reason: str | None = None


class _GenerateContentResponse(_APIModel):
    candidates: list[_Candidate] = Field(default_factory=list)
    model_version: str | None = None
    prompt_feedback: _PromptFeedback = Field(default_factory=_PromptFeedback)
    usage_metadata: _UsageMetadata = Field(default_factory=_UsageMetadata)

    def result(self) -> GeminiResponse:
        usage = self.usage_metadata.accounting()
        failure = self._failure()
        if failure is not None:
            raise self._error(failure, usage)
        payload = ''.join(
            part.text
            for part in self.candidates[0].content.parts
            if not part.thought
        )
        if not payload.strip():
            raise self._error(GeminiFailure.INVALID_RESPONSE, usage)
        return GeminiResponse(payload, self.model_version, usage)

    def _failure(self) -> GeminiFailure | None:
        if self.prompt_feedback.block_reason not in {
            None,
            'BLOCK_REASON_UNSPECIFIED',
        }:
            return GeminiFailure.BLOCKED
        if len(self.candidates) != 1:
            return GeminiFailure.INVALID_RESPONSE
        reason = self.candidates[0].finish_reason
        if reason == 'MAX_TOKENS':
            return GeminiFailure.TRUNCATED
        if reason in _BLOCKED_FINISH_REASONS:
            return GeminiFailure.BLOCKED
        if reason != 'STOP':
            return GeminiFailure.INVALID_RESPONSE
        return None

    def _error(
        self, failure: GeminiFailure, usage: GeminiUsage
    ) -> GeminiError:
        return GeminiError(
            failure, model_version=self.model_version, usage=usage
        )


class GeminiAdapter:
    """Cada envio usa uma reserva e um transporte sem retries."""

    def __init__(self, client: httpx.AsyncClient, api_key: str) -> None:
        self._client = client
        self._api_key = api_key

    async def generate(  # noqa: PLR0913
        self,
        *,
        model: str,
        prompt: str,
        schema: dict,
        timeout_seconds: float,
        max_output_tokens: int,
        thinking_level: str | None = None,
    ) -> GeminiResponse:
        if not _MODEL_ID.fullmatch(model):
            raise ValueError('Identificador de modelo Gemini inválido.')
        generation_config = {
            'candidateCount': 1,
            'maxOutputTokens': max_output_tokens,
            'responseMimeType': 'application/json',
            'responseJsonSchema': schema,
        }
        if thinking_level is not None:
            generation_config['thinkingConfig'] = {
                'thinkingLevel': thinking_level,
            }
        try:
            async with asyncio.timeout(timeout_seconds):
                response = await self._client.post(
                    f'{_MODELS_URL}/{model}:generateContent',
                    headers={'x-goog-api-key': self._api_key},
                    json={
                        'contents': [
                            {'role': 'user', 'parts': [{'text': prompt}]}
                        ],
                        'generationConfig': generation_config,
                    },
                    timeout=timeout_seconds,
                    follow_redirects=False,
                )
        except TimeoutError, httpx.TimeoutException:
            raise GeminiError(GeminiFailure.TIMEOUT) from None
        except httpx.RequestError:
            raise GeminiError(GeminiFailure.TRANSPORT) from None

        if not response.is_success:
            raise GeminiError(
                GeminiFailure.HTTP, status_code=response.status_code
            )
        try:
            result = _GenerateContentResponse.model_validate_json(
                response.content
            )
        except ValidationError:
            raise GeminiError(GeminiFailure.INVALID_RESPONSE) from None
        return result.result()
