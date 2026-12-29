"""Claude via the `anthropic` SDK."""

import json
from contextlib import contextmanager

import anthropic
import httpx2

import credentials

from . import LLMError, dropped, error_reason, limit_error, parse_billed, tokens_so_far

# An error sent in the middle of a stream comes with the stream's own status (200), so its type is
# what says whether asking again could work.
_PASSING_ERRORS = {"overloaded_error", "api_error", "timeout_error"}


def _client():
    key = credentials.get_key("anthropic")
    if not key:
        raise LLMError(
            "No Anthropic API key configured. Add one in Settings before running "
            "an AI-assisted review."
        )
    return anthropic.Anthropic(api_key=key)


@contextmanager
def _errors_as_llm_errors():
    try:
        yield
    except anthropic.AuthenticationError as exc:
        raise LLMError("Anthropic rejected the API key - check it in Settings.") from exc
    except anthropic.RateLimitError as exc:
        raise limit_error("Anthropic", error_reason(exc)) from exc
    except anthropic.APIStatusError as exc:
        if exc.type == "rate_limit_error":
            raise limit_error("Anthropic", error_reason(exc)) from exc
        raise LLMError(
            f"Anthropic API error: {exc.api_message or exc.message}",
            retryable=exc.status_code >= 500 or exc.type in _PASSING_ERRORS,
        ) from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError("Failed to reach Anthropic. Check your network connection.", retryable=True) from exc
    except httpx2.TransportError as exc:
        # A connection lost while a stream is being read comes through the SDK unwrapped.
        raise dropped("Anthropic") from exc


def _call(client, **kwargs):
    with _errors_as_llm_errors():
        return client.messages.create(**kwargs)


def _stream(client, on_text, **kwargs):
    """The same finished message _call returns, with on_text told of the text as it arrives."""
    message = None

    def tokens():
        return (message.usage.input_tokens, message.usage.output_tokens) if message else (0, 0)

    with tokens_so_far(tokens):
        with _errors_as_llm_errors(), client.messages.stream(**kwargs) as stream:
            for event in stream:
                if event.type == "message_start":
                    message = stream.current_message_snapshot
                elif event.type == "text":
                    on_text(event.snapshot)
            if message is not None:
                message = stream.current_message_snapshot
        if message is None or message.stop_reason is None:
            raise dropped("Anthropic")
    return message


def _parsed_json(response):
    """Pull the structured-output JSON out of a response, raising LLMError
    (instead of an unhandled StopIteration/JSONDecodeError) for every way a
    response can fail to be the clean text block output_config.format
    promises - a refusal, a mid-response cutoff at max_tokens, output that never
    matched the schema, or otherwise malformed JSON."""
    if response.stop_reason == "refusal":
        raise LLMError("Anthropic declined to process this request.", declined=True)
    if response.stop_reason == "max_tokens":
        raise LLMError(
            "Anthropic's response was cut off before finishing. Try again, or use a different AI model.", cut_off=True
        )
    if response.stop_reason == "schema_enforcement_failed":
        # Claude 5.6 models report this as a normal reply holding unusable text.
        raise LLMError("Anthropic returned an answer in the wrong format. Please try again.")

    text_block = next((b for b in response.content if b.type == "text"), None)
    if text_block is None:
        raise LLMError("Anthropic returned no text content to parse.")

    try:
        return json.loads(text_block.text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"Anthropic returned unparseable JSON: {exc}") from exc


def complete_json(model, system, user, schema, max_tokens, on_text=None):
    client = _client()
    request = dict(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"format": {"type": "json_schema", "schema": schema}},
    )
    response = _stream(client, on_text, **request) if on_text else _call(client, **request)
    tokens = response.usage.input_tokens, response.usage.output_tokens
    return parse_billed(_parsed_json, response, *tokens), *tokens
