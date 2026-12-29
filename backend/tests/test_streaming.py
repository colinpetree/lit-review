"""Grades shown while the AI is still writing them: each provider's streamed replies (read by the real
SDKs from faked responses), reading a reply that has only partly arrived, and what the page is told."""

import json

import anthropic
import httpx2
import openai
import pytest
from google import genai
from google.genai import types as genai_types

import app as app_module
import db
import jobs
import live_grades
import llm
from providers import LLMError, gemini, openai_compat
from providers import anthropic as anthropic_provider
from test_run_processing import make_run, scores_for

ABSTRACT = "This study measures the effect of coral growth on reef output in field conditions. " * 2
MODEL = "claude-haiku-4-5"


def papers(count):
    return [{"id": str(i), "title": f"Paper {i}", "abstract": ABSTRACT} for i in range(1, count + 1)]


def reply(count, title=None):
    rows = [
        {"id": str(i), "comparison": f"Paper {i} measures \"reef\" growth \u00e9.", "bracket": "direct", "score": 85 + i % 15}
        for i in range(1, count + 1)
    ]
    return json.dumps({**({"title": title} if title else {}), "scores": rows})


def in_pieces(text, size=7):
    return [text[i : i + size] for i in range(0, len(text), size)]


def sse(events, named=False):
    return "".join((f"event: {e['type']}\n" if named else "") + f"data: {json.dumps(e)}\n\n" for e in events)


class Breaking(httpx2.SyncByteStream):
    """A reply body that ends with a lost connection."""

    def __init__(self, text):
        self.text = text

    def __iter__(self):
        yield self.text.encode()
        raise httpx2.ReadError("connection reset")


# Each of these makes one provider answer with `text` in pieces, then end in the way asked for:
# "ok", "cut_off", "declined", "broken" (connection lost), "silent" (ends without a finish reason) or
# "overloaded" (an error in the middle of the stream).


