"""SQLite persistence for datasets (retrieved paper pools) and analysis runs
(LLM relevance-scoring passes against a dataset) - see PLAN.md's Data model
(Phase 3) section for the full design rationale.

Stdlib sqlite3 only - deliberately no ORM until the schema grows enough to
want one (see PLAN.md's Dependencies section). Each call opens a short-lived
connection; _LOCK serializes write transactions since app.py runs Flask
threaded.
"""

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import platformdirs

from credentials import APP_NAME
from openalex import dedupe_key
from source_http import safe_url
from title_match import title_key

# LIT_REVIEW_DATA_DIR is for development and tests only, so they never touch the
# real database.
DB_PATH = Path(os.environ.get("LIT_REVIEW_DATA_DIR") or platformdirs.user_data_dir(APP_NAME, appauthor=False)) / "lit_review.db"

_LOCK = threading.Lock()

# Bumped when the schema changes in a way an older copy of the app could not read.
# 1 = everything up to the title_key column and the indexes.
# 2 = dataset.retrieval (how complete each search was).
# 3 = dataset.last_refresh (the latest "check for new papers").
# 4 = paper.is_retracted, paper.work_type and analysis_run.include_retracted.
# 5 = dataset.search_limit.
# 6 = paper.abstract_answered.
# 7 = analysis_run.max_usd.
# 8 = the job table (background work) and dataset.pending (a dataset whose search has not
# finished).
# 9 = analysis_run.limit_step.
# 10 = the dataset_paper_source table (which sources found each paper, per dataset). A database
# stamped higher than this was made by a newer version and is not opened.
SCHEMA_VERSION = 10

# The version that added dataset_paper_source: a database older than this is backfilled once.
_PAPER_SOURCES_VERSION = 10

# What a job the user stopped says (set by jobs.JobContext.check). Here, not in jobs.py, because
# _migrate rewrites older wordings to it and jobs.py imports this module.
STOPPED_BY_USER = "Stopped by user."

_INIT_LOCK = threading.Lock()
# Goes up each time a backup replaces the database. A background job remembers the number it
# started under and stops without writing if it changed, since its ids mean nothing in the
# restored data.
_EPOCH = 0
_ready_for = None  # the DB_PATH that has been created, migrated and tuned


class DatabaseTooNew(sqlite3.DatabaseError):
    pass


_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    doi TEXT,
    title TEXT,
    abstract TEXT,
    year INTEGER,
    publication_date TEXT,
    citation_count INTEGER,
    venue TEXT,
    authors TEXT NOT NULL,
    url TEXT,
    is_review INTEGER NOT NULL,
    first_seen_at TEXT NOT NULL,
    UNIQUE (source, source_id)
);

