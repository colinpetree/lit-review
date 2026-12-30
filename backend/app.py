import datetime
import errno
import hmac
import json
import math
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import Timer
from urllib.parse import urlparse

import requests
from flask import Flask, Response, abort, g, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException
from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler
from werkzeug.utils import safe_join

import abstracts
import app_settings
import access
import bundle
import credentials
import db
import desktop_window
import export
import jobs
import live_grades
import llm
import logfile
import mac_app
import notices
import openalex
import search_sources
import single_instance
import telemetry
import tray
import ui
import updater
import version
from request_gate import RequestGate
from source_http import SourceError, redact, safe_url

SUPPORTED_PROVIDERS = set(llm.PROVIDERS)

# Broader than SUPPORTED_PROVIDERS (which only gates *AI* provider/model
# choice for datasets/analysis runs) - this set is which providers the
# generic api-key endpoints below will store/return a key for. OpenAlex
# isn't an AI provider, but as of its Feb 2026 usage-based pricing change,
# an (free) OpenAlex API key gets its own private per-day credit budget
# instead of sharing the anonymous pool's much smaller one with every other
# anonymous caller on the same IP - the same encrypted credential storage
# credentials.py already has for Anthropic works unchanged for this. The same
# goes for the keys used to look up missing abstracts (abstracts.py): Elsevier
# and Springer Nature need one for their publishers' DOIs, Semantic Scholar's
# is optional and only raises its rate limit.
CREDENTIAL_PROVIDERS = SUPPORTED_PROVIDERS | {"openalex", "elsevier", "springernature", "semanticscholar"}
# The providers abstracts.py can use for lookups, so saving one of their keys
# makes an earlier "no abstract found" worth retrying.
LOOKUP_KEY_PROVIDERS = {"elsevier", "springernature", "semanticscholar"}

# Papers looked up per chunk (abstracts.lookup_batch). Semantic Scholar and Europe PMC are
# asked about the whole chunk in one request each, so a chunk usually takes a few seconds (up
# to about a minute when Europe PMC is slow: see abstracts.EUROPEPMC_BATCH_TIMEOUT). It is not
# made bigger because a chunk is one unit of a job: Stop, the progress shown and a backup
# restore (which waits only RESTORE_WAIT_SECONDS) all wait for the chunk in hand to finish.
FIND_ABSTRACTS_CHUNK_SIZE = 25

# Sized to control cost/latency per LLM call without hitting output-token
# limits (each candidate needs a full rationale in the response) - see
# PLAN.md's Core pipeline step 5 and the resumable-chunk design in Data
# model (Phase 3).
SCORE_CHUNK_SIZE = 20

MAX_DATASET_NAME_CHARS = 120

STATIC_DIR = bundle.resource_path("static")
# LIT_REVIEW_PORT is for tests only, so launching real copies never touches the
# port a real app is using. The Vite dev proxy (vite.config.js) assumes 8100.
PORT = int(os.environ.get("LIT_REVIEW_PORT") or 8100)

# Python's mimetypes (and the Windows registry it reads) may not know .webp or
# the web font types, in which case send_from_directory serves them as
# application/octet-stream and stricter browsers refuse the favicon.
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("font/woff", ".woff")
mimetypes.add_type("font/woff2", ".woff2")

# static_folder=None disables Flask's own auto-registered static route, so the
# catch-all below is the only route serving files/index.html - no silent collision.
app = Flask(__name__, static_folder=None)

# No request here is large (the biggest body is a paper's abstract), so anything
# bigger is refused (413) without being read.
MAX_REQUEST_BYTES = 1_000_000
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES


class InvalidRequest(ValueError):
    """A request body that cannot be used. The message is safe to show the user and
    is sent back as a 400, so a route only has to raise it."""


@app.errorhandler(InvalidRequest)
def _invalid_request(exc):
    return jsonify({"error": str(exc)}), 400


@app.errorhandler(Exception)
def _unexpected_error(exc):
    if isinstance(exc, HTTPException):
        # 404, 405, 413...: keep their status, but answer API calls in JSON like
        # every other API error (the page expects {"error": ...}).
        if request.path.startswith("/api/"):
            return jsonify({"error": exc.description or exc.name}), exc.code
        return exc
    # Anything else is a bug, not the caller's mistake. The details go to the log
    # (with API keys removed) and the caller gets a plain message.
    app.logger.error(
        "Unhandled error on %s %s:\n%s",
        _one_line(request.method),
        _one_line(request.path),
        redact(traceback.format_exc()),
    )
    return jsonify({"error": "Something went wrong on the server. Please try again."}), 500


def _one_line(text):
    """Text from the request, made safe to log: Werkzeug decodes %0A in a path to a real
    newline, which would let an address write a line of its own into the log."""
    return text.replace("\r", "\\r").replace("\n", "\\n")

# The only Host values this app answers to. It listens on 127.0.0.1 only, but a
# website can still reach it from the user's own browser: a plain cross-site POST
# needs no permission, and a hostile domain re-pointed (DNS rebinding) at
# 127.0.0.1 gets same-origin access. Anything not addressed to us by one of
# these names is refused. The Vite dev server is covered by vite.config.js,
# which rewrites Host and Origin on the way through its proxy.
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}


@app.before_request
def reject_foreign_requests():
    if request.host.lower() not in ALLOWED_HOSTS:
        return jsonify({"error": "Forbidden host."}), 403
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        # Browsers send Origin on every cross-site POST/PATCH/DELETE. Absent is
        # fine (curl, tests, same-origin tools); the literal "null" (sandboxed
        # frames, file:// pages) parses to no host and is refused with the rest.
        origin = request.headers.get("Origin")
        if origin is not None:
            parsed = urlparse(origin)
            if parsed.scheme != "http" or parsed.netloc.lower() not in ALLOWED_HOSTS:
                return jsonify({"error": "Forbidden origin."}), 403
    return None


@app.after_request
def add_security_headers(response):
    # Not framed by another site (clickjacking on the Delete buttons).
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# One piece of slow, billable or quota-spending work per run (or dataset) at a
# time. Stopping a request in the browser does not stop the server's call to the
# AI model, so without this a quick Stop then Resume, or a second tab, would
# score the same papers twice and pay twice.
_BUSY_LOCKS = {}
_BUSY_GUARD = threading.Lock()


def _jobs_running():
    """True while any slow job (a search, a lookup, a scoring run, a restore) is in
    progress; the tray asks before quitting on one, since a call to the AI model
    already paid for would be lost."""
    with _BUSY_GUARD:
        if any(lock.locked() for lock in _BUSY_LOCKS.values()):
            return True
    try:
        return db.has_active_jobs()
    except (OSError, sqlite3.Error):
        return False


@contextmanager
def _exclusive(kind, item_id):
    """Yields True holding the lock for (kind, item_id), or False at once, without
    waiting, if something else holds it."""
    with _BUSY_GUARD:
        lock = _BUSY_LOCKS.setdefault((kind, item_id), threading.Lock())
    if not lock.acquire(blocking=False):
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


# Who may use this copy. The port is shared by every account on the computer, so
# the API requires a secret that only its own user can read (see access.py). The
# browser page keeps it and sends it as an Authorization header on every API call.
# It is not a cookie, because browsers send a cookie to every server on the same
# host name whatever its port, so any other local web server could collect it.
# The page itself (the HTML and scripts) holds nothing private and is open.
#
# Names this running copy in /api/health, so a second launch by the same user can
# tell its own copy from another user's on the same port.
INSTANCE_ID = uuid.uuid4().hex
# Set by main() once the secret is loaded. While it is unset every API call except
# the health check is refused, so a copy that was not started through main() fails
# closed instead of serving everyone.
app.config["ACCESS_TOKEN"] = None
OPEN_PATHS = {"/api/health"}

NOT_CONNECTED_MESSAGE = (
    "This browser is not connected to Lit Review. Open Lit Review again from its icon "
    "(it opens a connected browser window) to reconnect."
)


def _same_secret(supplied, token):
    # Bytes, so whatever text a client sends compares without raising, and constant
    # time, so the secret cannot be guessed a character at a time.
    return hmac.compare_digest(supplied.encode("utf-8", "replace"), token.encode("utf-8"))


def _bearer_token():
    """The secret from "Authorization: Bearer <secret>", or "" if there is none. Only
    that header counts: not a cookie (which a browser sends by itself on any request
    another site makes), and not the address."""
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def _refuse_access(status):
    message = NOT_CONNECTED_MESSAGE if status == 401 else "Lit Review is not ready yet."
    return jsonify({"error": message}), status


@app.before_request
def require_session():
    if not request.path.startswith("/api/") or request.path in OPEN_PATHS:
        return None
    token = app.config.get("ACCESS_TOKEN")
    if not token:
        return _refuse_access(503)
    if not _same_secret(_bearer_token(), token):
        return _refuse_access(401)
    return None


# Every API request registers here while it runs, so a restore can replace the database
# file only when nothing else is using it (see request_gate.py). The health check is
# exempt: it touches nothing, and a second launch must still be able to ask it.
_GATE = RequestGate()


# How the update route ends this process: set by main() once it knows how it is being served.
_QUIT = {"fn": None}

# The app window's behaviour (desktop_window.DesktopShell) while this copy shows one, else None.
_WINDOW = {"shell": None}

# A launch that installs an update on its own starts the app as usual and waits for a page to show
# "Installing the update" before handing over to the helper. The page tells us it has by asking for the
# update status while it says "applying". If no page ever asks (no browser opened), the install goes ahead
# after LAUNCH_APPLY_PAGE_WAIT seconds. LAUNCH_APPLY_MIN_SHOW keeps the message up long enough to read.
_PAGE_SAW_APPLYING = threading.Event()
LAUNCH_APPLY_PAGE_WAIT = 20
LAUNCH_APPLY_MIN_SHOW = 3


@app.before_request
def hold_off_during_restore():
    if not request.path.startswith("/api/") or request.path in OPEN_PATHS:
        return None
    if not _GATE.enter():
        return jsonify({"error": "Restoring a backup. Try again in a moment."}), 503
    g.in_flight = True
    return None


@app.teardown_request
def leave_the_gate(_exc):
    if g.pop("in_flight", False):
        _GATE.leave()


@app.get("/api/health")
def health():
    """Lets a second launch tell that this port is already Lit Review, and which
    copy (`instance`) it is. Open to everyone, so it carries nothing private."""
    return jsonify({"app": "lit-review", "instance": INSTANCE_ID})


@app.get("/api/about")
def about():
    """What Settings shows about this copy: its version and where it keeps things, so
    a user can find their data and the log without guessing a hidden folder."""
    return jsonify(
        {
            "version": version.__version__,
            "data_dir": str(db.DB_PATH.parent),
            "log_dir": str(db.DB_PATH.parent / "logs"),
            "packaged": bundle.is_frozen(),
            # "window" when this copy shows its own app window, "browser" when it opens the browser
            # (from source, or where the window could not be used). For the maintainer and the
            # smoke test: a build that fell back says so here and in the log.
            "shell": "window" if _WINDOW["shell"] is not None and _WINDOW["shell"].has_window() else "browser",
        }
    )


@app.post("/api/window/show")
def show_window():
    """A second launch asks the running copy to bring its window forward (the launch that
    wins the lock is the only one that runs; see hand_over_to_running_copy). Needs the secret,
    like every API call. 409 when there is no window to show, so the caller opens the browser."""
    shell = _WINDOW["shell"]
    if shell is None or not shell.has_window():
        return jsonify({"error": "This copy of Lit Review has no app window."}), 409
    shell.show()
    return "", 204


@app.get("/api/notices")
def third_party_notices():
    """The licenses of the software Lit Review includes, read from the file the build
    shipped (notices.py), for Settings, License and Notices."""
    try:
        return jsonify({"text": notices.read_notices()})
    except notices.NoticesUnavailable as exc:
        return jsonify({"error": str(exc)}), exc.status


@app.get("/api/update-check")
def update_check():
    """Where the update stands (updater.py): nothing new, available, downloading, staged and
    ready, failed, or this copy cannot update itself. The packaged app checks on its own, in
    the background, whether or not a page is open."""
    # `instance` names this run of the app: the page uses it to offer the "update ready" dialog
    # once per start, not once per browser tab ever.
    status = updater.status()
    if status["state"] == "applying":
        _PAGE_SAW_APPLYING.set()
    return jsonify({**status, "instance": INSTANCE_ID})


@app.post("/api/update/check")
def update_check_now():
    """"Check now": start a check in the background and answer at once with the current status."""
    updater.check_now(_jobs_running)
    return jsonify(updater.status()), 202


@app.post("/api/update/installed-seen")
def update_installed_seen():
    """The page showed its "version X was installed" welcome; do not show it again for this run."""
    updater.acknowledge_installed()
    return jsonify(updater.status())


def _apply_update_now(*, at_launch=False):
    """With the server quiet (as for a restore), hand the staged copy to the update helper and
    quit. Work already running finishes and is saved first; if it does not within 30 seconds
    nothing changes. Returns (body, http status). A launch that is installing on its own has
    already marked the update "applying" for the page, so it accepts that state too."""
    with _exclusive("update-apply", 0) as acquired:
        if not acquired:
            return {"error": "The update is already being installed."}, 409
        if updater.status()["state"] not in (("staged", "applying") if at_launch else ("staged",)):
            return {"error": "There is no update ready to install."}, 409
        if _QUIT["fn"] is None:
            return {"error": "This copy cannot restart itself."}, 409
        # A request is the caller on the button path; the launch thread is not one.
        if not _GATE.close_when_quiet(RESTORE_WAIT_SECONDS, own_requests=0 if at_launch else 1):
            return {"error": "Lit Review is still working. Try again in a moment."}, 409
        try:
            updater.start_apply()
        except updater.UpdateError as exc:
            _GATE.open()
            return {"error": str(exc)}, 500
        # The gate stays closed (every other request gets a 503 and the page shows "restarting"):
        # the helper is already waiting for this process to end.
        threading.Timer(1, _QUIT["fn"]).start()
        return {"ok": True}, 200


@app.post("/api/update/apply")
def update_apply():
    """"Install and restart": see `_apply_update_now`."""
    body, status = _apply_update_now()
    return jsonify(body), status


