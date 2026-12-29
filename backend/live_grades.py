"""The grades of evaluations being graded right now, before they are saved.

A batch of papers is graded in one reply, and only the end of that reply says whether it can be
used, so its grades are saved together when it is over (db.record_analysis_chunk). Until then they
are kept here, in memory only, for the page to show as they are written. Nothing else reads them:
exports, costs and what is left to grade all come from the database.
"""

import itertools
import threading
from contextlib import contextmanager

_lock = threading.Lock()
_runs = {}
# Never the same number twice, so a page can tell a new batch (or a resumed run) from the last one.
_batches = itertools.count(1)


def _set(run_id, grades, writing, next_batch=False):
    with _lock:
        run = _runs.get(run_id)
        if run is None:
            return
        if next_batch:
            run["batch"] = next(_batches)
        run["grades"], run["writing"] = grades, writing


@contextmanager
def tracking(run_id):
    """Keep live grades for a run while the block grades it. They are gone afterwards, however it ends."""
    with _lock:
        _runs[run_id] = {"batch": next(_batches), "grades": {}, "writing": None}
    try:
        yield
    finally:
        with _lock:
            _runs.pop(run_id, None)


def update(run_id, grades, writing):
    """What the batch holds now, replacing what it held (llm.score_batch's on_live)."""
    _set(run_id, dict(grades), writing)


def discard(run_id):
    """The batch failed: nothing in it was saved."""
    _set(run_id, {}, None)


def saved(run_id):
    """The batch is in the database, and the next one begins."""
    _set(run_id, {}, None, next_batch=True)


def snapshot(run_id):
    """What the page is told: {active, batch, grades, writing}, the grades in the order they came."""
    with _lock:
        run = _runs.get(run_id)
        if run is None:
            return {"active": False, "batch": None, "grades": [], "writing": None}
        batch, grades, writing = run["batch"], run["grades"], run["writing"]
    return {
        "active": True,
        "batch": batch,
        "grades": [{"id": int(paper_id), **grade} for paper_id, grade in grades.items()],
        "writing": {"id": int(writing["id"]), "text": writing["text"]} if writing else None,
    }