def serve_anthropic(monkeypatch, text, end):
    message = {"id": "m", "type": "message", "role": "assistant", "model": MODEL, "content": [],
               "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 90, "output_tokens": 1}}
    events = [{"type": "message_start", "message": message},
              {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}]
    events += [{"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": t}} for t in in_pieces(text)]
    stops = {"ok": "end_turn", "cut_off": "max_tokens", "declined": "refusal", "bad_format": "schema_enforcement_failed"}
    if end in stops:
        events += [{"type": "content_block_stop", "index": 0},
                   {"type": "message_delta", "delta": {"stop_reason": stops[end], "stop_sequence": None}, "usage": {"output_tokens": 160}},
                   {"type": "message_stop"}]
    elif end == "overloaded":
        events.append({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    serve(monkeypatch, sse(events, named=True), end, lambda http: anthropic.Anthropic(api_key="x", http_client=http),
          lambda client: monkeypatch.setattr(anthropic_provider, "_client", lambda: client))


def serve_openai(monkeypatch, text, end):
    def chunk(choices, usage=None):
        return {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": choices, "usage": usage}

    events = [chunk([{"index": 0, "delta": {"content": t}, "finish_reason": None}]) for t in in_pieces(text)]
    stops = {"ok": "stop", "cut_off": "length", "declined": "content_filter"}
    if end in stops:
        events += [chunk([{"index": 0, "delta": {}, "finish_reason": stops[end]}]),
                   chunk([], {"prompt_tokens": 90, "completion_tokens": 160, "total_tokens": 250})]
    elif end == "overloaded":
        events.append({"error": {"message": "Overloaded", "code": "server_error"}})
    serve(monkeypatch, sse(events) + ("data: [DONE]\n\n" if end in stops else ""), end,
          lambda http: openai.OpenAI(api_key="x", http_client=http),
          lambda client: monkeypatch.setattr(openai_compat.OpenAICompatProvider, "_client", lambda self: client))


def serve_gemini(monkeypatch, text, end):
    def chunk(finish=None, text=None):
        candidate = {"content": {"role": "model", "parts": [{"text": text}] if text else []}}
        return {"candidates": [{**candidate, **({"finishReason": finish} if finish else {})}],
                "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 100, "thoughtsTokenCount": 60}}

    events = [chunk(text=t) for t in in_pieces(text)]
    stops = {"ok": "STOP", "cut_off": "MAX_TOKENS", "declined": "SAFETY"}
    if end in stops:
        events.append(chunk(stops[end]))
    elif end == "overloaded":
        events.append({"error": {"code": 503, "message": "Overloaded", "status": "UNAVAILABLE"}})
    serve(monkeypatch, sse(events), end,
          lambda http: genai.Client(api_key="x", http_options=genai_types.HttpOptions(httpx_client=http)),
          lambda client: monkeypatch.setattr(gemini, "_client", lambda: client))


def serve(monkeypatch, body, end, make_client, install):
    def answer(request):
        headers = {"content-type": "text/event-stream"}
        if end == "broken":
            return httpx2.Response(200, stream=Breaking(body), headers=headers)
        return httpx2.Response(200, text=body, headers=headers)

    install(make_client(httpx2.Client(transport=httpx2.MockTransport(answer))))


PROVIDERS = [("anthropic", MODEL, serve_anthropic), ("openai", "gpt-6-luna", serve_openai), ("gemini", "gemini-helium", serve_gemini)]


@pytest.mark.parametrize("ai_api, model, serve_reply", PROVIDERS, ids=[p[0] for p in PROVIDERS])
class TestProviders:
    def ask(self, ai_api, model):
        seen = []
        try:
            return seen, llm._complete_json(ai_api, model, "sys", "user", {"type": "object"}, 100, on_text=seen.append)
        except LLMError as exc:
            return seen, exc

    def test_the_text_arrives_as_it_is_written(self, monkeypatch, ai_api, model, serve_reply):
        text = reply(2)
        serve_reply(monkeypatch, text, "ok")
        seen, (parsed, usage) = self.ask(ai_api, model)
        assert parsed == json.loads(text)
        assert len(seen) == len(in_pieces(text)) and seen[-1] == text
        assert all(later.startswith(earlier) for earlier, later in zip(seen, seen[1:]))
        assert (usage.input_tokens, usage.output_tokens) == (90, 160)

    @pytest.mark.parametrize("end", ["cut_off", "declined"])
    def test_a_reply_that_ends_badly_says_how_and_what_it_cost(self, monkeypatch, ai_api, model, serve_reply, end):
        serve_reply(monkeypatch, reply(2)[:-20], end)
        _, error = self.ask(ai_api, model)
        assert (error.cut_off, error.declined, error.retryable) == (end == "cut_off", end == "declined", False)
        assert (error.usage.input_tokens, error.usage.output_tokens) == (90, 160)

    @pytest.mark.parametrize("end", ["broken", "silent", "overloaded"])
    def test_a_reply_that_breaks_off_is_worth_retrying_and_still_costs(self, monkeypatch, ai_api, model, serve_reply, end):
        text = reply(3)[:-20]
        serve_reply(monkeypatch, text, end)
        seen, error = self.ask(ai_api, model)
        assert seen and error.retryable, str(error)
        written = round(len(text) / llm.CHARS_PER_TOKEN)
        # Gemini reports its running total, hidden thinking included; the others' is worked out.
        assert error.usage.output_tokens == (160 if ai_api == "gemini" else written)
        assert error.usage.input_tokens == 90 if ai_api != "openai" else error.usage.input_tokens > 0

    def test_a_reply_lost_while_still_thinking_costs_what_was_reported(self, monkeypatch, ai_api, model, serve_reply):
        serve_reply(monkeypatch, " ", "broken")
        _, error = self.ask(ai_api, model)
        assert error.retryable and error.usage.input_tokens > 0
        if ai_api == "gemini":
            assert error.usage.output_tokens == 160

    def test_grades_already_written_survive_a_lost_connection(self, monkeypatch, ai_api, model, serve_reply):
        serve_reply(monkeypatch, reply(3, title="Coral")[:-20], "broken")
        scores, usage, title = llm.score_batch("coral", papers(3), ai_api, model, want_title=True, on_live=lambda *_: None)
        assert {i: s["score"] for i, s in scores.items()} == {"1": 86, "2": 87}  # the third stopped halfway
        assert title == "Coral" and usage.output_tokens > 0


def test_claudes_wrong_format_ending_throws_its_grades_away(monkeypatch):
    serve_anthropic(monkeypatch, reply(3), "bad_format")
    live = []
    with pytest.raises(LLMError, match="wrong format"):
        llm.score_batch("coral", papers(3), "anthropic", MODEL, on_live=lambda grades, writing: live.append(grades))
    assert any(live) and live[-1] == {}


def openai_client(monkeypatch, answer):
    client = openai.OpenAI(api_key="x", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(answer)))
    monkeypatch.setattr(openai_compat.OpenAICompatProvider, "_client", lambda self: client)


def test_openai_falls_back_when_an_account_may_not_stream(monkeypatch):
    asked = []

    def answer(request):
        body = json.loads(request.content)
        asked.append(bool(body.get("stream")))
        if body.get("stream"):
            error = {"message": "Your organization must be verified to stream this model.", "param": "stream", "code": "unsupported_value"}
            return httpx2.Response(400, json={"error": error})
        return httpx2.Response(200, json={
            "id": "c", "object": "chat.completion", "created": 1, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": reply(2)}}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 160, "total_tokens": 250},
        })

    openai_client(monkeypatch, answer)
    scores, usage, _ = llm.score_batch("coral", papers(2), "openai", "gpt-6-luna", on_live=lambda *_: None)
    assert len(scores) == 2 and usage.output_tokens == 160
    assert asked == [True, False]


def test_another_bad_request_is_not_sent_twice(monkeypatch):
    asked = []

    def answer(request):
        asked.append(1)
        return httpx2.Response(400, json={"error": {"message": "Unknown model", "param": "model", "code": "x"}})

    openai_client(monkeypatch, answer)
    with pytest.raises(LLMError, match="Unknown model"):
        llm.score_batch("coral", papers(2), "openai", "gpt-6-luna", on_live=lambda *_: None)
    assert len(asked) == 1


class TestReadingAPartialReply:
    def test_no_wrong_grade_is_ever_shown(self, fake_llm):
        """One character at a time, so every place a reply can stop is tried."""
        full = json.loads(reply(12, title="Coral"))
        fake_llm.respond = lambda system, user, schema: full
        fake_llm.pieces = len(json.dumps(full))
        live = []
        scores, _, _ = llm.score_batch(
            "coral", papers(12), "anthropic", MODEL, want_title=True, on_live=lambda grades, writing: live.append((grades, writing))
        )
        assert live[-1] == (scores, None)  # what was shown last is exactly what is saved
        for grades, writing in live:
            assert all(scores[i] == grade for i, grade in grades.items())
            if writing:
                assert scores[writing["id"]]["rationale"].startswith(writing["text"])
                assert writing["id"] not in grades
        counts = [len(grades) for grades, _ in live]
        assert counts == sorted(counts) and set(counts) == set(range(13))

    @pytest.mark.parametrize("text", ["", " ", "nonsense", "[]", "5", '{"scores": 5', '{"scores": [5, null, [', '{"scores": [{"id": {'])
    def test_odd_text_is_ignored(self, text):
        said = []
        reader = llm._ReplyReader(papers(2), lambda *args: said.append(args))
        reader(text)
        assert reader.graded == {} and all(args == ({}, None) for args in said)

    def test_a_paper_that_was_not_sent_is_not_shown(self):
        said = []
        llm._ReplyReader(papers(2), lambda *args: said.append(args))('{"scores": [{"id": "99", "comparison": "Made up')
        assert all(writing is None for _, writing in said)


class TestAFailurePartway:
    def run(self, fake_llm, first_failure, count=4):
        """Two papers are written, then the reply fails; every later call answers normally."""
        real = llm._complete_json
        sent = []

        def complete(ai_api, model, system, user, schema, max_tokens, on_text=None):
            sent.append(user)
            if len(sent) == 1:
                on_text(reply(3)[:-20])
                raise first_failure
            return real(ai_api, model, system, user, schema, max_tokens, on_text)

        fake_llm.respond = lambda system, user, schema: scores_for(user)
        live = []
        llm._complete_json = complete
        try:
            scores, usage, _ = llm.score_batch("coral", papers(count), "anthropic", MODEL, on_live=lambda g, w: live.append(g))
        finally:
            llm._complete_json = real
        return scores, live, sent

    def test_a_cut_off_reply_keeps_what_it_finished(self, fake_llm):
        scores, live, sent = self.run(fake_llm, LLMError("cut off", cut_off=True))
        assert {i: s["score"] for i, s in scores.items()} == {"1": 86, "2": 87, "3": 70, "4": 70}
        assert not any('<paper id="1">' in user for user in sent[1:])  # not paid for twice
        assert {"1", "2"} <= set(live[-1])

    def test_a_declined_reply_does_not(self, fake_llm):
        scores, live, sent = self.run(fake_llm, LLMError("declined", declined=True))
        assert {s["score"] for s in scores.values()} == {70}
        assert {} in live[1:]  # taken off the page before they are asked about again


class TestRepeatedDrops:
    """A service that breaks off every reply after a paper or two."""

    @pytest.fixture
    def dropping(self, fake_llm, monkeypatch):
        calls = []

        def complete(ai_api, model, system, user, schema, max_tokens, on_text=None):
            calls.append(user)
            on_text(json.dumps(scores_for(user))[:120])
            raise LLMError("The connection was lost.", retryable=True, usage=llm.Usage(1000, 50, model=model))

        monkeypatch.setattr(llm, "_complete_json", complete)
        return calls

    def test_the_job_waits_between_tries_and_gives_up_keeping_the_grades(self, client, dropping, monkeypatch):
        _, _, run_id = make_run(20)
        monkeypatch.setattr(jobs, "RETRY_WAITS", (5, 20, 60))
        waits, notes = [], []

        def sleep(ctx, seconds):
            waits.append(seconds)
            notes.append(ctx.progress["note"])

        monkeypatch.setattr(jobs.JobContext, "sleep", sleep)
        job = client.post("/api/jobs", json={"kind": "run_score", "run_id": run_id}).get_json()["job"]
        jobs.drain()
        assert waits == [5, 20, 60] and len(dropping) == 4
        assert all("Trying again in" in note for note in notes)
        graded = len(db.get_run_results(run_id))
        assert graded == 4  # one from each reply, none lost or asked about twice
        ended = db.get_job(job["id"])
        assert ended["status"] == "incomplete" and "connection was lost" in ended["error"]
        assert ended["progress"]["done"] == graded
        with db.closing(db._connect()) as conn:
            assert conn.execute("SELECT SUM(input_tokens) FROM llm_call WHERE run_id = ?", (run_id,)).fetchone()[0] == 4000

    def test_the_older_route_answers_with_what_was_graded(self, client, dropping):
        _, _, run_id = make_run(20)
        answer = client.post(f"/api/analysis-runs/{run_id}/process")
        assert answer.status_code == 200 and answer.get_json()["processed"] == 1


class TestThePage:
    def live(self, client, run_id):
        return client.get(f"/api/analysis-runs/{run_id}/live").get_json()

    def watch(self, monkeypatch, client, run_id):
        """What the page would be told (and what is saved) at each step of the grading."""
        seen, real = [], live_grades.update

        def update(*args):
            real(*args)
            seen.append((self.live(client, run_id), len(db.get_run_results(run_id))))

        monkeypatch.setattr(live_grades, "update", update)
        return seen

    def queue(self, client, run_id):
        client.post("/api/jobs", json={"kind": "run_score", "run_id": run_id})
        jobs.drain()

    def test_grades_show_before_they_are_saved(self, client, fake_llm, monkeypatch):
        _, paper_ids, run_id = make_run(25)
        fake_llm.respond = lambda system, user, schema: scores_for(user)
        seen = self.watch(monkeypatch, client, run_id)
        self.queue(client, run_id)
        first = [state for state, saved in seen if saved == 0]
        assert any(0 < len(state["grades"]) < 20 for state in first)
        assert any(state["writing"] for state in first)
        assert first[-1]["grades"][0] == {"id": paper_ids[0], "score": 70, "rationale": "Compared."}
        second = [state for state, saved in seen if saved == 20]
        assert second and second[0]["batch"] != first[0]["batch"]
        assert not {g["id"] for g in second[-1]["grades"]} & {g["id"] for g in first[-1]["grades"]}
        assert self.live(client, run_id) == {"active": False, "batch": None, "grades": [], "writing": None}
        assert len(db.get_run_results(run_id)) == 25

    def test_a_failed_batch_leaves_nothing_behind(self, client, fake_llm, monkeypatch):
        _, _, run_id = make_run(3)

        def fail(*args):
            raise LLMError("no")

        fake_llm.respond = fail
        self.queue(client, run_id)
        assert self.live(client, run_id)["active"] is False
        assert db.get_run_results(run_id) == []

    def test_the_older_blocking_route_cleans_up_too(self, client, fake_llm):
        _, _, run_id = make_run(3)
        fake_llm.respond = lambda system, user, schema: scores_for(user)
        assert client.post(f"/api/analysis-runs/{run_id}/process").get_json()["processed"] == 3
        assert self.live(client, run_id)["active"] is False

    def test_a_run_nobody_grades_or_that_does_not_exist_is_not_active(self, client):
        assert self.live(client, 999)["active"] is False


def test_only_successful_live_requests_are_left_off_the_console(monkeypatch):
    lines = []
    monkeypatch.setattr(app_module.WSGIRequestHandler, "log_request", lambda self, code="-", size="-": lines.append((self.path, code)))
    handler = object.__new__(app_module.QuietRequestHandler)
    for path, code in [("/api/analysis-runs/1/live", 200), ("/api/analysis-runs/1/live", 500), ("/api/jobs", 200)]:
        handler.path = path
        handler.log_request(code)
    assert lines == [("/api/analysis-runs/1/live", 500), ("/api/jobs", 200)]