def _apply_update_at_launch():
    """Runs on its own thread when a launch finds an update that installs by itself. The page is
    already saying "Installing the update"; wait until it has shown that (and for a moment after, so
    it can be read), then install the way the button does. If that cannot be done, the update is
    left waiting as a normal staged one and checking carries on."""
    deadline = time.monotonic() + LAUNCH_APPLY_PAGE_WAIT
    while _QUIT["fn"] is None and time.monotonic() < deadline:
        time.sleep(0.1)  # main() sets it as it starts serving
    if _PAGE_SAW_APPLYING.wait(max(0.0, deadline - time.monotonic())):
        time.sleep(LAUNCH_APPLY_MIN_SHOW)
    try:
        body, status = _apply_update_now(at_launch=True)
    except Exception:  # noqa: BLE001 - logged; the app must carry on as it is
        app.logger.error("The update could not be started:\n%s", redact(traceback.format_exc()))
        body, status = {"error": "unexpected"}, 500
    if status != 200:
        app.logger.warning("The update was not installed at launch: %s", body.get("error"))
        updater.stop_applying()  # so the page does not keep saying it is installing
        _start_checking()


def _start_checking():
    """The two background threads of a packaged app: the update check, and the anonymous usage
    count (its own thread, so it can never delay an update). Neither runs from source."""
    updater.start_background(_jobs_running)
    if updater.enabled():
        telemetry.start_background()


@app.get("/api/settings/updates")
def get_update_settings():
    return jsonify({"auto_apply": app_settings.auto_apply()})


@app.put("/api/settings/updates")
def put_update_settings():
    value = _json_body().get("auto_apply")
    if not isinstance(value, bool):
        raise InvalidRequest("auto_apply must be true or false.")
    return jsonify({"auto_apply": app_settings.save(auto_apply=value)["auto_apply"]})


@app.get("/api/settings/api-key")
def get_api_key_status():
    status = {provider: credentials.has_key(provider) for provider in CREDENTIAL_PROVIDERS}
    # True when saved keys exist but can't be read (see credentials.py), so the
    # Settings page can say so instead of showing every key as missing.
    status["store_error"] = credentials.store_error()
    return jsonify(status)


def _provider_name(body):
    provider = body.get("provider")
    if not isinstance(provider, str) or provider not in CREDENTIAL_PROVIDERS:
        raise InvalidRequest(f"Unsupported provider '{str(provider)[:40]}'.")
    return provider


@app.post("/api/settings/api-key")
def set_api_key():
    body = _json_body()
    provider = _provider_name(body)
    api_key = _str(body, "api_key", MAX_API_KEY_CHARS)
    if not api_key:
        return jsonify({"error": "missing 'api_key'"}), 400
    credentials.set_key(provider, api_key)
    if provider in LOOKUP_KEY_PROVIDERS:
        # A new source for abstract lookup: let papers it could now help with
        # be tried again, and look for them in the background.
        db.clear_abstract_checked()
        _queue_lookups_for_all_datasets()
    return jsonify({"ok": True})


@app.delete("/api/settings/api-key")
def delete_api_key():
    provider = _provider_name(_json_body())
    credentials.delete_key(provider)
    return jsonify({"ok": True})


def _stream_then_remove(path):
    """The file's bytes, then the folder it was made in is removed (also if the client
    goes away half way, which closes this generator)."""
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                yield chunk
    finally:
        shutil.rmtree(Path(path).parent, ignore_errors=True)


@app.get("/api/data/backup")
def download_backup():
    """The whole database as one file: every dataset, paper, result run, prompt and the
    record of spending. Not the API keys, which are kept apart and are not backed up."""
    db.ensure_ready()
    # In the user's own data folder (private to their account), not a shared temp folder.
    folder = tempfile.mkdtemp(prefix="backup-", dir=db.DB_PATH.parent)
    path = Path(folder) / "backup.db"
    try:
        db.write_backup(path)
        size = path.stat().st_size
    except (OSError, sqlite3.Error):
        shutil.rmtree(folder, ignore_errors=True)
        app.logger.error("Making a backup failed:\n%s", redact(traceback.format_exc()))
        return jsonify({"error": "The backup could not be made."}), 500
    filename = f"lit-review-backup-{datetime.date.today().isoformat()}.db"
    return Response(
        _stream_then_remove(path),
        content_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Content-Length": str(size)},
    )


# A backup is a whole database, far above the 1 MB every other request is held to, so
# this route reads its own body (see restore_backup) and has its own ceiling.
MAX_RESTORE_BYTES = 500 * 1024 * 1024
# How long a restore waits for requests already running (a scoring call can take a while)
# before giving up with nothing changed.
RESTORE_WAIT_SECONDS = 30


def _discard_body(length):
    """Read and drop the rest of a request body that is being refused, so the browser, which
    is still sending it, receives the refusal instead of a dropped connection."""
    stream = request.environ["wsgi.input"]
    remaining = length
    while remaining:
        chunk = stream.read(min(1 << 20, remaining))
        if not chunk:
            break
        remaining -= len(chunk)


@app.post("/api/data/restore")
def restore_backup():
    """Replace all the data with a backup (the request body is the backup file itself). It
    is checked first, the current data is kept as lit_review.db.before-restore-<time>, and
    while the file is swapped every other request is turned away (503)."""
    length = request.content_length
    if not length or length < 0:
        raise InvalidRequest("Send the backup file as the request body.")
    if length > MAX_RESTORE_BYTES:
        return jsonify({"error": f"That file is larger than {MAX_RESTORE_BYTES // (1024 * 1024)} MB, too large to be a backup."}), 413
    with _exclusive("restore", 0) as acquired:
        if not acquired:
            _discard_body(length)
            return jsonify({"error": "A backup is already being restored."}), 409
        db.ensure_ready()
        descriptor, temp_name = tempfile.mkstemp(prefix="restore-", suffix=".tmp", dir=db.DB_PATH.parent)
        temp = Path(temp_name)
        try:
            # Read straight from the connection, a megabyte at a time, so a large file is
            # never held in memory and the 1 MB limit on ordinary bodies does not apply.
            try:
                with os.fdopen(descriptor, "wb") as out:
                    stream = request.environ["wsgi.input"]
                    remaining = length
                    while remaining:
                        chunk = stream.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        out.write(chunk)
                        remaining -= len(chunk)
            except OSError:
                app.logger.error("Saving an uploaded backup failed:\n%s", redact(traceback.format_exc()))
                return jsonify(
                    {"error": "The uploaded backup could not be saved (is the disk full?). Nothing was changed."}
                ), 500
            if remaining:
                raise InvalidRequest("The upload was cut short, so nothing was changed.")
            try:
                db.validate_backup_file(temp)
            except db.BackupError as exc:
                return jsonify({"error": str(exc)}), 400
            if not _GATE.close_when_quiet(RESTORE_WAIT_SECONDS):
                return jsonify(
                    {"error": "Other work is still running, so nothing was changed. Wait for it to finish and try again."}
                ), 409
            try:
                safety_copy = db.replace_with_backup(temp)
                # Whatever the restored data says was running, nothing is: see db.interrupt_stale_jobs.
                db.interrupt_stale_jobs()
            except db.BackupError as exc:
                return jsonify({"error": str(exc)}), 500
            finally:
                _GATE.open()
                jobs.wake()
        finally:
            for leftover in (temp, Path(f"{temp}-wal"), Path(f"{temp}-shm"), Path(f"{temp}-journal")):
                leftover.unlink(missing_ok=True)
    return jsonify(
        {
            "ok": True,
            "safety_copy": safety_copy,
            "message": f"Backup restored. Your previous data was kept as {safety_copy} in the app's data folder.",
        }
    )


def _trash_item(kind, item_id):
    """Only the kinds of thing the trash holds, and ids the database can hold, are routes."""
    if kind not in db.TRASH_KINDS or item_id > MAX_SQLITE_INT:
        abort(404)


@app.get("/api/trash")
def get_trash():
    return jsonify(db.list_trash())


@app.post("/api/trash/<kind>/<int:item_id>/restore")
def restore_trash_item(kind, item_id):
    _trash_item(kind, item_id)
    restored = db.restore_from_trash(kind, item_id)
    if restored is None:
        return jsonify({"error": "That item is not in the trash."}), 404
    return jsonify(restored)


MAX_QUESTION_CHARS = 4000
MAX_TOKEN_COUNT = 10_000_000
MAX_API_KEY_CHARS = 512
MAX_SKIP_IDS = 10_000
MAX_SQLITE_INT = 2**63 - 1


def _json_body():
    """The request's JSON body, which must be an object ({} if there is none)."""
    body = request.get_json(silent=True)
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise InvalidRequest("The request body must be a JSON object.")
    return body


def _str(body, key, max_chars=None):
    """body[key] stripped, '' if missing or null. Raises InvalidRequest for a value
    that is not text or is longer than max_chars."""
    value = body.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidRequest(f"'{key}' must be text")
    value = value.strip()
    if max_chars is not None and len(value) > max_chars:
        raise InvalidRequest(f"'{key}' must be at most {max_chars} characters")
    return value


def _int_id(value, name):
    """A database id: a whole number (not true/false, not text), within what the
    database stores."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_SQLITE_INT:
        raise InvalidRequest(f"'{name}' must be a whole number id")
    return value


def _token_count(value, name):
    """A token count: 0 if missing, else a whole number from 0 to MAX_TOKEN_COUNT."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_TOKEN_COUNT:
        raise InvalidRequest(f"'{name}' must be a whole number from 0 to {MAX_TOKEN_COUNT}")
    return value


def _clean_queries(raw):
    """The search queries from a request: a list of text, stripped, with blank and
    repeated ones (ignoring case) dropped. At least one must remain, and no more
    than llm.MAX_QUERIES of at most llm.MAX_QUERY_CHARS characters each, since every
    one is run against every selected source."""
    if not isinstance(raw, list) or not all(isinstance(q, str) for q in raw):
        raise InvalidRequest("'queries' must be a list of text")
    if any(len(" ".join(q.split())) > llm.MAX_QUERY_CHARS for q in raw):
        raise InvalidRequest(f"Each search query must be at most {llm.MAX_QUERY_CHARS} characters")
    queries = llm.clean_queries(raw)
    if not queries:
        raise InvalidRequest("missing or empty 'queries'")
    if len(queries) > llm.MAX_QUERIES:
        raise InvalidRequest(f"At most {llm.MAX_QUERIES} search queries are allowed")
    return queries


def _search_limit(body):
    """How many of the most relevant papers each search keeps: one of
    search_sources.SEARCH_LIMIT_CHOICES, the default if not given."""
    value = body.get("search_limit")
    if value is None:
        return search_sources.DEFAULT_SEARCH_LIMIT
    if isinstance(value, bool) or not isinstance(value, int) or value not in search_sources.SEARCH_LIMIT_CHOICES:
        choices = ", ".join(str(c) for c in search_sources.SEARCH_LIMIT_CHOICES)
        raise InvalidRequest(f"'search_limit' must be one of {choices}")
    return value


def _optional_year(body, field):
    value = body.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"'{field}' must be an integer")
    return value


def _optional_date(body, date_field, year_field, end_of_year):
    """A "YYYY-MM-DD" bound from body[date_field], else from a bare year in
    body[year_field] (Jan 1, or Dec 31 for an end bound), else None."""
    value = body.get(date_field)
    if value is not None:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(f"'{date_field}' must be a date like 2026-03-05")
        try:
            datetime.date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"'{date_field}' is not a real date") from exc
        return value
    year = _optional_year(body, year_field)
    if year is None:
        return None
    if not 1 <= year <= 9999:
        raise ValueError(f"'{year_field}' must be a four-digit year")
    return f"{year:04d}-12-31" if end_of_year else f"{year:04d}-01-01"


def _optional_range(body):
    """(from_date, to_date) publication date bounds from a request body, each a
    "YYYY-MM-DD" string or None. Raises ValueError (message safe to show)."""
    from_date = _optional_date(body, "from_date", "from_year", False)
    to_date = _optional_date(body, "to_date", "to_year", True)
    if from_date and to_date and from_date > to_date:
        raise ValueError("The 'from' date is after the 'to' date.")
    return from_date, to_date


def _validate_ai_api(ai_api):
    if not isinstance(ai_api, str) or ai_api not in SUPPORTED_PROVIDERS:
        raise ValueError(f"Unsupported ai_api '{ai_api}'.")


def _validate_ai_model(ai_api, ai_model):
    """Models are only unique within a provider, so the pair is validated."""
    _validate_ai_api(ai_api)
    if not isinstance(ai_model, str) or ai_model not in llm.MODELS[ai_api]:
        raise ValueError(f"Unsupported ai_model '{ai_model}' for '{ai_api}'.")


def _ai_choice(body):
    """(ai_api, ai_model) from a request body, validated. A missing ai_api
    means the default provider and a missing ai_model that provider's default
    model. Raises ValueError for an unsupported provider or model."""
    ai_api = body.get("ai_api") or llm.DEFAULT_PROVIDER
    _validate_ai_api(ai_api)
    ai_model = body.get("ai_model") or llm.default_model(ai_api)
    _validate_ai_model(ai_api, ai_model)
    return ai_api, ai_model


def _openalex_error(exc):
    """(message, http status) for OpenAlex answering with an error status - not a connectivity
    problem, so "try again" would be misleading (especially for a 4xx that
    a retry can't fix). For a 429, OpenAlex sends a Retry-After header
    telling us exactly how long the (usually short, burst-limit) cooldown
    is - surface that instead of a vague "wait a moment"."""
    status = exc.response.status_code if exc.response is not None else None
    app.logger.warning("OpenAlex returned HTTP %s: %s", status, redact(exc))
    if status == 429:
        retry_after = exc.response.headers.get("Retry-After") if exc.response is not None else None
        if retry_after:
            message = f"OpenAlex rate limit reached. Please wait {retry_after} seconds and try again."
        else:
            message = "OpenAlex rate limit reached. Please wait a moment and try again."
        return message, 429
    return f"OpenAlex rejected the request (HTTP {status}).", 502


def _openalex_error_response(exc):
    message, status = _openalex_error(exc)
    return jsonify({"error": message}), status


def _mark_new(papers, last_refresh):
    """The papers, each with `is_new`: whether it joined the dataset in its latest check
    for new papers (they are stamped with that check's time)."""
    at = (last_refresh or {}).get("at")
    return [{**paper, "is_new": bool(at) and paper.get("added_at") == at} for paper in papers]


