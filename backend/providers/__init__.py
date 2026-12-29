"""One module per AI provider SDK. Each exposes the same function:

    complete_json(model, system, user, schema, max_tokens, on_text=None)
        -> (parsed_dict, input_tokens, output_tokens)

With `on_text`, the reply is streamed and on_text(all the text so far) is called as it arrives.
The result is the same either way: how a reply ended is only known at its end, so what on_text
saw is provisional until complete_json returns. A stream that stops without saying how it ended
is a dropped connection (`dropped`).

and raises LLMError (with a message fit to show the user) for every way a call
can fail: missing or rejected key, rate limit, connection failure, refusal,
cut-off, or unparseable output. Prompts, schemas and score handling live in
llm.py and are shared by every provider.
"""

import logging
import re
from contextlib import contextmanager

from source_http import redact

log = logging.getLogger(__name__)

MAX_REASON_CHARS = 500
# Limits that waiting cannot get past: one request bigger than the whole per-minute allowance
# (OpenAI), and a model the plan gives no allowance for at all (Gemini's "limit: 0").
_HOPELESS_LIMIT = re.compile(r"request too large|limit: 0(?!\.?\d)", re.I)


class LLMError(Exception):
    """Missing credentials or an unrecoverable provider error. `usage` is set when
    the model was called and billed before the failure (an answer that could not
    be used), so the caller can still record what it cost. `retryable` is True only when
    asking again could plausibly work (a rate limit, an overloaded or failing server, a dropped
    connection); a rejected key, a refusal, a cut-off or an unreadable answer is not, and asking
    again would only be billed again. `declined` is True when the model refused the content it was
    sent, which can be down to one paper in a batch. `cut_off` is True when the answer reached the
    output limit unfinished, which a smaller batch can avoid. `tokens` is how a provider module reports the
    (input, output) tokens of a reply it could not use; llm.py turns it into `usage`."""

    def __init__(self, message="", usage=None, retryable=False, declined=False, cut_off=False):
        super().__init__(message)
        self.usage = usage
        self.retryable = retryable
        self.declined = declined
        self.cut_off = cut_off
        self.tokens = None


@contextmanager
def tokens_so_far(read):
    """Note on an LLMError raised in the block what the reply had cost by then: read() gives the
    (input, output) tokens the provider has reported, hidden thinking included where it says so."""
    try:
        yield
    except LLMError as exc:
        exc.tokens = read()
        raise


def dropped(label):
    """The LLMError for a streamed reply that stopped before it was finished."""
    return LLMError(f"The connection to {label} was lost before it finished answering.", retryable=True)


def error_reason(exc):
    """What the provider itself said, on one line, from an `openai` or `anthropic` status error
    ("" if it said nothing). Their own message starts with "Error code: 429 - "."""
    body = getattr(exc, "body", None)
    if isinstance(body, str):
        return ""  # not the provider's JSON: a web page from something in between, not a reason
    if isinstance(body, dict):
        error = body.get("error")
        message = (error if isinstance(error, dict) else body).get("message")
        if isinstance(message, str) and message.strip():
            return message
    return re.sub(r"^Error code: \d+(\s*-\s*)?", "", str(exc))


def limit_error(label, reason, account=None):
    """The LLMError for a 429, quoting the provider's own `reason`: it is the only thing that tells
    a passing rate limit from a plan (often a free one) that does not cover the model."""
    reason = redact(" ".join(str(reason or "").split()))
    log.warning("%s refused a request over a limit: %s", label, reason or "(no reason given)")
    hopeless = bool(_HOPELESS_LIMIT.search(reason))
    if len(reason) > MAX_REASON_CHARS:
        reason = reason[:MAX_REASON_CHARS].rstrip() + "..."
    said = f' {label} said: "{reason}"' if reason else ""
    return LLMError(
        f"{label} usage limit reached.{said} If this keeps happening, your plan may not cover this AI "
        f"model (free plans often do not cover the larger ones). Check your plan with {account or label}, "
        "or use a smaller AI model.",
        retryable=not hopeless,
    )


def parse_billed(parse, response, input_tokens, output_tokens):
    """parse(response), noting on any LLMError the tokens the reply was billed for."""
    try:
        return parse(response)
    except LLMError as exc:
        exc.tokens = (input_tokens, output_tokens)
        raise
