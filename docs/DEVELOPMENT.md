# Development

This document covers the dev environment, test strategy, auth setup details, and operational tips. For system structure and module responsibilities, see [ARCHITECTURE.md](ARCHITECTURE.md).

## Environment

Requires Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/zeikar/like-surgeon.git
cd like-surgeon
uv sync --extra dev
```

`uv sync --extra dev` installs both runtime deps (`ytmusicapi`, `typer`, `rich`, `pydantic`, `rapidfuzz`, `sqlalchemy`, `google-auth-oauthlib`, `google-api-python-client`, `browser-cookie3`) and dev deps (`pytest`, `ruff`).

Run tools via `uv run` (no venv activation needed) or `source .venv/bin/activate` once and call them directly.

```bash
uv run likesurgeon --help
uv run pytest
uv run ruff check .
uv run ruff format .
```

## Test strategy

Test layout mirrors source: `tests/test_<module>.py` per `src/likesurgeon/<module>.py`. Three flavors:

- **Unit** — pure-functional modules (`classify`, `normalize`, `drift`, `align`) get exhaustive coverage with lightweight stand-in inputs. No DB, no network. `test_align.py` drives the LL→LM alignment with small synthetic lists (consecutive relinks, duplicate copies, edge gaps, *k* ≠ *m*). `test_playlist_repoint.py` drives `find_pairs`, `report_only_cause`, `persist_report` (with the `session` fixture), `plan` and `summarize` over small hand-built playlist scans (reusing `create_playlist_scan`). `test_playlist_canonicalize.py` does the same for `playlist_canonicalize`: discovery (eligible playlists, ATV-only artist ids, A shown as itself for a playable item of its own, the counts), each report-only cause, the reason text, item ids and tracks, per-playlist skip carry-over, and the planner (keyword-only `--include-flagged`, the repoint / merge forecast, order, indices) and `summarize`. `test_canonicalize.py` drives `find_candidates` with hand-built liked-song dicts and `ArtistSongs` pages (`song` / `page` helpers: title key, ±1 s, listed vs. unlisted, unreadable artists, the version-keyword net); its `persist_report` and `plan` tests use the `session` fixture below. `test_ytmusic_client.py` feeds `parse_artist_page` minimal raw `browse` responses (a headerless promo carousel, a plain channel, an artist page without its songs shelf, a shelf without a Show-all link).
- **Integration** — `test_db`, `test_snapshot`, `test_playlists`, `test_diagnosis`, `test_pipeline`, `test_sync`, `test_sync_dispatch`, `test_sync_preflight` (including `unsettled_playlist_actions`), `test_playlist_dispatch`, `test_doctor`, `test_export`, `test_diff` use the in-memory SQLite fixture from [`tests/conftest.py`](../tests/conftest.py):
  ```python
  @pytest.fixture
  def session() -> Iterator[Session]:
      """In-memory SQLite session, schema initialized."""
  ```
  `test_playlists.py` builds playlist scans with `create_playlist_scan` and checks the report (music share, dead and unchecked items, playlists without a YouTube side, empty playlists).
  `test_playlist_dispatch.py` runs `playlist_dispatch.execute` against `FakePlaylistAccount` (below): the clean path, each failed check, an insert or delete that errors but lands, automatically sorted playlists (`auto_sorted`: a positional insert is refused, an unpositioned one lands at the top or the end), a delete that lands late or lags in the YouTube read, a restore, quota exhaustion and unreadable sides, asserting the item status, the `playlist_*` rows and the playlist's final state on both sides. Its canonical cases (`_canonical_action`: A shown as itself) cover the canonical precheck, a canonical repoint, the flow picked from the baseline rather than the forecast, and the merge: the clean path, a duplicate A, later actions moving up past the removed slot (sorted playlists too), a quota-rejected or unconfirmed delete, A put back (positional and sorted) or left removed, an errored delete that landed, and the interrupt paths, including the stderr fallback that must never advise removing B.
  `diff_snapshots` takes a `Session` and reads snapshot/items rows directly, so it lives with the integration tier rather than the pure modules above.
- **CLI wiring** — `test_cli` uses Typer's `CliRunner` against a `tmp_path` home (`LIKE_SURGEON_HOME` env override) and monkeypatched fakes for `YouTubeClient` / `YTMusicClient`. The pattern: replace the provider class on the module the command imports it from, then assert the captured kwargs. `canonicalize` report mode uses the discovery fake `_FakeYTMusicDiscovery` (fixture `patch_discovery_client`, swapped onto `cli.YTMusicClient`): class-level liked songs, artist pages and per-artist errors, plus a `during_artist_read` hook that runs mid-read so a test can inspect the DB (the snapshot is committed before artist pages are read) or make a write there. `canonicalize --apply` uses `FakeAccount` like `sync`. `repoint-playlists` seeds a playlist scan straight into the DB (`_seed_playlist_scan`) and checks the report, the issues listing, skip carry-over and the refusals; `canonicalize-playlists` seeds one with `_seed_canonical_scan` (audio tracks with artist ids, lengths and albums) and runs its report against `_FakeYTMusicDiscovery` (fixture `patch_canonical_report`: one artist read per artist, no YouTube client), its `--apply` through `_seed_playlist_canonical` (scan and report built with `playlist_canonicalize`) on the same playlist fakes; its `--apply` tests swap `FakePlaylistAccount` in as both `YouTubeClient` and the YT Music client and assert the exit code, the printed leftovers and that no client is built when nothing is to apply. `scan playlists` uses a fake YT Music client (library list, per-playlist results and errors) and a fake YouTube client (per-playlist items, per-playlist errors, video statuses), swapped in the same way; the tests cover a YouTube side that fails, is unauthorized or is partial, and that nothing is written.
- **Live** — `test_ytmusic_client_live.py` is opt-in (`@pytest.mark.live`), deselected by default via `pyproject.toml`. Set `LIKESURGEON_LIVE_BROWSER=firefox` to point at a non-default browser:
  ```bash
  uv run pytest -m live
  LIKESURGEON_LIVE_BROWSER=firefox uv run pytest -m live
  ```

`pyproject.toml` sets `addopts = "-q -m 'not live'"` so the default `uv run pytest` skips live tests.

### Fakes and isolation

Four recurring patterns:

- **In-memory DB** — every test that touches SQL uses `session` fixture (clean schema per test). The fixture creates a fresh `:memory:` engine, calls `init_db`, and yields a session.
- **`tests/fake_account.py`** — `FakeAccount` is one fake account seen through both sync clients (the YouTube and YT Music surfaces `sync_dispatch` uses). It holds LL ratings (newest first) plus a render map; LM is derived from LL on every read (each liked video shows as `renders.get(video, video)`, or not at all for `None`), so a write changes LM the way the rendering model says. That is what `test_sync_dispatch.py` and the `sync` tests in `test_cli.py` rely on to exercise the post-unlike LM check and restore. Knobs simulate a like that doesn't land, an unlike that lands late, a re-liked video that renders (`relike_renders`: video → what LM shows once a like on it lands, `None` for not shown; a like through `rate_song` always shows the video as itself), write/read errors, quota exhaustion and stale or failing LM reads.
- **`tests/fake_playlists.py`** — `FakePlaylistAccount` is one fake account's playlists seen through both playlist clients (used by `repoint-playlists` and `canonicalize-playlists` alike; a canonical test simply leaves A and B out of `renders`, so each shows as itself) (`playlistItems` insert / delete / list on the YouTube side, `fetch_playlist` on the YT Music side). Each playlist's YouTube side is `(item id, video id)` in order; the YT Music side is derived from it on every read (`renders.get(video, video)`, or not shown for `None`), so inserting a blocked A again shows its B in that slot, as seen live. Knobs: an insert or delete that returns OK without landing, errors before or after landing, an insert that lands at the end, a delete that lands late or whose YouTube read lags, quota exhaustion after N calls, failing or stale reads of either side. It records the write calls and reads. The dispatcher's waits are patched out in the tests.
- **`LIKE_SURGEON_HOME` override** — CLI tests set the env var to `tmp_path` so `Config.load()` reads a test-controlled directory:
  ```python
  @pytest.fixture
  def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
      monkeypatch.setenv("LIKE_SURGEON_HOME", str(tmp_path))
      return tmp_path
  ```

For provider clients, monkeypatch the *symbol the command imports*, not the class definition. E.g. `scan_youtube_likes` does `from .youtube_client import YouTubeClient` at call time, so:

```python
import likesurgeon.youtube_client as _yt_mod
monkeypatch.setattr(_yt_mod, "YouTubeClient", _FakeYouTubeClient)
```

## Auth setup details

Two auth flows live in this project. Both write credentials to `~/.like-surgeon/` with POSIX `0o600`.

### YouTube Music (browser-header)

Cookie-based auth via [browser-cookie3](https://pypi.org/project/browser-cookie3/). The `--from-browser` flag reads cookies straight from a logged-in browser's local store, writes a ytmusicapi-compatible `browser.json` and records the browser and signed-in account as `ytmusic_browser` / `ytmusic_account` in `config.json`. Every CLI `YTMusicClient` gets both, so a stale Liked songs, library playlists (`scan playlists`) or single playlist (`repoint-playlists --apply`) read re-extracts cookies once and retries if the browser is still that account (verified on a candidate file before it replaces `browser.json`; refresh-path `_build` overrides take an optional `path`); the manual flow clears both keys. An empty library list followed by an unreadable account menu also counts as stale, because a logged-out library page parses as no playlists; `scan playlists`' per-playlist reads never refresh. Tests fake the extraction by monkeypatching `write_browser_json_from_browser` (on `likesurgeon.ytmusic_client` for the client, on `likesurgeon.cli` for `auth`, plus `YTMusicClient.account_identity`) — never a real browser. The `real_ytmusic_client` fixture in `test_cli.py` runs the real client over `FakeAccount` to test a refresh inside a `sync` LM check.

```bash
uv run likesurgeon auth ytmusic --from-browser chrome
```

Supported names (lowercase): `chrome`, `chromium`, `firefox`, `edge`, `brave`, `safari`, `opera`, `opera_gx`, `librewolf`, `vivaldi`, `arc`, `w3m`, `lynx`.

**macOS Keychain prompt.** Chromium-family browsers encrypt their cookie store with a Keychain entry; the first run prompts you to allow `python` (or `Terminal`) to read it. Firefox stores cookies in plain SQLite and avoids the prompt. Safari may need **Full Disk Access** (System Settings → Privacy & Security) for the terminal/IDE.

**Manual fallback** (if `--from-browser` doesn't work in your environment):

```bash
uv run likesurgeon auth ytmusic
```

prints the four-step `ytmusicapi browser` paste recipe.

**Why no OAuth.** ytmusicapi 1.12 + Google's current backend reject every non-TV `clientName` for OAuth-issued tokens, and the TV clients return YouTube-shape responses ytmusicapi can't parse. See [`docs/notes/ytmusic-oauth-tvhtml5-fallback.md`](notes/ytmusic-oauth-tvhtml5-fallback.md) for the full investigation. Browser-header is the working path for now.

### YouTube Data API (OAuth)

```bash
uv run likesurgeon auth youtube
```

First run prints a 6-step Google Cloud Console walkthrough that ends with you placing `youtube-oauth-client.json` (Desktop-app OAuth client) in `~/.like-surgeon/`. Subsequent runs open a browser for consent and persist the refresh token to `~/.like-surgeon/youtube-token.json`.

The refresh token rotates silently after that. If you delete `youtube-token.json`, the next command re-runs the consent flow.

### Quota budget

YouTube Data API default daily quota is **10,000 units**. A single full scan of 5,000 likes costs ~200 units:
- ~100 units for `playlistItems.list` (50 items per page, 1 unit/call)
- ~100 units for `videos.list?part=status,contentDetails` (50 video ids per call, 1 unit/call regardless of `part` selection)
- 1 unit for the likes `itemCount` lookup (`playlists.list`; the likes playlist id was already resolved by the fetch) that `scan youtube-likes` runs afterwards

`repoint-playlists --apply` costs 50 units per `playlistItems.insert` and per `playlistItems.delete` (about 100 per item), plus 1 unit per page of 50 items for each read of a playlist's YouTube side: one baseline read per playlist, then one after the insert and one after the delete per item. Re-reads on a mismatch (15 s later), undo writes (about 50 each), the positional insert an automatically sorted playlist refuses (one per such playlist, 50) and YT Music reads (no quota) aren't in the plan's estimate. At 10,000 units a day that is roughly 90 items. `canonicalize-playlists --apply` costs the same per repoint; a merge is one `playlistItems.delete` (50) plus one read of the playlist's YouTube side, so roughly 190 merges a day. The `canonicalize-playlists` report costs no YouTube quota: it reads the stored scan and YT Music artist pages.

`scan playlists` costs 1 unit per 50 items of each owned playlist (saved playlists get no YouTube read; `playlistItems.list`; at least 1 per playlist tried, including playlists the Data API can't read, which fail with an error), plus 1 unit per 50 distinct videos for availability.

So you can comfortably re-scan dozens of times per day. If you hit the quota, the YouTube client surfaces a clean `quota_exceeded` reason rather than a traceback.

## Database operations

### Schema lifecycle

`init_db(engine)` (called from `_bootstrap`) creates all tables on first run. There is no Alembic-style migration framework, but `make_engine` calls [`_migrate_in_place`](../src/likesurgeon/db.py) on every connection, which idempotently issues `ALTER TABLE ... ADD COLUMN` for nullable columns introduced after a table was first created (e.g. `snapshot_items.is_available` / `unavailable_reason` from 0.3, and the `snapshots.playlist_*` columns and `snapshot_items.video_type` for playlist scans). Existing rows aren't rewritten — the new columns just default to NULL.

This handles **additive** changes only. For breaking schema changes (renamed columns, type changes, FK reshuffles) during the 0.x series, drop the DB and re-scan:

```bash
rm ~/.like-surgeon/like-surgeon.sqlite
uv run likesurgeon scan ytmusic
uv run likesurgeon scan youtube-likes --region KR
```

The DB only holds derived data (snapshots are local archives, diagnoses are local computations). No original-source state is lost — re-scanning rebuilds everything.

### Inspecting the DB

`uv run sqlite3` is your friend for ad-hoc queries:

```bash
# Recent snapshots
uv run sqlite3 ~/.like-surgeon/like-surgeon.sqlite \
  "SELECT id, source, created_at, raw_count FROM snapshots ORDER BY id DESC LIMIT 10;"

