---
name: packaging-release
description: How Lit Review is packaged, released and auto-updated (PyInstaller build, tray and macOS app behaviour, updater and signed manifest, release workflow, user docs, license notices). Use when touching packaging/, pyinstaller.spec, updater.py, desktop_window.py, tray.py, mac_app.py, ui.py, logfile.py, selfcheck.py, the release workflow, RELEASING.md, INSTALL.md, or the license/notices pages.
---

# Packaging and release

The primary user gets a double-click app, not source. Build, from the repo root, on the OS you are
building for (PyInstaller cannot cross-compile; CI builds all three):
```
cd frontend; npm run build                  # writes backend/static
python packaging/make_icons.py              # packaging/build/: LitReview.ico, tray.png, trayTemplate.png, LitReview.iconset
python packaging/make_notices.py            # THIRD_PARTY_NOTICES.txt (licenses of what is bundled)
pyinstaller backend/pyinstaller.spec --noconfirm     # needs backend/requirements-build.txt
python packaging/smoke_test.py "dist/Lit Review/Lit Review.exe"   # self-check, then a real launch
```
`packaging/icon-source.png` is the one logo: 1024x1024, transparent, its own corners rounded about
160 px. The script makes the Windows `.ico` from it as it is and the macOS look itself: art scaled
to 824 px, squircle mask, drop shadow. `iconutil -c icns` runs only on a Mac, so CI does that step.
Use `--distpath`/`--workpath` to build outside the repo; `/build`, `/dist` and `packaging/build` are
gitignored.

- **What the packaged app is:** a PyInstaller onedir folder, `console=False`, with its own window, a tray
  (Windows) or menu-bar (macOS) icon and no console. From source the tray is off (console and Ctrl+C); `--tray`
  turns it on, `--no-tray` or `LIT_REVIEW_NO_TRAY=1` turns it off (tests, CI). Quit from the tray asks first if a
  slow job holds an `_exclusive` lock (`_jobs_running`), and the server thread dying takes the icon (and window)
  down with it. Shutdown and cleanup (`server_close`, `clear_instance`, lock release, log teardown) all happen in
  `main()`'s `finally`, never in a tray or window callback.
