"""Which AI failures are worth asking again about. A background job retries only these; a rejected key,
a refusal or an unreadable answer is not retried, since asking again would only be billed again."""

import anthropic
import httpx2
import openai
import pytest
from google.genai import errors as genai_errors

from providers import LLMError, anthropic as anthropic_provider, gemini, openai_compat


def response(status):
    return httpx2.Response(status, request=httpx2.Request("POST", "http://localhost/test"))


def raising(exc):
    def call(**kwargs):
        raise exc

    return call


class Client:
    """Anthropic's client shape: client.messages.create(...)."""

    def __init__(self, exc):
        self.messages = type("M", (), {"create": staticmethod(raising(exc))})()


class OpenAIClient:
    def __init__(self, exc):
        self.chat = type("C", (), {"completions": type("D", (), {"create": staticmethod(raising(exc))})()})()


class GeminiClient:
    def __init__(self, exc):
        self.models = type("M", (), {"generate_content": staticmethod(raising(exc))})()


def failure_of(call):
    with pytest.raises(LLMError) as caught:
        call()
    return caught.value


class TestAnthropic:
    def error(self, exc):
        return failure_of(lambda: anthropic_provider._call(Client(exc), model="m"))

    def test_rate_limits_and_server_trouble_are_worth_retrying(self):
        assert self.error(anthropic.RateLimitError("slow down", response=response(429), body=None)).retryable
        assert self.error(anthropic.InternalServerError("overloaded", response=response(529), body=None)).retryable
        assert self.error(anthropic.APIConnectionError(request=httpx2.Request("POST", "http://localhost/x"))).retryable

    def test_a_rejected_key_or_bad_request_is_not(self):
        assert not self.error(anthropic.AuthenticationError("no", response=response(401), body=None)).retryable
        assert not self.error(anthropic.BadRequestError("bad", response=response(400), body=None)).retryable


class TestOpenAI:
    def error(self, exc):
        return failure_of(lambda: openai_compat.OpenAICompatProvider("OpenAI", "openai")._create(OpenAIClient(exc), model="m"))

    def test_rate_limits_and_server_trouble_are_worth_retrying(self):
        assert self.error(openai.RateLimitError("slow down", response=response(429), body=None)).retryable
        assert self.error(openai.InternalServerError("oops", response=response(500), body=None)).retryable
        assert self.error(openai.APIConnectionError(request=httpx2.Request("POST", "http://localhost/x"))).retryable

    def test_a_rejected_key_or_bad_request_is_not(self):
        assert not self.error(openai.AuthenticationError("no", response=response(401), body=None)).retryable
        assert not self.error(openai.BadRequestError("bad", response=response(400), body=None)).retryable

    def test_a_flagged_prompt_counts_as_declined(self):
        flagged = openai.BadRequestError("flagged", response=response(400), body={"code": "invalid_prompt"})
        assert self.error(flagged).declined
        assert not self.error(openai.BadRequestError("bad", response=response(400), body=None)).declined


class TestGemini:
    def error(self, exc):
        return failure_of(lambda: gemini._generate(GeminiClient(exc), model="m"))

    def test_rate_limits_server_trouble_and_dropped_connections_are_worth_retrying(self):
        assert self.error(genai_errors.APIError(429, {"error": {"message": "slow"}})).retryable
        assert self.error(genai_errors.APIError(503, {"error": {"message": "busy"}})).retryable
        assert self.error(httpx2.ConnectError("gone")).retryable

    def test_a_rejected_key_is_not(self):
        assert not self.error(genai_errors.APIError(401, {"error": {"message": "no"}})).retryable
        assert not self.error(genai_errors.APIError(403, {"error": {"message": "denied"}})).retryable


class TestLimits:
    """A 429 keeps the provider's own words: only they tell a passing limit from a plan that does
    not cover the model."""

    def openai_error(self, message, code="rate_limit_exceeded"):
        exc = openai.RateLimitError(
            f"Error code: 429 - {message}", response=response(429), body={"message": message, "code": code}
        )
        return TestOpenAI().error(exc)

    def test_the_reason_is_shown_and_logged(self, caplog):
        error = self.openai_error("Rate limit reached for\nrequests per min. Limit: 3")
        assert 'OpenAI said: "Rate limit reached for requests per min. Limit: 3"' in str(error)
        assert "Error code" not in str(error) and "smaller AI model" in str(error)
        assert error.retryable
        assert "Limit: 3" in caplog.text

    def test_anthropics_reason_is_inside_its_error_object(self):
        body = {"type": "error", "error": {"type": "rate_limit_error", "message": "30,000 tokens per minute"}}
        exc = anthropic.RateLimitError("Error code: 429 - ...", response=response(429), body=body)
        assert 'Anthropic said: "30,000 tokens per minute"' in str(TestAnthropic().error(exc))

    def test_limits_that_waiting_cannot_fix_are_not_retried(self):
        assert not self.openai_error("Request too large for m on tokens per min: Limit 10000, Requested 26000").retryable

        def gemini_error(text):
            return TestGemini().error(genai_errors.APIError(429, {"error": {"message": text}}))

        assert not gemini_error("Quota exceeded, limit: 0, model: m").retryable
        assert gemini_error("Quota exceeded, limit: 0.5, model: m").retryable
        assert gemini_error("Quota exceeded, limit: 20, model: m").retryable
        assert "Check your plan with Google" in str(gemini_error("x"))

    def test_an_account_out_of_credit_still_says_so(self):
        error = self.openai_error("You exceeded your current quota", code="insufficient_quota")
        assert "out of credit" in str(error) and not error.retryable

    @pytest.mark.parametrize("body", [None, "<html>busy</html>", [], {}, {"error": None}, {"error": {"message": 5}}])
    def test_a_reply_with_no_usable_reason_still_makes_sense(self, body):
        said = body if isinstance(body, str) else "Error code: 429"
        exc = openai.RateLimitError(said, response=response(429), body=body)
        assert str(TestOpenAI().error(exc)).startswith("OpenAI usage limit reached. If this keeps")

    def test_a_long_reason_is_shortened_and_a_key_in_it_hidden(self):
        error = str(self.openai_error("see ?key=SECRET123 " + "x" * 2000 + " Request too large"))
        assert "SECRET123" not in error and len(error) < 900 and "..." in error
        assert not self.openai_error("x" * 2000 + " Request too large").retryable


def test_an_unreadable_answer_is_not_retryable():
    assert LLMError("The AI returned grades in an unexpected format.").retryable is False