# Snapshots of the latest playlist scan
uv run sqlite3 ~/.like-surgeon/like-surgeon.sqlite \
  "SELECT id, source, playlist_title, raw_count FROM snapshots
   WHERE playlist_scan_id = (SELECT MAX(id) FROM playlist_scans) ORDER BY id;"

# Why was a specific video classified as unavailable?
uv run sqlite3 ~/.like-surgeon/like-surgeon.sqlite \
  "SELECT video_id, is_available, unavailable_reason FROM snapshot_items
   WHERE video_id = 'u5trz8pk7rI' ORDER BY snapshot_id DESC;"

# Latest diagnosis breakdown (compare-likes; use kind = 'canonicalize', 'playlists' or 'playlist_canonicalize' for those reports)
uv run sqlite3 ~/.like-surgeon/like-surgeon.sqlite \
  "SELECT issue_type, COUNT(*) FROM diagnosis_items
   WHERE diagnosis_id = (SELECT MAX(id) FROM diagnoses WHERE kind IS NULL)
   GROUP BY issue_type ORDER BY 2 DESC;"
```

For larger lookups (`Track.id.in_(...)`), the CLI batches into chunks of 500 to stay under SQLite's `SQLITE_MAX_VARIABLE_NUMBER` (default 999 on older builds).

## Debugging tips

**Isolated home for experiments.** Set `LIKE_SURGEON_HOME` to a tmp dir to avoid polluting your real DB while testing:

```bash
SCRATCH=$(mktemp -d)
LIKE_SURGEON_HOME="$SCRATCH" uv run likesurgeon scan youtube-likes --region KR
rm -rf "$SCRATCH"
```

**Tracebacks for unexpected failures.** The CLI catches known exceptions (`InvalidRegionError`, `ClientSecretsMissingError`, `AuthorizationRequiredError`, `CookieExtractionError`, plus `AuthFileMissingError` / `UnexpectedResponseError` from YT Music and `HttpError` from the YouTube liked-videos fetch; `scan playlists` fails only on the YT Music library read, since its YouTube side turns any error into a warning) and converts them to `_fail(...)`. The YT Music client wraps every ytmusicapi failure (parse, server, transport) into those two types, keeping the original as `__cause__`. Anything else (e.g. sqlalchemy IntegrityError) is intentionally allowed to propagate as a traceback so you have stack frames to debug from.

**JSON output for piping.** `issues --format json` is structured for `jq` / `python3 -c '...'`:

```bash
uv run likesurgeon issues --type relinked --format json | \
  python3 -c "