def _dataset_to_dict(dataset_row, papers):
    # Deliberately no run/score info here - a dataset is pure retrieval
    # (PLAN.md's Paper/Dataset model), never joined to any analysis_run for
    # display. Scores only ever appear on the Paper Evaluations
    # side (RunResultsPage), never on Paper Datasets.
    # Excluded papers are in `papers` (so the detail page can show them grayed
    # out) but don't count toward the year spread, matching list_datasets.
    active = [p for p in papers if not p.get("excluded")]
    years = [p["year"] for p in active if p.get("year")]
    dates = [p["publication_date"] for p in active if p.get("publication_date")]
    by_dataset, _ = _job_index()
    return _with_dataset_state({
        "id": dataset_row["id"],
        "pending": bool(dataset_row.get("pending")),
        "name": dataset_row["name"],
        "verbose_query": dataset_row["verbose_query"],
        "from_year": dataset_row["from_year"],
        "to_year": dataset_row["to_year"],
        "from_date": dataset_row["from_date"],
        "to_date": dataset_row["to_date"],
        "expanded_queries": dataset_row["expanded_queries"],
        "sources": dataset_row["sources"],
        # How complete each search was (None for a dataset from before it was
        # recorded): see create_dataset.
        "retrieval": dataset_row.get("retrieval"),
        # How many of the most relevant papers each search kept (None for a dataset from
        # before this was a choice).
        "search_limit": dataset_row.get("search_limit"),
        "created_at": dataset_row["created_at"],
        "papers": _mark_new(papers, dataset_row.get("last_refresh")),
        # The latest check for new papers (None if never checked): when, the dates
        # searched, how many papers were new, and how complete the searches were.
        "last_refresh": dataset_row.get("last_refresh"),
        # The actual publication-year spread of what got retrieved (not to
        # be confused with from_year/to_year, the search filter constraints)
        # - lets the user eyeball whether a dataset looks stale and worth
        # re-running (e.g. newest_year is several years behind today).
        "oldest_year": min(years) if years else None,
        "newest_year": max(years) if years else None,
        # ISO date string (YYYY-MM-DD) of the most recent paper, when known -
        # lets the frontend show the newest paper's month, not just its year.
        "newest_publication_date": max(dates) if dates else None,
        "cost": round(db.get_cost(dataset_id=dataset_row["id"]), 6),
        # Which AI model expanded the query and what that call cost (None for
        # a dataset with no logged expansion call).
        "expansion": _expansion_to_dict(db.get_dataset_expansion(dataset_row["id"])),
    }, by_dataset)


def _expansion_to_dict(expansion):
    if expansion is None:
        return None
    return {**expansion, "cost": round(expansion["cost"], 6)}


