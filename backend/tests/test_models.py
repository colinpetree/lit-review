"""The model list, and Claude's replies as the newer models send them."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import openai
import pytest
from google.genai import types as genai_types

import llm
from providers import LLMError, gemini, openai_compat
from providers import anthropic as anthropic_provider

MODELS_JS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "models.js"


def page_models(name):
    """{provider: [model ids]} from one of the lists in the page's models.js."""
    block = re.search(rf"export const {name} = {{\n(.*?)\n}}\n", MODELS_JS.read_text(encoding="utf-8"), re.S).group(1)
    return {
        provider: re.findall(r"\bid: '([^']+)'", models)
        for provider, models in re.findall(r"^  (\w+): \[(.*?)^  \],", block, re.S | re.M)
    }


def test_the_page_and_the_backend_list_the_same_models():
    offered, older = page_models("MODELS_BY_PROVIDER"), page_models("OLDER_MODELS")
    assert {p: offered[p] + older.get(p, []) for p in offered} == {p: list(m) for p, m in llm.MODELS.items()}


def test_offered_models_are_cheapest_first():
    for provider, models in page_models("MODELS_BY_PROVIDER").items():
        prices = [llm.MODELS[provider][m]["output"] for m in models]
        assert prices == sorted(prices)


def reply(stop_reason, *blocks):
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks))


def test_the_answer_is_read_past_a_thinking_block():
    thinking = SimpleNamespace(type="thinking", thinking="")
    text = SimpleNamespace(type="text", text='{"scores": []}')
    assert anthropic_provider._parsed_json(reply("end_turn", thinking, text)) == {"scores": []}


def test_an_answer_that_never_matched_the_schema_is_refused_even_if_it_parses():
    text = SimpleNamespace(type="text", text='{"scores": []}')
    with pytest.raises(LLMError, match="wrong format") as caught:
        anthropic_provider._parsed_json(reply("schema_enforcement_failed", text))
    assert not caught.value.retryable


ABSTRACT = "This study measures the effect of coral growth on reef output in field conditions. " * 2
MODEL = "claude-haiku-5-5"


def papers(count):
    return [{"id": str(i), "title": f"Paper {i}", "abstract": ABSTRACT} for i in range(1, count + 1)]


def ids_in(user):
    return re.findall(r'<paper id="(\d+)">', user)


def grades(ids):
    return {"title": "Coral", "scores": [
        {"id": i, "comparison": "Compared.", "bracket": "strong", "score": 70} for i in ids
    ]}


def declining(*bad):
    """A model that declines any batch holding one of the `bad` papers."""

    def respond(system, user, schema):
        ids = ids_in(user)
        if set(ids) & set(bad):
            raise LLMError("declined", usage=llm.Usage(10, 1, model=MODEL), declined=True)
        return grades(ids)

    return respond


class TestDeclinedBatches:
    def score(self, count, **kwargs):
        return llm.score_batch("coral", papers(count), "anthropic", MODEL, **kwargs)

    def test_only_the_paper_behind_it_goes_unscored(self, fake_llm):
        fake_llm.respond = declining("7")
        scores, usage, title = self.score(20, want_title=True)
        assert len(scores) == 20
        assert [i for i, s in scores.items() if s["score"] is None] == ["7"]
        assert scores["7"]["rationale"] == llm.DECLINED_RATIONALE
        assert title == "Coral"
        refused = sum("7" in ids_in(c["user"]) for c in fake_llm.calls)
        accepted = len(fake_llm.calls) - refused
        assert usage.input_tokens == refused * 10 + accepted * 100

    def test_a_last_declined_paper_does_not_hold_up_the_run(self, fake_llm):
        fake_llm.respond = declining("1")
        scores, _, _ = self.score(1)
        assert scores == {"1": {"score": None, "rationale": llm.DECLINED_RATIONALE}}

    def test_declining_everything_stops_the_run_and_keeps_the_cost(self, fake_llm):
        fake_llm.respond = declining(*[str(i) for i in range(1, 21)])
        with pytest.raises(LLMError, match="different AI model") as caught:
            self.score(20)
        assert caught.value.usage.input_tokens == 10 * len(fake_llm.calls)
        assert not caught.value.retryable

    def test_a_failure_after_some_grades_keeps_them_and_leaves_the_rest_ungraded(self, fake_llm):
        def respond(system, user, schema):
            ids = ids_in(user)
            if len(ids) == 4:
                raise LLMError("declined", declined=True)
            if "3" in ids:
                raise LLMError("busy", retryable=True)
            return grades(ids)

        fake_llm.respond = respond
        scores, _, title = self.score(4, want_title=True)
        assert set(scores) == {"1", "2"}
        assert title == "Coral"  # asked for once only, so it must not be lost with the rest

    def test_a_failure_before_any_grade_raises_as_it_was(self, fake_llm):
        def respond(system, user, schema):
            raise LLMError("busy", retryable=True)

        fake_llm.respond = respond
        with pytest.raises(LLMError, match="busy") as caught:
            self.score(4)
        assert caught.value.retryable and caught.value.usage is None