import json, sys
data = json.load(sys.stdin)
print(f'Total: {len(data[\"items\"])}')
for it in data['items'][:5]:
    print(f'  {it[\"reason\"]}: {it[\"source_video_id\"]}')
"
```

## Workflow

Per-task TDD discipline (failing test → implementation → green → commit) for non-trivial changes; small fixes (typos, docstring drift, comment cleanup) can land as single commits. Run the CI gate before pushing:

```bash
uv run pytest -q && uv run ruff check . && uv run ruff format --check .
```

CI is GitHub Actions ([`.github/workflows/ci.yml`](../.github/workflows/ci.yml)) running `ruff check`, `ruff format --check`, and `pytest` on Ubuntu / Python 3.13 for every push to main. Live tests stay deselected (the runner has no logged-in browser).

## Release process

1. Bump version in `pyproject.toml` and `src/likesurgeon/__init__.py` (must match).
2. Run `uv sync --extra dev` to refresh `uv.lock`.
3. Update `README.md` roadmap + relevant caveats.
4. Update [ARCHITECTURE.md](ARCHITECTURE.md) roadmap section if scope-relevant.
5. Tag the merge commit on main: `git tag v<X.Y.Z> && git push --tags`.
6. `gh release create v<X.Y.Z> ...`. Publishing the release runs [`.github/workflows/release.yml`](../.github/workflows/release.yml): it fails unless the tag matches both version strings, builds with `uv build`, runs `twine check --strict`, and uploads to [PyPI](https://pypi.org/project/likesurgeon/) through trusted publishing (no token; the publisher is registered on PyPI for workflow `release.yml`, environment `pypi`).

To check the package locally first: `uv build && uvx twine check --strict dist/*`, then `uvx --from dist/likesurgeon-<X.Y.Z>-py3-none-any.whl likesurgeon --version`.

### README images

The README loads its images from `raw.githubusercontent.com` (absolute URLs, so they also show on PyPI). Sources are the HTML files in [`docs/assets/src/`](assets/src/); edit one, then run `docs/assets/src/render.sh` (Google Chrome + uv) to regenerate the PNGs next to it.