CREATE TABLE IF NOT EXISTS dataset (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    verbose_query TEXT NOT NULL,
    from_year INTEGER,
    to_year INTEGER,
    expanded_queries TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dataset_paper (
    dataset_id INTEGER NOT NULL REFERENCES dataset(id),
    paper_id INTEGER NOT NULL REFERENCES paper(id),
    added_at TEXT NOT NULL,
    excluded_at TEXT,
    PRIMARY KEY (dataset_id, paper_id)
);

-- Which of a dataset's sources found each of its papers (one row per source). Per dataset, not
-- on the paper: the same paper can come from PubMed in one dataset and OpenAlex in another, and
-- paper.source is only the first source that ever found it. Datasets from before this table
-- that searched more than one source have no rows (it was never recorded).
CREATE TABLE IF NOT EXISTS dataset_paper_source (
    dataset_id INTEGER NOT NULL REFERENCES dataset(id),
    paper_id INTEGER NOT NULL REFERENCES paper(id),
    source TEXT NOT NULL,
    PRIMARY KEY (dataset_id, paper_id, source)
);

CREATE TABLE IF NOT EXISTS analysis_run (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    grading_prompt TEXT NOT NULL,
    ai_api TEXT NOT NULL,
    ai_model TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS analysis_run_dataset (
    run_id INTEGER NOT NULL REFERENCES analysis_run(id),
    dataset_id INTEGER NOT NULL REFERENCES dataset(id),
    PRIMARY KEY (run_id, dataset_id)
);

CREATE TABLE IF NOT EXISTS analysis_result (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES analysis_run(id),
    paper_id INTEGER NOT NULL REFERENCES paper(id),
    rationale TEXT,
    score INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE (run_id, paper_id)
);

CREATE TABLE IF NOT EXISTS prompt (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    title_pending INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS prompt_example (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt_id INTEGER NOT NULL REFERENCES prompt(id),
    paper_id INTEGER NOT NULL REFERENCES paper(id),
    source_run_id INTEGER REFERENCES analysis_run(id),
    score INTEGER NOT NULL,
    rationale TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (prompt_id, paper_id)
);

-- Background work the app does by itself (see jobs.py): one row per piece of work, kept after
-- it finishes so the pages can show how it ended.
CREATE TABLE IF NOT EXISTS job (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    dataset_id INTEGER REFERENCES dataset(id),
    run_id INTEGER REFERENCES analysis_run(id),
    dedupe_key TEXT NOT NULL,
    params TEXT,
    progress TEXT,
    error TEXT,
    stop_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS llm_call (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    purpose TEXT NOT NULL,
    dataset_id INTEGER REFERENCES dataset(id),
    run_id INTEGER REFERENCES analysis_run(id),
    ai_api TEXT NOT NULL,
    ai_model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    usd REAL NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _placeholder_title(text):
    """Stand-in title (first few words of the text) for a prompt or dataset."""
    return " ".join(text.split()[:4])[:60] or "Untitled"


MAX_RUN_NAME_CHARS = 120


def _unique_run_name(conn, base, exclude_run_id=None):
    """`base`, or `base (2)`, `base (3)`... when another live (not deleted) run
    already has the name. Case-insensitive. Callers hold _LOCK, so two writers
    can't pick the same name."""
    base = " ".join((base or "").split())[:MAX_RUN_NAME_CHARS] or "Untitled"
    taken = {
        row["name"].lower()
        for row in conn.execute(
            "SELECT name FROM analysis_run WHERE deleted_at IS NULL AND name IS NOT NULL AND id != ?",
            (exclude_run_id or -1,),
        )
    }
    if base.lower() not in taken:
        return base
    n = 2
    while True:
        suffix = f" ({n})"
        candidate = base[: MAX_RUN_NAME_CHARS - len(suffix)] + suffix
        if candidate.lower() not in taken:
            return candidate
        n += 1


def _migrate(conn):
    """Idempotent ALTER-based migrations for columns added after a table's
    initial CREATE TABLE IF NOT EXISTS - CREATE TABLE IF NOT EXISTS only
    handles a table that doesn't exist yet at all, not one that exists with
    an older shape, and unlike earlier schema changes in this project's
    history, this one must never require deleting the user's existing data
    to pick up."""
    existing_columns = {row["name"] for row in conn.execute("PRAGMA table_info(paper)")}
    if "publication_date" not in existing_columns:
        conn.execute("ALTER TABLE paper ADD COLUMN publication_date TEXT")
        conn.commit()
    # Which source an abstract was looked up from after the fact (NULL for
    # abstracts that came with the paper or were typed in by hand).
    if "abstract_source" not in existing_columns:
        conn.execute("ALTER TABLE paper ADD COLUMN abstract_source TEXT")
        conn.commit()
    # When an abstract lookup last completed for a paper without finding one,
    # so the automatic lookup on opening a dataset doesn't retry it every time.
    # Which abstract sources have already answered "no abstract here" for this paper (JSON
    # list of source ids), so a lookup that could not reach every source later asks only the
    # ones that never answered. abstract_checked_at is set once all of them have.
    if "abstract_answered" not in existing_columns:
        conn.execute("ALTER TABLE paper ADD COLUMN abstract_answered TEXT")
        conn.commit()
    if "abstract_checked_at" not in existing_columns:
        conn.execute("ALTER TABLE paper ADD COLUMN abstract_checked_at TEXT")
        conn.commit()
    # When the user marked a paper read (NULL = unread). On the paper itself,
    # not a dataset or run, so it follows the paper everywhere it shows up.
    if "read_at" not in existing_columns:
        conn.execute("ALTER TABLE paper ADD COLUMN read_at TEXT")
        conn.commit()
    # Whether the source says the paper was retracted (NULL = it does not say), and what
    # kind of work it is (the source's own word: "article", "review", ...). Rows from before
    # are NULL until a search finds the paper again.
    for column, ddl in (("is_retracted", "INTEGER"), ("work_type", "TEXT")):
        if column not in existing_columns:
            conn.execute(f"ALTER TABLE paper ADD COLUMN {column} {ddl}")
            conn.commit()
    # The title reduced to what identifies the paper across sources
    # (title_match.title_key), the dedupe key for papers without a DOI.
    if "title_key" not in existing_columns:
        conn.execute("ALTER TABLE paper ADD COLUMN title_key TEXT")
        conn.commit()
    _backfill_title_keys(conn)

    # The user's relevance call on one run's result: 'relevant', 'not_relevant',
    # or NULL for neutral. Per result because relevance depends on the run's
    # research criteria.
    result_columns = {row["name"] for row in conn.execute("PRAGMA table_info(analysis_result)")}
    if "relevance" not in result_columns:
        conn.execute("ALTER TABLE analysis_result ADD COLUMN relevance TEXT")
        conn.commit()

    # Soft delete: hidden from the UI but kept, since scored runs are meant to
    # stay available as examples for reusable prompts.
    for table in ("dataset", "analysis_run"):
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "deleted_at" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN deleted_at TEXT")
            conn.commit()

    # Which paper sources a dataset was retrieved from (JSON list of ids).
    # NULL on datasets from before sources could be chosen: all OpenAlex.
    dataset_columns = {row["name"] for row in conn.execute("PRAGMA table_info(dataset)")}
    if "sources" not in dataset_columns:
        conn.execute("ALTER TABLE dataset ADD COLUMN sources TEXT")
        conn.commit()

    # How complete each search was (JSON list, one entry per source and query: the
    # hits the source reported, how many were fetched, and why any were not).
    # NULL on datasets from before it was recorded.
    if "retrieval" not in dataset_columns:
        conn.execute("ALTER TABLE dataset ADD COLUMN retrieval TEXT")
        conn.commit()

    # How many of the most relevant papers each search kept (NULL on datasets from before
    # it was a choice).
    if "search_limit" not in dataset_columns:
        conn.execute("ALTER TABLE dataset ADD COLUMN search_limit INTEGER")
        conn.commit()

    # The latest "check for new papers" (JSON: when, the dates searched, how many papers
    # were new, and how complete the searches were). NULL if the dataset was never checked.
    if "last_refresh" not in dataset_columns:
        conn.execute("ALTER TABLE dataset ADD COLUMN last_refresh TEXT")
        conn.commit()

    # 1 while a dataset's search has not finished (queued, running, stopped or failed): the dataset
    # is a placeholder with no papers and is not offered for evaluating. NULL/0 once complete, and
    # on every dataset from before searches ran in the background.
    if "pending" not in dataset_columns:
        conn.execute("ALTER TABLE dataset ADD COLUMN pending INTEGER")
        conn.commit()

    # The search's publication date bounds ("YYYY-MM-DD"), replacing the bare
    # years in from_year/to_year (still filled in, as the year of each bound).
    # Datasets from before get a bound from their year: Jan 1 / Dec 31.
    for column in ("from_date", "to_date"):
        if column not in dataset_columns:
            conn.execute(f"ALTER TABLE dataset ADD COLUMN {column} TEXT")
    conn.execute("UPDATE dataset SET from_date = printf('%04d-01-01', from_year) WHERE from_date IS NULL AND from_year IS NOT NULL")
    conn.execute("UPDATE dataset SET to_date = printf('%04d-12-31', to_year) WHERE to_date IS NULL AND to_year IS NOT NULL")
    conn.commit()

    # Datasets from before titles existed get the first few words of their
    # topic as a title (editable later). New datasets always set a name.
    if "name" not in dataset_columns:
        conn.execute("ALTER TABLE dataset ADD COLUMN name TEXT")
        conn.commit()
    for row in conn.execute("SELECT id, verbose_query FROM dataset WHERE name IS NULL").fetchall():
        conn.execute(
            "UPDATE dataset SET name = ? WHERE id = ?",
            (_placeholder_title(row["verbose_query"]), row["id"]),
        )
    conn.commit()

    # A run keeps its own copy of the prompt text (grading_prompt) and of the
    # examples it was scored with (examples_snapshot), so editing a prompt
    # later never changes what an old run's results mean.
    run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(analysis_run)")}
    # name: the run's own, unique (among live runs) and renamable title.
    # name_auto: still the placeholder from a run that created its own prompt,
    # so the AI-generated prompt title replaces it unless the user renamed first.
    # include_retracted: whether the run scores retracted papers (new runs leave them
    # out unless asked). Runs from before it existed scored everything, so they keep
    # doing so (DEFAULT 1); a new run always sets it.
    for column, ddl in (
        ("prompt_id", "INTEGER"),
        ("examples_snapshot", "TEXT"),
        ("name", "TEXT"),
        ("name_auto", "INTEGER NOT NULL DEFAULT 0"),
        ("include_retracted", "INTEGER NOT NULL DEFAULT 1"),
        # max_usd: the most the run may spend scoring (NULL = no limit, as for every run
        # from before it existed). Checked before each chunk, so a run can pass it by up
        # to one chunk.
        ("max_usd", "REAL"),
        # limit_step: the limit the run was created with, which Resume adds to max_usd each
        # time the limit stops the run. NULL on older runs (their max_usd is used instead).
        ("limit_step", "REAL"),
    ):
        if column not in run_columns:
            conn.execute(f"ALTER TABLE analysis_run ADD COLUMN {column} {ddl}")
            conn.commit()

    # Runs from before saved prompts existed get a prompt made from their
    # grading text. New runs always set prompt_id, so a NULL one is legacy.
    # If every run that used the text is already deleted, the prompt is made
    # hidden too, so a deleted run doesn't resurface as a listed prompt.
    legacy = conn.execute(
        """
        SELECT grading_prompt, MIN(created_at) AS created_at,
               SUM(CASE WHEN deleted_at IS NULL THEN 1 ELSE 0 END) AS live_runs
        FROM analysis_run WHERE prompt_id IS NULL GROUP BY grading_prompt
        """
    ).fetchall()
    for row in legacy:
        cur = conn.execute(
            """
            INSERT INTO prompt (name, description, title_pending, created_at, updated_at, deleted_at)
            VALUES (?, ?, 0, ?, ?, ?)
            """,
            (
                _placeholder_title(row["grading_prompt"]),
                row["grading_prompt"],
                row["created_at"],
                row["created_at"],
                None if row["live_runs"] else _now(),
            ),
        )
        conn.execute(
            "UPDATE analysis_run SET prompt_id = ? WHERE prompt_id IS NULL AND grading_prompt = ?",
            (cur.lastrowid, row["grading_prompt"]),
        )
    if legacy:
        conn.commit()

    # Runs from before they had their own name start from their prompt's name,
    # made unique in the order the runs were created. Deleted runs are kept
    # out of the uniqueness check, so they just take the plain name.
    unnamed = conn.execute(
        """
        SELECT run.id, run.grading_prompt, run.deleted_at, pr.name AS prompt_name
        FROM analysis_run run LEFT JOIN prompt pr ON pr.id = run.prompt_id
        WHERE run.name IS NULL
        ORDER BY run.created_at, run.id
        """
    ).fetchall()
    for row in unnamed:
        base = row["prompt_name"] or _placeholder_title(row["grading_prompt"])
        name = (
            _unique_run_name(conn, base, row["id"])
            if row["deleted_at"] is None
            else " ".join(base.split())[:MAX_RUN_NAME_CHARS] or "Untitled"
        )
        conn.execute("UPDATE analysis_run SET name = ? WHERE id = ?", (name, row["id"]))
    if unnamed:
        conn.commit()

    # Jobs stopped before the stop message was shortened keep the wording they were saved with;
    # give them the current one, so every stopped job reads the same.
    conn.execute(
        "UPDATE job SET error = ? WHERE error IN (?, ?)",
        (
            STOPPED_BY_USER,
            "Stopped. What was finished is kept; resume it to carry on.",
            "Stopped by user. What was finished is kept.",
        ),
    )
    conn.commit()


def _backfill_title_keys(conn):
    """Give every paper from before title_key existed its key, in batches. A
    paper with no usable title gets '' (not NULL), so it is not revisited."""
    while True:
        rows = conn.execute("SELECT id, title FROM paper WHERE title_key IS NULL LIMIT 1000").fetchall()
        if not rows:
            return
        conn.executemany(
            "UPDATE paper SET title_key = ? WHERE id = ?",
            [(title_key(row["title"]), row["id"]) for row in rows],
        )
        conn.commit()


def _create_indexes(conn):
    for statement in (
        "CREATE INDEX IF NOT EXISTS idx_paper_doi ON paper(lower(doi))",
        "CREATE INDEX IF NOT EXISTS idx_paper_title_key ON paper(title_key)",
        "CREATE INDEX IF NOT EXISTS idx_dataset_paper_paper ON dataset_paper(paper_id)",
        "CREATE INDEX IF NOT EXISTS idx_llm_call_run ON llm_call(run_id)",
        "CREATE INDEX IF NOT EXISTS idx_llm_call_dataset ON llm_call(dataset_id)",
        "CREATE INDEX IF NOT EXISTS idx_prompt_example_paper ON prompt_example(paper_id)",
        "CREATE INDEX IF NOT EXISTS idx_job_status ON job(status)",
        "CREATE INDEX IF NOT EXISTS idx_job_dataset ON job(dataset_id)",
        "CREATE INDEX IF NOT EXISTS idx_job_run ON job(run_id)",
        "CREATE INDEX IF NOT EXISTS idx_job_dedupe ON job(dedupe_key)",
    ):
        conn.execute(statement)
    conn.commit()


def _backfill_paper_sources(conn):
    """Record the source of every paper in a dataset that searched one source only, once, for
    a database from before dataset_paper_source. That is exact: its searches and checks only
    ever used that source. A dataset that searched several is left without rows, since which
    of them found each paper was never recorded (paper.source is the first source that ever
    found the paper, in any dataset, so it would be a guess). Deleted datasets are included:
    they can be restored. Caller commits."""
    rows = conn.execute("SELECT id, sources FROM dataset").fetchall()
    for row in rows:
        sources = _dataset_sources(row["sources"])
        if not isinstance(sources, list) or len(sources) != 1 or not isinstance(sources[0], str):
            continue
        conn.execute(
            "INSERT OR IGNORE INTO dataset_paper_source (dataset_id, paper_id, source) "
            "SELECT dataset_id, paper_id, ? FROM dataset_paper WHERE dataset_id = ?",
            (sources[0], row["id"]),
        )


def _keep_copy_before_upgrade(conn, old_version):
    """Copy the database (as it is, before any migration touches it) next to the
    original, once, so the first launch after an upgrade can never cost the user
    their data. Never overwritten or deleted by the app."""
    copy = DB_PATH.with_name(f"{DB_PATH.name}.pre-upgrade-{old_version}-to-{SCHEMA_VERSION}")
    if copy.exists():
        return
    temp = copy.with_name(copy.name + ".partial")
    temp.unlink(missing_ok=True)
    target = sqlite3.connect(str(temp))
    try:
        conn.backup(target)
    finally:
        target.close()
    os.replace(temp, copy)


def _ensure_ready():
    """Create, upgrade and tune the database once per process (and again if
    DB_PATH changes, which tests do). Routes never run migrations themselves."""
    global _ready_for
    if _ready_for == DB_PATH and DB_PATH.exists():
        return
    with _INIT_LOCK:
        if _ready_for == DB_PATH and DB_PATH.exists():
            return
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        had_data = DB_PATH.exists() and DB_PATH.stat().st_size > 0
        conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise DatabaseTooNew(
                    "This data was made by a newer version of Lit Review. Please update Lit Review to open it."
                )
            if had_data and version < SCHEMA_VERSION:
                _keep_copy_before_upgrade(conn, version)
            conn.executescript(_SCHEMA)
            _migrate(conn)
            if version < _PAPER_SOURCES_VERSION:
                _backfill_paper_sources(conn)
            _create_indexes(conn)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
            # Foreign keys are enforced from here on. Rows an older version left
            # dangling are reported, never repaired behind the user's back.
            orphans = conn.execute("PRAGMA foreign_key_check").fetchall()
            if orphans:
                logging.getLogger(__name__).warning(
                    "The database has %d rows that point at missing rows (left as they are).", len(orphans)
                )
        finally:
            conn.close()
        _ready_for = DB_PATH


def _connect():
    _ensure_ready()
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_ready():
    """Create the data folder and database now (and bring an older database up to
    date), so a folder that cannot be used fails here, at launch, where it can be
    explained, instead of as an error on the first request. Raises OSError or
    sqlite3.Error."""
    _ensure_ready()


def _backfill_abstract_if_blank(conn, paper_id, existing_abstract, new_abstract):
    """Shared by both of _get_or_create_paper()'s "found an existing row"
    branches (the initial dedupe-key lookup, and the lost-an-insert-race
    fallback) - never overwrites an existing non-blank abstract, only fills
    a gap. Caller commits; this only executes the UPDATE when needed."""
    if not (existing_abstract or "").strip() and new_abstract and new_abstract.strip():
        conn.execute("UPDATE paper SET abstract = ? WHERE id = ?", (new_abstract, paper_id))


def _update_known_paper(conn, paper_id, result):
    """What a paper seen again can add to the row already stored. A citation count only
    ever grows, and a source that has none (PubMed reports 0) must never lower what
    another reported. A retraction is never undone by a source that does not know of it,
    and the kind of work is filled in only if it was not known."""
    new_count = result.get("citation_count")
    if isinstance(new_count, int) and not isinstance(new_count, bool) and new_count > 0:
        conn.execute(
            "UPDATE paper SET citation_count = ? WHERE id = ? AND ? > COALESCE(citation_count, 0)",
            (new_count, paper_id, new_count),
        )
    if result.get("is_retracted") is True:
        conn.execute("UPDATE paper SET is_retracted = 1 WHERE id = ? AND COALESCE(is_retracted, 0) = 0", (paper_id,))
    elif result.get("is_retracted") is False:
        conn.execute("UPDATE paper SET is_retracted = 0 WHERE id = ? AND is_retracted IS NULL", (paper_id,))
    if result.get("work_type"):
        conn.execute("UPDATE paper SET work_type = ? WHERE id = ? AND work_type IS NULL", (result["work_type"], paper_id))


def _get_or_create_paper(conn, result):
    """One paper's lookup-then-insert on an open connection, without committing
    (see get_or_create_papers, which holds _LOCK and commits once)."""
    key = dedupe_key(result)
    row = None
    if key[0] == "doi":
        row = conn.execute("SELECT id, abstract FROM paper WHERE lower(doi) = ?", (key[1],)).fetchone()
    elif key[0] == "title":
        row = conn.execute(
            "SELECT id, abstract FROM paper WHERE doi IS NULL AND title_key = ? "
            "AND (year IS ? OR year = ?) ORDER BY id LIMIT 1",
            (key[1], key[2], key[2]),
        ).fetchone()
    if row:
        _backfill_abstract_if_blank(conn, row["id"], row["abstract"], result.get("abstract"))
        _update_known_paper(conn, row["id"], result)
        return row["id"]

    cur = conn.execute(
        """
        INSERT INTO paper
            (source, source_id, doi, title, title_key, abstract, year, publication_date,
             citation_count, venue, authors, url, is_review, is_retracted, work_type, first_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source, source_id) DO NOTHING
        """,
        (
            result.get("source", "openalex"),
            result["id"],
            result.get("doi"),
            result.get("title"),
            title_key(result.get("title")),
            result.get("abstract"),
            result.get("year"),
            result.get("publication_date"),
            result.get("citation_count", 0),
            result.get("venue"),
            json.dumps(result.get("authors") or []),
            safe_url(result.get("url")),
            int(bool(result.get("is_review"))),
            None if result.get("is_retracted") is None else int(bool(result["is_retracted"])),
            result.get("work_type") or None,
            _now(),
        ),
    )
    if cur.rowcount:
        return cur.lastrowid
    # The same source id is already stored under a different dedupe key (its
    # title or DOI changed since): use that row. The abstract backfill applies
    # here too, so a more complete copy is not dropped just because it came second.
    row = conn.execute(
        "SELECT id, abstract FROM paper WHERE source = ? AND source_id = ?",
        (result.get("source", "openalex"), result["id"]),
    ).fetchone()
    _backfill_abstract_if_blank(conn, row["id"], row["abstract"], result.get("abstract"))
    _update_known_paper(conn, row["id"], result)
    return row["id"]


def get_or_create_papers(results):
    """Insert each paper (in the shape openalex._work_to_result() returns) that has
    no matching row yet, and return every paper's row id, in input order. All in
    one transaction, so a search of thousands of papers is one commit, and one
    that fails part way leaves nothing behind.

    Matching follows the same rule openalex.dedupe() applies in-memory: DOI first,
    else normalized (title, year) - not expressible as a single UNIQUE
    constraint, so it's a lookup-then-insert done under _LOCK. A paper repeated
    within `results` matches the row its first occurrence inserted.

    If a matching row already exists but has no abstract, and this occurrence
    of the paper does, backfill it - the same paper can turn up more than
    once (different expanded queries in one search, or different source
    databases) and whichever occurrence is seen first otherwise wins
    forever, even if a later one is more complete. Abstracts are stored as
    '' (not NULL) when OpenAlex has none (openalex.reconstruct_abstract()
    returns '' for a missing/empty abstract_inverted_index) - a blank check
    has to treat both as "missing", not just NULL, or this would never
    trigger. Never overwrites an existing non-blank abstract with a
    different one - this only fills a gap, it doesn't reconcile conflicts."""
    with _LOCK, closing(_connect()) as conn:
        ids = [_get_or_create_paper(conn, result) for result in results]
        conn.commit()
        return ids


def get_or_create_paper(result):
    """get_or_create_papers() for one paper."""
    return get_or_create_papers([result])[0]


def _paper_row_to_dict(row):
    paper = {
        "id": row["paper_id"] if "paper_id" in row.keys() else row["id"],
        "title": row["title"],
        "abstract": row["abstract"],
        "year": row["year"],
        "publication_date": row["publication_date"] if "publication_date" in row.keys() else None,
        "citation_count": row["citation_count"],
        "doi": row["doi"],
        "url": row["url"],
        "venue": row["venue"],
        "authors": json.loads(row["authors"]),
        "is_review": bool(row["is_review"]),
    }
    # Which source it was first found in (used by the export).
    if "source" in row.keys():
        paper["source"] = row["source"]
    # Left out (not False) when the row lacks the column, like the flags below.
    if "is_retracted" in row.keys():
        paper["is_retracted"] = bool(row["is_retracted"])
        paper["work_type"] = row["work_type"]
    # A per-dataset flag, so only set for rows read through dataset_paper. Left
    # out otherwise (not False), so a paper edit's response can't overwrite the
    # page's existing excluded state when merged into it.
    if "excluded_at" in row.keys():
        paper["excluded"] = bool(row["excluded_at"])
    # When the paper joined this dataset (read through dataset_paper only).
    if "added_at" in row.keys():
        paper["added_at"] = row["added_at"]
    # Whether an abstract lookup has already completed for this paper. Left out
    # (not False) when the row doesn't carry the column, for the same reason.
    if "abstract_checked_at" in row.keys():
        paper["abstract_checked"] = row["abstract_checked_at"] is not None
    # Global to the paper. Left out (not False) when the row lacks the column,
    # for the same reason.
    if "read_at" in row.keys():
        paper["read"] = row["read_at"] is not None
    # Which sources found the paper for this dataset (or this run's datasets): read only
    # through get_dataset_papers and get_run_results. Left out otherwise, so a paper edit's
    # response does not clear the labels the page shows.
    if "found_in" in row.keys():
        paper["found_in"] = sorted(set(row["found_in"].split(","))) if row["found_in"] else []
    return paper


def get_paper(paper_id):
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM paper WHERE id = ?", (paper_id,)).fetchone()
        return _paper_row_to_dict(row) if row else None


# Fields the user is allowed to hand-edit - the paper table's identity
# columns (source, source_id, first_seen_at) and the DOI (the key papers are
# matched on across searches) are deliberately excluded.
EDITABLE_PAPER_FIELDS = {"title", "abstract", "year", "citation_count", "venue", "url", "authors"}


def update_paper(paper_id, fields):
    """Partial update of an existing paper row - lets the user correct or
    fill in data OpenAlex didn't have, most commonly a missing abstract
    (papers are shared globally across every dataset that pulled them in,
    so an edit here is visible everywhere that paper appears, which is the
    point - one corrected copy, not one per dataset). Unknown keys are
    silently ignored; only EDITABLE_PAPER_FIELDS may be touched."""
    updates = {k: v for k, v in fields.items() if k in EDITABLE_PAPER_FIELDS}
    if not updates:
        return
    if "authors" in updates:
        updates["authors"] = json.dumps(updates["authors"] or [])
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    if "title" in updates:
        set_clause += ", title_key = ?"
        updates["title_key"] = title_key(updates["title"])
    with _LOCK, closing(_connect()) as conn:
        conn.execute(f"UPDATE paper SET {set_clause} WHERE id = ?", (*updates.values(), paper_id))
        if "year" in updates:
            # Sorting and the dataset's date range prefer the full publication
            # date, so one that contradicts the corrected year is cleared and the
            # year is used instead. Only this paper, only when the user saves it.
            conn.execute(
                "UPDATE paper SET publication_date = NULL WHERE id = ? AND publication_date IS NOT NULL "
                "AND year IS NOT NULL AND substr(publication_date, 1, 4) != CAST(year AS TEXT)",
                (paper_id,),
            )
        conn.commit()


def set_paper_read(paper_id, read):
    """Mark a paper read or unread. Global to the paper, so it shows in every
    dataset and run containing it. Returns False if the paper doesn't exist."""
    with _LOCK, closing(_connect()) as conn:
        cur = conn.execute(
            "UPDATE paper SET read_at = ? WHERE id = ?",
            (_now() if read else None, paper_id),
        )
        conn.commit()
        return cur.rowcount > 0


def get_dataset_papers_missing_abstract(dataset_id):
    """(id, doi, checked, title) of each non-excluded paper in the dataset with
    a blank abstract; doi may be None, and checked is whether a lookup already
    completed for it without finding one. Excluded papers are left alone,
    since they won't be scored and a lookup would only spend API quota."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.doi, p.abstract_checked_at IS NOT NULL AS checked, p.title
            FROM dataset_paper dp
            JOIN paper p ON p.id = dp.paper_id
            WHERE dp.dataset_id = ? AND dp.excluded_at IS NULL
              AND (p.abstract IS NULL OR TRIM(p.abstract) = '')
            ORDER BY p.id
            """,
            (dataset_id,),
        ).fetchall()
        return [(row["id"], row["doi"], bool(row["checked"]), row["title"]) for row in rows]


def mark_abstract_checked(paper_id):
    with _LOCK, closing(_connect()) as conn:
        conn.execute("UPDATE paper SET abstract_checked_at = ? WHERE id = ?", (_now(), paper_id))
        conn.commit()


def get_abstract_answers(paper_ids):
    """{paper_id: set of abstract source ids that already answered "no abstract" for it}
    for the papers that have any."""
    answers = {}
    with closing(_connect()) as conn:
        for start in range(0, len(paper_ids), 500):
            batch = list(paper_ids[start : start + 500])
            marks = ",".join("?" * len(batch))
            for row in conn.execute(
                f"SELECT id, abstract_answered FROM paper WHERE id IN ({marks}) AND abstract_answered IS NOT NULL",
                batch,
            ):
                try:
                    sources = json.loads(row["abstract_answered"])
                except ValueError:
                    continue
                if isinstance(sources, list) and sources:
                    answers[row["id"]] = {s for s in sources if isinstance(s, str)}
    return answers


def add_abstract_answers(paper_id, sources):
    """Remember that these abstract sources answered "no abstract" for the paper (added to
    those already recorded)."""
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute("SELECT abstract_answered FROM paper WHERE id = ?", (paper_id,)).fetchone()
        if row is None:
            return
        try:
            known = set(json.loads(row["abstract_answered"] or "[]"))
        except (ValueError, TypeError):
            known = set()
        merged = sorted(known | set(sources))
        conn.execute("UPDATE paper SET abstract_answered = ? WHERE id = ?", (json.dumps(merged), paper_id))
        conn.commit()


def clear_abstract_checked():
    """Forget which papers an abstract lookup already gave up on, so the next
    lookup tries them all again. Called when a new lookup API key is saved,
    since a source that couldn't be asked before now can be."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute("UPDATE paper SET abstract_checked_at = NULL WHERE abstract_checked_at IS NOT NULL")
        conn.commit()


def set_paper_abstract_if_blank(paper_id, abstract, source):
    """Fill a blank abstract and record where it came from. Never overwrites
    one that's there (the user may have typed one in since the lookup
    started). Returns whether it was written."""
    with _LOCK, closing(_connect()) as conn:
        cur = conn.execute(
            "UPDATE paper SET abstract = ?, abstract_source = ? "
            "WHERE id = ? AND (abstract IS NULL OR TRIM(abstract) = '')",
            (abstract, source, paper_id),
        )
        conn.commit()
        return cur.rowcount > 0


def _dataset_sources(raw):
    """A dataset's source ids from its stored JSON; OpenAlex for datasets that
    predate the column."""
    try:
        sources = json.loads(raw) if raw else None
    except ValueError:
        sources = None
    return sources or ["openalex"]


def create_dataset(
    verbose_query,
    expanded_queries,
    from_date=None,
    to_date=None,
    name=None,
    sources=None,
    retrieval=None,
    search_limit=None,
):
    """from_date and to_date are the search's "YYYY-MM-DD" publication date bounds. name is the short title (AI-written at expansion time); without one, the
    first few words of the topic stand in. sources are the paper source ids it
    was retrieved from (default OpenAlex). retrieval is how complete each search was
    (a JSON-serializable list, see app.create_dataset)."""
    with _LOCK, closing(_connect()) as conn:
        dataset_id = _insert_dataset(
            conn, verbose_query, expanded_queries, from_date, to_date, name, sources, retrieval, search_limit
        )
        conn.commit()
        return dataset_id


def _insert_dataset(
    conn, verbose_query, expanded_queries, from_date, to_date, name, sources, retrieval, search_limit
):
    """The dataset row, on an open connection, without committing."""
    name = (name or "").strip() or _placeholder_title(verbose_query)
    cur = conn.execute(
        """
        INSERT INTO dataset
            (name, verbose_query, from_year, to_year, from_date, to_date, expanded_queries, sources,
             retrieval, search_limit, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            name,
            verbose_query,
            int(from_date[:4]) if from_date else None,
            int(to_date[:4]) if to_date else None,
            from_date,
            to_date,
            json.dumps(expanded_queries),
            json.dumps(sources or ["openalex"]),
            json.dumps(retrieval) if retrieval is not None else None,
            search_limit,
            _now(),
        ),
    )
    return cur.lastrowid


def create_pending_dataset(verbose_query, from_date, to_date, sources, search_limit):
    """The placeholder a queued search is shown as: no papers, not offered for evaluating, until
    complete_dataset. Returns the dataset id."""
    with _LOCK, closing(_connect()) as conn:
        dataset_id = _insert_dataset(conn, verbose_query, [], from_date, to_date, None, sources, None, search_limit)
        conn.execute("UPDATE dataset SET pending = 1 WHERE id = ?", (dataset_id,))
        conn.commit()
        return dataset_id


def set_pending_dataset_queries(dataset_id, expanded_queries, name):
    """The expanded queries and AI-written title, as soon as they exist, so the card shows the
    title while the papers are still being fetched."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            "UPDATE dataset SET expanded_queries = ?, name = COALESCE(NULLIF(?, ''), name) WHERE id = ? AND pending = 1",
            (json.dumps(expanded_queries), (name or "").strip(), dataset_id),
        )
        conn.commit()


def complete_dataset(dataset_id, candidates, retrieval):
    """A pending dataset's finished retrieval, as one unit: its papers (in the shape
    openalex._work_to_result() returns), their membership and how complete each search was. A failure
    part way leaves it pending with no papers. Returns False if it is gone or already complete."""
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute("SELECT pending FROM dataset WHERE id = ? AND deleted_at IS NULL", (dataset_id,)).fetchone()
        if row is None or not row["pending"]:
            return False
        paper_ids = [_get_or_create_paper(conn, candidate) for candidate in candidates]
        _insert_dataset_papers(conn, dataset_id, paper_ids)
        _insert_candidate_sources(conn, dataset_id, paper_ids, candidates)
        conn.execute(
            "UPDATE dataset SET pending = 0, retrieval = ? WHERE id = ?",
            (json.dumps(retrieval) if retrieval is not None else None, dataset_id),
        )
        conn.commit()
        return True


def pending_dataset_ids(dataset_ids):
    """Which of these datasets are still waiting for their search to finish."""
    ids = list(dataset_ids)
    if not ids:
        return []
    with closing(_connect()) as conn:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(f"SELECT id FROM dataset WHERE pending = 1 AND id IN ({marks})", ids).fetchall()
        return [row["id"] for row in rows]


def save_retrieved_dataset(
    verbose_query,
    expanded_queries,
    candidates,
    usage,
    from_date=None,
    to_date=None,
    name=None,
    sources=None,
    retrieval=None,
    search_limit=None,
):
    """Save a finished retrieval as one unit: the dataset, the cost of the query
    expansion that produced it, its papers (in the shape openalex._work_to_result()
    returns) and their membership. All in one transaction, so a failure part way
    leaves no half-made dataset (an empty one, or a cost with no dataset) behind,
    and a retry starts clean. Returns the dataset id."""
    with _LOCK, closing(_connect()) as conn:
        dataset_id = _insert_dataset(
            conn, verbose_query, expanded_queries, from_date, to_date, name, sources, retrieval, search_limit
        )
        _insert_llm_call(conn, "query_expansion", usage.provider, usage.model, usage, dataset_id=dataset_id)
        paper_ids = [_get_or_create_paper(conn, candidate) for candidate in candidates]
        _insert_dataset_papers(conn, dataset_id, paper_ids)
        _insert_candidate_sources(conn, dataset_id, paper_ids, candidates)
        conn.commit()
        return dataset_id


def _insert_dataset_papers(conn, dataset_id, paper_ids):
    now = _now()
    conn.executemany(
        "INSERT OR IGNORE INTO dataset_paper (dataset_id, paper_id, added_at) VALUES (?, ?, ?)",
        [(dataset_id, paper_id, now) for paper_id in paper_ids],
    )


def _insert_paper_sources(conn, dataset_id, paper_id, sources):
    """Record that these source ids found the paper for this dataset (kept if already there)."""
    conn.executemany(
        "INSERT OR IGNORE INTO dataset_paper_source (dataset_id, paper_id, source) VALUES (?, ?, ?)",
        [(dataset_id, paper_id, source) for source in sources if isinstance(source, str) and source],
    )


def _insert_candidate_sources(conn, dataset_id, paper_ids, candidates):
    """Each candidate's `found_in` (the search source ids that kept it, set by
    app._run_searches), for the paper row it was saved as. Never `result["source"]`: Elsevier's
    results say "scopus", and it is the first source of the merged copy, not all of them."""
    for paper_id, candidate in zip(paper_ids, candidates):
        _insert_paper_sources(conn, dataset_id, paper_id, candidate.get("found_in") or [])


def save_refresh(dataset_id, candidates, refresh):
    """Add what a "check for new papers" found to the dataset, as one unit: the papers
    (in the shape openalex._work_to_result() returns), their membership, and the
    dataset's `last_refresh` record (`refresh` is a JSON-serializable dict; the time,
    which new papers are stamped with too, and the number of new papers are added to
    it). A paper already in the dataset is left exactly as it is (excluded and read
    states included). Returns the ids of the papers that were new to the dataset."""
    with _LOCK, closing(_connect()) as conn:
        now = _now()
        new_ids = []
        new = set()
        for candidate in candidates:
            paper_id = _get_or_create_paper(conn, candidate)
            cur = conn.execute(
                "INSERT OR IGNORE INTO dataset_paper (dataset_id, paper_id, added_at) VALUES (?, ?, ?)",
                (dataset_id, paper_id, now),
            )
            if cur.rowcount:
                new_ids.append(paper_id)
                new.add(paper_id)
            # Only for papers new to the dataset (the check already dropped held ones, see
            # app._keep_new); a paper listed twice under different keys gets both copies' sources.
            if paper_id in new:
                _insert_paper_sources(conn, dataset_id, paper_id, candidate.get("found_in") or [])
        record = {**refresh, "at": now, "new_count": len(new_ids)}
        conn.execute("UPDATE dataset SET last_refresh = ? WHERE id = ?", (json.dumps(record), dataset_id))
        conn.commit()
        return new_ids


def known_in_dataset(dataset_id, results):
    """The `dedupe_key` of each result that is already in the dataset, excluded papers
    included (a paper the user removed must not come back as new). Read-only. Follows
    `_get_or_create_paper` exactly: the stored paper a result would be merged into (DOI,
    else normalized title and year among papers with no DOI, else the source's own id;
    the lowest id if there are copies) is what must be in the dataset."""
    keys = {dedupe_key(result) for result in results}
    # SQLite allows at least 999 parameters; a batch leaves room for the extras.
    batch = 500

    def chunks(values):
        values = list(values)
        for i in range(0, len(values), batch):
            chunk = values[i : i + batch]
            yield chunk, ",".join("?" * len(chunk))

    merged_into = {}  # key -> the stored paper's id
    with closing(_connect()) as conn:
        for chunk, marks in chunks(k[1] for k in keys if k[0] == "doi"):
            rows = conn.execute(
                f"SELECT lower(doi), MIN(id) FROM paper WHERE lower(doi) IN ({marks}) GROUP BY lower(doi)", chunk
            )
            merged_into.update((("doi", doi), paper_id) for doi, paper_id in rows)
        by_title = {}
        for chunk, marks in chunks({k[1] for k in keys if k[0] == "title"}):
            rows = conn.execute(
                "SELECT title_key, year, MIN(id) FROM paper "
                f"WHERE doi IS NULL AND title_key IN ({marks}) GROUP BY title_key, year",
                chunk,
            )
            by_title.update(((title_key, year), paper_id) for title_key, year, paper_id in rows)
        for k in keys:
            if k[0] == "title" and (k[1], k[2]) in by_title:
                merged_into[k] = by_title[(k[1], k[2])]
        sources = {}
        for k in keys:
            if k[0] == "id":
                sources.setdefault(k[1], []).append(k[2])
        for source, source_ids in sources.items():
            for chunk, marks in chunks(source_ids):
                rows = conn.execute(
                    f"SELECT source_id, id FROM paper WHERE source = ? AND source_id IN ({marks})", (source, *chunk)
                )
                merged_into.update((("id", source, source_id), paper_id) for source_id, paper_id in rows)
        held = set()
        for chunk, marks in chunks(set(merged_into.values())):
            rows = conn.execute(
                f"SELECT paper_id FROM dataset_paper WHERE dataset_id = ? AND paper_id IN ({marks})",
                (dataset_id, *chunk),
            )
            held.update(row[0] for row in rows)
    return {k for k, paper_id in merged_into.items() if paper_id in held}


def add_papers_to_dataset(dataset_id, paper_ids, sources=None):
    """Add papers to a dataset directly (sample data and tests; searches use
    complete_dataset and save_refresh). `sources`, if given, is the source ids recorded as
    having found every one of them."""
    with _LOCK, closing(_connect()) as conn:
        _insert_dataset_papers(conn, dataset_id, paper_ids)
        for paper_id in paper_ids:
            _insert_paper_sources(conn, dataset_id, paper_id, sources or [])
        conn.commit()


def find_dataset(verbose_query, from_date=None, to_date=None, sources=None, search_limit=None, legacy_limit=None):
    """Look up an existing dataset with the same question + date filters +
    paper sources, so resubmitting an identical search reuses it instead of
    re-running expansion/retrieval (see PLAN.md's reuse-first rule for
    POST /api/datasets). The same topic searched in different sources is a
    different paper pool, so it isn't reused. Neither is the same topic searched with a
    different search limit; a dataset from before the limit was a choice (NULL) counts as
    having legacy_limit."""
    wanted = sorted(sources or ["openalex"])
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT id, sources FROM dataset
            WHERE verbose_query = ?
              AND deleted_at IS NULL
              AND COALESCE(pending, 0) = 0
              AND (from_date IS ? OR from_date = ?)
              AND (to_date IS ? OR to_date = ?)
              AND COALESCE(search_limit, ?) IS ?
            ORDER BY created_at DESC
            """,
            (verbose_query, from_date, from_date, to_date, to_date, legacy_limit, search_limit),
        ).fetchall()
        for row in rows:
            if sorted(_dataset_sources(row["sources"])) == wanted:
                return row["id"]
        return None