- **The app window** (`desktop_window.py`, pywebview 6: WebView2 through pythonnet on Windows, WKWebView on macOS).
  `_window_wanted`: packaged on; from source `--tray --window`; off whenever the tray is off, with `--no-window` or
  `LIT_REVIEW_NO_WINDOW=1` (so tests, CI and the smoke test stay on the browser path). `--debug-window` (source only)
  turns on developer tools. Icons: the packaged app's window, taskbar and Dock icons come from the `.exe` / `.app`
  (pywebview reads the running executable's icon on Windows), so nothing is passed then; passing `icon` on a Mac
  would replace the bundle's icon, Liquid Glass included. From source the program is Python, so `_source_run_icon`
  passes `packaging/build/LitReview.ico` (Windows, made by `make_icons.py`) or `packaging/icon-source.png` (Mac), and
  `_set_source_run_taskbar_identity` gives the process its own AppUserModelID so Windows does not group it with
  other Python windows. Threads: `webview.start` must own the **main thread**, so `_serve_with_window` runs the
  server on a thread, the tray with `Tray.start()` (its own daemon thread on Windows; pystray's `run_detached` on
  macOS, joining the window's AppKit loop) and the window here. The behaviour is `DesktopShell` (plain Python,
  `tests/test_desktop_window.py`): the window starts hidden and appears when the page loads; **close hides** (and a
  one-time Windows balloon, `app_settings` `tray_notice_shown`); `show()` restores and brings it forward; **one
  quit path**, `DesktopShell.quit()` (tray Quit after `_confirm_quit`, `_QUIT["fn"]` for updates, a dead server, and
  again after the loop ends), which stops the Windows tray icon and destroys the window so `start` returns. Rules
  learned from pywebview's and pystray's source: on macOS never call pystray's `icon.stop()` after `start()` (it
  stops `NSApplication`, which is the window's loop); pywebview sets its **own** app delegate when it makes the
  window (its `applicationShouldTerminate_` sends Cmd+Q to the window's close, which only hides), so `mac_app.install`
  runs **after** the window exists (`Tray.install_mac_app`, through `AppHelper.callAfter`) with `main_menu=False`,
  keeping pywebview's menus (its Edit menu is what Cmd+C/V need in WKWebView). On Windows the decision to hide is made
  in a `FormClosing` handler on `window.native` (the WinForms Form), which sees `CloseReason`: only `UserClosing` hides;
  sign-out, shutdown and Task Manager are allowed, or Windows would say the app is preventing shutdown (WinForms keeps
  the old reason after a cancelled close, so a later Task Manager close only hides and Task Manager ends the process
  itself). Text can be highlighted (`text_select=True`; pywebview's default blocks it). The right-click menu is on but
  limited to editing items; developer tools and browser keys stay off. On Windows (`_windows_menu`) it must be turned on
  in WebView2's initialization event, hooked from `before_show`: WebView2 applies the setting only to later navigations
  and the page never navigates again, so turning it on after the load silently does nothing. On macOS pywebview empties
  the menu, so `_mac_menu` replaces that method on its private `BrowserView.WebKitHost` class (a Mac-only test checks it
  is still there). `--debug-window` leaves the whole menu. **Fallbacks:** `desktop_window.available()` (called before anything is shown) refuses any
  renderer but `edgechromium`/`wkwebview` (without WebView2 pywebview silently uses Internet Explorer), and a load
  watchdog opens the browser if the page has not loaded 20 s after the window exists; either way the app keeps
  working from the tray and `GET /api/about` reports `"shell": "browser"`. Page storage persists
  (`private_mode=False`): on Windows in `<data dir>/webview` (per user, outside the install folder the updater swaps);
  on macOS pywebview **ignores `storage_path`** and uses WebKit's default store for the bundle id (also per user and
  outside the bundle, but not in the data folder, so deleting the data folder does not reset the window's saved secret
  or page settings there). Either way the window's localStorage is separate from the browser's. The self-check's
  `"app window"` check only looks for the window's modules and files (`find_spec`, file paths); it must never load
  .NET or AppKit's application object, because the updater runs it on the user's computer and refuses an update that
  fails it, while the app itself falls back to the browser where the window cannot be used. Downloads (`ALLOW_DOWNLOADS`) show the system Save
  dialog; `target="_blank"` links open in the default browser. **Second launch:** the record (`access.write_instance`)
  carries `window_pid` when there is a window; the new launch calls `AllowSetForegroundWindow(pid)` and
  `POST /api/window/show` (with the secret), and opens the browser only on 409/404/no answer. On macOS a reopen
  (Dock click, second open) calls `DesktopShell.show`. What is still to try on real machines is in RELEASING.md.
- **No console means no stdout/stderr** (they are `None`: a `print` is a silent no-op and a message
  is lost). `ui.py` is how anything is told to the user: `show_error` prints when there is a console
  and otherwise opens the OS's own dialog (a Windows message box; `osascript` on macOS with the text
  as arguments, never inside the script), `confirm` asks yes/no, `ensure_streams` replaces missing
  streams with devnull. No GUI toolkit (tkinter is excluded: it would fight pystray on macOS).
  `LIT_REVIEW_NO_DIALOG=1` turns dialogs off. The launch link carries the secret, so those two
  `print`s stay console-only and never go through anything that logs.
- **Log file:** `logfile.setup` (called in `main()` after the lock is won, so a hand-over launch writes
  nothing) keeps warnings and errors in `<data dir>/logs/lit-review.log` (1 MB x 3), every line
  passed through `source_http.redact` (it hides `key=`, `api_key=` and `token=` values). Request lines
  are not kept. Tray: "Open log folder".
- **Finding files:** `bundle.resource_path` (static files, `tray.png`, `trayTemplate.png`): `sys._MEIPASS` when frozen,
  the backend folder otherwise. Never use `__file__` for a shipped file. The data and key folders still
  come from platformdirs with app name `lit-review` (`credentials.APP_NAME`), so a packaged copy sees
  the same database and keys as a source run: do not change that name (a test pins it).
- **Version:** `version.py` says `0.0.0-dev`; the build workflow (`build-test.yml`) writes in the version
  its caller decided, so no person ever types one. Numbering counts on from the highest X.Y.Z any published
  release or any `vX.Y.Z` tag has used (`.github/scripts/version-base.sh`: a pulled release's tag is protected and
  stays, and its number must never be reused); builds are tested against the newest published release
  (`.github/scripts/previous-release.sh`). CI builds `main` as the next patch, pull requests as `<base>-ci.<sha>`,
  branch test builds as `<base>-test.<branch>.<sha>`, and Publish release a minor/major rebuild as the new version. Any
  version `updates.parse_version` rejects (dev, `-ci.`, `-test.`) never updates and never sends usage counts.
  The Mac bundle's version keys get only the numeric part (`BUNDLE_VERSION` in `pyinstaller.spec`).
  `GET /api/about` returns the version and the data and log folders (Settings, "Software and Updates").
- **`--self-check`** (`selfcheck.py`): imports every provider module (from `llm.PROVIDERS`), builds each
  SDK client with a dummy key, loads the certificate stores (certifi's file for `requests`; for the AI SDKs,
  which send through `httpx2`, the system's own store through `truststore` on Windows and macOS; it checks
  that `truststore` works in the build, not which store httpx2 picks, since a user's `SSL_CERT_FILE` or
  `SSL_CERT_DIR` rightly changes that and the updater runs the self-check on their computer), checks
  `static/index.html`, and writes JSON
  to `LIT_REVIEW_SELFCHECK_FILE`, exit code 0/1 (a windowed exe has no stdout). It cannot see
  everything lazy, so the release checklist also makes one real call per provider and per source.
- **Updates** (`updater.py`, `update_manifest.py`, `app_settings.py`, `packaging/update_helper.py`).
  The packaged app **always** checks (no user switch: the AI models it uses get retired, so an old build must be
  able to learn of a fix): 30 s after start, then daily, on a background thread (`updater.start_background`, off
  from source and under `LIT_REVIEW_TESTING=1` + `LIT_REVIEW_NO_UPDATE_THREAD`, which the smoke test sets so CI
  never reaches GitHub). It fetches `update-manifest.json` and `.sig` straight from
  `github.com/.../releases/latest/download/` (not the rate-limited API), verifies the **Ed25519 signature over the raw
  bytes with a domain prefix** against `update_manifest.PUBLIC_KEYS` (two keys: active and spare), requires
  version == tag and strictly newer, then downloads the platform zip (HTTPS, GitHub hosts across redirects, **resumes**
  a partial file, signed size and SHA-256), unpacks it next to the install as `<install>.new` (zip-slip checks; `ditto`
  and `codesign --verify` on macOS) and runs the new build's `--self-check`, which must report the expected version.
  It never downloads while a search, lookup or grading run is active. Where the install cannot be replaced (read-only,
  translocated, not writable, long path) the state is `unsupported` with the manual link, quietly.
  **Applying:** the `auto_apply` setting (server-side `settings.json` in the config dir, default **off**) decides whether
  a staged update installs at the **next launch** (`due_at_launch`, in `main()` after the instance lock: it only decides, and the
  app then starts as usual, opens the browser, marks the status `applying` so the page shows "Installing the update", and
  `_apply_update_at_launch` waits until a page has asked for that status plus `LAUNCH_APPLY_MIN_SHOW` seconds (or
  `LAUNCH_APPLY_PAGE_WAIT` if no page ever does) before running the same `_apply_update_now` as the button, with
  `own_requests=0`; if that cannot run it goes back to `staged` and checking resumes) or waits for the page's **Install and restart** (`POST /api/update/apply`,
  which quiesces with `_GATE.close_when_quiet` like a restore, starts the helper and quits via `_QUIT["fn"]`). A running
  version below the manifest's signed `min_version` is "required": it installs at the next launch whatever the setting
  says. It is shown like any other update, just as quietly: the same **Update ready** dialog (also for someone with
  automatic installing on), worded "There is an update that is ready to install. This update will be applied automatically on the next start.", with no special banner and no "required" wording (it never locks anyone out of their data;
  only a failed install shows a banner, with the manual link). There is deliberately **no
  quit-time swap** (it races a relaunch, can be killed at logoff, and would raise the macOS App Management prompt while
  exiting). **A pulled release is withdrawn:** `fetch_manifest` (every check) and `start_apply` (every install,
  button or launch, best effort and skipped when offline) call `withdraw_if_pulled`, which deletes a staged copy
  whose version is higher than the newest correctly signed release (only possible if its release was deleted on
  GitHub, since numbers are never reused). `state.json` in `<data>/updates/` counts attempts: a version that fails twice is marked `failed` (with `failed_at`, and `failures` counting how often) and left alone, but only for a wait (`FAILED_RETRY_SECONDS` 24 h, then `FAILED_RETRY_LATER_SECONDS` 7 days), after which it is tried afresh; "Check now" (`let_failed_install_retry`, which also clears `install_failed`, else the pass stops at the failure message) ends the wait at once, and the staged copy is kept so no new download is needed. Whatever reads or changes that file holds `_state_lock`. A different running version than last time (`state["running"]`) clears the counts. `take_result` logs the helper's reason, which now ends in the operating system's own error text (`swap` returns `(outcome, detail)`). The helper that runs an update is the **old** install's, so changes to it (and to `take_result`, which runs in the old app after a rollback) only protect updates made from a version that has them. The helper (`packaging/update_helper.py`, stdlib only, built by the workflow into `update-helper[.exe]` and
  shipped inside the app) is copied out of the install folder and run with an argument list: wait for the old process,
  rename install to `.old`, new to install (retried), start the new copy with `--after-update` (it waits up to 30 s for
  the instance lock instead of handing over), wait for `started.json` naming the new version (written by `main()` once
  the server is up), then delete `.old`; otherwise roll back, restart the old one and write `result.json`, which the
  next launch turns into a message (`updater.take_result`, `note_failure`). The marker is written **before** cleanup
  runs, because cleanup deletes `.old`. There is no OS-level window any more (the helper's old `--announce` window is gone): a launch that installs on its own shows the same "Installing the update" dialog as the button, in the browser, and the new copy (started with `--after-update`, which calls `updater.note_installed`) shows "Welcome to Lit Review X / Version X was successfully installed" once (`installed_version` in the status, cleared by `POST /api/update/installed-seen`; `UpdateModal`, ahead of any other update dialog). The tab that watched the install cannot close itself, so `UpdateProvider` remembers the `instance` it was talking to (`installFrom`) and, when the app answers as a different one (`hasRestarted`), swaps "Installing" for "Lit Review was updated / The update was not installed" with an OK button (the poll stays fast while it restarts: `useUpdateStatus` paces from the last answer); that tab never shows the welcome (the new window does), and after `INSTALL_STUCK_MS` of waiting the installing dialog becomes closable. The database is backed up to `updates/before-update-<version>.db` first.
  Test-only overrides (`LIT_REVIEW_UPDATE_BASE` loopback URL, `LIT_REVIEW_UPDATE_PUBKEY`) work only with
  `LIT_REVIEW_TESTING=1`. Page: `UpdateProvider` (one shared poll of `GET /api/update-check`, a status read that also
  names this run of the app via `instance`), `UpdateModal` (the **Update ready** dialog: opens when a download
  finishes and at every start that finds one staged, only when `auto_apply` is off; Install update, or Not now / X /
  Escape / click away, remembered per run and version in sessionStorage), `UpdateBanner` (failed only; the restart is the Installing dialog, not a banner; a waiting update is deliberately not a banner), and Settings "New versions" (`UpdatesCard`: the
  toggle, **Check now**, and the same **Install update** button whenever one is staged, for auto users too).
  `lib/updateCheck.js` holds the pure logic (tested). Release side: Publish release writes the unsigned manifest
  (`make_manifest.py`, zips only, never the `.dmg`); its `sign` job, after the maintainer's Approve (GitHub environment
  `release`, which holds the active key), runs `sign_release.py --ci --publish`; by hand, `sign_release.py --key` is the
  fallback and the way to sign with the offline spare; see `RELEASING.md`. Needs the repo to be **public**. Verified on real Windows, Intel Mac and Apple Silicon Mac machines, manual and automatic (before the browser-based launch install, the OS "Updating Lit Review" window vanished too fast to read; the browser flow itself is not yet run on a real machine); what remains unproven is in RELEASING.md "Still to prove".