class TestCutOffBatches:
    """An answer that hits the output limit is billed in full, so the batch is split, but only so far."""

    def score(self, count):
        return llm.score_batch("coral", papers(count), "anthropic", MODEL)

    def cutting_off(self, fails):
        def respond(system, user, schema):
            ids = ids_in(user)
            if fails(ids):
                raise LLMError("cut off", usage=llm.Usage(10, 1000, model=MODEL), cut_off=True)
            return grades(ids)

        return respond

    def test_a_batch_too_long_for_one_answer_is_graded_in_halves(self, fake_llm):
        fake_llm.respond = self.cutting_off(lambda ids: len(ids) > 10)
        scores, usage, _ = self.score(20)
        assert len(scores) == 20 and all(s["score"] == 70 for s in scores.values())
        assert len(fake_llm.calls) == 3
        assert usage.output_tokens == 1000 + 2 * 50

    def test_one_or_two_bad_papers_never_hold_up_a_run(self, fake_llm):
        """Each batch grades what it can within the cap, until a bad paper is alone."""
        for bad in ({"1"}, {"10"}, {"20"}, {"1", "20"}, {"5", "6"}, {"9", "11"}, {"19", "20"}):
            fake_llm.respond = self.cutting_off(lambda ids, bad=bad: bad & set(ids))
            left, done = papers(20), {}
            for _ in range(10):
                fake_llm.calls.clear()
                scores, _, _ = llm.score_batch("coral", left, "anthropic", MODEL)
                assert scores
                assert sum(bool(bad & set(ids_in(c["user"]))) for c in fake_llm.calls) <= llm.MAX_CUT_OFFS_UNGRADED
                done.update(scores)
                left = [p for p in left if p["id"] not in done]
                if not left:
                    break
            assert not left
            assert {i for i, s in done.items() if s["score"] is None} == bad
            assert all(done[i]["rationale"] == llm.CUT_OFF_RATIONALE for i in bad)

    def test_a_model_that_always_runs_out_stops_early_and_keeps_the_cost(self, fake_llm):
        fake_llm.respond = self.cutting_off(lambda ids: True)
        with pytest.raises(LLMError, match="cut off") as caught:
            self.score(20)
        assert len(fake_llm.calls) == llm.MAX_CUT_OFFS_UNGRADED
        assert caught.value.usage.output_tokens == 1000 * llm.MAX_CUT_OFFS_UNGRADED


class TestBilledFailures:
    """A reply that was billed but could not be used reports what it cost."""

    def failure(self, provider, model):
        with pytest.raises(LLMError) as caught:
            llm._complete_json(provider, model, "s", "u", {"type": "object"}, 100)
        return caught.value

    @pytest.mark.parametrize(
        "stop, declined", [("max_tokens", False), ("schema_enforcement_failed", False), ("refusal", True)]
    )
    def test_anthropic(self, monkeypatch, stop, declined):
        body = {
            "id": "m", "type": "message", "role": "assistant", "model": MODEL, "content": [],
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 9000, "output_tokens": 16000},
        }
        transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=body))
        client = anthropic.Anthropic(api_key="x", http_client=httpx2.Client(transport=transport))
        monkeypatch.setattr(anthropic_provider, "_client", lambda: client)
        error = self.failure("anthropic", MODEL)
        assert (error.usage.input_tokens, error.usage.output_tokens, error.usage.model) == (9000, 16000, MODEL)
        assert error.declined is declined
        assert error.cut_off is (stop == "max_tokens")

    @pytest.mark.parametrize("finish, declined", [("length", False), ("content_filter", True)])
    def test_openai(self, monkeypatch, finish, declined):
        body = {
            "id": "c", "object": "chat.completion", "created": 1, "model": "gpt-6-luna",
            "choices": [{"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": ""}}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 160, "total_tokens": 250},
        }
        transport = httpx2.MockTransport(lambda request: httpx2.Response(200, text=json.dumps(body),
                                                                         headers={"content-type": "application/json"}))
        client = openai.OpenAI(api_key="x", http_client=httpx2.Client(transport=transport))
        monkeypatch.setattr(openai_compat.OpenAICompatProvider, "_client", lambda self: client)
        error = self.failure("openai", "gpt-6-luna")
        assert (error.usage.input_tokens, error.usage.output_tokens) == (90, 160)
        assert error.declined is declined
        assert error.cut_off is (finish == "length")

    @pytest.mark.parametrize("finish, declined", [("MAX_TOKENS", False), ("SAFETY", True)])
    def test_gemini(self, monkeypatch, finish, declined):
        response = genai_types.GenerateContentResponse(
            candidates=[genai_types.Candidate(finish_reason=finish)],
            usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
                prompt_token_count=90, candidates_token_count=100, thoughts_token_count=60
            ),
        )
        monkeypatch.setattr(gemini, "_client", lambda: None)
        monkeypatch.setattr(gemini, "_generate", lambda client, **kwargs: response)
        error = self.failure("gemini", "gemini-helium")
        assert (error.usage.input_tokens, error.usage.output_tokens) == (90, 160)
        assert error.declined is declined
        assert error.cut_off is (finish == "MAX_TOKENS")


def test_the_estimate_allows_for_thinking_and_the_newer_tokenizer():
    def estimate(model, per_paper=None, ai_api="anthropic"):
        return llm.estimate_scoring_cost(papers(20), "coral", [], ai_api, model, 20, per_paper)

    old, new = estimate("claude-haiku-4-5"), estimate(MODEL)
    assert new["input_tokens"] > old["input_tokens"]
    assert new["output_tokens"] == 20 * llm.DEFAULT_OUTPUT_TOKENS_PER_PAPER * 4 / 3
    for thinks in ("gemini-helium", "gemini-4-carbon"):
        guess = estimate(thinks, ai_api="gemini")["output_tokens"]
        assert guess == 20 * (llm.DEFAULT_OUTPUT_TOKENS_PER_PAPER + llm.THINKING_TOKENS_PER_PAPER)
    for barely in ("gpt-6.2-sol", "gpt-6.3-astra"):
        assert estimate(barely, ai_api="openai")["output_tokens"] == 20 * llm.DEFAULT_OUTPUT_TOKENS_PER_PAPER
    assert estimate(MODEL, per_paper=1000)["output_tokens"] == 20_000  # what earlier runs used replaces the guess