def list_datasets():
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT d.id, d.name, d.verbose_query, d.from_year, d.to_year, d.created_at,
                   COALESCE(d.pending, 0) AS pending,
                   -- When the dataset was last checked for new papers (NULL if never, or if
                   -- the record is unreadable: json_extract raises on malformed JSON, which
                   -- would fail the whole list over one bad row).
                   CASE WHEN json_valid(d.last_refresh) THEN json_extract(d.last_refresh, '$.at') END
                       AS updated_at,
                   COUNT(dp.paper_id) AS paper_count,
                   MIN(p.year) AS oldest_year,
                   MAX(p.year) AS newest_year,
                   MAX(p.publication_date) AS newest_publication_date,
                   (SELECT ai_api FROM llm_call
                     WHERE dataset_id = d.id AND run_id IS NULL AND purpose = 'query_expansion'
                     ORDER BY id DESC LIMIT 1) AS ai_api,
                   (SELECT ai_model FROM llm_call
                     WHERE dataset_id = d.id AND run_id IS NULL AND purpose = 'query_expansion'
                     ORDER BY id DESC LIMIT 1) AS ai_model
            FROM dataset d
            LEFT JOIN dataset_paper dp ON dp.dataset_id = d.id AND dp.excluded_at IS NULL
            LEFT JOIN paper p ON p.id = dp.paper_id
            WHERE d.deleted_at IS NULL
            GROUP BY d.id
            ORDER BY d.created_at DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]


