"""Providers that speak the OpenAI Chat Completions API (the `openai` SDK).
`base_url` and `strict_schema_models` let another compatible host reuse it."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import httpx2
import openai

import credentials

from . import LLMError, dropped, error_reason, limit_error, parse_billed


class OpenAICompatProvider:
    """`label` names the provider in messages shown to the user. `credential`
    is the name its API key is stored under. `strict_schema_models`, when not
    None, lists the models that accept a strict JSON-schema response format;
    any other model gets plain JSON mode, with the schema spelled out in the
    system prompt and the shape checked by the caller instead."""

    def __init__(self, label, credential, base_url=None, strict_schema_models=None):
        self.label = label
        self.credential = credential
        self.base_url = base_url
        self.strict_schema_models = strict_schema_models

    def _client(self):
        key = credentials.get_key(self.credential)
        if not key:
            raise LLMError(
                f"No {self.label} API key configured. Add one in Settings before "
                "running an AI-assisted review."
            )
        return openai.OpenAI(api_key=key, base_url=self.base_url)

    @contextmanager
    def _errors_as_llm_errors(self):
        try:
            yield
        except openai.AuthenticationError as exc:
            raise LLMError(f"{self.label} rejected the API key - check it in Settings.") from exc
        except openai.PermissionDeniedError as exc:
            # A valid key can still be refused (unsupported region, no access to
            # this model), so show the provider's reason, not "bad key".
            raise LLMError(f"{self.label} denied access: {exc.message}") from exc
        except openai.RateLimitError as exc:
            # A 429 is also how an account with no credit is reported, and
            # waiting won't fix that.
            if exc.code == "insufficient_quota" or "current quota" in exc.message.lower():
                raise LLMError(
                    f"Your {self.label} account is out of credit or over its quota. "
                    "Check your plan and billing with the provider."
                ) from exc
            raise limit_error(self.label, error_reason(exc)) from exc
        except openai.APIStatusError as exc:
            if exc.code == "invalid_prompt":
                # How a prompt flagged by the safety checks comes back, instead of a refusal.
                raise LLMError(f"{self.label} declined to process this request.", declined=True) from exc
            raise LLMError(f"{self.label} API error: {exc.message}", retryable=exc.status_code >= 500) from exc
        except openai.APIConnectionError as exc:
            raise LLMError(f"Failed to reach {self.label}. Check your network connection.", retryable=True) from exc
        except openai.APIError as exc:
            # An error sent in the middle of a stream has no status, only a code and a message.
            if exc.code == "invalid_prompt":
                raise LLMError(f"{self.label} declined to process this request.", declined=True) from exc
            if exc.code == "rate_limit_exceeded":
                raise limit_error(self.label, error_reason(exc)) from exc
            retryable = exc.code != "insufficient_quota" and not isinstance(exc, openai.APIResponseValidationError)
            raise LLMError(f"{self.label} API error: {exc.message}", retryable=retryable) from exc
        except httpx2.TransportError as exc:
            # A connection lost while a stream is being read comes through the SDK unwrapped.
            raise dropped(self.label) from exc

    def _create(self, client, **kwargs):
        with self._errors_as_llm_errors():
            return client.chat.completions.create(**kwargs)

    def _stream(self, client, on_text, **kwargs):
        """The finished reply, in the parts of _create's shape that complete_json reads, with
        on_text told of the text as it arrives."""
        content, refusal, finish_reason, usage = "", "", None, None
        with self._errors_as_llm_errors():
            try:
                stream = client.chat.completions.create(
                    **kwargs, stream=True, stream_options={"include_usage": True}
                )
            except openai.BadRequestError as exc:
                if "stream" not in f"{exc.param} {exc.message}".lower():
                    raise
                # Some accounts may not stream some models. The grades then arrive all at once.
                return client.chat.completions.create(**kwargs)
            with stream:
                for chunk in stream:
                    usage = chunk.usage or usage  # on its own at the end, with no choices
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    finish_reason = choice.finish_reason or finish_reason
                    refusal += choice.delta.refusal or ""
                    if choice.delta.content:
                        content += choice.delta.content
                        on_text(content)
        if finish_reason is None:
            raise dropped(self.label)
        message = SimpleNamespace(content=content, refusal=refusal)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish_reason, message=message)], usage=usage)

    def _parsed_json(self, response):
        """The JSON object in a response, raising LLMError for a refusal, a
        cut-off at the token limit, an empty reply or malformed JSON."""
        if not response.choices:
            raise LLMError(f"{self.label} returned no response to parse.")
        choice = response.choices[0]
        if choice.message.refusal or choice.finish_reason == "content_filter":
            raise LLMError(f"{self.label} declined to process this request.", declined=True)
        if choice.finish_reason == "length":
            raise LLMError(
                f"{self.label}'s response was cut off before finishing. Try again, or use a different AI model.", cut_off=True
            )
        if not choice.message.content:
            raise LLMError(f"{self.label} returned no text content to parse.")
        try:
            return json.loads(choice.message.content)
        except json.JSONDecodeError as exc:
            raise LLMError(f"{self.label} returned unparseable JSON: {exc}") from exc

    def complete_json(self, model, system, user, schema, max_tokens, on_text=None):
        client = self._client()
        if self.strict_schema_models is None or model in self.strict_schema_models:
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": "result", "strict": True, "schema": schema},
            }
        else:
            response_format = {"type": "json_object"}
            system = (
                f"{system}\n\nRespond with only a JSON object that matches this JSON "
                f"Schema:\n{json.dumps(schema)}"
            )
        request = dict(
            model=model,
            max_completion_tokens=max_tokens,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            response_format=response_format,
        )
        response = self._stream(client, on_text, **request) if on_text else self._create(client, **request)
        usage = response.usage
        tokens = (usage.prompt_tokens or 0, usage.completion_tokens or 0) if usage else (0, 0)
        return parse_billed(self._parsed_json, response, *tokens), *tokens
