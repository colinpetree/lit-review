"""Gemini via the `google-genai` SDK."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import httpx2
from google import genai
from google.genai import errors, types

import credentials

from . import LLMError, dropped, limit_error, parse_billed, tokens_so_far

_BLOCKED_FINISH_REASONS = {
    types.FinishReason.SAFETY,
    types.FinishReason.RECITATION,
    types.FinishReason.BLOCKLIST,
    types.FinishReason.PROHIBITED_CONTENT,
    types.FinishReason.SPII,
}


def _client():
    key = credentials.get_key("gemini")
    if not key:
        raise LLMError(
            "No Gemini API key configured. Add one in Settings before running "
            "an AI-assisted review."
        )
    return genai.Client(api_key=key)


@contextmanager
def _errors_as_llm_errors():
    try:
        yield
    except errors.APIError as exc:
        message = exc.message or ""
        # Gemini reports a malformed key as a 400 INVALID_ARGUMENT, not a 401.
        if exc.code == 401 or (exc.code == 400 and "API key" in message):
            raise LLMError("Gemini rejected the API key - check it in Settings.") from exc
        if exc.code == 403:
            # A valid key can still be refused (unsupported region, no access to
            # this model), so show the provider's reason, not "bad key".
            raise LLMError(f"Gemini denied access: {message or 'permission denied'}") from exc
        if exc.code == 429:
            # Both a per-minute rate limit and an exhausted or missing quota.
            raise limit_error("Gemini", message, account="Google") from exc
        raise LLMError(f"Gemini API error: {message or exc.code}", retryable=bool(exc.code and exc.code >= 500)) from exc
    except httpx2.TransportError as exc:
        # google-genai sends through httpx2 (a fork of httpx under its own name since 3.x; its
        # errors are not httpx's) and passes its connection errors through unwrapped.
        raise LLMError("Failed to reach Gemini. Check your network connection.", retryable=True) from exc


def _generate(client, **kwargs):
    with _errors_as_llm_errors():
        return client.models.generate_content(**kwargs)


def _tokens(usage):
    if usage is None:
        return 0, 0
    # Thinking tokens are billed as output but reported separately.
    output_tokens = (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
    return usage.prompt_token_count or 0, output_tokens


def _stream(client, on_text, **kwargs):
    """The finished reply, in the parts of _generate's shape that complete_json reads, with on_text
    told of the text as it arrives."""
    text, finish_reason, usage, blocked = "", None, None, False
    with tokens_so_far(lambda: _tokens(usage)):
        # The request itself is only sent when the loop asks for the first chunk.
        with _errors_as_llm_errors():
            try:
                for chunk in client.models.generate_content_stream(**kwargs):
                    usage = chunk.usage_metadata or usage  # totals so far, not this chunk's own
                    if chunk.prompt_feedback and chunk.prompt_feedback.block_reason:
                        blocked = True
                    if not chunk.candidates:
                        continue
                    finish_reason = chunk.candidates[0].finish_reason or finish_reason
                    if chunk.text:
                        text += chunk.text
                        on_text(text)
            except errors.UnknownApiResponseError as exc:
                raise dropped("Gemini") from exc  # a chunk that stops halfway is not readable JSON
        if finish_reason is None and not blocked:
            raise dropped("Gemini")
    candidates = [] if blocked else [SimpleNamespace(finish_reason=finish_reason)]
    return SimpleNamespace(candidates=candidates, text=text, usage_metadata=usage)


def _parsed_json(response):
    """The JSON object in a response, raising LLMError for a blocked prompt, a
    refusal, a cut-off at the token limit, an empty reply or malformed JSON."""
    if not response.candidates:
        raise LLMError("Gemini declined to process this request.", declined=True)
    candidate = response.candidates[0]
    if candidate.finish_reason in _BLOCKED_FINISH_REASONS:
        raise LLMError("Gemini declined to process this request.", declined=True)
    if candidate.finish_reason == types.FinishReason.MAX_TOKENS:
        raise LLMError(
            "Gemini's response was cut off before finishing. Try again, or use a different AI model.", cut_off=True
        )
    text = response.text
    if not text:
        raise LLMError("Gemini returned no text content to parse.")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"Gemini returned unparseable JSON: {exc}") from exc


def complete_json(model, system, user, schema, max_tokens, on_text=None):
    client = _client()
    request = dict(
        model=model,
        contents=user,
        config=types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=max_tokens,
            response_mime_type="application/json",
            response_json_schema=schema,
        ),
    )
    response = _stream(client, on_text, **request) if on_text else _generate(client, **request)
    tokens = _tokens(response.usage_metadata)
    return parse_billed(_parsed_json, response, *tokens), *tokens