def get_dataset(dataset_id, include_deleted=False):
    query = "SELECT * FROM dataset WHERE id = ?"
    if not include_deleted:
        query += " AND deleted_at IS NULL"
    with closing(_connect()) as conn:
        row = conn.execute(query, (dataset_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["expanded_queries"] = json.loads(d["expanded_queries"])
        d["sources"] = _dataset_sources(d.get("sources"))
        for column in ("retrieval", "last_refresh"):
            try:
                d[column] = json.loads(d[column]) if d.get(column) else None
            except ValueError:
                d[column] = None
        return d


def get_dataset_papers(dataset_id, include_excluded=False):
    query = """
        SELECT p.*, dp.paper_id, dp.excluded_at, dp.added_at,
               (SELECT group_concat(s.source) FROM dataset_paper_source s
                 WHERE s.dataset_id = dp.dataset_id AND s.paper_id = dp.paper_id) AS found_in
        FROM dataset_paper dp
        JOIN paper p ON p.id = dp.paper_id
        WHERE dp.dataset_id = ?
    """
    if not include_excluded:
        query += " AND dp.excluded_at IS NULL"
    with closing(_connect()) as conn:
        rows = conn.execute(query, (dataset_id,)).fetchall()
        return [_paper_row_to_dict(row) for row in rows]


def set_dataset_paper_excluded(dataset_id, paper_id, excluded):
    """Soft-exclude (or restore) a paper within one dataset. Returns False if
    the paper isn't in the dataset."""
    with _LOCK, closing(_connect()) as conn:
        cur = conn.execute(
            "UPDATE dataset_paper SET excluded_at = ? WHERE dataset_id = ? AND paper_id = ?",
            (_now() if excluded else None, dataset_id, paper_id),
        )
        conn.commit()
        return cur.rowcount > 0


def rename_dataset(dataset_id, name):
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            "UPDATE dataset SET name = ? WHERE id = ? AND deleted_at IS NULL", (name, dataset_id)
        )
        conn.commit()


def delete_dataset(dataset_id):
    """Soft-deletes only the dataset grouping. Runs that scored it are kept
    (they still list it by name), as are papers and LLM call logs."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            "UPDATE dataset SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
            (_now(), dataset_id),
        )
        conn.commit()


def rename_analysis_run(run_id, name):
    """Give a run a new name. Returns the saved (whitespace-normalized) name, or
    None if another live run already has it (case-insensitive). A rename also
    stops the AI prompt title from replacing the name later."""
    name = " ".join(name.split())
    with _LOCK, closing(_connect()) as conn:
        if _unique_run_name(conn, name, run_id) != name:
            return None
        conn.execute(
            "UPDATE analysis_run SET name = ?, name_auto = 0 WHERE id = ? AND deleted_at IS NULL",
            (name, run_id),
        )
        conn.commit()
        return name


def delete_analysis_run(run_id):
    """Soft delete, like datasets and prompts: the run is hidden everywhere but kept, with
    its scores, its dataset links and what it spent, in Deleted Items. There it can be
    restored (restore_from_trash); nothing in the app removes it for good."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            "UPDATE analysis_run SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL", (_now(), run_id)
        )
        conn.commit()