- **Usage counts** (`telemetry.py`, `telemetry-worker/`): its own thread (`telemetry.start_background`, started by
  `app._start_checking` next to the update check and only where `updater.enabled()`), which wakes hourly and
  sends only when a new UTC day began or a send is owed (after a failed send it waits 1, 3, 6, then 12 hours), and under `LIT_REVIEW_TESTING=1` it can only ever reach a loopback `LIT_REVIEW_CENSUS_URL`, never the real service, so a slow service can never delay an update and a copy
  left running for days reports every day. It never touches the updater's `_status`.
  Sends `daily` (once per UTC day) and `new_install` (once, decided by `note_launch()` in `main()` before the
  database exists) as `{event, version, platform}` to `ENDPOINT` (`https://litreview-data.colinpetree.com/`; empty = off; test override
  `LIT_REVIEW_CENSUS_URL`, loopback only, needs `LIT_REVIEW_TESTING=1`). State is `census.json` in the data
  dir, not the updater's `state.json`, so the two writers never race. A 410 reply stops it for good. Disclosed
  in the notices card, INSTALL.md and RELEASING.md "Usage counts".
- **macOS specifics** (`mac_app.py`, wired in by `tray.Tray.run`; all of it is **untested off a Mac**, so a
  new build needs a look on a real one). The behaviour is in `MacActions` (plain Python, tested anywhere in
  `tests/test_mac_app.py`); `install()` is the thin AppKit layer, wrapped in `try/except` so a failure leaves
  the app working as before (and falls back to the older `tray.register_reopen` Apple-event handler).
  The app is a normal Dock app (`LSUIElement` off). An app delegate gives it: a **Dock menu** ("Open Lit
  Review", "Open log folder"), **reopen** (a click on the Dock icon, or opening the app a second time, shows
  the app window, or opens the browser without one: Launch Services never starts a second process of a running .app, so the Windows hand-over
  does not apply; ignored for 4 s after launch), a minimal **main menu** so Cmd+Q has something to trigger,
  and **quit routing**: Cmd+Q and the Dock's Quit land in `applicationShouldTerminate:`, which always answers
  "cancel" (so AppKit never ends the process under `main()`) and asks `_confirm_quit` on a worker thread
  (the dialog waits on `osascript`, and the main thread runs the menu bar); if the user agrees `Tray.stop()`
  ends the loop and `main()` cleans up normally. A quit **sent by the system** (log out, restart, shut down,
  recognised by the Apple event's `'why?'` attribute) is answered "terminate now", because cancelling it
  makes macOS say the app interrupted the log out. The menu-bar picture is `trayTemplate.png` (made by
  `packaging/make_icons.py:menu_template`: a plain black cap on transparent, 36 px shown at 18 points, as a
  "template" image the system recolours for light, dark and Liquid Glass bars; the cap's width is
  `MENU_GLYPH_WIDTH_PX`, a first guess to tune on a Mac). pystray would otherwise squeeze the full-colour logo
  into a 22 px square, so `mac_app.set_menu_bar_image` swaps it once the icon is visible (on the main thread,
  through pystray's private `_status_item`). **Liquid Glass app icon (macOS 26):** the classic `.icns` stays for
  macOS 11 to 15; a layered icon authored in Apple's Icon Composer as `packaging/macos/AppIcon.icon` (the cap
  as a foreground layer: `packaging/make_glyph_svg.py` writes the committed `packaging/macos/glyph-*.svg`, **filled outlines, not strokes**, because Icon Composer's per-layer Fill colours a layer's shapes and flooded a stroke-only cap)
  is compiled by the workflow's `icon` job (`xcrun actool`, Xcode 26 on `macos-latest`) into `Assets.car`,
  which the Mac builds copy into `Contents/Resources` **before signing** and name with `CFBundleIconName`
  (`pyinstaller.spec` sets it only when the compiled file exists, so a local build without it keeps the classic icon; the release workflow requires it and fails if the `.icon` is missing or does not compile).
  Bundle id `io.github.colinpetree.lit-review` (changing it makes macOS treat a release as a new app).
  Builds are signed ad hoc only; the first-launch "Open Anyway" step is in INSTALL.md.
- **Workflows** (`.github/workflows/`; the maintainer's guide is RELEASING.md). Modelled on personal-website's:
  "build once on `main`, then promote".
  - `ci.yml`, every pull request and push to `main`: `prepare` (the version, from published releases), `lint`
    (ruff, oxlint, actionlint), `backend-tests` (Windows with a coverage floor, macOS), `frontend-tests`, `e2e`
    (the job flow in Chromium from source with fakes: `backend/tests/e2e_server.py`, `frontend/scripts/verify-jobs.mjs`),
    `build` (below), `dependency-review` (PRs), then on `main` the `draft` job keeps one **Candidate** draft
    ("Candidate X.Y.Z (<sha7>), tested against v<prev>"; titles "Uploading"/"Candidate"/"Publishing" are a
    protocol release.yml reads, copied from personal-website), and `mode: test` publishes a pre-release.
  - `build-test.yml` (reusable): the `icon` job and the three legs (Windows, macOS arm64, `macos-15-intel`). Each
    installs `requirements-build.txt` only and freezes it (`requirements-<asset>.txt`) before PyInstaller, so nothing
    else can be bundled; writes the version; builds the helper and the app; ad-hoc signs the Mac app; runs
    `smoke_test.py`; zips (`ditto` on Mac: `upload-artifact` would break an `.app`). Each Mac leg then makes a **disk
    image** with dmgbuild (`packaging/requirements-dmg.txt`, installed after PyInstaller), mounts it read-only,
    requires exactly the app and an `Applications` link, runs `codesign --verify` and `--self-check` on the mounted
    app, proves the start-up check below on the runner (`/Applications` must read writable, the image read-only, and
    the app launched from the image must exit 1 and leave no `instance.lock`), and always detaches. Then: the
    browser walk of the frozen app (Windows: `packaging/browser_test.py`, `backend/ci_fixture.py`,
    `frontend/scripts/verify-app.mjs`), `packaging/upgrade_test.py` (the previous release's database), and for a
    release version `packaging/update_rehearsal.py` (the previous release updates itself to this build through
    `LIT_REVIEW_UPDATE_BASE`/`LIT_REVIEW_UPDATE_PUBKEY` and a throwaway key; it waits on the old copy after Install,
    because on macOS an exited child stays a zombie until collected and the helper's `os.kill(pid, 0)` would count it
    as still running). These share `packaging/app_runner.py`
    (throwaway folders, no browser/tray/dialog, testing switch with the update thread off). The build takes no `ref`:
    it always builds the run's own commit (CodeQL flags a passed-in commit as cache poisoning). A final `collect` job
    requires exactly 3 zips and 2 disk images, writes `SHA256SUMS.txt` and `dependency-changes.md`
    (`.github/scripts/dependency_diff.py`). The `.dmg` is what people download; the `.zip` stays for the updater,
    whose signed manifest must list the zips only.
  - `release.yml`, **Publish release** (by hand, patch/minor/major, a `required_update` checkbox that sets the
    manifest's `min_version` to the version published, and a `notice`): claims the Candidate; patch ships its files,
    minor/major rebuilds with the new version (only if the Candidate is the run's own commit, i.e. `main`'s newest when
    started); makes the draft `Lit Review X.Y.Z` (tag set, created only on publish) with the unsigned manifest; the
    `sign` job (environment `release`, waits for Approve, hash-pinned cryptography only, explicit `if:` because a
    skipped `build` would otherwise skip it) signs, publishes and verifies. First used for v0.1.4 (November 2026),
    which then updated real installs on Windows and an Intel Mac.
  - `codeql.yml`, `dependency-audit.yml` (monthly), `.github/dependabot.yml`.
  - Typical times (November 2026): a CI run 15 to 20 minutes, set by the Windows backend tests with coverage (16 to
    18; the job allows 45); the builds 4 (Windows), 4 to 6 (Apple Silicon) and 8 to 9 (Intel) minutes; e2e about 2;
    a patch Publish about a minute each side of the Approve.
  - `main` has two rulesets (see RELEASING.md): a pull request and the CI checks are required, and `v*` tags (except
    test builds' `v*-test.*`) cannot be deleted or moved. Renaming a CI job means renaming its required check too.
  **Read-only start-up check:** a packaged Mac app that finds its own volume read-only (the mounted disk
  image, a Gatekeeper-translocated copy, read-only media; `mac_app.running_from_read_only_volume`, via
  `statvfs`) shows `RUN_FROM_INSTALLER_MESSAGE` and exits 1 in `main()`, after the `--self-check` branch and
  before the instance lock, so everyone installs by dragging the app onto Applications. Any `statvfs` error
  means "not read-only" (the app starts as before).
  Actions are pinned by commit SHA. Nothing a person types (branch names, Publish inputs) goes inside `${{ }}` in a
  `run:` block (a test checks). The Intel runner label and the macOS backend tests skipping `test_app_instances.py`
  are the first things to check if CI misbehaves. `tests/test_release_tools.py` and `tests/test_packaging.py` guard
  the workflows' key properties (only `sign` reads the key, the draft never needs a PR-only job, and so on).
- **Docs for users:** `README.md`, `INSTALL.md` (plain language: no terminal, first-launch steps per OS,
  where data lives), `packaging/release-notes.md` (the release body). License: FSL-1.1-MIT (source-available: free for any use except a competing commercial product, each version turns MIT after 2 years; the author's choice, so do not swap it for a permissive license without asking); the bundled software's
  licenses ship as `THIRD_PARTY_NOTICES.txt` (made by `packaging/make_notices.py`: Python packages, npm
  packages, and the Python runtime with its native libraries), which with `LICENSE` is **inside the app** in a
  `licenses` folder (data files in `pyinstaller.spec`, added before the Mac signature; the spec stops if the notices
  were not made), so the zips hold only the app. The zip step lists where the files landed. Settings, "License and
  Notices" is a page with two cards. `LicenseCard` (`LicenseModal`): the modal shows the repo's `LICENSE` embedded at
  build time (`?raw` import, so `vite.config.js` lets the dev server read the repo root), and the card lists what
  is sent to AI companies and databases. `ThirdPartyCard` (`ThirdPartyNoticesModal`): reads the packaged notices from
  `GET /api/notices` (`notices.py`: two fixed paths, 2 MB cap, never a path from the request; 404 with a plain
  message in a source run until `make_notices.py` has been run), fetched once and kept (`lib/notices.js`); both
  modals share `TextModal`. The self-check and the smoke test fail a packaged build without them. If a new
  feature sends data somewhere new, update those notices.