@app.post("/api/datasets/expand")
def expand_dataset_query():
    """Step 1 of dataset creation: the LLM part only (query expansion), plus
    the reuse check (which needs no LLM/OpenAlex call at all). Split out
    from the OpenAlex retrieval step (POST /api/datasets below) so that if
    OpenAlex's rate limit trips, the frontend can retry *just* the
    retrieval step with these same queries/usage - without paying for
    another expansion call just to retry a paper-database fetch."""
    body = _json_body()
    question = _str(body, "question", MAX_QUESTION_CHARS)
    if not question:
        return jsonify({"error": "missing 'question'"}), 400

    try:
        from_date, to_date = _optional_range(body)
        ai_api, ai_model = _ai_choice(body)
        sources = search_sources.validate_sources(body.get("sources"))
        search_limit = _search_limit(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # Reuse an existing dataset for the exact same question + filters + paper
    # sources instead of re-running expansion/retrieval - this is what makes
    # repeat testing free. force_new opts out (e.g. periodically re-checking a
    # field later). Reuse deliberately ignores ai_model - it's about whether
    # the same paper pool was already retrieved, not which model happened to
    # expand it.
    if not body.get("force_new"):
        existing_id = db.find_dataset(
            question,
            from_date=from_date,
            to_date=to_date,
            sources=sources,
            search_limit=search_limit,
            legacy_limit=search_sources.DEFAULT_SEARCH_LIMIT,
        )
        if existing_id is not None:
            dataset_row = db.get_dataset(existing_id)
            papers = db.get_dataset_papers(existing_id)
            return jsonify({"reused": True, "dataset": _dataset_to_dict(dataset_row, papers)})

    try:
        queries, expand_usage, title = llm.expand_query(question, ai_api, ai_model)
    except llm.LLMError as exc:
        if exc.usage is not None:
            # The model answered (and was billed) but the answer was unusable. No
            # dataset follows, so the cost is logged on its own rather than lost.
            db.record_llm_call("query_expansion", ai_api, exc.usage.model, exc.usage)
        return jsonify({"error": str(exc)}), 400

    return jsonify(
        {
            "reused": False,
            "queries": queries,
            "title": title,
            "usage": {
                "input_tokens": expand_usage.input_tokens,
                "output_tokens": expand_usage.output_tokens,
                "ai_api": expand_usage.provider,
                "model": expand_usage.model,
            },
        }
    )


@app.post("/api/datasets")
def create_dataset():
    """Step 2: given already-expanded queries (from POST /api/datasets/expand)
    and their usage, run OpenAlex retrieval and persist the dataset. Nothing
    is written to the DB until retrieval fully succeeds, so a failed call
    (e.g. OpenAlex's rate limit) leaves no partial state - retrying this
    same request with the same body is always safe, and never re-runs the
    LLM expansion that already happened in step 1."""
    body = _json_body()
    question = _str(body, "question", MAX_QUESTION_CHARS)
    usage = body.get("usage")
    if usage is None:
        usage = {}
    if not isinstance(usage, dict):
        raise InvalidRequest("'usage' must be an object")
    # Short title from the expansion step; carried through here so a retried
    # retrieval keeps it without another LLM call. Optional (a placeholder is
    # made from the topic if missing).
    title = _str(body, "title")[:MAX_DATASET_NAME_CHARS]
    if not question:
        return jsonify({"error": "missing 'question'"}), 400
    queries = _clean_queries(body.get("queries"))

    try:
        from_date, to_date = _optional_range(body)
        usage_api, usage_model = _ai_choice({"ai_api": usage.get("ai_api"), "ai_model": usage.get("model")})
        sources = search_sources.validate_sources(body.get("sources"))
        search_limit = _search_limit(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    input_tokens = _token_count(usage.get("input_tokens"), "input_tokens")
    output_tokens = _token_count(usage.get("output_tokens"), "output_tokens")
    expand_usage = llm.Usage(input_tokens, output_tokens, model=usage_model, provider=usage_api)

    # A long search spends the sources' quotas, so the same search is not run twice at
    # once (a second tab, a double click); the second asker is told, and finds the
    # dataset reused once the first has finished.
    search_key = (question.lower(), from_date, to_date, tuple(sources), tuple(q.lower() for q in queries), search_limit)
    with _exclusive("search", search_key) as acquired:
        if not acquired:
            return jsonify({"error": "This search is already running. Wait for it to finish."}), 409
        return _retrieve_dataset(question, queries, from_date, to_date, title, sources, expand_usage, search_limit)


# Searches that finished while a retrieval was still failing, kept for a few minutes so
# its retry button only re-runs what did not finish (a broad search can be minutes of
# requests). Dropped when the retrieval succeeds, so a later search of the same
# question asks the sources again, and after SEARCH_CACHE_SECONDS, so it is never stale.
# Keyed by (source id, query, from date, to date, limit); the value is (when, SearchResult).
_SEARCH_CACHE = {}
_SEARCH_CACHE_LOCK = threading.Lock()
SEARCH_CACHE_SECONDS = 600
# Bounded by the papers held, not by how many searches: a full search is thousands of
# papers with abstracts, so this keeps the most it can hold to some tens of MB.
SEARCH_CACHE_MAX_PAPERS = 20_000


def _cached_search(key):
    """The finished search stored under `key`, or None."""
    now = time.monotonic()
    with _SEARCH_CACHE_LOCK:
        for stale in [k for k, (when, _) in _SEARCH_CACHE.items() if now - when >= SEARCH_CACHE_SECONDS]:
            del _SEARCH_CACHE[stale]
        entry = _SEARCH_CACHE.get(key)
    return entry[1] if entry else None


def _remember_search(key, found):
    """Keep a finished search, dropping the oldest ones if that holds too many papers."""
    with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE[key] = (time.monotonic(), found)
        # The newest is never dropped for its own size (a search is at most
        # the largest search limit papers), so a retry always keeps the last finished one.
        while len(_SEARCH_CACHE) > 1 and sum(len(f) for _, f in _SEARCH_CACHE.values()) > SEARCH_CACHE_MAX_PAPERS:
            del _SEARCH_CACHE[min(_SEARCH_CACHE, key=lambda k: _SEARCH_CACHE[k][0])]


def _forget_searches(keys):
    with _SEARCH_CACHE_LOCK:
        for key in keys:
            _SEARCH_CACHE.pop(key, None)


def _keep_new(found, dataset_id, cap):
    """(the most relevant papers of one search that the dataset does not hold yet, up to
    `cap`, in rank order; a sentence saying so if more were left out, else None)."""
    known = db.known_in_dataset(dataset_id, found)
    new = [paper for paper in found if openalex.dedupe_key(paper) not in known]
    if len(new) <= cap:
        return new, None
    return new[:cap], (
        f"{len(new):,} new papers were found; the {cap:,} most relevant of them were kept."
    )


def _refresh_cap(dataset_row):
    """How many new papers one search of a check may add: the dataset's own limit, as for
    the first search, so repeated checks do not grow it into a broad pool."""
    return dataset_row.get("search_limit") or search_sources.DEFAULT_SEARCH_LIMIT


def _run_searches(queries, sources, from_date, to_date, limit, unit=None, on_progress=None, keep_new=None):
    """Run every query against every selected source. Returns (candidates, retrieval,
    used): the papers (deduplicated, each with `found_in`, the ids of the sources that kept
    it), how complete each search was (one entry per source
    and query, kept with the dataset so it can be seen later: `total` is what the source
    says matches, `fetched` what it returned, `capped` why any were left out), and the
    cache keys used (see _forget_searches). All of them have to succeed: a source that
    fails (rate limit, rejected key) fails the whole retrieval, with nothing saved, so
    the retry button is always safe and a dataset never silently lacks a source the user
    asked for. The searches that did finish are kept briefly (see _SEARCH_CACHE), so a
    retry does not repeat them. Raises requests.RequestException or SourceError.
    A background job passes `unit` (its way to run one search inside the request gate, and to
    notice a stop before it starts) and `on_progress(done, total)`. A check for new papers
    passes `keep_new=(dataset_id, cap)`: each search then keeps only its `cap` most relevant
    papers the dataset does not hold yet (see _keep_new)."""
    result_lists = []
    retrieval = []
    used = []
    # Which sources kept each paper (by the key dedupe merges on), for its `found_in`.
    found_by = {}
    total = len(sources) * len(queries)
    for source_id in sources:
        for q in queries:
            if on_progress:
                on_progress(len(used), total)
            key = (source_id, q, from_date, to_date, limit)
            found = _cached_search(key)
            if found is None:
                with (unit() if unit else nullcontext()):
                    found = search_sources.SEARCH_SOURCES_BY_ID[source_id].search(q, from_date, to_date, limit)
                _remember_search(key, found)
            used.append(key)
            fetched = getattr(found, "fetched", len(found))
            capped = getattr(found, "capped", None)
            capped_by = None if not capped else ("limit" if fetched >= limit else "source")
            total_matched = getattr(found, "total", None)
            if keep_new:
                # In the gate like the search itself, so a restore cannot swap the data mid-read.
                with (unit() if unit else nullcontext()):
                    found, left_out = _keep_new(found, *keep_new)
                # For a check, "fetched" is how many new papers were kept.
                fetched = len(found)
                if left_out:
                    # Keep the read ceiling's note too: new papers ranked past it were never seen.
                    # A source's own limit stays marked as the source's, so the page still lists it.
                    capped = " ".join(s for s in (left_out, capped) if s)
                    capped_by = "source" if capped_by == "source" else "limit"
            result_lists.append(found)
            for paper in found:
                found_by.setdefault(openalex.dedupe_key(paper), set()).add(source_id)
            retrieval.append(
                {
                    "source": source_id,
                    "query": q,
                    "total": total_matched,
                    "fetched": fetched,
                    "kept": len(found),
                    "capped": capped,
                    # Why, so the page can tell the user's own limit (narrow the question) from
                    # a limit of the source's: "limit", "source", or None if nothing was left out.
                    "capped_by": capped_by,
                }
            )
    # Copies, not the dicts themselves: those are also held in _SEARCH_CACHE. `found_in` is the
    # search's source id, never the paper's own "source" (Elsevier's results say "scopus").
    candidates = [
        {**paper, "found_in": sorted(found_by.get(openalex.dedupe_key(paper), ()))}
        for paper in openalex.dedupe(result_lists)
    ]
    return candidates, retrieval, used


def _search_failure_message(exc):
    """(message, http status) for a search that failed (an exception from _run_searches)."""
    if isinstance(exc, requests.HTTPError):
        return _openalex_error(exc)
    if isinstance(exc, requests.RequestException):
        app.logger.warning("OpenAlex request failed: %s", redact(exc))
        return "Failed to reach OpenAlex. Please try again.", 502
    return str(exc), 502


def _search_failure(exc):
    """The response for a search that failed (an exception from _run_searches)."""
    message, status = _search_failure_message(exc)
    return jsonify({"error": message}), status


def _retrieve_dataset(question, queries, from_date, to_date, title, sources, expand_usage, search_limit):
    """Run every query against every selected source and save the dataset (the
    caller holds the search's lock)."""
    try:
        candidates, retrieval, used = _run_searches(queries, sources, from_date, to_date, search_limit)
    except (requests.RequestException, SourceError) as exc:
        return _search_failure(exc)

    # One transaction: a failure here leaves no half-made dataset, and the finished
    # searches stay kept (see _SEARCH_CACHE) so the retry does not repeat them.
    dataset_id = db.save_retrieved_dataset(
        question,
        queries,
        candidates,
        expand_usage,
        from_date=from_date,
        to_date=to_date,
        name=title,
        sources=sources,
        retrieval=retrieval,
        search_limit=search_limit,
    )
    _forget_searches(used)

    dataset_row = db.get_dataset(dataset_id)
    papers = db.get_dataset_papers(dataset_id)
    return jsonify(_dataset_to_dict(dataset_row, papers))


# A refresh searches from this long before the last check, not from it: sources index
# papers late and PubMed dates some by their print issue, so a paper that appeared just
# before the last check can show up only now. Papers already held are absorbed.
REFRESH_OVERLAP_DAYS = 45


def _refresh_window(dataset_row, today):
    """(from_date, to_date) to search for papers that have appeared since the dataset was
    last searched. Raises InvalidRequest if the search ended in the past, since nothing
    newer can fall inside it.

    Searching the whole original range again would return the same most-relevant
    papers, and on a broad topic the new ones would rarely make the cut, so the window
    is narrowed to the time since the last search (less the overlap above)."""
    to_date = dataset_row["to_date"]
    if to_date and to_date < today.isoformat():
        raise InvalidRequest(
            f"This search ends on {to_date}, so no newer papers can appear. "
            "Start a new search with a later end date."
        )
    last = dataset_row.get("last_refresh") or {}
    searched_on = datetime.date.fromisoformat((last.get("at") or dataset_row["created_at"])[:10])
    since = (searched_on - datetime.timedelta(days=REFRESH_OVERLAP_DAYS)).isoformat()
    return max(dataset_row["from_date"] or "", since), to_date


@app.post("/api/datasets/<int:dataset_id>/refresh")
def refresh_dataset(dataset_id):
    """Check the dataset's sources again for papers that have appeared since it was
    last searched, and add only the new ones (nothing is spent on the AI: the saved
    queries are reused). Papers already in the dataset, with their excluded and read
    states, are untouched."""
    dataset_row = db.get_dataset(dataset_id)
    if dataset_row is None:
        return jsonify({"error": "dataset not found"}), 404
    if dataset_row.get("pending"):
        return jsonify({"error": "This dataset's search has not finished."}), 400
    try:
        sources = search_sources.validate_sources(dataset_row["sources"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    queries = llm.clean_queries([q for q in dataset_row["expanded_queries"] if isinstance(q, str)])
    from_date, to_date = _refresh_window(dataset_row, datetime.date.today())
    # Not the dataset's own limit: see REFRESH_SEARCH_LIMIT.
    limit = search_sources.REFRESH_SEARCH_LIMIT

    with _exclusive("search", ("refresh", dataset_id)) as acquired:
        if not acquired:
            return jsonify({"error": "This dataset is already being checked. Wait for it to finish."}), 409
        try:
            candidates, retrieval, used = _run_searches(
                queries, sources, from_date, to_date, limit, keep_new=(dataset_id, _refresh_cap(dataset_row))
            )
        except (requests.RequestException, SourceError) as exc:
            return _search_failure(exc)
        new_ids = db.save_refresh(
            dataset_id, candidates, {"from_date": from_date, "to_date": to_date, "retrieval": retrieval}
        )
        _forget_searches(used)
        dataset = _dataset_to_dict(db.get_dataset(dataset_id), db.get_dataset_papers(dataset_id, include_excluded=True))
        return jsonify({"new_count": len(new_ids), "dataset": dataset})


@app.get("/api/datasets")
def list_datasets():
    by_dataset, _ = _job_index()
    return jsonify({"datasets": [_with_dataset_state(d, by_dataset) for d in db.list_datasets()]})


@app.get("/api/datasets/<int:dataset_id>")
def get_dataset(dataset_id):
    dataset_row = db.get_dataset(dataset_id)
    if not dataset_row:
        return jsonify({"error": "dataset not found"}), 404
    papers = db.get_dataset_papers(dataset_id, include_excluded=True)
    return jsonify(_dataset_to_dict(dataset_row, papers))


@app.patch("/api/datasets/<int:dataset_id>")
def update_dataset(dataset_id):
    """Rename a dataset (its short title). The topic it was retrieved with is
    not editable."""
    if db.get_dataset(dataset_id) is None:
        return jsonify({"error": "dataset not found"}), 404
    name = _str(_json_body(), "name", MAX_DATASET_NAME_CHARS)
    if not name:
        return jsonify({"error": "'name' cannot be blank"}), 400
    db.rename_dataset(dataset_id, name)
    return jsonify(
        _dataset_to_dict(db.get_dataset(dataset_id), db.get_dataset_papers(dataset_id, include_excluded=True))
    )


@app.delete("/api/datasets/<int:dataset_id>")
def delete_dataset(dataset_id):
    """Soft delete of the grouping only; papers and runs that used it are
    left alone."""
    if db.get_dataset(dataset_id) is None:
        return jsonify({"error": "dataset not found"}), 404
    db.stop_jobs_for(dataset_id=dataset_id)
    db.delete_dataset(dataset_id)
    return jsonify({"ok": True})


@app.patch("/api/analysis-runs/<int:run_id>")
def update_analysis_run(run_id):
    """Rename a run and/or set its spending limit (`max_usd`, null to remove it). Names
    are unique among live runs (case-insensitive)."""
    run_row = db.get_analysis_run(run_id)
    if run_row is None:
        return jsonify({"error": "analysis run not found"}), 404
    body = _json_body()
    # Both checked before either is saved, so a refused request changes nothing.
    sets_limit = "max_usd" in body
    max_usd = _max_usd(body["max_usd"]) if sets_limit else None
    saved = run_row["name"]
    if "name" in body or not sets_limit:
        name = " ".join(_str(body, "name").split())
        if not name:
            return jsonify({"error": "'name' cannot be blank"}), 400
        if len(name) > db.MAX_RUN_NAME_CHARS:
            return jsonify({"error": f"'name' must be at most {db.MAX_RUN_NAME_CHARS} characters"}), 400
        saved = db.rename_analysis_run(run_id, name)
        if saved is None:
            return jsonify({"error": "Another analysis run already has that name"}), 409
    if sets_limit:
        db.set_run_max_usd(run_id, max_usd)
    return jsonify({"id": run_id, "name": saved, "max_usd": max_usd if sets_limit else run_row["max_usd"]})


@app.delete("/api/analysis-runs/<int:run_id>")
def delete_analysis_run(run_id):
    if db.get_analysis_run(run_id) is None:
        return jsonify({"error": "analysis run not found"}), 404
    db.stop_jobs_for(run_id=run_id)
    db.delete_analysis_run(run_id)
    return jsonify({"ok": True})


@app.post("/api/datasets/<int:dataset_id>/find-abstracts")
def find_dataset_abstracts(dataset_id):
    """Look up missing abstracts (by DOI, from abstracts.py's sources) for one
    chunk of the dataset's papers. The client calls this repeatedly, like an
    analysis run's /process, until `remaining` is 0. It is stateless: the
    client sends back the paper ids already attempted (skip_ids, so a paper
    with no abstract anywhere isn't retried forever) and any sources that
    failed (skip_sources, so a rejected key isn't retried per paper)."""
    dataset_row = db.get_dataset(dataset_id)
    if dataset_row is None:
        return jsonify({"error": "dataset not found"}), 404
    if dataset_row.get("pending"):
        return jsonify({"error": "This dataset's search has not finished."}), 400

    body = _json_body()
    skip_ids = body.get("skip_ids") or []
    skip_sources = body.get("skip_sources") or []
    if (
        not isinstance(skip_ids, list)
        or len(skip_ids) > MAX_SKIP_IDS
        or not all(isinstance(i, int) and not isinstance(i, bool) for i in skip_ids)
    ):
        return jsonify({"error": f"'skip_ids' must be a list of at most {MAX_SKIP_IDS} integers"}), 400
    if (
        not isinstance(skip_sources, list)
        or len(skip_sources) > len(abstracts.SOURCE_IDS)
        or not all(isinstance(s, str) for s in skip_sources)
        or not set(skip_sources) <= abstracts.SOURCE_IDS
    ):
        return jsonify({"error": "'skip_sources' must be a list of known source ids"}), 400

    with _exclusive("lookup", dataset_id) as acquired:
        if not acquired:
            return jsonify({"error": "A lookup is already running for this dataset."}), 409
        return jsonify(_find_abstracts_chunk(dataset_id, set(skip_ids), set(skip_sources)))


def _find_abstracts_chunk(dataset_id, attempted_before, skipped):
    """One chunk of the lookup, as the dict /find-abstracts returns."""
    # Papers a lookup already completed for without finding an abstract are
    # left out, so opening a dataset or clicking the button again doesn't ask
    # the same sources the same question. Saving a new API key clears those
    # marks (see set_api_key), since a new source can be asked.
    missing = db.get_dataset_papers_missing_abstract(dataset_id)
    no_doi = sum(1 for _, doi, _, _ in missing if not abstracts.normalize_doi(doi))
    candidates = [
        (paper_id, doi, title)
        for paper_id, doi, checked, title in missing
        if paper_id not in attempted_before and abstracts.normalize_doi(doi) and not checked
    ]
    batch = candidates[:FIND_ABSTRACTS_CHUNK_SIZE]

    source_errors = {}
    filled = []
    checked_ids = []
    results = abstracts.lookup_batch(
        batch, frozenset(skipped), db.get_abstract_answers([paper_id for paper_id, _, _ in batch])
    )
    # Saved in the batch's own order, on this thread.
    for paper_id, doi, title in batch:
        found = results[paper_id]
        source_errors.update(found.errors)
        skipped.update(found.errors)
        if found.abstract and db.set_paper_abstract_if_blank(paper_id, found.abstract, found.source):
            filled.append(db.get_paper(paper_id))
            continue
        # Remember which sources said "no abstract", so a later lookup asks only the rest.
        if found.answered:
            db.add_abstract_answers(paper_id, found.answered)
        # Recorded as looked up only once every source that applies has answered: one that
        # was down or skipped has not been asked, and the paper must be tried again.
        if found.complete:
            db.mark_abstract_checked(paper_id)
            checked_ids.append(paper_id)

    return {
        "attempted": [paper_id for paper_id, _, _ in batch],
        "filled": filled,
        "checked": checked_ids,
        "remaining": len(candidates) - len(batch),
        "no_doi": no_doi,
        "source_errors": source_errors,
    }


@app.patch("/api/datasets/<int:dataset_id>/papers/<int:paper_id>")
def update_dataset_paper(dataset_id, paper_id):
    """Exclude (or restore) a paper within this dataset. Excluded papers stay
    in the dataset but are skipped when it's used in an analysis run."""
    if db.get_dataset(dataset_id) is None:
        return jsonify({"error": "dataset not found"}), 404
    excluded = _json_body().get("excluded")
    if not isinstance(excluded, bool):
        return jsonify({"error": "'excluded' must be true or false"}), 400
    if not db.set_dataset_paper_excluded(dataset_id, paper_id, excluded):
        return jsonify({"error": "paper not in dataset"}), 404
    return jsonify({"id": paper_id, "excluded": excluded})


MAX_PAPER_TITLE_CHARS = 1000
MAX_PAPER_ABSTRACT_CHARS = 20_000
MAX_PAPER_VENUE_CHARS = 300
MAX_PAPER_URL_CHARS = 2000
MIN_PAPER_YEAR, MAX_PAPER_YEAR = 1000, 2100


@app.patch("/api/papers/<int:paper_id>")
def update_paper(paper_id):
    """Manual correction/fill-in for paper data OpenAlex didn't have -
    mainly a missing abstract, but any editable field goes through here.
    A paper is a single shared row across every dataset it appears in
    (PLAN.md's Paper model), so this edit is visible everywhere that paper
    shows up, not just the dataset the user happened to be looking at."""
    if db.get_paper(paper_id) is None:
        return jsonify({"error": "paper not found"}), 404

    body = _json_body()
    fields = {}
    if "title" in body:
        title = _str(body, "title", MAX_PAPER_TITLE_CHARS)
        if not title:
            return jsonify({"error": "'title' cannot be blank"}), 400
        fields["title"] = title
    if "abstract" in body:
        fields["abstract"] = _str(body, "abstract", MAX_PAPER_ABSTRACT_CHARS)
    # The DOI is deliberately not editable: it's how the same paper is
    # recognized across searches (db.get_or_create_paper), so changing it
    # would split off a duplicate that lacks the user's edits.
    if "venue" in body:
        fields["venue"] = _str(body, "venue", MAX_PAPER_VENUE_CHARS) or None
    if "url" in body:
        raw_url = body.get("url")
        if isinstance(raw_url, str) and len(raw_url) > MAX_PAPER_URL_CHARS:
            return jsonify({"error": f"'url' must be at most {MAX_PAPER_URL_CHARS} characters"}), 400
        url = safe_url(raw_url)
        # Blank clears the link; anything else must be a web address, since it
        # is opened in the browser (javascript: and data: links are refused).
        if url is None and isinstance(raw_url, str) and raw_url.strip():
            return jsonify({"error": "'url' must start with http:// or https://"}), 400
        if url is None and raw_url is not None and not isinstance(raw_url, str):
            return jsonify({"error": "'url' must be text"}), 400
        fields["url"] = url
    if "year" in body:
        year = body.get("year")
        if year is not None and (
            isinstance(year, bool) or not isinstance(year, int) or not MIN_PAPER_YEAR <= year <= MAX_PAPER_YEAR
        ):
            return jsonify({"error": f"'year' must be a year from {MIN_PAPER_YEAR} to {MAX_PAPER_YEAR}"}), 400
        fields["year"] = year

    # Not a data correction: whether the user has read the paper, shared like
    # the edits above across every dataset and run it appears in.
    read = body.get("read") if "read" in body else None
    if "read" in body and not isinstance(read, bool):
        return jsonify({"error": "'read' must be true or false"}), 400

    if not fields and read is None:
        return jsonify({"error": "no editable fields provided"}), 400

    if fields:
        db.update_paper(paper_id, fields)
    if read is not None:
        db.set_paper_read(paper_id, read)
    return jsonify(db.get_paper(paper_id))


MAX_RUN_USD = 10_000


def _limit_reached(max_usd, spent):
    """Whether a run with this spending limit may not score another chunk. It is checked
    before a chunk, so a run can pass its limit by up to one chunk's cost."""
    return max_usd is not None and spent >= max_usd


def _next_limit(run_row, spent):
    """The limit Resume raises a run to once its limit has stopped it: the current one plus the
    limit the run started with (`limit_step`; an older run's current limit; never under a cent), as many times as it
    takes to be above what is spent (a batch can go past the limit), at most MAX_RUN_USD. None when
    the run has no limit or cannot go higher."""
    max_usd = run_row["max_usd"]
    if max_usd is None:
        return None
    # At least a cent, so the steps below always move the limit (a limit can be any amount above 0).
    step = max(run_row["limit_step"] or max_usd, 0.01)
    steps = math.floor(max(spent - max_usd, 0) / step) + 1
    # The division can land just under a whole number ($0.30 spent on a $0.10 step gives 1.999...),
    # which would make the new limit equal what is spent; add steps until it is truly above it.
    while round(max_usd + steps * step, 4) <= spent and max_usd + steps * step < MAX_RUN_USD:
        steps += 1
    new = round(min(max_usd + steps * step, MAX_RUN_USD), 4)
    return new if new > spent and new > max_usd else None


def _max_usd(value):
    """A run's spending limit in dollars: None (no limit) or a number above 0."""
    if value is None:
        return None
    # One range check, no float conversion: a huge whole number would raise OverflowError in
    # math.isfinite (a 500), and NaN and infinity fail the range check by themselves.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_RUN_USD:
        raise InvalidRequest(f"'max_usd' must be an amount above 0 and at most {MAX_RUN_USD}")
    return round(float(value), 4)


def _run_request(body):
    """What a request to start (or price) a run asks for, validated: (dataset_ids,
    grading_prompt, prompt_id, include_retracted, ai_api, ai_model). Raises InvalidRequest."""
    dataset_ids = body.get("dataset_ids")
    grading_prompt = _str(body, "grading_prompt", MAX_PROMPT_DESCRIPTION_CHARS)
    prompt_id = body.get("prompt_id")
    # Retracted papers are not scored (and paid for) unless the user asks for them.
    include_retracted = body.get("include_retracted", False)
    if not isinstance(include_retracted, bool):
        raise InvalidRequest("'include_retracted' must be true or false")

    if not isinstance(dataset_ids, list) or not dataset_ids:
        raise InvalidRequest("missing or empty 'dataset_ids'")
    if prompt_id is not None:
        # An existing saved prompt: its own description is used, so any
        # grading_prompt text in the body is ignored.
        prompt_id = _int_id(prompt_id, "prompt_id")
        if db.get_prompt(prompt_id) is None:
            raise InvalidRequest("prompt not found")
    elif not grading_prompt:
        raise InvalidRequest("missing 'prompt_id' or 'grading_prompt'")
    # De-duplicated, order preserved - a repeated id would otherwise hit
    # analysis_run_dataset's (run_id, dataset_id) PK constraint on the
    # second insert and crash with a raw 500 instead of a clean error.
    dataset_ids = list(dict.fromkeys(_int_id(d, "dataset_ids") for d in dataset_ids))
    try:
        ai_api, ai_model = _ai_choice(body)
    except ValueError as exc:
        raise InvalidRequest(str(exc)) from exc

    for dataset_id in dataset_ids:
        if db.get_dataset(dataset_id) is None:
            raise InvalidRequest(f"dataset {dataset_id} not found")
    if db.pending_dataset_ids(dataset_ids):
        raise InvalidRequest("A dataset you chose is still being created. Wait for its search to finish.")
    return dataset_ids, grading_prompt, prompt_id, include_retracted, ai_api, ai_model


@app.post("/api/analysis-runs")
def create_analysis_run():
    body = _json_body()
    dataset_ids, grading_prompt, prompt_id, include_retracted, ai_api, ai_model = _run_request(body)
    max_usd = _max_usd(body.get("max_usd"))
    # "start" queues the grading in the same request, so a browser closed between creating the run
    # and asking for it to start cannot leave a run that nothing is going to grade.
    start = body.get("start", False)
    if not isinstance(start, bool):
        raise InvalidRequest("'start' must be true or false")
    run_id = db.create_analysis_run(
        dataset_ids, grading_prompt, ai_api, ai_model, prompt_id, include_retracted=include_retracted, max_usd=max_usd
    )
    if start:
        _enqueue("run_score", run_id=run_id)
    return jsonify(_run_to_dict(db.get_analysis_run(run_id)))


@app.post("/api/analysis-runs/estimate")
def estimate_analysis_run():
    """What starting this run would roughly cost, without starting it or calling the AI
    (the body is the same as for creating one). Based on what the prompts will contain and,
    once this model has scored enough of the user's papers, on what it really wrote
    for them (`basis` says which). Approximate: shown as "about"."""
    dataset_ids, grading_prompt, prompt_id, include_retracted, ai_api, ai_model = _run_request(_json_body())
    examples = []
    if prompt_id is not None:
        inputs = db.get_scoring_inputs(prompt_id)
        if inputs is None:  # deleted since the request was checked
            raise InvalidRequest("prompt not found")
        grading_prompt, examples = inputs
    observed = db.observed_output_tokens_per_paper(ai_api, ai_model)
    estimate = llm.estimate_scoring_cost(
        db.get_estimate_candidates(dataset_ids, include_retracted),
        grading_prompt,
        examples,
        ai_api,
        ai_model,
        SCORE_CHUNK_SIZE,
        output_tokens_per_paper=observed[0] if observed else None,
    )
    estimate["basis"] = "history" if observed else "default"
    estimate["approximate"] = True
    return jsonify(estimate)


@app.get("/api/analysis-runs")
def list_analysis_runs():
    _, by_run = _job_index()
    runs = []
    for run in db.list_all_runs():
        state, job = jobs.run_state(run["unscored_count"], by_run.get(run["id"], []))
        runs.append({**run, "state": state, "job": jobs.public_job(job)})
    return jsonify({"runs": runs})


def _run_to_dict(run_row):
    run = dict(run_row)
    # The scoring snapshot is internal (full abstracts); the client only
    # needs to know which prompt the run belongs to.
    run.pop("examples_snapshot", None)
    run.pop("name_auto", None)
    prompt = db.get_prompt(run["prompt_id"], include_deleted=True) if run.get("prompt_id") else None
    run["prompt"] = (
        {"id": prompt["id"], "name": prompt["name"], "deleted": prompt["deleted_at"] is not None}
        if prompt
        else None
    )
    run["datasets"] = db.get_run_datasets(run["id"])
    run["results"] = db.get_run_results(run["id"])
    run["remaining"] = db.count_unscored_papers(run["id"])
    # The papers still to be graded are listed so the page can show them (without a grade) beside the
    # graded ones, which `results` already holds. Sending the graded ones a second time (abstracts and
    # all) would only double a large run's download, on every reload as it is graded.
    run["candidate_papers"] = db.get_run_candidate_papers(run["id"], unscored_only=True) if run["remaining"] else []
    run["include_retracted"] = bool(run["include_retracted"])
    # Retracted papers this run's datasets hold but it does not score, so the page can say so.
    run["retracted_left_out"] = db.count_retracted_left_out(run["id"])
    run["cost"] = round(db.get_run_cost(run["id"]), 6)
    # What scoring alone has cost (the limit is checked against this, not `cost`, which
    # also holds the datasets' query expansion), and whether the limit is what is
    # holding the run back.
    run["scoring_cost"] = round(db.get_run_scoring_cost(run["id"]), 6)
    run["limit_reached"] = _limit_reached(run["max_usd"], run["scoring_cost"]) and run["remaining"] > 0
    # What Resume would raise the limit to, so the page can say so without its own copy of the rule.
    run["next_limit"] = _next_limit(run, run["scoring_cost"]) if run["limit_reached"] else None
    run.pop("limit_step", None)
    _, by_run = _job_index()
    state, job = jobs.run_state(run["remaining"], by_run.get(run["id"], []))
    run["state"], run["job"] = state, jobs.public_job(job)
    return run


@app.get("/api/analysis-runs/<int:run_id>")
def get_analysis_run(run_id):
    run_row = db.get_analysis_run(run_id)
    if not run_row:
        return jsonify({"error": "analysis run not found"}), 404
    return jsonify(_run_to_dict(run_row))


@app.get("/api/analysis-runs/<int:run_id>/live")
def get_live_grades(run_id):
    """The grades being written right now, before their batch is saved (see live_grades.py). The page
    asks several times a second while a run is graded, so this reads nothing from the database; a
    run that is not being graded, or does not exist, is simply not active."""
    return jsonify(live_grades.snapshot(run_id))


MAX_EXPORT_IDS = 50_000


def _export_response(papers, name, scored):
    """The file for a POST .../export: `format` (csv, ris or bibtex) and, optionally,
    `paper_ids`, the papers to include in that order (the page sends what its filter
    and sort show). Ids that are not among `papers` are ignored, so a paper excluded
    in another tab since the page loaded does not fail the download. Without
    `paper_ids`, every paper in `papers`."""
    body = _json_body()
    fmt = _str(body, "format", 20).lower()
    if fmt not in export.FORMATS:
        raise InvalidRequest(f"'format' must be one of {', '.join(export.FORMATS)}")
    ids = body.get("paper_ids")
    if ids is not None:
        if not isinstance(ids, list) or len(ids) > MAX_EXPORT_IDS:
            raise InvalidRequest("'paper_ids' must be a list of paper ids")
        by_id = {paper["id"]: paper for paper in papers}
        papers = [by_id[i] for i in dict.fromkeys(_int_id(raw, "paper_ids") for raw in ids) if i in by_id]
    if not papers:
        raise InvalidRequest("There are no papers to export.")
    data, content_type, extension = export.build(fmt, papers, scored=scored)
    filename = export.safe_filename(name, extension, datetime.date.today().isoformat())
    return Response(
        data, content_type=content_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@app.post("/api/analysis-runs/<int:run_id>/export")
def export_analysis_run(run_id):
    run_row = db.get_analysis_run(run_id)
    if not run_row:
        return jsonify({"error": "analysis run not found"}), 404
    return _export_response(db.get_run_results(run_id), run_row.get("name"), scored=True)


@app.post("/api/datasets/<int:dataset_id>/export")
def export_dataset(dataset_id):
    dataset_row = db.get_dataset(dataset_id)
    if not dataset_row:
        return jsonify({"error": "dataset not found"}), 404
    return _export_response(db.get_dataset_papers(dataset_id), dataset_row["name"], scored=False)


@app.post("/api/analysis-runs/<int:run_id>/process")
def process_analysis_run(run_id):
    with _exclusive("run", run_id) as acquired:
        if not acquired:
            return jsonify({"error": "This run is already being graded. Wait for it to finish."}), 409
        with live_grades.tracking(run_id):
            return _process_run_chunk(run_id)


def _limit_message(run_row):
    step = max(run_row["limit_step"] or run_row["max_usd"], 0.01)
    return (
        f"This run reached its spending limit of ${run_row['max_usd']:.2f}. "
        f"Resume raises it by ${step:.2f} and carries on."
    )


def _process_run_chunk(run_id):
    """The /process response for one chunk (the caller holds the run's lock)."""
    try:
        outcome, run_row, processed = _score_next_chunk(run_id)
    except llm.LLMError as exc:
        # Leave the run "running" with nothing written for this chunk, so the
        # next /process call retries the same unscored remainder instead of
        # skipping or duplicating anything.
        return jsonify({"error": str(exc)}), 400
    if outcome == "missing":
        return jsonify({"error": "analysis run not found"}), 404
    if outcome == "limit":
        # Nothing is written and the run is left as it is, so raising the limit and
        # calling /process again carries on from the same unscored papers.
        return jsonify({"error": _limit_message(run_row), "limit_reached": True}), 400
    return jsonify({**_run_to_dict(run_row), "processed": processed})


def _score_next_chunk(run_id, raise_interrupted=False):
    """Grade one chunk of the run's ungraded papers (the caller holds the run's lock, so the
    unscored set can't be taken by a second request or job meanwhile). Returns (outcome, run row,
    papers scored): outcome is "missing" (no such run), "nothing_left" (the run is finished),
    "limit" (its spending limit stops it, nothing written) or "scored". Raises llm.LLMError when
    the AI call fails; nothing is written for that chunk then. A reply that broke off partway has
    its finished grades saved; with `raise_interrupted` the failure is then raised as well, if it
    may pass, so that the caller waits (and in the end gives up) as for any other: asking again at
    once would send, and bill, nearly the whole batch each time."""
    run_row = db.get_analysis_run(run_id)
    if not run_row:
        return "missing", None, 0

    chunk = db.get_unscored_papers(run_id, SCORE_CHUNK_SIZE)
    if not chunk:
        # Nothing left to score. A run still marked "running" is finished: its
        # last unscored papers may all have been excluded since it started.
        if run_row["status"] != "completed":
            db.mark_run_completed(run_id)
            run_row = db.get_analysis_run(run_id)
        return "nothing_left", run_row, 0

    if _limit_reached(run_row["max_usd"], db.get_run_scoring_cost(run_id)):
        return "limit", run_row, 0

    if run_row["status"] == "completed":
        # Papers have come back since the run finished (an excluded one was
        # restored, or a dataset gained papers): the run is in progress again
        # until they are scored. Its prompt, examples and earlier scores stand.
        db.reopen_run(run_id)
        run_row = db.get_analysis_run(run_id)

    # Only a prompt created by this run (from New Evaluation) is still waiting for an
    # AI title; existing prompts never ask for one.
    prompt = db.get_prompt(run_row["prompt_id"], include_deleted=True) if run_row["prompt_id"] else None
    want_title = bool(prompt and prompt["title_pending"])

    interruptions = []
    try:
        scores, usage, title = llm.score_batch(
            run_row["grading_prompt"],
            [{**paper, "id": str(paper["id"])} for paper in chunk],
            run_row["ai_api"],
            run_row["ai_model"],
            examples=run_row["examples_snapshot"],
            want_title=want_title,
            on_live=lambda grades, writing: live_grades.update(run_id, grades, writing),
            on_interrupted=interruptions.append,
        )
    except llm.LLMError as exc:
        live_grades.discard(run_id)
        if exc.usage is not None:
            # The model answered (and was billed) but the answer was unusable: keep the cost.
            db.record_llm_call("scoring", run_row["ai_api"], exc.usage.model, exc.usage, run_id=run_id)
        raise

    scores_by_paper_id = {int(paper_id): scored for paper_id, scored in scores.items()}
    db.record_analysis_chunk(run_id, scores_by_paper_id, usage)
    live_grades.saved(run_id)
    if want_title:
        db.set_generated_prompt_title(prompt["id"], title)
    if raise_interrupted and interruptions and interruptions[0].retryable:
        raise interruptions[0]

    if not db.count_unscored_papers(run_id):
        db.mark_run_completed(run_id)
    run_row = db.get_analysis_run(run_id)
    return "scored", run_row, len(scores_by_paper_id)


MAX_PROMPT_NAME_CHARS = 120
MAX_PROMPT_DESCRIPTION_CHARS = 4000


def _prompt_fields(body):
    """(name, description, error) from a create/edit body."""
    name = _str(body, "name", MAX_PROMPT_NAME_CHARS)
    description = _str(body, "description", MAX_PROMPT_DESCRIPTION_CHARS)
    if not name:
        return None, None, "'name' cannot be blank"
    if not description:
        return None, None, "'description' cannot be blank"
    return name, description, None


@app.get("/api/prompts")
def list_prompts():
    return jsonify({"prompts": db.list_prompts()})


@app.post("/api/prompts")
def create_prompt():
    name, description, error = _prompt_fields(_json_body())
    if error:
        return jsonify({"error": error}), 400
    prompt_id = db.create_prompt(name, description)
    return jsonify(_prompt_to_dict(db.get_prompt(prompt_id)))


def _prompt_to_dict(prompt):
    prompt["examples"] = db.list_prompt_examples(prompt["id"])
    prompt["example_limit"] = db.EXAMPLE_LIMIT
    return prompt


@app.get("/api/prompts/<int:prompt_id>")
def get_prompt(prompt_id):
    prompt = db.get_prompt(prompt_id)
    if not prompt:
        return jsonify({"error": "prompt not found"}), 404
    return jsonify(_prompt_to_dict(prompt))


@app.patch("/api/prompts/<int:prompt_id>")
def update_prompt(prompt_id):
    if db.get_prompt(prompt_id) is None:
        return jsonify({"error": "prompt not found"}), 404
    name, description, error = _prompt_fields(_json_body())
    if error:
        return jsonify({"error": error}), 400
    db.update_prompt(prompt_id, name, description)
    return jsonify(_prompt_to_dict(db.get_prompt(prompt_id)))


@app.delete("/api/prompts/<int:prompt_id>")
def delete_prompt(prompt_id):
    if db.get_prompt(prompt_id) is None:
        return jsonify({"error": "prompt not found"}), 404
    db.delete_prompt(prompt_id)
    return jsonify({"ok": True})


@app.delete("/api/prompts/<int:prompt_id>/examples/<int:example_id>")
def remove_prompt_example(prompt_id, example_id):
    if db.get_prompt(prompt_id) is None:
        return jsonify({"error": "prompt not found"}), 404
    if not db.remove_prompt_example(prompt_id, example_id):
        return jsonify({"error": "example not found"}), 404
    return jsonify({"ok": True})


@app.patch("/api/analysis-runs/<int:run_id>/results/<int:paper_id>")
def update_run_result(run_id, paper_id):
    """Set the user's relevance call on one graded paper in this run."""
    if not db.get_analysis_run(run_id):
        return jsonify({"error": "analysis run not found"}), 404
    relevance = _json_body().get("relevance")
    if not isinstance(relevance, str) or relevance not in db.RELEVANCE_VALUES:
        return jsonify({"error": "'relevance' must be relevant, neutral or not_relevant"}), 400
    if not db.set_result_relevance(run_id, paper_id, relevance):
        return jsonify({"error": "that paper has no result in this run"}), 404
    return jsonify({"id": paper_id, "relevance": relevance})


@app.post("/api/analysis-runs/<int:run_id>/examples")
def mark_run_example(run_id):
    """Save one scored paper from this run as a good example for the run's
    prompt. Stores a copy of the score and reasoning as they are now."""
    run_row = db.get_analysis_run(run_id)
    if not run_row:
        return jsonify({"error": "analysis run not found"}), 404
    prompt = db.get_prompt(run_row["prompt_id"]) if run_row["prompt_id"] else None
    if not prompt:
        return jsonify({"error": "this run's prompt no longer exists"}), 400

    paper_id = _int_id(_json_body().get("paper_id"), "paper_id")

    result = db.get_run_result(run_id, paper_id)
    if not result or result["score"] is None or not result["rationale"]:
        return jsonify({"error": "that paper has no grade in this run"}), 400

    db.add_prompt_example(prompt["id"], paper_id, run_id, result["score"], result["rationale"])
    return jsonify({"ok": True, "prompt_id": prompt["id"]})


@app.get("/")
@app.get("/<path:path>")
def serve_frontend(path="index.html"):
    # Serve the requested static asset if it exists; otherwise fall back to
    # index.html so any future client-side route (e.g. a "past runs" page)
    # still loads the app instead of 404ing on direct navigation/refresh.
    # safe_join resolves ".."/absolute-path traversal to None *before* we ever
    # touch the filesystem, so a crafted path can't be used to probe for the
    # existence of arbitrary files outside STATIC_DIR.
    # An unknown API path is an error, not a client-side route: without this a
    # mistyped or removed endpoint would answer 200 with the app's HTML page.
    if path == "api" or path.startswith("api/"):
        return jsonify({"error": "not found"}), 404
    safe_path = safe_join(str(STATIC_DIR), path)
    if safe_path and Path(safe_path).is_file():
        return send_from_directory(STATIC_DIR, path)
    return send_from_directory(STATIC_DIR, "index.html")


def _open_browser(port=None, token=None):
    """Open the browser on the app: through the private link when there is a secret
    (the page reads it from the address and keeps it), else on the plain address."""
    url = access.launch_url(port or PORT, token)
    if os.environ.get("LIT_REVIEW_NO_BROWSER"):  # tests: say so instead of opening one
        print(f"Would open {url}")
        return
    webbrowser.open(url)


# The whole probe of a busy port, not each read: a per-read timeout starts again
# with every byte, so a program that streams or drips data would hold it forever.
HEALTH_PROBE_SECONDS = 3
# Long enough for a listener to accept a loopback connection (milliseconds, with
# a wide margin), short enough that a free port costs a launch almost nothing.
PORT_CONNECT_SECONDS = 0.25
HEALTH_PROBE_MAX_BYTES = 65536


def _health_reply(data):
    """The JSON object in `data` (the raw bytes a server sent back) if it is a 200
    whose body says this is Lit Review, else None. Anything else, including a
    program that does not speak HTTP at all, is not."""
    head, separator, body = data.partition(b"\r\n\r\n")
    if not separator:
        return None
    status = head.split(b"\r\n", 1)[0].split(None, 2)
    if len(status) < 2 or not status[0].startswith(b"HTTP/") or status[1] != b"200":
        return None
    try:
        reply = json.loads(body)
    except ValueError:  # not JSON, or not UTF-8
        return None
    if isinstance(reply, dict) and reply.get("app") == "lit-review":
        return reply
    return None


def _is_our_health_reply(data):
    return _health_reply(data) is not None


def probe_port(port):
    """What is listening on 127.0.0.1:port, as (state, reply): (None, None) if
    nothing, ("other", None) if something that is not Lit Review, or ("ours", reply)
    with the JSON the app answered to GET /api/health.

    Whether anything listens is decided by connecting, with a short timeout:
    a listener accepts a loopback connection in a few milliseconds (even one on
    all interfaces or dual-stack IPv6, which binding the port to test it would
    miss). A port with nothing on it is the normal case on every launch, and on
    Windows a closed loopback port takes 1 to 2 seconds to refuse, so waiting for
    the refusal would slow every start; the short timeout bounds it instead.

    A held port is then probed with a raw socket on purpose, not urllib: the
    probe must talk only to the one address it was given (urllib follows
    redirects wherever a program sends it, and honors proxy settings), must give
    up after HEALTH_PROBE_SECONDS in total, and must read a bounded amount,
    whatever the program on the port does."""
    deadline = time.monotonic() + HEALTH_PROBE_SECONDS
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=PORT_CONNECT_SECONDS)
    except OSError:
        # Nothing accepted in time: a free port (the normal case), or something
        # that holds it without accepting connections (a socket bound and never
        # listened on). Either way there is no running app to hand over to.
        return None, None
    try:
        with sock:
            sock.sendall(
                f"GET /api/health HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
            )
            data = b""
            while len(data) < HEALTH_PROBE_MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "other", None
                sock.settimeout(remaining)
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
    except OSError:  # refused, reset, or timed out mid-read
        return "other", None
    reply = _health_reply(data)
    if reply is None:
        return "other", None
    return "ours", reply


def check_port(port, instance=None):
    """What is already listening on 127.0.0.1:port: None if nothing, "ours" if it
    answers GET /api/health as Lit Review, else "other". With `instance`, "ours"
    means that particular running copy (its id in the answer), so a copy of the
    app belonging to another user on the same port is "other"."""
    state, reply = probe_port(port)
    if state == "ours" and instance is not None and reply.get("instance") != instance:
        return "other"
    return state


class PortTaken(Exception):
    """The port is already in use (so the next one can be tried)."""


class QuietRequestHandler(WSGIRequestHandler):
    """Werkzeug's, without a console line for each time the page asks for live grades (several a
    second, which would bury everything else). One that fails is still shown."""

    def log_request(self, code="-", size="-"):
        if str(code) != "200" or not self.path.endswith("/live"):
            super().log_request(code, size)


class SingleOwnerServer(ThreadedWSGIServer):
    """Werkzeug's threaded server, refusing a port that is already in use.

    On Windows, SO_REUSEADDR (which Werkzeug sets) lets a second server bind a
    port another one is listening on, with no error at all, so the exclusive
    flag is used there instead: the bind fails. That is reported as PortTaken,
    not as Werkzeug's own "port is in use" message and exit, so that startup can
    carry on with the next port when two copies, each looking for a free port
    at the same moment, pick the same one. Elsewhere SO_REUSEADDR does not allow
    a second listener, and keeping it lets the app restart straight after it
    stops. Threaded matters since dataset creation and analysis-run processing
    can each take several seconds (LLM + OpenAlex calls): without it nothing
    else, not even a static asset, could be served meanwhile."""

    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def server_bind(self):
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)  # Windows only
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        try:
            super().server_bind()
        except OSError as exc:
            # Windows reports a port held by an exclusive socket as "access denied"
            # (WSAEACCES, 10013), and one held by an ordinary socket as 10048: both
            # are the same situation as "address in use".
            if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) in (10013, 10048):
                raise PortTaken(f"port {self.server_address[1]} is in use") from exc
            raise


# How long a second launch waits for the first to start answering, when the
# first holds the lock but has not bound its port yet (importing takes a moment; a
# packaged first run can take far longer, while antivirus scans the unpacked files).
RUNNING_COPY_WAIT_SECONDS = 60 if bundle.is_frozen() else 15
# How long a second launch waits for a record before deciding the other copy is an
# older version that never writes one (a new copy writes it within a second or two).
LEGACY_GRACE_SECONDS = 4
# How many ports, from the default up, a copy may try when the default is taken
# (by another user's copy of this app, or by another program).
PORT_FALLBACK_COUNT = 20


def start_server(start=None, count=PORT_FALLBACK_COUNT):
    """A server bound to the first usable port from `start` (the default port), trying
    `count` in a row, or None if they are all taken. A port is skipped if anything
    listens on it (another user's copy of this app is as taken as any other: it
    needs its owner's secret, so it is no use to this user) and also if it cannot
    be bound, which is what happens when another copy, looking for a port at the
    same moment, chose the same one first."""
    if start is None:
        start = PORT
    for port in range(start, start + count):
        if check_port(port) is not None:
            continue
        try:
            return SingleOwnerServer("127.0.0.1", port, app, QuietRequestHandler)
        except PortTaken:
            continue
    return None


def hand_over_to_running_copy(state_dir, wait_seconds=RUNNING_COPY_WAIT_SECONDS):
    """This user's other copy holds the lock. Open the browser on it, signed in,
    without starting a second app, once it answers; wait for it if it is still
    starting. Which copy it is, and where, comes from the record it wrote (not
    from the default port: it may be on another). Returns the exit code.

    A copy from before records existed holds the lock too but never writes one, and
    never asks for a secret. If there is still no record after a few seconds and
    the default port answers as Lit Review without an instance id (only such an
    older copy does that), that is the copy: open it as it is."""
    started = time.monotonic()
    deadline = started + wait_seconds
    while True:
        record = access.read_instance(state_dir)
        if record and check_port(record["port"], instance=record["id"]) == "ours":
            token = access.load_or_create_token(state_dir)
            if record.get("window_pid") and _ask_to_show_window(record, token):
                print("Lit Review is already running. Showing its window.")
                return 0
            print(f"Lit Review is already running. Opening it at http://localhost:{record['port']}")
            _open_browser(record["port"], token)
            return 0
        if record is None and time.monotonic() - started >= LEGACY_GRACE_SECONDS:
            state, reply = probe_port(PORT)
            if state == "ours" and "instance" not in reply:
                print(
                    f"An older version of Lit Review is already running. Opening it at http://localhost:{PORT}\n"
                    "(Close it and start Lit Review again to use the latest version.)"
                )
                _open_browser(PORT)
                return 0
        if time.monotonic() >= deadline:
            ui.show_error(
                "Lit Review",
                "Another copy of Lit Review is running but is not answering. "
                "Close it and start Lit Review again.",
            )
            return 1
        time.sleep(0.25)


SHOW_WINDOW_SECONDS = 5


def _allow_foreground(pid):
    """Windows only lets the program the person is using bring a window to the front. This
    launch is that program (it was just double-clicked), so it hands that right to the running
    copy, whose window would otherwise only flash in the taskbar (AllowSetForegroundWindow, the
    documented way to pass it on)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(int(pid))
    except Exception:  # noqa: BLE001 - the window still shows, just maybe not in front
        pass


def _ask_to_show_window(record, token):
    """Ask the running copy (found in its record) to show its app window. True if it did; False
    if it has none, is an older version without the route, or did not answer in time, in which
    case the caller opens the browser as before. A plain request with the secret, sent straight
    to 127.0.0.1 (no proxy, no redirects), like the health probe."""
    import http.client

    _allow_foreground(record["window_pid"])
    connection = http.client.HTTPConnection("127.0.0.1", record["port"], timeout=SHOW_WINDOW_SECONDS)
    try:
        connection.request("POST", "/api/window/show", headers={"Authorization": f"Bearer {token}", "Content-Length": "0"})
        return connection.getresponse().status == 204
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _data_folder_problem(folder, exc):
    reason = getattr(exc, "strerror", None) or str(exc)
    advice = (
        "Then start Lit Review again."
        if isinstance(exc, db.DatabaseTooNew)
        else "Make sure that folder can be written to and the disk is not full, then start Lit Review again."
    )
    ui.show_error(
        "Lit Review",
        "Lit Review cannot use its data folder:\n"
        f"  {folder}\n"
        f"{reason}\n"
        f"{advice}",
    )
    return 1


def _tray_wanted(argv):
    """The tray is the packaged app's only visible part. From source it is off (the
    console and Ctrl+C do the job) unless asked for with --tray; tests and CI turn
    it off with LIT_REVIEW_NO_TRAY or --no-tray."""
    if "--no-tray" in argv or os.environ.get("LIT_REVIEW_NO_TRAY"):
        return False
    return bundle.is_frozen() or "--tray" in argv


def _window_wanted(argv):
    """The packaged app opens in its own window (desktop_window.py) rather than the browser.
    From source the browser stays the default (it works with the Vite dev server and its
    developer tools); --window turns the window on. It needs the tray (a hidden window could
    never come back without it), so anything that turns the tray off turns it off too, which
    keeps tests and CI on the browser path; --no-window or LIT_REVIEW_NO_WINDOW also do."""
    if not _tray_wanted(argv) or "--no-window" in argv or os.environ.get("LIT_REVIEW_NO_WINDOW"):
        return False
    return bundle.is_frozen() or "--window" in argv


# ---------------------------------------------------------------------------------------------
# Background jobs. jobs.py runs them on two worker threads; these are the pieces of work (the same
# code the routes above always used, now not tied to a request) and the routes that queue, stop
# and resume them. The pages poll GET /api/jobs, so work carries on whatever page is open.

_ENQUEUE_LOCK = threading.Lock()  # the look-then-create steps below must not interleave


def _enqueue(kind, dataset_id=None, run_id=None, params=None, dedupe_key=None):
    job, created = db.enqueue_job(kind, dataset_id=dataset_id, run_id=run_id, params=params, dedupe_key=dedupe_key)
    jobs.wake()
    return job, created


def _job_index():
    """The latest jobs grouped by dataset and by run, for the pages' badges (one query)."""
    by_dataset, by_run = {}, {}
    for job in db.latest_jobs():
        if job["dataset_id"] is not None:
            by_dataset.setdefault(job["dataset_id"], []).append(job)
        if job["run_id"] is not None:
            by_run.setdefault(job["run_id"], []).append(job)
    return by_dataset, by_run


def _with_dataset_state(item, by_dataset):
    """Adds `state` and `job` (see jobs.dataset_state) to a dataset dict."""
    state, job = jobs.dataset_state(bool(item.get("pending")), by_dataset.get(item["id"], []))
    return {**item, "pending": bool(item.get("pending")), "state": state, "job": jobs.public_job(job)}


def _queue_lookups_for_all_datasets():
    """After a new lookup key is saved: look for the abstracts it may now find, in every dataset
    that still has papers to try."""
    try:
        for dataset in db.list_datasets():
            if dataset["pending"]:
                continue
            missing = db.get_dataset_papers_missing_abstract(dataset["id"])
            if any(abstracts.normalize_doi(doi) and not checked for _, doi, checked, _ in missing):
                _enqueue("find_abstracts", dataset_id=dataset["id"])
    except (OSError, sqlite3.Error):
        app.logger.error("Could not queue abstract lookups:\n%s", redact(traceback.format_exc()))


def _retry_unit(ctx, call):
    """Run `call()` (one AI call) as a unit of work. If it fails in a way that may pass (a rate
    limit, an overloaded service, a dropped connection) wait and ask again, a few times; anything
    else is raised at once, since asking again would only be billed again."""
    for attempt in range(len(jobs.RETRY_WAITS) + 1):
        try:
            with ctx.unit():
                result = call()
            ctx.set_progress(note=None)
            return result
        except llm.LLMError as exc:
            if not exc.retryable or attempt >= len(jobs.RETRY_WAITS):
                raise
            wait = jobs.RETRY_WAITS[attempt]
            ctx.set_progress(note=f"Trying again in {wait} seconds. {exc}")
            ctx.sleep(wait)


def _job_run_score(ctx):
    run_id = ctx.job["run_id"]
    with _exclusive("run", run_id) as acquired:
        if not acquired:
            raise jobs.JobFailed("This run is already being graded. Wait for it to finish.")
        if db.get_analysis_run(run_id) is None:
            raise jobs.JobStopped("This evaluation was deleted.")
        total = len(db.get_run_candidate_papers(run_id))

        def report_progress():
            remaining = db.count_unscored_papers(run_id)
            ctx.set_progress(done=max(total - remaining, 0), total=total, remaining=remaining)
            return remaining

        def next_chunk():
            try:
                return _score_next_chunk(run_id, raise_interrupted=True)
            except llm.LLMError:
                report_progress()  # a reply that broke off may still have graded some
                raise

        with live_grades.tracking(run_id):
            while True:
                try:
                    outcome, run_row, processed = _retry_unit(ctx, next_chunk)
                except llm.LLMError as exc:
                    raise jobs.JobFailed(str(exc)) from exc
                if outcome == "missing":
                    raise jobs.JobStopped("This evaluation was deleted.")
                if outcome == "limit":
                    raise jobs.JobFailed(_limit_message(run_row))
                remaining = report_progress()
                if outcome == "nothing_left" or remaining == 0:
                    return
                if processed == 0:
                    # Never loop on a model that keeps returning nothing: each call is billed.
                    raise jobs.JobFailed("The AI did not grade any of the papers it was sent. Try again later.")


def _job_find_abstracts(ctx):
    dataset_id = ctx.job["dataset_id"]
    attempted, skipped = set(), set()
    filled = 0
    source_errors = {}
    with _exclusive("lookup", dataset_id) as acquired:
        if not acquired:
            raise jobs.JobFailed("A lookup is already running for this dataset.")
        while True:
            with ctx.unit():
                dataset_row = db.get_dataset(dataset_id)
                if dataset_row is None:
                    raise jobs.JobStopped("This dataset was deleted.")
                if dataset_row.get("pending"):
                    return
                result = _find_abstracts_chunk(dataset_id, attempted, skipped)
            attempted.update(result["attempted"])
            filled += len(result["filled"])
            source_errors.update(result["source_errors"])
            ctx.set_progress(
                attempted=len(attempted),
                total=len(attempted) + max(result["remaining"], 0),
                filled=filled,
                no_doi=result["no_doi"],
                source_errors=source_errors,
            )
            # The same stopping rule the page's loop always had: nothing left, or a pass that
            # found nothing it could try (everything left has been tried or has no DOI).
            if result["remaining"] <= 0 or not result["attempted"]:
                return


def _job_dataset_search(ctx):
    dataset_id = ctx.job["dataset_id"]
    params = ctx.params
    question = params["question"]
    from_date, to_date = params.get("from_date"), params.get("to_date")
    sources, limit = params["sources"], params["search_limit"]
    if db.get_dataset(dataset_id) is None:
        raise jobs.JobStopped("This dataset was deleted.")

    queries = params.get("queries")
    if not queries:
        # The AI step. Its queries are kept with the job, so resuming after a failed search never
        # pays for it twice.
        ctx.set_progress(stage="Processing the topic...")
        try:
            queries, usage, title = _retry_unit(
                ctx, lambda: llm.expand_query(question, params["ai_api"], params["ai_model"])
            )
        except llm.LLMError as exc:
            if exc.usage is not None:
                # The model answered (and was billed) but the answer was unusable.
                db.record_llm_call("query_expansion", params["ai_api"], exc.usage.model, exc.usage, dataset_id=dataset_id)
            raise jobs.JobFailed(str(exc)) from exc
        db.record_llm_call("query_expansion", usage.provider, usage.model, usage, dataset_id=dataset_id)
        title = (title or "")[:MAX_DATASET_NAME_CHARS]
        db.set_pending_dataset_queries(dataset_id, queries, title)
        ctx.save_params(queries=queries, title=title)

    # A long search spends the sources' quotas, so the same search is not run twice at once.
    search_key = (question.lower(), from_date, to_date, tuple(sources), tuple(q.lower() for q in queries), limit)
    with _exclusive("search", search_key) as acquired:
        if not acquired:
            raise jobs.JobFailed("This search is already running. Wait for it to finish.")
        try:
            candidates, retrieval, used = _run_searches(
                queries,
                sources,
                from_date,
                to_date,
                limit,
                unit=ctx.unit,
                on_progress=lambda done, total: ctx.set_progress(
                    stage="Searching the paper databases...", done=done, total=total
                ),
            )
        except (requests.RequestException, SourceError) as exc:
            raise jobs.JobFailed(_search_failure_message(exc)[0]) from exc
        with ctx.unit():
            saved = db.complete_dataset(dataset_id, candidates, retrieval)
        if not saved:
            raise jobs.JobStopped("This dataset was deleted.")
        _forget_searches(used)
    # Queued before this job is marked finished, so there is never a moment with no job showing.
    _enqueue("find_abstracts", dataset_id=dataset_id)
    ctx.set_progress(stage="Done", papers=len(candidates))


def _job_dataset_refresh(ctx):
    dataset_id = ctx.job["dataset_id"]
    dataset_row = db.get_dataset(dataset_id)
    if dataset_row is None or dataset_row.get("pending"):
        raise jobs.JobStopped("This dataset was deleted.")
    try:
        sources = search_sources.validate_sources(dataset_row["sources"])
        queries = llm.clean_queries([q for q in dataset_row["expanded_queries"] if isinstance(q, str)])
        from_date, to_date = _refresh_window(dataset_row, datetime.date.today())
    except ValueError as exc:  # InvalidRequest is one
        raise jobs.JobFailed(str(exc)) from exc
    with _exclusive("search", ("refresh", dataset_id)) as acquired:
        if not acquired:
            raise jobs.JobFailed("This dataset is already being checked. Wait for it to finish.")
        try:
            candidates, retrieval, used = _run_searches(
                queries,
                sources,
                from_date,
                to_date,
                # Not the dataset's own limit: see REFRESH_SEARCH_LIMIT.
                search_sources.REFRESH_SEARCH_LIMIT,
                keep_new=(dataset_id, _refresh_cap(dataset_row)),
                unit=ctx.unit,
                on_progress=lambda done, total: ctx.set_progress(
                    stage="Checking the paper sources...", done=done, total=total
                ),
            )
        except (requests.RequestException, SourceError) as exc:
            raise jobs.JobFailed(_search_failure_message(exc)[0]) from exc
        with ctx.unit():
            new_ids = db.save_refresh(
                dataset_id, candidates, {"from_date": from_date, "to_date": to_date, "retrieval": retrieval}
            )
        _forget_searches(used)
    _enqueue("find_abstracts", dataset_id=dataset_id)
    ctx.set_progress(stage="Done", new_count=len(new_ids))


jobs.configure(_GATE)
jobs.register("run_score", _job_run_score)
jobs.register("find_abstracts", _job_find_abstracts)
jobs.register("dataset_search", _job_dataset_search)
jobs.register("dataset_refresh", _job_dataset_refresh)


@app.get("/api/jobs")
def list_jobs():
    return jsonify({"jobs": [jobs.public_job(job) for job in db.list_jobs()]})


def _dataset_for_job(body, *, check_refresh=False):
    """The dataset a job in this request works on (404 as a JSON response if it is gone), or a
    (response, status) tuple to return. Raises InvalidRequest."""
    dataset_id = _int_id(body.get("dataset_id"), "dataset_id")
    dataset_row = db.get_dataset(dataset_id)
    if dataset_row is None:
        return None, (jsonify({"error": "dataset not found"}), 404)
    if dataset_row.get("pending"):
        raise InvalidRequest("This dataset's search has not finished.")
    if check_refresh:
        _refresh_window(dataset_row, datetime.date.today())  # raises InvalidRequest if its dates are over
    return dataset_row, None


def _queue_dataset_search(body):
    question = _str(body, "question", MAX_QUESTION_CHARS)
    if not question:
        return jsonify({"error": "missing 'question'"}), 400
    try:
        from_date, to_date = _optional_range(body)
        ai_api, ai_model = _ai_choice(body)
        sources = search_sources.validate_sources(body.get("sources"))
        search_limit = _search_limit(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # An identical search that already finished is reused, as it always was (force_new opts out).
    if not body.get("force_new"):
        existing_id = db.find_dataset(
            question,
            from_date=from_date,
            to_date=to_date,
            sources=sources,
            search_limit=search_limit,
            legacy_limit=search_sources.DEFAULT_SEARCH_LIMIT,
        )
        if existing_id is not None:
            dataset_row = db.get_dataset(existing_id)
            return jsonify({"reused": True, "dataset": _dataset_to_dict(dataset_row, db.get_dataset_papers(existing_id))})

    key = "dataset_search:" + json.dumps([question.lower(), from_date, to_date, sorted(sources), search_limit])
    params = {
        "question": question,
        "from_date": from_date,
        "to_date": to_date,
        "sources": sources,
        "search_limit": search_limit,
        "ai_api": ai_api,
        "ai_model": ai_model,
    }
    # The same search already queued or running is that one (a second click, a second tab).
    running = db.find_job(key, ("queued", "running"))
    if running is not None and db.get_dataset(running["dataset_id"]) is not None:
        dataset = _dataset_to_dict(db.get_dataset(running["dataset_id"]), [])
        return jsonify({"job": jobs.public_job(running), "dataset": dataset, "existing": True}), 202
    # The same search left unfinished (stopped, or it failed): carry that on instead of piling up copies.
    stopped = db.find_job(key, ("incomplete",))
    if stopped is not None and db.get_dataset(stopped["dataset_id"]) is not None:
        db.update_job(stopped["id"], params={**stopped["params"], "ai_api": ai_api, "ai_model": ai_model})
        job = db.requeue_job(stopped["id"])
        jobs.wake()
        dataset = _dataset_to_dict(db.get_dataset(stopped["dataset_id"]), [])
        return jsonify({"job": jobs.public_job(job), "dataset": dataset, "existing": True}), 202

    dataset_id = db.create_pending_dataset(question, from_date, to_date, sources, search_limit)
    job, _ = _enqueue("dataset_search", dataset_id=dataset_id, params=params, dedupe_key=key)
    return jsonify({"job": jobs.public_job(job), "dataset": _dataset_to_dict(db.get_dataset(dataset_id), [])}), 202


@app.post("/api/jobs")
def queue_job():
    """Queue a piece of work: {kind: "dataset_search", question, ...}, {kind: "run_score", run_id,
    extend_limit?} (Resume sends extend_limit: true, which first raises a spending limit that has
    stopped the run), {kind: "dataset_refresh", dataset_id} or {kind: "find_abstracts", dataset_id}. Answers at once;
    the work is done in the background (see jobs.py). Asking again for work that is already queued or
    running returns that job."""
    body = _json_body()
    kind = body.get("kind")
    if kind not in jobs.ALL_KINDS:
        raise InvalidRequest("'kind' must be one of: " + ", ".join(jobs.ALL_KINDS))
    with _ENQUEUE_LOCK:
        if kind == "dataset_search":
            return _queue_dataset_search(body)
        if kind == "run_score":
            run_id = _int_id(body.get("run_id"), "run_id")
            if db.get_analysis_run(run_id) is None:
                return jsonify({"error": "analysis run not found"}), 404
            if db.pending_dataset_ids(d["id"] for d in db.get_run_datasets(run_id)):
                raise InvalidRequest("A dataset in this evaluation is still being created.")
            extend = body.get("extend_limit", False)
            if not isinstance(extend, bool):
                raise InvalidRequest("'extend_limit' must be true or false")
            if extend:
                refused = _extend_run_limit(run_id)
                if refused:
                    return refused
            job, _ = _enqueue("run_score", run_id=run_id)
        else:
            dataset_row, refused = _dataset_for_job(body, check_refresh=kind == "dataset_refresh")
            if refused:
                return refused
            job, _ = _enqueue(kind, dataset_id=dataset_row["id"])
    return jsonify({"job": jobs.public_job(job)}), 202


def _extend_run_limit(run_id):
    """Resume past a spending limit: when the run's limit is what stops it, raise the limit by the
    amount it started with (see _next_limit). The limit is a safety net the user can always go past,
    so this is what Resume does; a run its limit is not stopping is left alone. Returns a refusal
    response, or None."""
    run_row = db.get_analysis_run(run_id)
    spent = db.get_run_scoring_cost(run_id)
    if not _limit_reached(run_row["max_usd"], spent) or not db.count_unscored_papers(run_id):
        return None
    new = _next_limit(run_row, spent)
    if new is None:
        return jsonify({"error": f"This run is already at the highest spending limit (${MAX_RUN_USD:,})."}), 400
    # Only from the limit just read, so two Resumes sent together raise it once.
    db.extend_run_limit(run_id, run_row["max_usd"], new)
    return None


@app.post("/api/jobs/<int:job_id>/stop")
def stop_job(job_id):
    """Stop a job: a waiting one ends at once, a running one finishes the batch it is on (still
    billed) and then ends as Incomplete. Anything already finished is returned as it is."""
    job = db.get_job(job_id)
    if job is None:
        return jsonify({"error": "job not found"}), 404
    return jsonify({"job": jobs.public_job(db.request_stop(job_id) or job)})


@app.post("/api/jobs/<int:job_id>/resume")
def resume_job(job_id):
    """Put an Incomplete job back in the queue; what it already did is kept."""
    job = db.get_job(job_id)
    if job is None:
        return jsonify({"error": "job not found"}), 404
    if job["status"] != "incomplete":
        return jsonify({"error": "That job is not stopped, so there is nothing to resume."}), 409
    if job["dataset_id"] is not None and db.get_dataset(job["dataset_id"]) is None:
        return jsonify({"error": "dataset not found"}), 404
    if job["run_id"] is not None and db.get_analysis_run(job["run_id"]) is None:
        return jsonify({"error": "analysis run not found"}), 404
    with _ENQUEUE_LOCK:
        job = db.requeue_job(job_id)
    if job is None:
        return jsonify({"error": "That job is not stopped, so there is nothing to resume."}), 409
    jobs.wake()
    return jsonify({"job": jobs.public_job(job)})


def _confirm_quit():
    """Quitting while a search, lookup or scoring run is in progress would lose a
    call to the AI model that has already been paid for, so ask first."""
    if not _jobs_running():
        return True
    return ui.confirm(
        "Lit Review",
        "Lit Review is still working (searching, looking up abstracts or grading papers).\n\n"
        "If you quit now, it stops where it is, and a grading step you have already "
        "been charged for may be wasted. Graded papers so far are kept, and you can "
        "resume the rest next time.\n\n"
        "Quit anyway?",
    )


def _serve(server, open_app, log_dir):
    """Serve until the tray's Quit. The server runs on its own thread and the tray on
    this one, because macOS needs its event loop on the main thread. Returns when the
    tray ends: Quit, or the server dying (so the icon never stays up for a server
    that is gone). Without a usable tray it just serves on this thread."""
    try:
        icon = tray.Tray(open_app, lambda: tray.open_folder(log_dir), _confirm_quit)
    except tray.TrayUnavailable as exc:
        app.logger.warning("No tray icon (%s); serving without one.", exc)
        _QUIT["fn"] = lambda: threading.Thread(target=server.shutdown, daemon=True).start()
        server.serve_forever()
        return

    failed = []
    _QUIT["fn"] = icon.stop

    def serve():
        try:
            server.serve_forever()
        except Exception:  # noqa: BLE001 - logged here, with the traceback
            failed.append(True)
            app.logger.error("The server stopped:\n%s", redact(traceback.format_exc()))
        finally:
            icon.stop()

    thread = threading.Thread(target=serve, name="server", daemon=True)
    thread.start()
    try:
        icon.run()
    except Exception as exc:  # noqa: BLE001 - TrayUnavailable, or the shell failing under pystray
        app.logger.warning("The tray icon stopped (%s); serving without one.", exc)
        thread.join()
    finally:
        if thread.is_alive():
            server.shutdown()
            thread.join(10)
    if failed:
        ui.show_error(
            "Lit Review",
            "Lit Review stopped unexpectedly. Start it again, and if it keeps happening "
            f"the log has the details:\n{log_dir}",
        )


def _first_hide_notice(holder):
    """The first time the window is closed to the tray (once per install, Windows only), say
    that the app is still running and where it went. On macOS the Dock icon stays, which
    says so already."""
    if sys.platform != "win32" or holder.get("icon") is None:
        return
    if app_settings.load()["tray_notice_shown"]:
        return
    try:
        app_settings.save(tray_notice_shown=True)
    except (OSError, ValueError):
        app.logger.warning("Could not note that the tray notice was shown", exc_info=True)
    holder["icon"].notify(desktop_window.FIRST_HIDE_TITLE, desktop_window.FIRST_HIDE_MESSAGE)


def _source_run_icon():
    """The icon file for the app window when running from source, else None. From source the
    running program is Python, so the window and taskbar button (Windows) or the Dock (macOS)
    would show Python's icon. Windows needs the .ico that packaging/make_icons.py makes; macOS
    takes the logo itself. A packaged app gets its icon from its own executable or bundle, and
    passing one there would replace the macOS app icon (and its Liquid Glass version), so it is
    never passed then."""
    if bundle.is_frozen():
        return None
    packaging = bundle.resource_path("..", "packaging")
    path = packaging / "build" / "LitReview.ico" if sys.platform == "win32" else packaging / "icon-source.png"
    return path if path.is_file() else None


def _set_source_run_taskbar_identity():
    """Windows, from source: give this process its own taskbar identity, so Windows does not group
    the window with other Python programs (and show Python's button for it). Must run before the
    window exists. The packaged app is its own program already, so it keeps its default identity
    (and with it any pinned taskbar button)."""
    if bundle.is_frozen() or sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("io.github.colinpetree.lit-review.source")
    except Exception:  # noqa: BLE001 - only the taskbar grouping differs
        pass


def _serve_with_window(server, webview, port, token, state_dir, log_dir, debug=False):
    """Serve with the app's own window (desktop_window.py) and the tray icon, until Quit.

    The window's event loop needs the main thread (pywebview requires it, and on macOS it is
    AppKit's), so here the server runs on a thread, the tray icon on its own thread (Windows)
    or inside that loop (macOS), and this thread runs the window. Quitting closes the window,
    which ends the loop and returns here; `main()` then cleans up as it always did. If the
    window cannot run at all, the browser is opened and the app keeps serving from the tray."""
    open_browser = lambda: _open_browser(port, token)  # noqa: E731
    holder = {}
    shell = desktop_window.DesktopShell(open_browser, first_hide=lambda: _first_hide_notice(holder))
    try:
        icon = tray.Tray(shell.show, lambda: tray.open_folder(log_dir), _confirm_quit, open_browser=open_browser, stop_app=shell.quit)
        # Made and shown before the window, so a failure here is reported as what it is (the tray
        # icon, not the window) and the app is served as it was without one.
        icon.start()
    except Exception as exc:  # noqa: BLE001 - TrayUnavailable, or the shell refusing pystray's icon
        # Without a tray a hidden window could never be brought back, so no window either.
        app.logger.warning("No tray icon (%s); opening the browser instead of the app window.", exc)
        Timer(1, open_browser).start()
        _QUIT["fn"] = lambda: threading.Thread(target=server.shutdown, daemon=True).start()
        server.serve_forever()
        return
    holder["icon"] = icon
    shell.on_quit(icon.stop)
    _set_source_run_taskbar_identity()
    desktop_window.create(webview, access.launch_url(port, token), shell, debug=debug)

    failed = []

    def serve():
        try:
            server.serve_forever()
        except Exception:  # noqa: BLE001 - logged here, with the traceback
            failed.append(True)
            app.logger.error("The server stopped:\n%s", redact(traceback.format_exc()))
        finally:
            shell.quit()  # no window left up for a server that is gone

    _WINDOW["shell"] = shell
    _QUIT["fn"] = shell.quit
    thread = threading.Thread(target=serve, name="server", daemon=True)
    thread.start()
    try:
        after_shown = None
        if sys.platform == "darwin":

            def after_shown():
                from PyObjCTools import AppHelper

                AppHelper.callAfter(icon.install_mac_app)  # AppKit objects belong to the main thread

        desktop_window.run(
            webview, shell, state_dir / "webview", debug=debug, after_shown=after_shown, icon=_source_run_icon()
        )
    except Exception as exc:  # noqa: BLE001 - a window that cannot run must not stop the app
        app.logger.error("The app window could not run (%s); using the browser.\n%s", exc, redact(traceback.format_exc()))
        shell.broken = True
        if sys.platform == "darwin":
            # The menu-bar icon lives in the window's loop, which is gone, so nothing could bring
            # the app back or quit it: say so and stop, rather than run on unseen.
            ui.show_error(
                "Lit Review",
                "Lit Review could not open its window. Start it again, and if it keeps happening "
                f"the log has the details:\n{log_dir}",
            )
        else:
            open_browser()
            shell.quit_requested.wait()  # until Quit from the tray icon
    finally:
        _WINDOW["shell"] = None
        shell.quit()  # removes the tray icon however the window went away
        if thread.is_alive():
            server.shutdown()
            thread.join(10)
    if failed:
        ui.show_error(
            "Lit Review",
            "Lit Review stopped unexpectedly. Start it again, and if it keeps happening "
            f"the log has the details:\n{log_dir}",
        )


def _acquire_instance_lock(state_dir, after_update):
    """The instance lock. A copy started by the update helper waits up to 30 seconds for the
    old copy to let go of it, instead of treating the old one as a running copy to hand over to."""
    deadline = time.monotonic() + (30 if after_update else 0)
    while True:
        try:
            return single_instance.acquire(state_dir / "instance.lock")
        except single_instance.AlreadyRunning:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def main(argv=None):
    """Start the app, unless this user already has a copy running, in which case
    open the browser on that one and exit. Returns the exit code."""
    argv = sys.argv[1:] if argv is None else list(argv)
    if "--self-check" in argv:
        import selfcheck

        return selfcheck.run()
    ui.ensure_streams()
    if sys.platform == "darwin" and bundle.is_frozen() and mac_app.running_from_read_only_volume(sys.executable):
        # Opened from the installer's disk image (or a read-only download folder) instead of
        # from Applications: it could not update itself there, so say where to put it. Before
        # the instance lock, so this launch holds nothing and hands over to nothing.
        ui.show_error("Lit Review", mac_app.RUN_FROM_INSTALLER_MESSAGE)
        return 1
    state_dir = db.DB_PATH.parent
    log_dir = state_dir / "logs"
    try:
        # Held until the process ends (kept in a local that lives as long as main).
        instance_lock = _acquire_instance_lock(state_dir, "--after-update" in argv)
    except single_instance.AlreadyRunning:
        return hand_over_to_running_copy(state_dir)
    except OSError as exc:
        return _data_folder_problem(state_dir, exc)

    # Only the copy that stays up writes the log: a second launch that just hands
    # over has nothing to record.
    logfile.setup(log_dir)
    # A downloaded update that installs by itself (updater.py). This copy still starts as usual, so
    # the person sees the app open and the page says it is installing; `_apply_update_at_launch`
    # then hands over to the helper once the page has shown that.
    due_update = updater.due_at_launch()
    telemetry.note_launch()  # before the database exists: tells a new install from an update
    try:
        # Everything that touches the data folder happens here, so a folder that
        # cannot be used is reported plainly at launch instead of as errors later.
        db.ensure_ready()
        # Nothing is running yet, so any job still marked as running was cut off when the last
        # copy closed: paid ones wait for the user to resume them, free lookups start again.
        db.interrupt_stale_jobs()
        token = access.load_or_create_token(state_dir)
    except (OSError, sqlite3.Error) as exc:
        logfile.teardown()
        return _data_folder_problem(state_dir, exc)

    # Ports taken by another user's copy (or another program) are skipped, so two
    # people signed in at once each get their own copy. It binds before the
    # browser is asked to open.
    server = start_server()
    if server is None:
        logfile.teardown()
        ui.show_error(
            "Lit Review",
            f"Lit Review could not find a free port from {PORT} to {PORT + PORT_FALLBACK_COUNT - 1}. "
            "Close some programs and start Lit Review again.",
        )
        return 1
    port = server.server_port
    app.config["ACCESS_TOKEN"] = token
    ALLOWED_HOSTS.update({f"127.0.0.1:{port}", f"localhost:{port}"})

    use_tray = _tray_wanted(argv)
    webview = None  # the window library, when this copy opens in its own window
    if _window_wanted(argv):
        try:
            webview = desktop_window.available()
        except desktop_window.WindowUnavailable as exc:
            app.logger.warning("Opening in the browser: the app window cannot be used here (%s)", exc)

    try:
        access.write_instance(state_dir, port, INSTANCE_ID, window_pid=os.getpid() if webview else None)
    except OSError as exc:
        server.server_close()
        logfile.teardown()
        return _data_folder_problem(state_dir, exc)
    # Tell a waiting update helper this copy came up (it rolls back without the marker), then
    # report how an earlier attempt went and tidy up, and only then start checking again.
    updater.write_started_marker()
    if "--after-update" in argv:
        updater.note_installed()  # started by the update helper: the page welcomes the new version once
    problem = updater.take_result()
    if problem:
        updater.note_failure(problem)
    updater.cleanup_stale()
    updater.restore_status()
    if due_update:
        updater.mark_applying(due_update)  # no checking, no background work: this copy is about to be replaced
    else:
        _start_checking()
        jobs.start()
    if webview is None:
        Timer(1, _open_browser, args=(port, token)).start()
    if due_update:
        threading.Thread(target=_apply_update_at_launch, name="update-at-launch", daemon=True).start()
    # Console only, on purpose: the private link carries the secret, so it is never
    # logged (and a packaged app has no console to show it on; its tray menu opens
    # the signed-in page instead).
    stop_hint = "use the tray icon" if use_tray else "press Ctrl+C"
    print(f"Lit Review is running at http://localhost:{port}  ({stop_hint} to stop)")
    print(f"If your browser does not open, use this private link (only you can use it):\n  {access.launch_url(port, token)}")
    try:
        if webview is not None:
            debug = "--debug-window" in argv and not bundle.is_frozen()
            _serve_with_window(server, webview, port, token, state_dir, log_dir, debug=debug)
        elif use_tray:
            _serve(server, lambda: _open_browser(port, token), log_dir)
        else:
            _QUIT["fn"] = lambda: threading.Thread(target=server.shutdown, daemon=True).start()
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        jobs.stop()
        updater.stop_background()
        telemetry.stop_background()
        server.server_close()
        access.clear_instance(state_dir, INSTANCE_ID)
        instance_lock.release()
        logfile.teardown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