# Each example adds input tokens to every scoring chunk, so only the most
# recently added ones are sent to the judge.
EXAMPLE_LIMIT = 6


def _scoring_examples(conn, prompt_id):
    rows = conn.execute(
        """
        SELECT p.title, p.abstract, pe.score, pe.rationale
        FROM prompt_example pe
        JOIN paper p ON p.id = pe.paper_id
        WHERE pe.prompt_id = ?
        ORDER BY pe.created_at DESC, pe.id DESC
        LIMIT ?
        """,
        (prompt_id, EXAMPLE_LIMIT),
    ).fetchall()
    return [dict(row) for row in rows]


def get_scoring_inputs(prompt_id):
    """(description, examples) a run made from this saved prompt would be scored with, or
    None if there is no such live prompt. The same as create_analysis_run snapshots."""
    with closing(_connect()) as conn:
        prompt = conn.execute(
            "SELECT description FROM prompt WHERE id = ? AND deleted_at IS NULL", (prompt_id,)
        ).fetchone()
        if prompt is None:
            return None
        return prompt["description"], _scoring_examples(conn, prompt_id)


def create_analysis_run(
    dataset_ids, grading_prompt, ai_api, ai_model, prompt_id=None, include_retracted=False, max_usd=None
):
    """A run can span several datasets - scores the union of their papers in
    one pass. dataset_ids must be non-empty (validated by the caller).

    With prompt_id, the run uses that saved prompt: its description becomes the
    run's grading_prompt (a snapshot) and its current examples are snapshotted
    too. Without one, a new prompt is created from grading_prompt in the same
    transaction, with a placeholder name and title_pending set so the first
    scoring call supplies a real title. Retracted papers are left out of the run unless
    include_retracted (kept on the run, so resuming it applies the same rule). `max_usd` is
    the most the run may spend scoring, or None for no limit; it is also kept as the run's
    `limit_step`, what each Resume past the limit adds."""
    with _LOCK, closing(_connect()) as conn:
        now = _now()
        # The run's name starts as its prompt's. For a new prompt that is only a
        # placeholder until the AI title arrives, so name_auto lets that title
        # replace it (see set_generated_prompt_title).
        if prompt_id is None:
            prompt_name = _placeholder_title(grading_prompt)
            cur = conn.execute(
                """
                INSERT INTO prompt (name, description, title_pending, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                """,
                (prompt_name, grading_prompt, now, now),
            )
            prompt_id = cur.lastrowid
            examples = []
            name_auto = 1
        else:
            prompt = conn.execute(
                "SELECT name, description FROM prompt WHERE id = ?", (prompt_id,)
            ).fetchone()
            grading_prompt = prompt["description"]
            prompt_name = prompt["name"]
            examples = _scoring_examples(conn, prompt_id)
            name_auto = 0
        cur = conn.execute(
            """
            INSERT INTO analysis_run
                (grading_prompt, ai_api, ai_model, status, created_at, prompt_id, examples_snapshot,
                 name, name_auto, include_retracted, max_usd, limit_step)
            VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                grading_prompt, ai_api, ai_model, now, prompt_id, json.dumps(examples),
                _unique_run_name(conn, prompt_name), name_auto, int(bool(include_retracted)), max_usd,
                max_usd,
            ),
        )
        run_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO analysis_run_dataset (run_id, dataset_id) VALUES (?, ?)",
            [(run_id, dataset_id) for dataset_id in dataset_ids],
        )
        conn.commit()
        return run_id


def get_run_datasets(run_id):
    """The datasets feeding a run, for display (e.g. "built from: X, Y")."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT d.id, d.name, d.verbose_query, d.created_at,
                   (d.deleted_at IS NOT NULL) AS deleted
            FROM analysis_run_dataset ard
            JOIN dataset d ON d.id = ard.dataset_id
            WHERE ard.run_id = ?
            ORDER BY d.created_at
            """,
            (run_id,),
        ).fetchall()
        return [{**row, "deleted": bool(row["deleted"])} for row in map(dict, rows)]




def list_all_runs():
    """All runs with their linked dataset names, status, and cost, for the
    Results list page."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            f"""
            SELECT run.id, run.name, run.grading_prompt, run.ai_api, run.ai_model, run.status,
                   run.created_at, run.completed_at, run.prompt_id, pr.name AS prompt_name,
                   json_group_array(json_object('id', d.id, 'name', d.name, 'created_at', d.created_at)) AS datasets,
                   (SELECT COUNT(*) FROM (
                        {_included_papers_sql("run.id", "run.include_retracted")}
                   )) AS paper_count,
                   -- Included papers with no result yet: what "Incomplete" means. Not the
                   -- run's status, which can lag (still "running" after the last unscored
                   -- papers were excluded) or be stale (a "completed" run whose papers came back).
                   (SELECT COUNT(*) FROM (
                        {_included_papers_sql("run.id", "run.include_retracted")}
                   ) included
                   LEFT JOIN analysis_result ar ON ar.run_id = run.id AND ar.paper_id = included.paper_id
                   WHERE ar.id IS NULL) AS unscored_count,
                   (SELECT COALESCE(SUM(usd), 0) FROM llm_call WHERE run_id = run.id)
                   + (SELECT COALESCE(SUM(usd), 0) FROM llm_call
                        WHERE run_id IS NULL
                          AND dataset_id IN (
                              SELECT dataset_id FROM analysis_run_dataset WHERE run_id = run.id
                          )) AS cost
            FROM analysis_run run
            JOIN analysis_run_dataset ard ON ard.run_id = run.id
            JOIN dataset d ON d.id = ard.dataset_id
            LEFT JOIN prompt pr ON pr.id = run.prompt_id
            WHERE run.deleted_at IS NULL
            GROUP BY run.id
            ORDER BY run.created_at DESC
            """
        ).fetchall()
        runs = []
        for row in rows:
            run = dict(row)
            run["datasets"] = json.loads(run["datasets"])
            runs.append(run)
        return runs


def get_analysis_run(run_id, include_deleted=False):
    query = "SELECT * FROM analysis_run WHERE id = ?"
    if not include_deleted:
        query += " AND deleted_at IS NULL"
    with closing(_connect()) as conn:
        row = conn.execute(query, (run_id,)).fetchone()
        if not row:
            return None
        run = dict(row)
        run["examples_snapshot"] = json.loads(run["examples_snapshot"] or "[]")
        return run


def get_run_result(run_id, paper_id):
    """One scored paper's score and reasoning in a run, or None if unscored."""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT score, rationale FROM analysis_result WHERE run_id = ? AND paper_id = ?",
            (run_id, paper_id),
        ).fetchone()
        return dict(row) if row else None


# Prompts

def create_prompt(name, description):
    with _LOCK, closing(_connect()) as conn:
        now = _now()
        cur = conn.execute(
            "INSERT INTO prompt (name, description, title_pending, created_at, updated_at) VALUES (?, ?, 0, ?, ?)",
            (name, description, now, now),
        )
        conn.commit()
        return cur.lastrowid


def list_prompts():
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT pr.id, pr.name, pr.description, pr.created_at, pr.updated_at,
                   (SELECT COUNT(*) FROM prompt_example pe WHERE pe.prompt_id = pr.id) AS example_count
            FROM prompt pr
            WHERE pr.deleted_at IS NULL
            ORDER BY pr.updated_at DESC, pr.id DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]


def get_prompt(prompt_id, include_deleted=False):
    query = "SELECT * FROM prompt WHERE id = ?"
    if not include_deleted:
        query += " AND deleted_at IS NULL"
    with closing(_connect()) as conn:
        row = conn.execute(query, (prompt_id,)).fetchone()
        return dict(row) if row else None


def update_prompt(prompt_id, name, description):
    """Saving any edit also clears title_pending, so a title the user just set
    can never be overwritten by the AI-generated one."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            """
            UPDATE prompt SET name = ?, description = ?, title_pending = 0, updated_at = ?
            WHERE id = ? AND deleted_at IS NULL
            """,
            (name, description, _now(), prompt_id),
        )
        conn.commit()


def set_generated_prompt_title(prompt_id, title):
    """Applies the AI's title only while the prompt is still awaiting one
    (title_pending), and clears the flag either way."""
    with _LOCK, closing(_connect()) as conn:
        if title:
            cur = conn.execute(
                "UPDATE prompt SET name = ? WHERE id = ? AND title_pending = 1",
                (title, prompt_id),
            )
            if cur.rowcount:
                # The run that made this prompt is still on its placeholder
                # name unless the user already renamed it.
                for run in conn.execute(
                    "SELECT id FROM analysis_run WHERE prompt_id = ? AND name_auto = 1", (prompt_id,)
                ).fetchall():
                    conn.execute(
                        "UPDATE analysis_run SET name = ? WHERE id = ?",
                        (_unique_run_name(conn, title, run["id"]), run["id"]),
                    )
        conn.execute("UPDATE analysis_run SET name_auto = 0 WHERE prompt_id = ?", (prompt_id,))
        conn.execute("UPDATE prompt SET title_pending = 0 WHERE id = ?", (prompt_id,))
        conn.commit()


def delete_prompt(prompt_id):
    """Soft delete. Runs keep their own snapshot of the prompt and examples."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            "UPDATE prompt SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
            (_now(), prompt_id),
        )
        conn.commit()


def list_prompt_examples(prompt_id):
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            -- The run an example was marked from, only while that run can still be opened: a
            -- deleted run's page is gone, so its link would lead nowhere.
            SELECT pe.id, pe.paper_id, r.id AS source_run_id, pe.score, pe.rationale, pe.created_at,
                   p.title, p.year
            FROM prompt_example pe
            JOIN paper p ON p.id = pe.paper_id
            LEFT JOIN analysis_run r ON r.id = pe.source_run_id AND r.deleted_at IS NULL
            WHERE pe.prompt_id = ?
            ORDER BY pe.created_at DESC, pe.id DESC
            """,
            (prompt_id,),
        ).fetchall()
        return [dict(row) for row in rows]


def add_prompt_example(prompt_id, paper_id, run_id, score, rationale):
    """Marking a paper that is already an example replaces the old one (newest
    score and reasoning win)."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            """
            INSERT INTO prompt_example (prompt_id, paper_id, source_run_id, score, rationale, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (prompt_id, paper_id) DO UPDATE SET
                source_run_id = excluded.source_run_id,
                score = excluded.score,
                rationale = excluded.rationale,
                created_at = excluded.created_at
            """,
            (prompt_id, paper_id, run_id, score, rationale, _now()),
        )
        conn.commit()


def remove_prompt_example(prompt_id, example_id):
    with _LOCK, closing(_connect()) as conn:
        cur = conn.execute(
            "DELETE FROM prompt_example WHERE id = ? AND prompt_id = ?", (example_id, prompt_id)
        )
        conn.commit()
        return cur.rowcount > 0


RELEVANCE_VALUES = {"relevant", "neutral", "not_relevant"}


def set_result_relevance(run_id, paper_id, relevance):
    """Set the user's relevance call on a paper's result in one run
    ('neutral' is stored as NULL). Returns False if the run has no result for
    the paper."""
    with _LOCK, closing(_connect()) as conn:
        cur = conn.execute(
            "UPDATE analysis_result SET relevance = ? WHERE run_id = ? AND paper_id = ?",
            (None if relevance == "neutral" else relevance, run_id, paper_id),
        )
        conn.commit()
        return cur.rowcount > 0


def get_run_results(run_id):
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT p.*, ar.paper_id, ar.rationale, ar.score, ar.relevance,
                   (pe.id IS NOT NULL) AS is_example,
                   -- Every source that found it in any of the run's datasets.
                   (SELECT group_concat(DISTINCT s.source)
                      FROM analysis_run_dataset ard
                      JOIN dataset_paper_source s ON s.dataset_id = ard.dataset_id
                     WHERE ard.run_id = ar.run_id AND s.paper_id = ar.paper_id) AS found_in
            FROM analysis_result ar
            JOIN paper p ON p.id = ar.paper_id
            JOIN analysis_run run ON run.id = ar.run_id
            LEFT JOIN prompt_example pe ON pe.prompt_id = run.prompt_id AND pe.paper_id = ar.paper_id
            WHERE ar.run_id = ?
            ORDER BY ar.score DESC
            """,
            (run_id,),
        ).fetchall()
        results = []
        for row in rows:
            paper = _paper_row_to_dict(row)
            paper["score"] = row["score"]
            paper["rationale"] = row["rationale"]
            paper["relevance"] = row["relevance"] or "neutral"
            paper["is_example"] = bool(row["is_example"])
            results.append(paper)
        return results


def _included_papers_sql(run_id_sql, include_retracted_sql, datasets_sql=None):
    """SQL selecting a run's candidate paper ids: the union of every linked dataset's
    non-excluded papers, deduped (a paper can appear in more than one selected dataset) -
    included if at least one of its dataset_paper rows among the run's datasets isn't
    excluded (excluded via dataset A but present via dataset B still counts as included).
    A retracted paper is left out unless the run includes them. The one definition of what
    a run scores: the Results counts, the papers scored, what is left to score and the
    estimate before a run exists all use it, so they cannot disagree. The arguments are SQL
    expressions for the run's id and its include_retracted flag (a placeholder, or a column
    of an outer query). `datasets_sql` (a query returning a dataset_id column) stands in
    for the run's linked datasets when there is no run yet."""
    if datasets_sql is None:
        datasets_sql = f"SELECT dataset_id FROM analysis_run_dataset WHERE run_id = {run_id_sql}"
    return f"""
        SELECT dp.paper_id
        FROM dataset_paper dp
        JOIN ({datasets_sql}) rd ON rd.dataset_id = dp.dataset_id
        JOIN paper pp ON pp.id = dp.paper_id
        WHERE ({include_retracted_sql} = 1 OR COALESCE(pp.is_retracted, 0) = 0)
        GROUP BY dp.paper_id
        HAVING SUM(CASE WHEN dp.excluded_at IS NULL THEN 1 ELSE 0 END) > 0
    """


def _run_papers_subquery(run_id):
    """(sql, params) for a run's candidate paper ids (see _included_papers_sql)."""
    return (
        _included_papers_sql("?", "(SELECT include_retracted FROM analysis_run WHERE id = ?)"),
        (run_id, run_id),
    )


def count_retracted_left_out(run_id):
    """How many retracted papers this run's datasets hold that it does not score (0 if the
    run includes them), so the Results page can say so rather than leave them out silently."""
    with closing(_connect()) as conn:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS total
            FROM ({_included_papers_sql("?", "1")}) wanted
            JOIN paper p ON p.id = wanted.paper_id
            WHERE COALESCE(p.is_retracted, 0) = 1
              AND (SELECT include_retracted FROM analysis_run WHERE id = ?) = 0
            """,
            (run_id, run_id),
        ).fetchone()
        return row["total"]


def get_run_candidate_papers(run_id, unscored_only=False):
    """Every candidate paper for a run (scored or not) - the full list a
    run's results get merged onto for progressive/resumed display. With
    `unscored_only`, just the ones with no result yet: the run's results already hold
    the others, so that is all a page showing a run in progress needs to be sent."""
    subquery, params = _run_papers_subquery(run_id)
    where = ""
    if unscored_only:
        where = "LEFT JOIN analysis_result ar ON ar.run_id = ? AND ar.paper_id = included.paper_id WHERE ar.id IS NULL"
        params = (*params, run_id)
    with closing(_connect()) as conn:
        rows = conn.execute(
            f"""
            SELECT p.*, included.paper_id AS paper_id
            FROM ({subquery}) included
            JOIN paper p ON p.id = included.paper_id
            {where}
            """,
            params,
        ).fetchall()
        return [_paper_row_to_dict(row) for row in rows]


def get_unscored_papers(run_id, limit):
    """This run's candidate papers that have no analysis_result yet - the
    resumable-chunk query PLAN.md describes: calling /process again after an
    interruption just re-selects this same set."""
    subquery, params = _run_papers_subquery(run_id)
    with closing(_connect()) as conn:
        rows = conn.execute(
            f"""
            SELECT p.*, included.paper_id AS paper_id
            FROM ({subquery}) included
            JOIN paper p ON p.id = included.paper_id
            LEFT JOIN analysis_result ar ON ar.run_id = ? AND ar.paper_id = included.paper_id
            WHERE ar.id IS NULL
            LIMIT ?
            """,
            (*params, run_id, limit),
        ).fetchall()
        return [_paper_row_to_dict(row) for row in rows]


def count_unscored_papers(run_id):
    subquery, params = _run_papers_subquery(run_id)
    with closing(_connect()) as conn:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS total
            FROM ({subquery}) included
            LEFT JOIN analysis_result ar ON ar.run_id = ? AND ar.paper_id = included.paper_id
            WHERE ar.id IS NULL
            """,
            (*params, run_id),
        ).fetchone()
        return row["total"]


def get_estimate_candidates(dataset_ids, include_retracted):
    """The papers a run over these datasets would score (title and abstract are all the
    estimate needs), by the same rule as a real run (see _included_papers_sql)."""
    sql = _included_papers_sql(
        None, "?", datasets_sql="SELECT value AS dataset_id FROM json_each(?)"
    )
    with closing(_connect()) as conn:
        rows = conn.execute(
            f"""
            SELECT p.title, p.abstract
            FROM ({sql}) included
            JOIN paper p ON p.id = included.paper_id
            """,
            (json.dumps(list(dataset_ids)), int(bool(include_retracted))),
        ).fetchall()
        return [dict(row) for row in rows]


def observed_output_tokens_per_paper(ai_api, model, minimum_papers=20):
    """(output tokens per scored paper, papers it is based on) from this user's earlier
    scoring with this provider and model, or None until `minimum_papers` have been scored
    (too few to say). A model that thinks before answering bills that as output, so what
    it really used says more than a fixed guess. The retry calls for skipped papers are
    in the tokens too, as they are in the bill."""
    with closing(_connect()) as conn:
        row = conn.execute(
            """
            SELECT
                (SELECT COALESCE(SUM(c.output_tokens), 0) FROM llm_call c
                  WHERE c.purpose = 'scoring' AND c.ai_api = ? AND c.ai_model = ?) AS tokens,
                (SELECT COUNT(*) FROM analysis_result ar
                   JOIN analysis_run r ON r.id = ar.run_id
                  WHERE r.ai_api = ? AND r.ai_model = ?) AS papers
            """,
            (ai_api, model, ai_api, model),
        ).fetchone()
    if row["papers"] < minimum_papers or row["tokens"] <= 0:
        return None
    return row["tokens"] / row["papers"], row["papers"]


def get_run_scoring_cost(run_id):
    """What scoring this run has cost so far (not the datasets' query expansion), which is
    what the run's spending limit is checked against."""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(usd), 0) AS total FROM llm_call WHERE run_id = ?", (run_id,)
        ).fetchone()
        return row["total"] or 0.0


def set_run_max_usd(run_id, max_usd):
    """Set (or, with None, remove) a run's spending limit."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute("UPDATE analysis_run SET max_usd = ? WHERE id = ?", (max_usd, run_id))
        conn.commit()


def extend_run_limit(run_id, expected, new):
    """Raise a run's spending limit from `expected` to `new`, only if it is still `expected`, so two
    Resumes sent together raise it once. Returns whether it was changed."""
    with _LOCK, closing(_connect()) as conn:
        cur = conn.execute(
            "UPDATE analysis_run SET max_usd = ? WHERE id = ? AND max_usd = ?", (new, run_id, expected)
        )
        conn.commit()
        return cur.rowcount == 1


def record_analysis_chunk(run_id, scores, usage):
    """Write a scored chunk's analysis_result rows + its llm_call row in one
    transaction, only ever called after the LLM call already succeeded - so
    an interrupted run never leaves a half-written chunk behind. Scoring
    llm_call rows get dataset_id = NULL - a run can span several datasets,
    so there's no single one to attribute the call to; get_run_cost() sums
    scoring cost by run_id alone."""
    with _LOCK, closing(_connect()) as conn:
        now = _now()
        conn.executemany(
            """
            INSERT INTO analysis_result (run_id, paper_id, rationale, score, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (run_id, paper_id) DO UPDATE SET
                rationale = excluded.rationale, score = excluded.score
            """,
            [
                (run_id, paper_id, scored["rationale"], scored["score"], now)
                for paper_id, scored in scores.items()
            ],
        )
        run = conn.execute("SELECT ai_api, ai_model FROM analysis_run WHERE id = ?", (run_id,)).fetchone()
        conn.execute(
            """
            INSERT INTO llm_call
                (purpose, dataset_id, run_id, ai_api, ai_model, input_tokens, output_tokens, usd, created_at)
            VALUES ('scoring', NULL, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, run["ai_api"], run["ai_model"], usage.input_tokens, usage.output_tokens, usage.usd, now),
        )
        conn.commit()


def _insert_llm_call(conn, purpose, ai_api, ai_model, usage, dataset_id=None, run_id=None):
    conn.execute(
        """
        INSERT INTO llm_call
            (purpose, dataset_id, run_id, ai_api, ai_model, input_tokens, output_tokens, usd, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (purpose, dataset_id, run_id, ai_api, ai_model, usage.input_tokens, usage.output_tokens, usage.usd, _now()),
    )


def record_llm_call(purpose, ai_api, ai_model, usage, dataset_id=None, run_id=None):
    with _LOCK, closing(_connect()) as conn:
        _insert_llm_call(conn, purpose, ai_api, ai_model, usage, dataset_id=dataset_id, run_id=run_id)
        conn.commit()


def mark_run_completed(run_id):
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            "UPDATE analysis_run SET status = 'completed', completed_at = ? WHERE id = ?",
            (_now(), run_id),
        )
        conn.commit()


def reopen_run(run_id):
    """Put a finished run back to "running" because it has unscored papers again.
    Does nothing for a run that is not completed."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            "UPDATE analysis_run SET status = 'running', completed_at = NULL WHERE id = ? AND status = 'completed'",
            (run_id,),
        )
        conn.commit()


def get_cost(dataset_id=None, run_id=None):
    """Sum of llm_call.usd matching whichever filter(s) are given. Callers
    that want a run's *total* cost (scoring + the dataset's one expansion
    call) must add two separate get_cost() calls together - see
    get_run_cost() below - since expansion/scoring calls sit on different
    columns and OR-ing them here would double count when both ids are given."""
    with closing(_connect()) as conn:
        if run_id is not None:
            row = conn.execute("SELECT SUM(usd) AS total FROM llm_call WHERE run_id = ?", (run_id,)).fetchone()
        elif dataset_id is not None:
            row = conn.execute(
                "SELECT SUM(usd) AS total FROM llm_call WHERE dataset_id = ? AND run_id IS NULL",
                (dataset_id,),
            ).fetchone()
        else:
            row = conn.execute("SELECT SUM(usd) AS total FROM llm_call").fetchone()
        return row["total"] or 0.0


def get_dataset_expansion(dataset_id):
    """The AI model that expanded this dataset's query and what that cost, as
    {"ai_api", "ai_model", "cost"}, or None if no expansion call was logged. The
    model is the latest logged call's; the cost sums every expansion call."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT ai_api, ai_model, usd FROM llm_call
            WHERE dataset_id = ? AND run_id IS NULL AND purpose = 'query_expansion'
            ORDER BY id DESC
            """,
            (dataset_id,),
        ).fetchall()
    if not rows:
        return None
    return {
        "ai_api": rows[0]["ai_api"],
        "ai_model": rows[0]["ai_model"],
        "cost": sum(row["usd"] for row in rows),
    }


def get_run_cost(run_id):
    """This run's own scoring cost plus the expansion cost of every dataset
    linked to it - the two halves of what the UI calls "cost of this run"."""
    with closing(_connect()) as conn:
        row = conn.execute(
            """
            SELECT
                (SELECT COALESCE(SUM(usd), 0) FROM llm_call WHERE run_id = ?)
                + (SELECT COALESCE(SUM(usd), 0) FROM llm_call
                     WHERE run_id IS NULL
                       AND dataset_id IN (
                           SELECT dataset_id FROM analysis_run_dataset WHERE run_id = ?
                       )) AS total
            """,
            (run_id, run_id),
        ).fetchone()
        return row["total"] or 0.0


# Backup, restore and the trash


# Background jobs (see jobs.py). A job is one row; its work is saved as it goes in the tables it
# changes (scores, abstracts, papers), so a job resumes by looking at what is left, and `progress`
# is only for showing how far along it is.

JOB_ACTIVE = ("queued", "running")
FINISHED_JOB_KEEP_SECONDS = 600


def _job_to_dict(row):
    job = dict(row)
    for column in ("params", "progress"):
        try:
            job[column] = json.loads(job[column]) if job.get(column) else {}
        except ValueError:
            job[column] = {}
    job["stop_requested"] = bool(job["stop_requested"])
    return job


def epoch():
    """See _EPOCH."""
    return _EPOCH


def enqueue_job(kind, dataset_id=None, run_id=None, params=None, dedupe_key=None):
    """Queue a job. If one with the same dedupe key is already queued or running, that one is
    returned instead and nothing is added: a second click or a second tab cannot double the work.
    The default key is the kind and what it works on. Returns (job, created)."""
    key = dedupe_key or f"{kind}:{dataset_id or ''}:{run_id or ''}"
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM job WHERE dedupe_key = ? AND status IN ('queued', 'running') ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        if row:
            return _job_to_dict(row), False
        cur = conn.execute(
            """
            INSERT INTO job (kind, status, dataset_id, run_id, dedupe_key, params, progress, created_at)
            VALUES (?, 'queued', ?, ?, ?, ?, '{}', ?)
            """,
            (kind, dataset_id, run_id, key, json.dumps(params or {}), _now()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM job WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _job_to_dict(row), True


def get_job(job_id):
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
        return _job_to_dict(row) if row else None


def find_job(dedupe_key, statuses):
    """The newest job with this dedupe key in one of these statuses, or None."""
    marks = ",".join("?" * len(statuses))
    with closing(_connect()) as conn:
        row = conn.execute(
            f"SELECT * FROM job WHERE dedupe_key = ? AND status IN ({marks}) ORDER BY id DESC LIMIT 1",
            (dedupe_key, *statuses),
        ).fetchone()
        return _job_to_dict(row) if row else None


def claim_next_job(kinds):
    """Take the oldest queued job of these kinds and mark it running, or None. Atomic: two
    workers cannot take the same job."""
    marks = ",".join("?" * len(kinds))
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute(
            f"SELECT * FROM job WHERE status = 'queued' AND kind IN ({marks}) ORDER BY id LIMIT 1", tuple(kinds)
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE job SET status = 'running', started_at = ?, finished_at = NULL, error = NULL WHERE id = ?",
            (_now(), row["id"]),
        )
        conn.commit()
        return _job_to_dict(conn.execute("SELECT * FROM job WHERE id = ?", (row["id"],)).fetchone())


def update_job(job_id, progress=None, params=None):
    """Save how far a running job is (and anything it needs to resume with)."""
    with _LOCK, closing(_connect()) as conn:
        if progress is not None:
            conn.execute("UPDATE job SET progress = ? WHERE id = ?", (json.dumps(progress), job_id))
        if params is not None:
            conn.execute("UPDATE job SET params = ? WHERE id = ?", (json.dumps(params), job_id))
        conn.commit()


def finish_job(job_id, status, error=None):
    """End a job as 'completed' or 'incomplete' (stopped, failed or interrupted)."""
    with _LOCK, closing(_connect()) as conn:
        conn.execute(
            "UPDATE job SET status = ?, error = ?, stop_requested = 0, finished_at = ? WHERE id = ?",
            (status, error, _now(), job_id),
        )
        conn.commit()


def request_stop(job_id):
    """Ask a job to stop. A queued job ends at once; a running one is flagged and ends at its next
    safe point. Returns the job, or None if it does not exist or has already ended."""
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
        if row is None or row["status"] not in JOB_ACTIVE:
            return None
        if row["status"] == "queued":
            conn.execute(
                "UPDATE job SET status = 'incomplete', error = 'Stopped before it started.', finished_at = ? WHERE id = ?",
                (_now(), job_id),
            )
        else:
            conn.execute("UPDATE job SET stop_requested = 1 WHERE id = ?", (job_id,))
        conn.commit()
        return _job_to_dict(conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone())


def stop_requested(job_id):
    """True when a running job should wind down: it was asked to stop, or is no longer running
    (it was ended or deleted behind its back)."""
    with closing(_connect()) as conn:
        row = conn.execute("SELECT stop_requested, status FROM job WHERE id = ?", (job_id,)).fetchone()
        return row is None or bool(row["stop_requested"]) or row["status"] != "running"


def requeue_job(job_id):
    """Put an incomplete job back in the queue. Returns the job, or None if it is not incomplete."""
    with _LOCK, closing(_connect()) as conn:
        cur = conn.execute(
            """
            UPDATE job SET status = 'queued', error = NULL, stop_requested = 0, finished_at = NULL
            WHERE id = ? AND status = 'incomplete'
            """,
            (job_id,),
        )
        conn.commit()
        if not cur.rowcount:
            return None
        return _job_to_dict(conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone())


def active_jobs_for(dataset_id=None, run_id=None):
    column, value = ("dataset_id", dataset_id) if dataset_id is not None else ("run_id", run_id)
    with closing(_connect()) as conn:
        rows = conn.execute(
            f"SELECT * FROM job WHERE {column} = ? AND status IN ('queued', 'running') ORDER BY id", (value,)
        ).fetchall()
        return [_job_to_dict(row) for row in rows]


def stop_jobs_for(dataset_id=None, run_id=None):
    """Ask every active job on a dataset or run to stop (it is being deleted). Their dedupe keys are
    changed too: a job still winding down must not be mistaken for the same work asked for again
    (a search repeated at once would otherwise be handed that job, and its deleted dataset)."""
    for job in active_jobs_for(dataset_id=dataset_id, run_id=run_id):
        request_stop(job["id"])
        with _LOCK, closing(_connect()) as conn:
            conn.execute("UPDATE job SET dedupe_key = dedupe_key || '#stopped' WHERE id = ?", (job["id"],))
            conn.commit()


def list_jobs():
    """Jobs that are queued or running, and those that ended in the last few minutes."""
    cutoff = datetime.fromtimestamp(time.time() - FINISHED_JOB_KEEP_SECONDS, timezone.utc).isoformat()
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM job WHERE status IN ('queued', 'running') OR finished_at >= ? ORDER BY id", (cutoff,)
        ).fetchall()
        return [_job_to_dict(row) for row in rows]


def latest_jobs():
    """For the lists: every active job, plus the newest job of each kind on each dataset or run."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            """
            SELECT * FROM job
            WHERE status IN ('queued', 'running')
               OR id IN (SELECT MAX(id) FROM job GROUP BY kind, COALESCE(dataset_id, 0), COALESCE(run_id, 0))
            ORDER BY id
            """
        ).fetchall()
        return [_job_to_dict(row) for row in rows]


def has_active_jobs():
    with closing(_connect()) as conn:
        return conn.execute("SELECT 1 FROM job WHERE status IN ('queued', 'running') LIMIT 1").fetchone() is not None


def interrupt_stale_jobs():
    """At launch (and after a restore): nothing is running, so a job still marked running or queued
    was cut off. Paid jobs become incomplete, for the user to resume; free abstract lookups just
    go back in the queue. Returns the number of jobs changed."""
    now = _now()
    with _LOCK, closing(_connect()) as conn:
        cur = conn.execute(
            """
            UPDATE job SET status = 'incomplete', stop_requested = 0, finished_at = ?,
                           error = 'It was interrupted when Lit Review closed. Resume it to carry on.'
            WHERE status IN ('queued', 'running') AND kind != 'find_abstracts'
            """,
            (now,),
        )
        changed = cur.rowcount
        cur = conn.execute(
            "UPDATE job SET status = 'queued', stop_requested = 0, started_at = NULL "
            "WHERE status = 'running' AND kind = 'find_abstracts'"
        )
        conn.commit()
        return changed + cur.rowcount


class BackupError(Exception):
    """A backup that cannot be made or used. The message is safe to show the user."""


# A file without these is not one of this app's databases, whatever else it holds. Only
# tables every version has had (prompts came later): the lit_review.db.pre-upgrade-* copies
# the app keeps are old databases, and restoring one must work. Newer tables are created
# by the upgrade that follows a restore.
REQUIRED_BACKUP_TABLES = ("paper", "dataset", "analysis_run")
_SQLITE_HEADER = b"SQLite format 3\x00"


def write_backup(destination):
    """Copy the whole database, as it is at this moment, to a new file at `destination`
    (SQLite's own backup, so a write in progress cannot give a torn copy). The copy is a
    single self-contained file, not one that needs a -wal file beside it."""
    with closing(_connect()) as source:
        target = sqlite3.connect(str(destination))
        try:
            source.backup(target)
            target.execute("PRAGMA journal_mode = DELETE")
        finally:
            target.close()


def validate_backup_file(path):
    """Raise BackupError unless `path` is a whole, undamaged database of this app that this
    version can open. It is opened read-only and immutable, so checking it writes nothing
    (not even side files) and cannot change it."""
    with open(path, "rb") as f:
        if f.read(len(_SQLITE_HEADER)) != _SQLITE_HEADER:
            raise BackupError("That file is not a Lit Review backup.")
    try:
        conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error as exc:
        raise BackupError("That file could not be opened as a backup.") from exc
    try:
        try:
            check = conn.execute("PRAGMA integrity_check").fetchall()
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error as exc:
            raise BackupError("That backup is damaged or is not a Lit Review backup.") from exc
    finally:
        conn.close()
    if check != [("ok",)]:
        raise BackupError("That backup is damaged (it failed its integrity check), so it was not used.")
    missing = [t for t in REQUIRED_BACKUP_TABLES if t not in tables]
    if missing:
        raise BackupError("That file is not a Lit Review backup (it has no " + ", ".join(missing) + " table).")
    if version > SCHEMA_VERSION:
        raise BackupError(
            "That backup was made by a newer version of Lit Review. Please update Lit Review to use it."
        )


def _remove_side_files(path):
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def _replace_file(source, target):
    """os.replace, trying a few times: on Windows a virus scanner or indexer can hold a
    file it has just seen for a moment, which fails the replace with PermissionError."""
    for attempt in range(10):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.2)


def replace_with_backup(upload):
    """Make the checked backup file `upload` (in the data folder, so the swap is one rename)
    the database. The current one is first copied to lit_review.db.before-restore-<time>,
    which the app never deletes. Nothing else may be using the database: the caller has
    shut the request gate (see request_gate.py). An older backup is upgraded the way any
    older database is. If the result cannot be opened, the previous data is put back.
    Returns the safety copy's file name. Raises BackupError."""
    global _ready_for, _EPOCH
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    safety = DB_PATH.with_name(f"{DB_PATH.name}.before-restore-{stamp}")
    n = 2
    while safety.exists():
        safety = DB_PATH.with_name(f"{DB_PATH.name}.before-restore-{stamp}-{n}")
        n += 1
    with _LOCK:
        try:
            write_backup(safety)
        except (OSError, sqlite3.Error) as exc:
            safety.unlink(missing_ok=True)
            raise BackupError("The current data could not be copied first, so nothing was changed.") from exc
        try:
            _remove_side_files(DB_PATH)
            _ready_for = None
            _replace_file(upload, DB_PATH)
            _ensure_ready()
            _EPOCH += 1
        except Exception as exc:
            logging.getLogger(__name__).error("Restoring a backup failed: %s", exc)
            _EPOCH += 1  # the file was swapped back and forth: nothing running can trust its ids
            try:
                _ready_for = None
                _remove_side_files(DB_PATH)
                staged = DB_PATH.with_name(DB_PATH.name + ".putback")
                shutil.copyfile(safety, staged)
                _replace_file(staged, DB_PATH)
            except OSError as put_back:
                raise BackupError(
                    "The backup could not be used, and your previous data could not be put back "
                    f"automatically. A full copy of it is kept as {safety.name} in the app's data folder."
                ) from put_back
            raise BackupError("That backup could not be used, so your previous data was put back.") from exc
    return safety.name


class TrashError(Exception):
    """Something in the trash cannot be removed (it is still in use). Safe to show."""


TRASH_KINDS = ("dataset", "prompt", "run")
_TRASH_TABLES = {"dataset": "dataset", "prompt": "prompt", "run": "analysis_run"}


def list_trash():
    """What was deleted but is still kept: datasets, prompts and result runs (all soft-deleted)."""
    with closing(_connect()) as conn:
        datasets = conn.execute(
            """
            SELECT d.id, d.name, d.verbose_query, d.deleted_at,
                   (SELECT COUNT(*) FROM dataset_paper dp WHERE dp.dataset_id = d.id) AS paper_count,
                   (SELECT COUNT(*) FROM analysis_run_dataset ard WHERE ard.dataset_id = d.id) AS run_count
            FROM dataset d WHERE d.deleted_at IS NOT NULL ORDER BY d.deleted_at DESC, d.id DESC
            """
        ).fetchall()
        prompts = conn.execute(
            """
            SELECT pr.id, pr.name, pr.description, pr.deleted_at,
                   (SELECT COUNT(*) FROM prompt_example pe WHERE pe.prompt_id = pr.id) AS example_count,
                   (SELECT COUNT(*) FROM analysis_run r WHERE r.prompt_id = pr.id) AS run_count
            FROM prompt pr WHERE pr.deleted_at IS NOT NULL ORDER BY pr.deleted_at DESC, pr.id DESC
            """
        ).fetchall()
        runs = conn.execute(
            """
            SELECT r.id, COALESCE(r.name, substr(r.grading_prompt, 1, 80)) AS name, r.deleted_at,
                   (SELECT COUNT(*) FROM analysis_result ar WHERE ar.run_id = r.id) AS result_count
            FROM analysis_run r WHERE r.deleted_at IS NOT NULL ORDER BY r.deleted_at DESC, r.id DESC
            """
        ).fetchall()
        return {
            "datasets": [dict(row) for row in datasets],
            "prompts": [dict(row) for row in prompts],
            "runs": [dict(row) for row in runs],
        }


def restore_from_trash(kind, item_id):
    """Bring a deleted item back. Returns {"id", and for a run its "name"}, or None if it
    is not in the trash. A run's name may now clash with a live run's, so it gets a
    free one (the name it ended up with is returned)."""
    table = _TRASH_TABLES[kind]
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ? AND deleted_at IS NOT NULL", (item_id,)).fetchone()
        if row is None:
            return None
        result = {"id": item_id}
        if kind == "run":
            result["name"] = _unique_run_name(conn, row["name"] or row["grading_prompt"], item_id)
            conn.execute(
                "UPDATE analysis_run SET deleted_at = NULL, name = ? WHERE id = ?", (result["name"], item_id)
            )
        else:
            conn.execute(f"UPDATE {table} SET deleted_at = NULL WHERE id = ?", (item_id,))
        conn.commit()
        return result


def _delete_unreferenced_papers(conn, paper_ids):
    """Remove those of `paper_ids` that nothing refers to any more, so a purged dataset does
    not leave its papers behind for ever. Only the ones that belonged to what was purged
    are considered: any other unreferenced paper is left as it is."""
    removed = 0
    ids = list(dict.fromkeys(paper_ids))
    for start in range(0, len(ids), 500):
        batch = ids[start : start + 500]
        marks = ",".join("?" * len(batch))
        removed += conn.execute(
            f"""
            DELETE FROM paper WHERE id IN ({marks})
              AND id NOT IN (SELECT paper_id FROM dataset_paper)
              AND id NOT IN (SELECT paper_id FROM prompt_example)
              AND id NOT IN (SELECT paper_id FROM analysis_result)
            """,
            batch,
        ).rowcount
    return removed


def purge_from_trash(kind, item_id):
    """Delete something in the trash for good. Returns the number of papers that went with
    it, or None if it is not in the trash. Raises TrashError if a result run still uses it.

    No route calls this (or empty_trash): deleting in the app is always a soft delete the
    user can restore. It is kept for database editor tools to build on.

    What is spent stays counted: the item's llm_call rows are detached from it, not deleted.
    Rows go in an order the foreign keys allow, in one transaction."""
    table = _TRASH_TABLES[kind]
    with _LOCK, closing(_connect()) as conn:
        row = conn.execute(f"SELECT id FROM {table} WHERE id = ? AND deleted_at IS NOT NULL", (item_id,)).fetchone()
        if row is None:
            return None
        if kind in ("dataset", "run"):
            working = conn.execute(
                f"SELECT COUNT(*) FROM job WHERE {'dataset_id' if kind == 'dataset' else 'run_id'} = ? "
                "AND status IN ('queued', 'running')",
                (item_id,),
            ).fetchone()[0]
            if working:
                raise TrashError(f"This {kind} is still being worked on. Try again in a moment.")
        if kind == "dataset":
            use = conn.execute(
                """
                SELECT COUNT(*) AS total, COALESCE(SUM(r.deleted_at IS NULL), 0) AS live
                FROM analysis_run_dataset ard JOIN analysis_run r ON r.id = ard.run_id
                WHERE ard.dataset_id = ?
                """,
                (item_id,),
            ).fetchone()
        elif kind == "prompt":
            use = conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(deleted_at IS NULL), 0) AS live FROM analysis_run WHERE prompt_id = ?",
                (item_id,),
            ).fetchone()
        else:
            use = None
        if use is not None and use["total"]:
            # A run that is itself in the trash still holds a link to this (and the database
            # keeps it): it has to be removed first. Which it is changes what to do about it.
            live, trashed = use["live"], use["total"] - use["live"]
            if live:
                raise TrashError(
                    f"{live} result run{' still uses' if live == 1 else 's still use'} this {kind}. "
                    f"Delete {'that run' if live == 1 else 'those runs'} first."
                )
            raise TrashError(
                f"{trashed} deleted result run{' still uses' if trashed == 1 else 's still use'} this {kind}. "
                f"Delete {'that run' if trashed == 1 else 'those runs'} permanently first."
            )
        if kind == "dataset":
            paper_ids = [r[0] for r in conn.execute("SELECT paper_id FROM dataset_paper WHERE dataset_id = ?", (item_id,))]
            conn.execute("UPDATE llm_call SET dataset_id = NULL WHERE dataset_id = ?", (item_id,))
            conn.execute("DELETE FROM job WHERE dataset_id = ?", (item_id,))
            conn.execute("DELETE FROM dataset_paper_source WHERE dataset_id = ?", (item_id,))
            conn.execute("DELETE FROM dataset_paper WHERE dataset_id = ?", (item_id,))
            conn.execute("DELETE FROM dataset WHERE id = ?", (item_id,))
        elif kind == "prompt":
            paper_ids = [r[0] for r in conn.execute("SELECT paper_id FROM prompt_example WHERE prompt_id = ?", (item_id,))]
            conn.execute("DELETE FROM prompt_example WHERE prompt_id = ?", (item_id,))
            conn.execute("DELETE FROM prompt WHERE id = ?", (item_id,))
        else:
            paper_ids = [r[0] for r in conn.execute("SELECT paper_id FROM analysis_result WHERE run_id = ?", (item_id,))]
            conn.execute("UPDATE llm_call SET run_id = NULL WHERE run_id = ?", (item_id,))
            conn.execute("UPDATE prompt_example SET source_run_id = NULL WHERE source_run_id = ?", (item_id,))
            conn.execute("DELETE FROM analysis_result WHERE run_id = ?", (item_id,))
            conn.execute("DELETE FROM job WHERE run_id = ?", (item_id,))
            conn.execute("DELETE FROM analysis_run_dataset WHERE run_id = ?", (item_id,))
            conn.execute("DELETE FROM analysis_run WHERE id = ?", (item_id,))
        removed = _delete_unreferenced_papers(conn, paper_ids)
        conn.commit()
        return removed


def empty_trash():
    """Purge everything in the trash that can be. Runs go first (a dataset or prompt a
    trashed run used is free once it is gone), then datasets, then prompts. What is still
    in use stays, and is listed with the reason. Returns {"purged": {kind: count},
    "papers_removed": n, "skipped": [{"kind", "id", "name", "reason"}]}."""
    trash = list_trash()
    purged = {"run": 0, "dataset": 0, "prompt": 0}
    skipped = []
    papers_removed = 0
    for kind, items in (("run", trash["runs"]), ("dataset", trash["datasets"]), ("prompt", trash["prompts"])):
        for item in items:
            try:
                removed = purge_from_trash(kind, item["id"])
            except TrashError as exc:
                skipped.append({"kind": kind, "id": item["id"], "name": item["name"], "reason": str(exc)})
                continue
            if removed is not None:
                purged[kind] += 1
                papers_removed += removed
    return {"purged": purged, "papers_removed": papers_removed, "skipped": skipped}
