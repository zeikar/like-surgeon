"""Typer CLI for likesurgeon.

Every command only reads the providers and writes the local DB, except
``sync`` and ``canonicalize --apply``, which write likes on YouTube (``sync
--relike-via-ytmusic``: in YT Music), and
``repoint-playlists --apply`` and ``canonicalize-playlists --apply``, which
edit playlists on YouTube.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, NoReturn

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from sqlalchemy.orm import sessionmaker

from . import __version__
from .config import (
    CONFIG_FILENAME,
    YTMUSIC_ACCOUNT_KEY,
    YTMUSIC_BROWSER_KEY,
    Config,
    InvalidFuzzyThresholdError,
    InvalidRegionError,
    _validate_region,
    update_config,
)
from .db import init_db, make_engine, make_session_factory, session_scope
from .diagnosis import (
    ALIGNMENT_ISSUE_TYPES,
    CANONICAL_ISSUE_TYPES,
    DIAGNOSIS_KIND_CANONICALIZE,
    DIAGNOSIS_KIND_PLAYLIST_CANONICALIZE,
    DIAGNOSIS_KIND_PLAYLISTS,
    ISSUE_CANONICAL_AMBIGUOUS,
    ISSUE_CANONICAL_VERSION,
    ISSUE_PLAYLIST_CANONICAL_VERSION,
    ISSUE_PLAYLIST_RELINKED,
    ISSUE_UNRENDERED_MUSIC,
    PLAYLIST_CANONICAL_ISSUE_TYPES,
    PLAYLIST_ISSUE_TYPES,
    diagnosis_items,
    latest_diagnosis,
)
from .diff import diff_snapshots
from .doctor import health_summary
from .export import export_snapshot_json
from .pipeline import MissingSnapshotsError, compare_and_persist, fetch_pair_metadata
from .playlists import is_backed_up, playlist_report
from .snapshot import (
    PlaylistRead,
    add_youtube_playlist_snapshot,
    create_playlist_scan,
    create_snapshot,
    get_snapshot_items,
    list_snapshots,
)
from .sync import (  # noqa: F401 — _TRACK_LOOKUP_BATCH_SIZE is re-exported
    _TRACK_LOOKUP_BATCH_SIZE,
    RelikeKind,
    _video_ids_for_tracks,
    plan,
    resolve_video_ids,
    summarize,
)
from .sync_dispatch import execute
from .sync_preflight import (
    diagnosis_staleness,
    stranded_unliked_video_ids,
    sync_attempts_since_older_scan,
    unsettled_playlist_actions,
)
from .youtube_client import playlist_item_video_id
from .ytmusic_client import (
    SUPPORTED_BROWSERS,
    YOUTUBE_LIKES_SETTING,
    AuthFileMissingError,
    CookieExtractionError,
    MissingSongsShelfError,
    UnexpectedResponseError,
    YTMusicClient,
    write_browser_json_from_browser,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .models import Diagnosis, DiagnosisItem
    from .playlist_repoint import PlaylistAction, PlaylistState

# All option/argument metadata is attached via ``Annotated[...]`` rather than
# ``typer.Option(...)`` defaults so that ruff's ``B008`` (function call in
# argument default) stays clean. This is also the modern Typer-recommended
# pattern.

app = typer.Typer(
    help=(
        "Back up your YouTube Music liked songs, find relinked, duplicate and dead likes, "
        "and fix the ones it can prove."
    ),
    no_args_is_help=True,
    add_completion=False,
)
auth_app = typer.Typer(help="Set up authentication with music providers.", no_args_is_help=True)
scan_app = typer.Typer(
    help="Scan music providers for liked songs and playlists.", no_args_is_help=True
)
app.add_typer(auth_app, name="auth")
app.add_typer(scan_app, name="scan")

console = Console()
err_console = Console(stderr=True)


def _safe_config_load() -> Config:
    """Wrap ``Config.load`` so a ``config.json`` typo on the ``region`` or
    ``fuzzy_threshold`` key fails fast with a friendly exit-2 instead of a
    traceback.

    Used by every CLI entrypoint that reads config — ``_bootstrap`` for
    DB-backed commands plus the ``auth`` setup commands that don't need
    a session. CLI flag validation lives elsewhere in the Typer callback
    ``_parse_region_flag``.
    """
    try:
        return Config.load()
    except (InvalidRegionError, InvalidFuzzyThresholdError) as e:
        _fail(str(e), code=2)


def _bootstrap() -> tuple[Config, sessionmaker]:
    """Resolve config, ensure app dir + schema, return a session factory."""
    cfg = _safe_config_load()
    cfg.ensure_app_dir()
    engine = make_engine(cfg.db_path)
    init_db(engine)
    return cfg, make_session_factory(engine)


def _ytmusic_client(cfg: Config) -> YTMusicClient:
    """A client that re-extracts stale cookies once from the browser ``auth
    ytmusic --from-browser`` recorded (if still signed in to the recorded
    account), saying so on stderr (stdout may be JSON)."""
    return YTMusicClient(
        browser_path=cfg.ytmusic_browser_path,
        refresh_browser=cfg.ytmusic_browser,
        refresh_account=cfg.ytmusic_account,
        on_refresh=lambda browser: err_console.print(
            f"[dim]YT Music cookies refreshed from {browser}.[/dim]"
        ),
    )


def _warn_if_youtube_likes_hidden(ytm: YTMusicClient, consequence: str) -> None:
    """Warn when YT Music hides likes made outside it. Only a warning: the
    settings read is undocumented, so failing it mustn't block a command."""
    try:
        shown = ytm.shows_youtube_likes()
    except (AuthFileMissingError, UnexpectedResponseError) as e:
        console.print(
            f"[dim]Couldn't read YT Music's \"{YOUTUBE_LIKES_SETTING}\" setting: "
            f"{escape(str(e))}[/dim]"
        )
        return
    if not shown:
        console.print(
            f'[yellow]⚠ "{YOUTUBE_LIKES_SETTING}" is off in YT Music\'s settings:[/yellow] '
            f"likes made outside YT Music (YouTube, import tools, this one) aren't shown "
            f"in Liked songs. {consequence}"
        )


_HIDDEN_LIKES_WRITE_NOTE = (
    "A like this run adds would stay hidden too: moving a like to another video is undone and "
    "stops the run, and a like that has to be restored may not show again. Turn the setting on "
    "first."
)
_HIDDEN_LIKES_RELIKE_NOTE = (
    " Each relike would spend its quota, move the video to the top of Liked videos and end "
    "'skipped'. To keep the setting off, use --relike-via-ytmusic instead of "
    "--relike-unrendered: it re-likes the videos in YT Music, so they can show in Liked songs."
)
_RESTORED_MAY_BE_HIDDEN = (
    f'A restored like doesn\'t show in YT Music while its "{YOUTUBE_LIKES_SETTING}" setting is off.'
)

_RELIKE_BY_HAND = f'by hand (in YT Music if its "{YOUTUBE_LIKES_SETTING}" setting is off)'


def _fail(msg: str, code: int = 1) -> NoReturn:
    err_console.print(f"[bold red]Error:[/bold red] {msg}")
    raise typer.Exit(code)


def _resolve_region(cli_region: str | None, config_region: str | None) -> str | None:
    """Pick the region to use for this scan.

    Precedence: CLI flag > config.json > None. Both inputs are
    pre-validated upstream (Config.load and the Typer parser callback
    both call ``_validate_region`` and raise ``InvalidRegionError`` on
    bad shape), so this helper sees only ``None`` or a valid alpha-2
    code.
    """
    return cli_region or config_region


def _parse_region_flag(value: str | None) -> str | None:
    """Typer callback for ``--region``: validates the alpha-2 shape and
    raises ``typer.BadParameter`` (exit 2) on bad input so the failure
    surfaces before any API call."""
    if value is None:
        return None
    try:
        return _validate_region(value)
    except InvalidRegionError as e:
        raise typer.BadParameter(str(e)) from e


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"likesurgeon {__version__}")
        raise typer.Exit()


# ``is_eager=True`` is required: the root ``Typer`` has ``no_args_is_help=True``,
# which short-circuits with the "Missing command" help text *before* a non-eager
# callback body runs. An eager option callback fires before that check.
@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = False,
) -> None:
    pass


@app.command()
def init() -> None:
    """Initialize the local app directory and SQLite database."""
    cfg, _ = _bootstrap()
    console.print(f"[green]✓[/green] Initialized at [cyan]{cfg.app_dir}[/cyan]")
    console.print(f"  Database: [cyan]{cfg.db_path}[/cyan]")


@auth_app.command("ytmusic")
def auth_ytmusic(
    from_browser: Annotated[
        str | None,
        typer.Option(
            "--from-browser",
            help=(
                "Auto-extract cookies from this browser instead of running "
                "the manual ytmusicapi paste flow. Supported (lowercase): "
                f"{', '.join(SUPPORTED_BROWSERS)}. Requires you to be logged "
                "into music.youtube.com in that browser."
            ),
        ),
    ] = None,
) -> None:
    """Set up ytmusicapi browser-header auth for YouTube Music."""
    cfg = _safe_config_load()
    cfg.ensure_app_dir()
    target = cfg.ytmusic_browser_path

    if from_browser is not None:
        # Normalize so `Chrome`, ` chrome `, and `CHROME` all dispatch the same
        # way — `SUPPORTED_BROWSERS` is lowercase by design.
        normalized = from_browser.strip().lower()
        try:
            write_browser_json_from_browser(normalized, target)
        except CookieExtractionError as e:
            _fail(str(e), code=2)
        # A refresh keeps new cookies only for this account (another one would
        # make every later LM read describe the wrong likes), so no account, no refresh.
        account: str | None = None
        try:
            account = YTMusicClient(browser_path=target).account_identity()
        except (AuthFileMissingError, UnexpectedResponseError) as e:
            err_console.print(
                f"[yellow]Couldn't read the signed-in YT Music account[/yellow] "
                f"({escape(str(e))}); stale cookies won't be refreshed automatically."
            )
        try:
            update_config(
                cfg.app_dir,
                {
                    YTMUSIC_BROWSER_KEY: normalized if account else None,
                    YTMUSIC_ACCOUNT_KEY: account,
                },
            )
        except (OSError, ValueError) as e:
            recorded = (normalized if account else None, account)
            armed = cfg.ytmusic_browser and cfg.ytmusic_account
            if armed and recorded != (cfg.ytmusic_browser, cfg.ytmusic_account):
                # The old pair would later "refresh" these cookies back to the
                # previously recorded browser/account, so don't leave it armed.
                _fail(
                    f"Couldn't update {escape(str(cfg.app_dir / CONFIG_FILENAME))} "
                    f"({escape(str(e))}); it still names {escape(cfg.ytmusic_browser)} for "
                    f"{escape(str(cfg.ytmusic_account))}. Fix the file or remove the "
                    f"{YTMUSIC_BROWSER_KEY} / {YTMUSIC_ACCOUNT_KEY} keys, then re-run auth."
                )
            if cfg.ytmusic_browser and cfg.ytmusic_account:
                kept = (
                    f"cookies are still refreshed from {cfg.ytmusic_browser} "
                    f"for {cfg.ytmusic_account}, as recorded before"
                )
            else:
                kept = "stale cookies won't be refreshed automatically"
            err_console.print(
                f"[yellow]Couldn't update {escape(str(cfg.app_dir / CONFIG_FILENAME))}[/yellow] "
                f"({escape(str(e))}); {escape(kept)}."
            )
        console.print(
            f"[green]✓[/green] browser.json written to [cyan]{target}[/cyan].\n"
            "[dim]Verify with: [/dim]"
            "[cyan]likesurgeon scan ytmusic[/cyan]"
        )
        return

    # A pasted browser.json isn't from the recorded browser; refreshing from it
    # would replace the paste.
    try:
        update_config(cfg.app_dir, {YTMUSIC_BROWSER_KEY: None, YTMUSIC_ACCOUNT_KEY: None})
    except (OSError, ValueError) as e:
        _fail(
            f"Couldn't clear the recorded browser in "
            f"{escape(str(cfg.app_dir / CONFIG_FILENAME))} ({escape(str(e))}), so a cookie "
            "refresh could overwrite a pasted browser.json. Fix the file and re-run."
        )
    console.print("[bold]YouTube Music browser-header setup[/bold]")
    console.print(
        "Tip: skip the manual paste with "
        "[cyan]likesurgeon auth ytmusic --from-browser chrome[/cyan] "
        "(or firefox / edge / etc.) if you're logged into music.youtube.com "
        "in that browser.\n\n"
        "Manual flow:\n"
        "1. Open YouTube Music in your browser and sign in.\n"
        "2. Open DevTools → Network → find an authenticated POST request to "
        "[cyan]/youtubei/v1/browse[/cyan] and copy its raw request headers.\n"
        "   (See [cyan]https://ytmusicapi.readthedocs.io/en/stable/setup/browser.html[/cyan])\n"
        # A `uv tool` / pipx install doesn't put ytmusicapi's own CLI on PATH.
        "3. Run [cyan]uvx --from ytmusicapi ytmusicapi browser[/cyan] and paste the "
        "headers when prompted.\n"
        f"4. Move the generated [cyan]browser.json[/cyan] to [cyan]{target}[/cyan]."
    )


@auth_app.command("youtube")
def auth_youtube() -> None:
    """Set up OAuth for YouTube Data API access."""
    cfg = _safe_config_load()
    cfg.ensure_app_dir()
    secrets_path = cfg.youtube_oauth_client_path
    token_path = cfg.youtube_token_path

    console.print("[bold]YouTube OAuth setup[/bold]")
    if not secrets_path.exists():
        console.print(
            "1. Open [cyan]https://console.cloud.google.com/[/cyan] and create "
            "(or pick) a project.\n"
            "2. Enable [bold]YouTube Data API v3[/bold] for the project.\n"
            "3. APIs & Services → OAuth consent screen → External, add yourself "
            "as a test user.\n"
            "4. Credentials → Create credentials → OAuth client ID → "
            "[bold]Desktop app[/bold] → download the JSON.\n"
            f"5. Save it as [cyan]{secrets_path}[/cyan].\n"
            "6. Re-run [cyan]likesurgeon auth youtube[/cyan]."
        )
        return

    from .youtube_client import YouTubeClient

    client = YouTubeClient(
        client_secrets_path=secrets_path,
        token_path=token_path,
    )
    console.print(
        "[dim]Opening browser for Google consent…[/dim] "
        "(this will block until you approve and the local server captures the redirect)."
    )
    client.authorize()
    console.print(f"[green]✓[/green] Authorized. Token saved to [cyan]{token_path}[/cyan].")


# Neither scan takes a --limit: compare-likes aligns the two lists by
# position, which a truncated scan breaks (spec §5.2).
@scan_app.command("ytmusic")
def scan_ytmusic() -> None:
    """Fetch every YouTube Music liked song and store a snapshot."""
    cfg, factory = _bootstrap()
    client = _ytmusic_client(cfg)
    try:
        items = client.fetch_liked_songs()
    except (AuthFileMissingError, UnexpectedResponseError) as e:
        _fail(escape(str(e)), code=2)

    with session_scope(factory) as session:
        snap = create_snapshot(session, "ytmusic_liked_songs", items)
        console.print(
            f"[green]✓[/green] Snapshot [bold]#{snap.id}[/bold] stored ({len(items)} tracks)."
        )
    _warn_if_youtube_likes_hidden(
        client,
        "[cyan]compare-likes[/cyan] reports the ones that look like music as unrendered_music; "
        "turning the setting on may be all they need, or keep it off and use "
        "[cyan]sync --relike-via-ytmusic[/cyan].",
    )


@scan_app.command("youtube-likes")
def scan_youtube_likes(
    region: Annotated[
        str | None,
        typer.Option(
            "--region",
            callback=_parse_region_flag,
            help=(
                "ISO 3166-1 alpha-2 country code for region-block detection. "
                "Overrides config.json for this scan only; never written to disk."
            ),
        ),
    ] = None,
) -> None:
    """Fetch every YouTube liked video (LL playlist) and store a snapshot.

    Also runs a per-video availability check (`videos.list?part=status,contentDetails`)
    and persists the result as `SnapshotItem.is_available` /
    `unavailable_reason` so `compare-likes` can surface ghost videos.
    Region-aware detection runs when ``region`` is provided either via
    ``--region`` or ``config.json``.
    Afterwards the playlist's ``itemCount`` is compared with the fetched items and a
    shortfall is only warned about: hidden likes can't be fetched, so it can't fail the scan.
    """
    from googleapiclient.errors import HttpError

    from .youtube_client import (
        AuthorizationRequiredError,
        ClientSecretsMissingError,
        YouTubeClient,
        attach_video_statuses,
    )

    cfg, factory = _bootstrap()
    user_region = _resolve_region(region, cfg.region)
    if user_region is None:
        console.print(
            "[yellow]⚠[/yellow] No region configured — region-blocked videos won't "
            "be detected as ghosts. Set [cyan]region[/cyan] in "
            "[cyan]~/.like-surgeon/config.json[/cyan] or pass [cyan]--region <ISO-code>[/cyan]."
        )

    client = YouTubeClient(
        client_secrets_path=cfg.youtube_oauth_client_path,
        token_path=cfg.youtube_token_path,
    )
    try:
        items = client.fetch_liked_videos()
    except (ClientSecretsMissingError, AuthorizationRequiredError) as e:
        _fail(str(e), code=2)
    except HttpError as e:
        _fail(f"YouTube API error while fetching liked videos: {e}", code=1)

    video_ids = [vid for vid in map(playlist_item_video_id, items) if vid]

    statuses = client.fetch_video_statuses(video_ids, user_region=user_region)
    attach_video_statuses(items, statuses)

    with session_scope(factory) as session:
        snap = create_snapshot(session, "youtube_liked_videos", items)
        scan_items = get_snapshot_items(session, snap.id)
        music_like = sum(1 for it in scan_items if it.is_music_candidate)
        unavailable = sum(1 for it in scan_items if it.is_available is False)
        console.print(
            f"[green]✓[/green] Snapshot [bold]#{snap.id}[/bold] stored "
            f"({len(items)} videos, [bold]{music_like}[/bold] music-like, "
            f"[bold]{unavailable}[/bold] unavailable)."
        )

    try:
        playlist_count = client.fetch_likes_item_count()
    except Exception as e:  # noqa: BLE001 — the check is advisory; never fail a stored scan
        console.print(
            "[yellow]⚠[/yellow] could not read the likes playlist count "
            f"({type(e).__name__}: {escape(str(e))}); hidden-likes check skipped"
        )
        return
    if playlist_count > len(items):
        console.print(
            f"[yellow]⚠[/yellow] YouTube counts {playlist_count} liked videos but the API "
            f"returned {len(items)}: {playlist_count - len(items)} like(s) are hidden from "
            "the Data API and from this scan. See "
            "https://github.com/zeikar/like-surgeon/blob/main/docs/notes/hidden-likes.md "
            "to find and re-like them."
        )


@scan_app.command("playlists")
def scan_playlists() -> None:
    """Back up every library playlist from YT Music, with dead items from YouTube.

    Read-only: nothing is written to YouTube or YT Music. Generated and system
    playlists (liked songs, episodes, mixes) are skipped. Only playlists you own
    get a YouTube side (saved ones are backed up from YT Music only). It is
    advisory: without YouTube auth, or on a YouTube error, the YT Music backup
    is still stored and the affected playlists get no dead-item data.
    """
    cfg, factory = _bootstrap()
    client = _ytmusic_client(cfg)
    console.print("[dim]Reading the YT Music library…[/dim]")
    try:
        library = client.fetch_library_playlists()
    except (AuthFileMissingError, UnexpectedResponseError) as e:
        _fail(escape(str(e)), code=2)

    titles = {
        p["playlistId"]: str(p.get("title") or p["playlistId"])
        for p in library
        if is_backed_up(p["playlistId"])
    }
    skipped = f"{len(library) - len(titles)} generated or system playlists skipped"
    if not titles:
        # Still stored: the report shows the latest scan, so playlists that are
        # gone from the library must drop out of it.
        with session_scope(factory) as session:
            scan = create_playlist_scan(session, [])
            console.print(
                f"[green]✓[/green] No playlists to back up ({skipped}); "
                f"empty playlist scan [bold]#{scan.id}[/bold] stored."
            )
        return

    console.print(f"[dim]Reading {len(titles)} playlists from YT Music…[/dim]")
    results, errors = client.fetch_playlists(titles)
    for playlist_id, message in errors.items():
        console.print(
            f"[yellow]⚠[/yellow] Could not read {escape(titles[playlist_id])} "
            f"from YT Music: {escape(message)}"
        )
    if not results:
        _fail(
            f"Could not read any of the {len(titles)} playlists from YT Music; nothing stored.",
            code=2,
        )

    # Committed before any YouTube call: that stage is advisory and can be long or
    # interrupted, and must not cost the backup already read.
    read_ids = [playlist_id for playlist_id in titles if playlist_id in results]
    reads = [PlaylistRead(pid, titles[pid], results[pid], None) for pid in read_ids]
    with session_scope(factory) as session:
        scan_id = create_playlist_scan(session, reads).id

    # YouTube is only asked for playlists the user owns: a saved playlist is the
    # owner's to change, so it gets the backup but no dead-item check or quota.
    own_ids = [pid for pid in read_ids if results[pid].get("owned") is True]
    saved = len(read_ids) - len(own_ids)
    if saved:
        console.print(
            f"[dim]{saved} playlist(s) you don't own backed up without a YouTube check.[/dim]"
        )
    youtube_items = _youtube_playlist_items(cfg, own_ids, titles) if own_ids else {}
    with session_scope(factory) as session:
        for pid, items in youtube_items.items():
            add_youtube_playlist_snapshot(session, scan_id, pid, titles[pid], items)
    tracks = sum(len(r.ytmusic["tracks"]) for r in reads)
    console.print(
        f"[green]✓[/green] Playlist scan [bold]#{scan_id}[/bold] stored "
        f"({len(reads)} playlists, {tracks} tracks; {skipped}). "
        "Run [cyan]likesurgeon playlists[/cyan] for the report."
    )


def _youtube_playlist_items(
    cfg: Config, playlist_ids: list[str], titles: dict[str, str]
) -> dict[str, list[dict[str, Any]]]:
    """YouTube items per playlist id, availability attached. Advisory: every
    failure is printed, and the playlists it affects are left out (or, if only
    the availability read fails, stored unchecked)."""
    from .youtube_client import (
        AuthorizationRequiredError,
        ClientSecretsMissingError,
        YouTubeClient,
        attach_video_statuses,
    )

    console.print(f"[dim]Reading {len(playlist_ids)} playlists from YouTube…[/dim]")
    client = YouTubeClient(
        client_secrets_path=cfg.youtube_oauth_client_path,
        token_path=cfg.youtube_token_path,
    )
    try:
        results, errors = client.fetch_playlists(playlist_ids)
    except (ClientSecretsMissingError, AuthorizationRequiredError) as e:
        console.print(
            "[dim]No dead-item data (needs [cyan]likesurgeon auth youtube[/cyan]): "
            f"{escape(str(e))}[/dim]"
        )
        return {}
    except Exception as e:  # noqa: BLE001 — advisory; never lose the YT Music backup
        console.print(
            f"[yellow]⚠[/yellow] YouTube read failed ({type(e).__name__}: {escape(str(e))}); "
            "no dead-item data this scan."
        )
        return {}

    if errors:
        console.print(
            f"[yellow]⚠[/yellow] {len(errors)} playlist(s) couldn't be read through the "
            "YouTube Data API (a 404 is expected for playlists it can't see); "
            "no dead-item data for them:"
        )
        for playlist_id, message in errors.items():
            console.print(f"  {escape(titles[playlist_id])}: {escape(message)}")

    video_ids = list(
        dict.fromkeys(
            vid for items in results.values() for vid in map(playlist_item_video_id, items) if vid
        )
    )
    if cfg.region is None and video_ids:
        console.print(
            "[dim]No region configured — region-blocked items won't count as dead. Set "
            "[cyan]region[/cyan] in [cyan]~/.like-surgeon/config.json[/cyan].[/dim]"
        )
    try:
        statuses = client.fetch_video_statuses(video_ids, user_region=cfg.region)
    except Exception as e:  # noqa: BLE001 — advisory; items without a status store as unchecked
        console.print(
            f"[yellow]⚠[/yellow] Could not check video availability "
            f"({type(e).__name__}: {escape(str(e))}); YouTube items stored unchecked."
        )
        return results
    for items in results.values():
        attach_video_statuses(items, statuses)
    return results


@app.command()
def snapshots() -> None:
    """List previous snapshots."""
    _, factory = _bootstrap()
    with session_scope(factory) as session:
        all_rows = list_snapshots(session)
    # Playlist snapshots are one per playlist per scan and would bury the likes
    # rows; `playlists` is where they are listed.
    rows = [s for s in all_rows if s.playlist_id is None]
    playlist_snapshots = len(all_rows) - len(rows)

    table = Table(title="Snapshots")
    table.add_column("ID", justify="right", min_width=2)
    table.add_column("Source")
    table.add_column("Created (UTC)")
    table.add_column("Items", justify="right")
    for s in rows:
        table.add_row(
            str(s.id),
            s.source,
            s.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            str(s.raw_count),
        )
    if not rows:
        if not playlist_snapshots:
            console.print(
                "[yellow]No snapshots yet.[/yellow] Run [cyan]likesurgeon scan ytmusic[/cyan]."
            )
            return
        console.print("[yellow]No likes snapshots yet.[/yellow]")
    else:
        console.print(table)
    if playlist_snapshots:
        noun = "snapshot is" if playlist_snapshots == 1 else "snapshots are"
        console.print(
            f"[dim]{playlist_snapshots} playlist {noun} not listed; "
            "see [cyan]likesurgeon playlists[/cyan].[/dim]"
        )


@app.command()
def playlists(
    dead: Annotated[
        bool, typer.Option("--dead", help="List the dead items of the latest scan.")
    ] = False,
) -> None:
    """Report the latest playlist scan: music share and dead items per playlist."""
    cfg, factory = _bootstrap()
    with session_scope(factory) as session:
        report = playlist_report(session)
    if report is None:
        console.print(
            "[yellow]No playlist scan yet.[/yellow] Run [cyan]likesurgeon scan playlists[/cyan]."
        )
        return

    when = report.created_at.strftime("%Y-%m-%d %H:%M:%S")
    if not report.rows:
        console.print(
            f"Playlist scan [bold]#{report.scan_id}[/bold] ({when} UTC) found no playlists."
        )
        return

    table = Table(title=f"Playlist scan #{report.scan_id} ({when} UTC)")
    # Counts never wrap; the title (plain Text, so no markup to escape) takes what's
    # left and is cut with an ellipsis, so a row stays one line at 80 columns.
    table.add_column("ID", justify="right", no_wrap=True)
    table.add_column("Playlist", max_width=24)
    table.add_column("Own", no_wrap=True, min_width=5)
    table.add_column("YTM", justify="right", no_wrap=True, min_width=3)
    table.add_column("Music%", justify="right", no_wrap=True, min_width=6)
    table.add_column("Music", justify="right", no_wrap=True, min_width=5)
    table.add_column("UGC", justify="right", no_wrap=True, min_width=3)
    table.add_column("Other", justify="right", no_wrap=True, min_width=5)
    table.add_column("YT", justify="right", no_wrap=True, min_width=2)
    table.add_column("Dead", justify="right", no_wrap=True, min_width=4)
    for r in report.rows:
        dead_cell = "-" if r.dead is None else str(r.dead)
        if r.unchecked:
            dead_cell += f" ({r.unchecked} unchecked)"
        table.add_row(
            str(r.ytmusic_snapshot_id),
            Text(r.title, no_wrap=True, overflow="ellipsis"),
            "?" if r.owned is None else "own" if r.owned else "saved",
            str(r.ytmusic_count),
            "-" if r.music_share is None else f"{r.music_share:.0%}",
            str(r.music),
            str(r.ugc),
            str(r.other),
            "-" if r.youtube_count is None else str(r.youtube_count),
            dead_cell,
        )
    console.print(table)

    # Saved playlists never get a YouTube side, so they don't count as missing coverage.
    own_rows = [r for r in report.rows if r.owned is True]
    no_youtube = bool(own_rows) and all(r.youtube_count is None for r in own_rows)
    if no_youtube:
        hint = ""
        if not cfg.youtube_token_path.exists():
            hint = " Run [cyan]likesurgeon auth youtube[/cyan] and scan again to add it."
        console.print(
            f"[yellow]This scan has no YouTube coverage, so no dead items.[/yellow]{hint}"
        )

    if dead:
        if not report.dead_items:
            # With no YouTube side the line above already explains the absence.
            if not no_youtube:
                console.print("No dead items in this scan.")
            return
        dead_table = Table(title="Dead items")
        dead_table.add_column("Playlist")
        dead_table.add_column("Pos", justify="right")
        dead_table.add_column("Video")
        dead_table.add_column("Reason")
        dead_table.add_column("Title")
        for d in report.dead_items:
            dead_table.add_row(
                escape(d.playlist_title),
                str(d.position),
                escape(d.video_id or "-"),
                escape(d.reason or "-"),
                escape(d.title),
            )
        console.print(dead_table)


@app.command()
def diff(
    old_snapshot_id: Annotated[int, typer.Argument(help="Older snapshot id.")],
    new_snapshot_id: Annotated[int, typer.Argument(help="Newer snapshot id.")],
) -> None:
    """Compare two snapshots and show added/removed tracks."""
    _, factory = _bootstrap()
    try:
        with session_scope(factory) as session:
            result = diff_snapshots(session, old_snapshot_id, new_snapshot_id)
    except ValueError as e:
        _fail(str(e), code=1)

    console.print(
        f"[bold]Common:[/bold] {result.common_count}  "
        f"[bold green]Added:[/bold green] {len(result.added)}  "
        f"[bold red]Removed:[/bold red] {len(result.removed)}"
    )

    if result.added:
        t = Table(title="Added")
        t.add_column("Track ID", justify="right")
        t.add_column("Title")
        t.add_column("Artists")
        t.add_column("Video ID")
        for s in result.added:
            t.add_row(str(s.track_id), s.title, ", ".join(s.artists), s.video_id or "")
        console.print(t)

    if result.removed:
        t = Table(title="Removed")
        t.add_column("Track ID", justify="right")
        t.add_column("Title")
        t.add_column("Artists")
        t.add_column("Video ID")
        for s in result.removed:
            t.add_row(str(s.track_id), s.title, ", ".join(s.artists), s.video_id or "")
        console.print(t)


@app.command()
def export(
    snapshot_id: Annotated[int, typer.Argument(help="Snapshot id to export.")],
    format: Annotated[
        str, typer.Option("--format", "-f", help="Export format. Currently 'json'.")
    ] = "json",
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Write to file instead of stdout."),
    ] = None,
) -> None:
    """Export a snapshot's tracks."""
    fmt = format.lower()
    if fmt != "json":
        _fail(f"Unsupported format: {format!r}. Currently only 'json' is supported.", code=2)

    _, factory = _bootstrap()
    try:
        with session_scope(factory) as session:
            payload = export_snapshot_json(session, snapshot_id)
    except ValueError as e:
        _fail(str(e), code=1)

    if output is not None:
        output.write_text(payload, encoding="utf-8")
        console.print(f"[green]✓[/green] Wrote [cyan]{output}[/cyan]")
    else:
        # Use the bare print so machine consumers can pipe stdout cleanly.
        print(payload)


@app.command()
def doctor() -> None:
    """Multi-source health summary using stored data."""
    _, factory = _bootstrap()
    with session_scope(factory) as session:
        report = health_summary(session)

    def _render_source(label: str, sh) -> None:
        if sh.latest_count is None:
            console.print(
                f"[yellow]{label}:[/yellow] no snapshots yet (run the matching scan command first)."
            )
            return
        line = f"[bold]{label}:[/bold] {sh.latest_count} items ({sh.snapshot_count} snapshots)"
        if sh.last_diff is not None:
            line += (
                f"  · vs prev: +{len(sh.last_diff.added)} / "
                f"-{len(sh.last_diff.removed)} / common {sh.last_diff.common_count}"
            )
        console.print(line)

    console.print("[bold]like-surgeon doctor[/bold]")
    _render_source("YouTube Music liked songs", report.ytmusic)
    _render_source("YouTube liked videos", report.youtube)

    if report.latest_diagnosis is None:
        console.print("[dim]No diagnosis yet — run [cyan]likesurgeon compare-likes[/cyan].[/dim]")
    else:
        d = report.latest_diagnosis
        console.print(
            f"[bold]Latest diagnosis #{d.diagnosis_id}:[/bold] "
            + " · ".join(f"{n} {issue_type}" for issue_type, n in d.counts.items())
        )

    if report.lm_backed_percent is None:
        console.print("[dim]LM backed: N/A (no diagnosed YT Music liked songs).[/dim]")
    else:
        score = report.lm_backed_percent
        color = "green" if score >= 80 else "yellow" if score >= 50 else "red"
        console.print(
            f"[bold]LM backed:[/bold] [{color}]{score:.1f}%[/{color}] of YT Music liked songs "
            "traced to the YouTube like behind them"
        )


@app.command("compare-likes")
def compare_likes_cmd() -> None:
    """Align the latest YouTube liked-videos and YT Music liked-songs snapshots."""
    cfg, factory = _bootstrap()
    if cfg.fuzzy_threshold is not None:
        console.print(
            "[yellow]⚠[/yellow] config.json [cyan]fuzzy_threshold[/cyan] is deprecated and "
            "ignored: compare-likes aligns the two lists by order, not by title matching."
        )
    try:
        with session_scope(factory) as session:
            outcome = compare_and_persist(session, cfg)
    except MissingSnapshotsError as e:
        _fail(str(e), code=2)

    for warning in outcome.warnings:
        console.print(warning)
    console.print(f"[green]✓[/green] Diagnosis [bold]#{outcome.diagnosis_id}[/bold] saved.")
    table = Table(title="compare-likes summary")
    table.add_column("Bucket")
    table.add_column("Count", justify="right")
    table.add_row("YT Music liked songs (LM)", str(outcome.lm_count))
    table.add_row("YouTube liked videos (LL)", str(outcome.ll_count))
    table.add_row("LM entries backed by their own video", str(outcome.anchor_count))
    eligible = outcome.findings.eligible
    for issue_type, total in outcome.findings.total.items():
        if issue_type in eligible:
            table.add_row(
                f"{issue_type} (write-eligible / total)", f"{eligible[issue_type]} / {total}"
            )
        else:
            table.add_row(issue_type, str(total))
    console.print(table)
    console.print("Run [cyan]likesurgeon issues[/cyan] for the full per-item breakdown.")


def _finding_rows(session, items) -> list[dict[str, Any]]:
    """Findings as JSON-ready dicts, with each track's video id next to its id."""
    # Bulk-fetch the Tracks referenced by the items so we can surface video_id
    # alongside the internal track_id PKs.
    track_ids: set[int] = {
        tid for it in items for tid in (it.source_track_id, it.related_track_id) if tid is not None
    }
    video_id_by_track = _video_ids_for_tracks(session, track_ids)

    def _vid(track_id: int | None) -> str | None:
        if track_id is None:
            return None
        return video_id_by_track.get(track_id)

    return [
        {
            "id": it.id,
            "issue_type": it.issue_type,
            "confidence": it.confidence,
            "reason": it.reason,
            "source_track_id": it.source_track_id,
            "source_video_id": _vid(it.source_track_id),
            "related_track_id": it.related_track_id,
            "related_video_id": _vid(it.related_track_id),
            "status": it.status,
        }
        for it in items
    ]


def _findings_table(title: str, rows: list[dict[str, Any]]) -> Table:
    table = Table(title=title)
    table.add_column("ID", justify="right")
    table.add_column("Type")
    table.add_column("Conf", justify="right")
    table.add_column("Source VID")
    table.add_column("Related VID")
    table.add_column("Status")
    table.add_column("Reason")
    for row in rows:
        table.add_row(
            str(row["id"]),
            row["issue_type"],
            f"{row['confidence']:.2f}",
            row["source_video_id"] or "",
            row["related_video_id"] or "",
            row["status"],
            escape(row["reason"]),  # holds titles and albums: user data, not markup
        )
    return table


# Diagnosis kind -> (report name, the command that writes it). ``None`` is compare-likes.
_REPORTS: dict[str | None, tuple[str, str]] = {
    None: ("Diagnosis", "compare-likes"),
    DIAGNOSIS_KIND_CANONICALIZE: ("Canonicalize report", "canonicalize"),
    DIAGNOSIS_KIND_PLAYLISTS: ("Playlist repoint report", "repoint-playlists"),
    DIAGNOSIS_KIND_PLAYLIST_CANONICALIZE: (
        "Playlist canonicalize report",
        "canonicalize-playlists",
    ),
}
# Issue types that live in a report other than the compare-likes diagnosis.
_KIND_BY_ISSUE_TYPE: dict[str, str] = {
    **dict.fromkeys(CANONICAL_ISSUE_TYPES, DIAGNOSIS_KIND_CANONICALIZE),
    **dict.fromkeys(PLAYLIST_ISSUE_TYPES, DIAGNOSIS_KIND_PLAYLISTS),
    **dict.fromkeys(PLAYLIST_CANONICAL_ISSUE_TYPES, DIAGNOSIS_KIND_PLAYLIST_CANONICALIZE),
}


@app.command()
def issues(
    type: Annotated[
        str | None,
        typer.Option(
            "--type",
            help=(
                "Filter findings by issue type. One of: "
                f"{' | '.join(ALIGNMENT_ISSUE_TYPES)}; from the latest canonicalize "
                f"report, {' | '.join(CANONICAL_ISSUE_TYPES)}; from the latest "
                f"repoint-playlists report, {' | '.join(PLAYLIST_ISSUE_TYPES)}; or, from "
                "the latest canonicalize-playlists report, "
                f"{' | '.join(PLAYLIST_CANONICAL_ISSUE_TYPES)}."
            ),
        ),
    ] = None,
    min_confidence: Annotated[
        float,
        typer.Option(
            "--min-confidence",
            help="Hide items with confidence below this (0.0–1.0).",
        ),
    ] = 0.0,
    format: Annotated[
        str,
        typer.Option("--format", "-f", help="Output format: 'table' (default) or 'json'."),
    ] = "table",
) -> None:
    """List issues from the latest diagnosis (or canonicalize, repoint-playlists or
    canonicalize-playlists report, for their types)."""
    import json as jsonlib

    fmt = format.lower()
    if fmt not in {"table", "json"}:
        _fail(f"Unsupported format: {format!r}. Use 'table' or 'json'.", code=2)
    known = (
        ALIGNMENT_ISSUE_TYPES
        + CANONICAL_ISSUE_TYPES
        + PLAYLIST_ISSUE_TYPES
        + PLAYLIST_CANONICAL_ISSUE_TYPES
    )
    if type is not None and type not in known:
        _fail(f"Unknown issue type: {type!r}. One of: {', '.join(known)}.", code=2)
    kind = _KIND_BY_ISSUE_TYPE.get(type) if type is not None else None
    report, command = _REPORTS[kind]

    _, factory = _bootstrap()
    with session_scope(factory) as session:
        diag = latest_diagnosis(session, kind=kind)
        if diag is None:
            console.print(
                f"[yellow]No {report.lower()} yet.[/yellow] "
                f"Run [cyan]likesurgeon {command}[/cyan] first."
            )
            return
        items = diagnosis_items(session, diag.id)

        if type is not None:
            items = [it for it in items if it.issue_type == type]
        items = [it for it in items if it.confidence >= min_confidence]
        rows = _finding_rows(session, items)

    if fmt == "json":
        payload = {"diagnosis_id": diag.id, "items": rows}
        print(jsonlib.dumps(payload, indent=2, ensure_ascii=False))
        return

    if not rows:
        console.print("[dim]No issues match the filter.[/dim]")
        return
    console.print(_findings_table(f"{report} #{diag.id} — issues ({len(rows)})", rows))


_ARTIST_WARNINGS_SHOWN = 10


def _artist_progress(done: int, total: int) -> None:
    """Artist-page read progress on stderr."""
    # Overwrite in place on a terminal; a log or pipe gets only the last line.
    if err_console.is_terminal:
        end = "\r" if done < total else "\n"
    elif done == total:
        end = "\n"
    else:
        return
    err_console.print(f"Reading artist pages: {done}/{total}", end=end, highlight=False)


def _warn_unreadable_artists(
    out: Console,
    artist_errors: Mapping[str, str],
    songs: Sequence[dict[str, Any]],
    *,
    full_list: str | None,
    rerun: str,
) -> None:
    """One line per unreadable artist (named from ``songs``), capped; past the
    cap, a count and, if there is one, where ``full_list`` lists them all."""
    from .canonicalize import artist_name

    # Capped: when YT Music drops the songs shelf for most artists, one line
    # each would bury the report.
    for artist_id, message in list(artist_errors.items())[:_ARTIST_WARNINGS_SHOWN]:
        out.print(
            f"[yellow]⚠[/yellow] artist {escape(artist_name(artist_id, *songs))} "
            f"({artist_id}) couldn't be read ({escape(message)}); its songs get no finding."
        )
    if len(artist_errors) > _ARTIST_WARNINGS_SHOWN:
        where = f"; {full_list} lists them all" if full_list else ""
        out.print(
            f"[yellow]⚠[/yellow] … and {len(artist_errors) - _ARTIST_WARNINGS_SHOWN} more "
            f"unreadable artist(s){where}."
        )
    if any(m.startswith(f"{MissingSongsShelfError.__name__}:") for m in artist_errors.values()):
        out.print(f"YT Music sometimes omits artist songs lists; re-run {rerun} later.")


@app.command("canonicalize")
def canonicalize_cmd(
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Print the report as one JSON document on stdout (progress goes to stderr).",
        ),
    ] = False,
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help=(
                "Instead of a new report, move each open write-eligible canonical_version "
                "of the latest report to its listed version on YouTube, oldest first."
            ),
        ),
    ] = False,
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=0, help="With --apply: act on at most the N oldest findings."),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="With --apply: skip the interactive confirmation prompt."),
    ] = False,
    include_flagged: Annotated[
        bool,
        typer.Option(
            "--include-flagged",
            help=(
                "With --apply: also act on canonical_version findings that are report-only "
                "only because A's album has a version keyword (Live, Remix, ...). Off by "
                "default — the album may hold a different recording; keep individual findings "
                "out with `likesurgeon skip`."
            ),
        ),
    ] = False,
) -> None:
    """Find liked songs whose artists' song lists hold another version of the same track.

    Reads YT Music Liked songs and each liked song's artist pages, and saves one
    finding per liked track that none of its artists' song lists has: a
    canonical_version when exactly one same-title, same-length track there
    does, a report-only canonical_ambiguous when two or more do. Nothing is
    written to YouTube, except by --apply.
    """
    import json as jsonlib
    from dataclasses import asdict

    from .canonicalize import artist_ids, find_candidates, persist_report

    if apply and json_output:
        _fail("--json can't be combined with --apply.", code=2)
    if not apply and (limit is not None or yes or include_flagged):
        _fail("--limit, --yes and --include-flagged only apply with --apply.", code=2)
    if apply:
        _canonicalize_apply(limit=limit, yes=yes, include_flagged=include_flagged)
        return

    cfg, factory = _bootstrap()
    out = err_console if json_output else console
    client = _ytmusic_client(cfg)
    try:
        liked = client.fetch_liked_songs()
    except (AuthFileMissingError, UnexpectedResponseError) as e:
        _fail(escape(str(e)), code=2)
    # Committed before any artist page is read, so the snapshot's time is when
    # Liked songs was observed: a write during the slow artist reads still
    # counts as newer than this scan (spec §4.3).
    with session_scope(factory) as session:
        snapshot_id = create_snapshot(session, "ytmusic_liked_songs", liked).id
    out.print(
        f"[green]✓[/green] Liked songs snapshot [bold]#{snapshot_id}[/bold] stored "
        f"({len(liked)} tracks)."
    )

    ids = artist_ids(liked)
    try:
        artists, artist_errors = client.fetch_artist_songs(ids, on_progress=_artist_progress)
    except AuthFileMissingError as e:
        _fail(escape(str(e)), code=2)
    candidates, summary = find_candidates(liked, artists)
    with session_scope(factory) as session:
        diag, carried = persist_report(session, snapshot_id, candidates)
        diag_id = diag.id
        rows = _finding_rows(session, diagnosis_items(session, diag.id))

    # --json keeps every error.
    _warn_unreadable_artists(
        out,
        artist_errors,
        liked,
        full_list="the JSON report" if json_output else "`canonicalize --json`",
        rerun="canonicalize",
    )
    if carried:
        out.print(f"Kept {carried} finding(s) 'skipped' from the previous report")
    if json_output:
        payload = {
            "diagnosis_id": diag_id,
            "summary": asdict(summary),
            "artist_errors": artist_errors,
            "items": rows,
        }
        print(jsonlib.dumps(payload, indent=2, ensure_ascii=False))
        return

    console.print(f"[green]✓[/green] Canonicalize report [bold]#{diag_id}[/bold] saved.")
    # What `--apply` would act on: carried-over skips don't count.
    eligible = sum(
        r["issue_type"] == ISSUE_CANONICAL_VERSION
        and r["confidence"] == 1.0
        and r["status"] == "open"
        for r in rows
    )
    # The first row counts every liked video; the rest only liked audio tracks
    # (ATV) with an artist id and a length, so they don't add up to it.
    table = Table(title="canonicalize summary")
    table.add_column("Bucket")
    table.add_column("Count", justify="right")
    table.add_row("Liked songs (distinct videos)", str(summary.songs))
    table.add_row("Artist pages read / total", f"{len(ids) - len(artist_errors)} / {len(ids)}")
    table.add_row("Audio tracks already listed by their artist", str(summary.listed))
    table.add_row("Audio tracks with an unreadable artist (no finding)", str(summary.unreadable))
    table.add_row(
        f"{ISSUE_CANONICAL_VERSION} (open write-eligible / total)",
        f"{eligible} / {summary.candidates}",
    )
    table.add_row(ISSUE_CANONICAL_AMBIGUOUS, str(summary.ambiguous))
    console.print(table)
    if not rows:
        console.print("[dim]No findings.[/dim]")
        return
    console.print(_findings_table(f"Canonicalize report #{diag_id} — findings ({len(rows)})", rows))
    console.print(
        "Review them, keep any out with [cyan]likesurgeon skip <id>[/cyan], then run "
        "[cyan]likesurgeon canonicalize --apply[/cyan]."
    )


def _canonicalize_apply(*, limit: int | None, yes: bool, include_flagged: bool) -> None:
    """``canonicalize --apply``: act on the latest report, behind the same gates
    as ``sync`` (spec §6). It doesn't refuse after earlier writes: each finding
    is about one song, and every action re-checks live state first."""
    from . import canonicalize

    cfg, factory = _bootstrap()
    with session_scope(factory) as session:
        diag = latest_diagnosis(session, kind=DIAGNOSIS_KIND_CANONICALIZE)
        if diag is None:
            console.print(
                "[yellow]No canonicalize report yet.[/yellow] "
                "Run [cyan]likesurgeon canonicalize[/cyan] first."
            )
            raise typer.Exit(1)
        items = diagnosis_items(session, diag.id)
        # The forecast (repoint or merge) and the order come from the Liked
        # songs read the report was built on.
        lm = get_snapshot_items(session, diag.ytmusic_snapshot_id)
        flagged = canonicalize.flagged_keywords(session, items, lm) if include_flagged else {}
        bad = canonicalize.performer_mismatches(session, items, lm)
        actions = canonicalize.plan(
            [it for it in items if it.id not in bad],
            resolve_video_ids(session, items),
            lm_position={it.track_id: it.position for it in lm},
            liked_video_ids={it.video_id for it in lm if it.video_id},
            flagged=flagged,
        )
        if limit is not None and limit < len(actions):
            console.print(
                f"[yellow]--limit {limit}: applying the {limit} oldest of "
                f"{len(actions)} actions.[/yellow]"
            )
            actions = actions[:limit]
        if actions:
            source_track = {it.id: it.source_track_id for it in items}
            title = {it.track_id: it.track.title for it in lm}
            # A full-confidence finding's album has no keyword (it would be
            # report-only), so only actions --include-flagged added get one.
            keyword = {a.item_id: flagged.get(source_track[a.item_id]) for a in actions}
            show_flagged = any(keyword.values())
            table = Table(title=f"Canonicalize report #{diag.id} — plan, oldest first")
            for column in ("ID", "Action", "A", "B", "Title"):
                table.add_column(column, justify="right" if column == "ID" else "left")
            if show_flagged:
                table.add_column("Flagged")
            for a in actions:
                row = [
                    str(a.item_id),
                    a.kind,
                    a.a_video_id,
                    a.b_video_id,
                    escape(title.get(source_track[a.item_id], "")),
                ]
                if show_flagged:
                    kw = keyword[a.item_id]
                    row.append(f"'{kw}' in album" if kw else "")
                table.add_row(*row)
            console.print(table)
        console.print(canonicalize.summarize(actions))
        _warn_stranded(session)
        if not actions:
            console.print("Nothing to apply.")
            return

        # Function-local so tests can swap the class on the youtube_client module.
        from .youtube_client import YouTubeClient

        yt = YouTubeClient(
            client_secrets_path=cfg.youtube_oauth_client_path,
            token_path=cfg.youtube_token_path,
        )
        if not yt.has_write_scope():
            console.print(
                "[yellow]YouTube write scope not granted.[/yellow] "
                "Run [cyan]likesurgeon auth youtube[/cyan] to re-grant it."
            )
            raise typer.Exit(1)

        ytm = _ytmusic_client(cfg)
        # Every action is checked against Liked songs read before and after it;
        # browser cookies go stale fast, so fail here (after the one automatic
        # refresh) rather than mid-run.
        try:
            ytm.fetch_liked_songs(limit=1)
        except (AuthFileMissingError, UnexpectedResponseError) as e:
            console.print(f"[yellow]YouTube Music auth check failed:[/yellow] {escape(str(e))}")
            raise typer.Exit(1) from e
        _warn_if_youtube_likes_hidden(ytm, _HIDDEN_LIKES_WRITE_NOTE)

        if not yes and not typer.confirm("Proceed?", default=False):
            raise typer.Abort()

        result = execute(session, actions, [], ytm=ytm, yt=yt)

    console.print(
        f"[bold]Canonicalize result:[/bold] "
        f"applied=[green]{result.applied}[/green] "
        f"failed=[red]{result.failed}[/red] "
        f"skipped=[yellow]{result.skipped}[/yellow] "
        f"restored=[yellow]{result.restored}[/yellow]"
    )
    if result.restored:
        console.print(
            f"[yellow]{result.restored} action(s) were undone:[/yellow] the unlike didn't "
            "take or YT Music liked songs didn't change as expected, so the YouTube like was "
            "restored and the finding marked 'skipped'. See "
            f"[cyan]likesurgeon issues --type {ISSUE_CANONICAL_VERSION}[/cyan]. "
            + _RESTORED_MAY_BE_HIDDEN
        )
    if result.quota_exhausted:
        console.print(
            f"[red]YouTube daily quota exhausted — stopped early; {result.unattempted} "
            "action(s) not attempted.[/red] After it resets (midnight Pacific), run "
            "[cyan]canonicalize --apply[/cyan] again."
        )
    if result.aborted:
        console.print(
            f"[red]Stopped early: {escape(result.aborted)}; {result.unattempted} action(s) "
            "not attempted.[/red]"
        )
    _print_left_behind(result)
    console.print(
        "Before the next [cyan]sync[/cyan], re-scan both sources ([cyan]scan youtube-likes[/cyan] "
        "and [cyan]scan ytmusic[/cyan]) and re-run [cyan]compare-likes[/cyan]: sync refuses a "
        "diagnosis older than these writes."
    )
    if result.failed or result.aborted:
        raise typer.Exit(1)


def _warn_stranded(session) -> None:
    """Name the videos an earlier `sync` or `canonicalize --apply` may have left liked nowhere."""
    if stranded := sorted(stranded_unliked_video_ids(session)):
        console.print(
            f"[bold red]{len(stranded)} video(s) an earlier run unliked on YouTube "
            "without confirming the result:[/bold red] "
            f"{', '.join(stranded)}. For each, check whether the song is still in your "
            "YT Music Liked songs; if it isn't, re-like that original YouTube video "
            f"{_RELIKE_BY_HAND}."
        )


def _print_left_behind(result) -> None:
    """The videos a write run couldn't put back: unliked (A) or liked (B)."""
    if result.left_unliked:
        console.print(
            "[bold red]These videos were unliked on YouTube and re-liking them failed, so "
            "they may be liked nowhere right now:[/bold red] "
            + ", ".join(result.left_unliked)
            + f"\nRe-like them on YouTube {_RELIKE_BY_HAND}."
        )
    if result.left_liked:
        console.print(
            "[bold red]A re-point liked these videos on YouTube, and undoing that like failed "
            "or couldn't be confirmed, so they may still be liked:[/bold red] "
            + ", ".join(result.left_liked)
            + "\nNo song is lost, but unlike them on YouTube by hand if you don't want them."
        )


@app.command("repoint-playlists")
def repoint_playlists_cmd(
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help=(
                "Instead of a new report, replace each open write-eligible playlist_relinked "
                "item of the latest report with the video YT Music shows in its place."
            ),
        ),
    ] = False,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            min=0,
            help="With --apply: act on at most the first N findings (smallest playlists first).",
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="With --apply: skip the interactive confirmation prompt."),
    ] = False,
) -> None:
    """Find dead playlist items that YT Music shows as another video.

    Reads the latest playlist scan and saves one playlist_relinked finding per
    dead item on a playlist's YouTube side that YT Music shows as another
    video in its place. videos.list metadata for both videos decides which are
    write-eligible. Nothing is written to YouTube, except by --apply, which
    replaces each open write-eligible finding's dead item with the video YT
    Music shows in its place, smallest playlists first.
    """
    from .playlist_repoint import find_pairs, persist_report
    from .playlists import load_scan

    if not apply and (limit is not None or yes):
        _fail("--limit and --yes only apply with --apply.", code=2)
    if apply:
        _playlist_apply(_repoint_command(), limit=limit, yes=yes)
        return

    cfg, factory = _bootstrap()
    warnings: list[str] = []
    with session_scope(factory) as session:
        scan = load_scan(session)
        if scan is None:
            _fail("No playlist scan yet. Run `likesurgeon scan playlists` first.")
        found = find_pairs(scan)
        # A dead row can lack a video id; it then has no metadata to fetch.
        vids = sorted({v for p in found.pairs for v in (p.a.video_id, p.b.video_id) if v})
        metadata = (
            fetch_pair_metadata(cfg, vids, warnings, report_only=f"{ISSUE_PLAYLIST_RELINKED} pairs")
            if vids
            else {}
        )
        diag, carried = persist_report(session, scan.scan.id, found.pairs, metadata)
        diag_id = diag.id
        rows = _finding_rows(session, diagnosis_items(session, diag.id))
        # Scans made before saved playlists lost their YouTube side may still hold one.
        own = [p for p in scan.playlists if p.ytmusic.playlist_owned is True]
        with_youtube = sum(p.youtube_items is not None for p in own)
        dead = sum(it.is_available is False for p in own for it in p.youtube_items or ())
        own_count = len(own)

    for warning in warnings:
        console.print(warning)
    if carried:
        console.print(f"Kept {carried} finding(s) 'skipped' from the previous report")
    console.print(f"[green]✓[/green] Playlist repoint report [bold]#{diag_id}[/bold] saved.")
    # What `--apply` would act on: carried-over skips don't count.
    eligible = sum(r["confidence"] == 1.0 and r["status"] == "open" for r in rows)
    table = Table(title="repoint-playlists summary")
    table.add_column("Bucket")
    table.add_column("Count", justify="right")
    table.add_row("Own playlists with a YouTube side / own", f"{with_youtube} / {own_count}")
    table.add_row("Dead items on the YouTube side", str(dead))
    table.add_row(
        f"{ISSUE_PLAYLIST_RELINKED} (open write-eligible / total)", f"{eligible} / {len(rows)}"
    )
    table.add_row("Dead items YT Music shows as themselves", str(found.dead_shown_as_itself))
    table.add_row("Dead items YT Music doesn't place (no finding)", str(found.dead_unplaced))
    console.print(table)
    if not rows:
        console.print("[dim]No findings.[/dim]")
        return
    console.print(
        _findings_table(f"Playlist repoint report #{diag_id} — findings ({len(rows)})", rows)
    )
    console.print(
        "Review them, keep any out with [cyan]likesurgeon skip <id>[/cyan], then run "
        "[cyan]likesurgeon repoint-playlists --apply[/cyan]."
    )


@app.command("canonicalize-playlists")
def canonicalize_playlists_cmd(
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help=(
                "Instead of a new report, move each open write-eligible "
                "playlist_canonical_version item of the latest report to the release its "
                "artist page lists (or remove it when the playlist already holds that release)."
            ),
        ),
    ] = False,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            min=0,
            help="With --apply: act on at most the first N findings (smallest playlists first).",
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="With --apply: skip the interactive confirmation prompt."),
    ] = False,
    include_flagged: Annotated[
        bool,
        typer.Option(
            "--include-flagged",
            help=(
                "With --apply: also act on playlist_canonical_version findings that are "
                "report-only only because A's album has a version keyword (Live, Remix, ...). "
                "Off by default — the album may hold a different recording; keep individual "
                "findings out with `likesurgeon skip`."
            ),
        ),
    ] = False,
) -> None:
    """Find playlist songs whose artist page lists another release of them.

    Reads the latest playlist scan and, once each, the artist pages of the
    audio tracks in your own playlists that have a YouTube side, and saves a
    playlist_canonical_version finding for each playable song YT Music shows
    as itself that none of its artists' song lists has while exactly one
    same-title, same-length track there does. Nothing is written to YouTube,
    except by --apply, which replaces each open write-eligible finding's item
    with that release, or removes it when the playlist already holds the
    release, smallest playlists first.
    """
    from .playlist_canonicalize import (
        artist_ids,
        eligible_playlists,
        find,
        persist_report,
        raw_tracks,
    )
    from .playlists import load_scan

    if not apply and (limit is not None or yes or include_flagged):
        _fail("--limit, --yes and --include-flagged only apply with --apply.", code=2)
    if apply:
        _playlist_apply(_canonical_command(include_flagged), limit=limit, yes=yes)
        return

    cfg, factory = _bootstrap()
    with session_scope(factory) as session:
        scan = load_scan(session)
        if scan is None:
            _fail("No playlist scan yet. Run `likesurgeon scan playlists` first.")
        client = _ytmusic_client(cfg)
        # Stale browser cookies are refreshed here, once, before the artist reads.
        try:
            client.fetch_liked_songs(limit=1)
        except (AuthFileMissingError, UnexpectedResponseError) as e:
            _fail(escape(str(e)), code=2)
        ids = artist_ids(scan)
        try:
            artists, artist_errors = client.fetch_artist_songs(ids, on_progress=_artist_progress)
        except AuthFileMissingError as e:
            _fail(escape(str(e)), code=2)
        found = find(scan, artists)
        diag, carried = persist_report(session, scan.scan.id, found.pairs)
        diag_id = diag.id
        rows = _finding_rows(session, diagnosis_items(session, diag.id))
        eligible = eligible_playlists(scan)
        songs = [t for p in eligible for t in raw_tracks(p)]
        own_count = sum(p.ytmusic.playlist_owned is True for p in scan.playlists)

    _warn_unreadable_artists(
        console, artist_errors, songs, full_list=None, rerun="canonicalize-playlists"
    )
    if carried:
        console.print(f"Kept {carried} finding(s) 'skipped' from the previous report")
    console.print(f"[green]✓[/green] Playlist canonicalize report [bold]#{diag_id}[/bold] saved.")
    # What `--apply` would act on: carried-over skips don't count.
    write_eligible = sum(r["confidence"] == 1.0 and r["status"] == "open" for r in rows)
    # Counts are per playlist: a song in two playlists counts twice.
    table = Table(title="canonicalize-playlists summary")
    table.add_column("Bucket")
    table.add_column("Count", justify="right")
    table.add_row("Own playlists with a YouTube side / own", f"{len(eligible)} / {own_count}")
    table.add_row("Artist pages read / total", f"{len(ids) - len(artist_errors)} / {len(ids)}")
    table.add_row("Audio tracks already listed by their artist", str(found.listed))
    table.add_row("Audio tracks with an unreadable artist (no finding)", str(found.unreadable))
    table.add_row(
        f"{ISSUE_PLAYLIST_CANONICAL_VERSION} (open write-eligible / total)",
        f"{write_eligible} / {len(rows)}",
    )
    table.add_row(
        "Audio tracks with two or more listed releases (no finding)", str(found.ambiguous)
    )
    table.add_row("Not shown as their own playable item (no finding)", str(found.not_own_item))
    console.print(table)
    if not rows:
        console.print("[dim]No findings.[/dim]")
        return
    console.print(
        _findings_table(f"Playlist canonicalize report #{diag_id} — findings ({len(rows)})", rows)
    )
    console.print(
        "Review them, keep any out with [cyan]likesurgeon skip <id>[/cyan], then run "
        "[cyan]likesurgeon canonicalize-playlists --apply[/cyan]."
    )


@dataclass(frozen=True)
class _PlaylistCommand:
    """What differs between the two playlist commands' ``--apply``."""

    name: str  # "<name> report", "<name> result"
    command: str  # the CLI command, e.g. "repoint-playlists"
    kind: str  # ``Diagnosis.kind`` of its report
    issue_type: str
    plan: Callable[[Session, Diagnosis], tuple[list[PlaylistAction], dict[str, PlaylistState]]]
    summarize: Callable[[Sequence[PlaylistAction], Mapping[str, PlaylistState]], str]
    # Plan-table columns after ID, Playlist and Position, and an action's cells there.
    columns: tuple[str, ...]
    cells: Callable[[Session, PlaylistAction, DiagnosisItem], tuple[str, ...]]


def _repoint_command() -> _PlaylistCommand:
    from . import playlist_repoint
    from .models import SnapshotItem

    def cells(session: Session, a: PlaylistAction, item: DiagnosisItem) -> tuple[str, ...]:
        # The scan-time row YT Music showed in A's place: B itself.
        b_title = session.get_one(SnapshotItem, item.related_item_id).title
        return (a.a_video_id, a.b_video_id, escape(b_title))

    return _PlaylistCommand(
        name="Playlist repoint",
        command="repoint-playlists",
        kind=DIAGNOSIS_KIND_PLAYLISTS,
        issue_type=ISSUE_PLAYLIST_RELINKED,
        plan=playlist_repoint.plan,
        summarize=playlist_repoint.summarize,
        columns=("A", "B", "B's title"),
        cells=cells,
    )


def _canonical_command(include_flagged: bool) -> _PlaylistCommand:
    from . import playlist_canonicalize
    from .canonicalize import version_keyword
    from .models import SnapshotItem, Track

    def cells(session: Session, a: PlaylistAction, item: DiagnosisItem) -> tuple[str, ...]:
        # The related item is A's own rendering here; B is the related Track.
        b_title = session.get_one(Track, item.related_track_id).title
        out = (a.kind, a.a_video_id, a.b_video_id, escape(b_title))
        if include_flagged:
            album = session.get_one(SnapshotItem, item.related_item_id).album
            out += (version_keyword(album or "") or "",)
        return out

    return _PlaylistCommand(
        name="Playlist canonicalize",
        command="canonicalize-playlists",
        kind=DIAGNOSIS_KIND_PLAYLIST_CANONICALIZE,
        issue_type=ISSUE_PLAYLIST_CANONICAL_VERSION,
        plan=lambda session, diag: playlist_canonicalize.plan(
            session, diag, include_flagged=include_flagged
        ),
        summarize=playlist_canonicalize.summarize,
        columns=("Kind", "A", "B", "B's title", *(("Keyword",) if include_flagged else ())),
        cells=cells,
    )


def _playlist_apply(cmd: _PlaylistCommand, *, limit: int | None, yes: bool) -> None:
    """``--apply`` of a playlist command: act on its latest report, behind the
    same gates as ``canonicalize --apply``. Every action re-reads both sides
    of its playlist before writing, so a playlist that changed since the scan
    only gets no writes."""
    from sqlalchemy import select

    from . import playlist_dispatch
    from .models import PlaylistScan

    report = f"{cmd.name} report"
    cfg, factory = _bootstrap()
    with session_scope(factory) as session:
        diag = latest_diagnosis(session, kind=cmd.kind)
        if diag is None:
            console.print(
                f"[yellow]No {report.lower()} yet.[/yellow] "
                f"Run [cyan]likesurgeon {cmd.command}[/cyan] first."
            )
            raise typer.Exit(1)
        latest_scan = session.scalars(
            select(PlaylistScan.id).order_by(PlaylistScan.created_at.desc(), PlaylistScan.id.desc())
        ).first()
        if latest_scan != diag.playlist_scan_id:
            console.print(
                f"[yellow]Playlist scan #{latest_scan} is newer than the scan "
                f"(#{diag.playlist_scan_id}) report #{diag.id} was built on.[/yellow] "
                f"Re-run [cyan]likesurgeon {cmd.command}[/cyan] first."
            )
            raise typer.Exit(1)
        actions, states = cmd.plan(session, diag)
        if limit is not None and limit < len(actions):
            console.print(
                f"[yellow]--limit {limit}: applying the first {limit} of "
                f"{len(actions)} actions.[/yellow]"
            )
            actions = actions[:limit]
        if actions:
            items = {it.id: it for it in diag.items}
            table = Table(title=f"{report} #{diag.id} — plan, smallest playlists first")
            for column in ("ID", "Playlist", "Position", *cmd.columns):
                table.add_column(
                    column, justify="right" if column in ("ID", "Position") else "left"
                )
            for a in actions:
                table.add_row(
                    str(a.item_id),
                    escape(a.playlist_title),
                    str(a.a_index + 1),
                    *cmd.cells(session, a, items[a.item_id]),
                )
            console.print(table)
        console.print(cmd.summarize(actions, states))
        if unsettled := unsettled_playlist_actions(session):
            console.print(
                f"[bold red]{len(unsettled)} playlist action(s) an earlier run left unsettled, "
                "so B may sit next to A or A may be gone:[/bold red] "
                + "; ".join(
                    f"{escape(title)} position {pos}: {a} → {b}" for title, pos, a, b in unsettled
                )
                + ". Check those slots on YouTube; each drops off this list once "
                "[cyan]scan playlists[/cyan] has read its playlist again."
            )
        if not actions:
            console.print("Nothing to apply.")
            return

        if not yes and not typer.confirm("Proceed?", default=False):
            raise typer.Abort()

        # Function-local so tests can swap the class on the youtube_client module.
        from .youtube_client import YouTubeClient

        yt = YouTubeClient(
            client_secrets_path=cfg.youtube_oauth_client_path,
            token_path=cfg.youtube_token_path,
        )
        if not yt.has_write_scope():
            console.print(
                "[yellow]YouTube write scope not granted.[/yellow] "
                "Run [cyan]likesurgeon auth youtube[/cyan] to re-grant it."
            )
            raise typer.Exit(1)

        ytm = _ytmusic_client(cfg)
        # Every write is checked against the playlist's YT Music side; browser
        # cookies go stale fast, so fail here (after the one automatic refresh)
        # rather than mid-run.
        try:
            ytm.fetch_liked_songs(limit=1)
        except (AuthFileMissingError, UnexpectedResponseError) as e:
            console.print(f"[yellow]YouTube Music auth check failed:[/yellow] {escape(str(e))}")
            raise typer.Exit(1) from e
        result = playlist_dispatch.execute(session, actions, states, ytm=ytm, yt=yt)

    console.print(
        f"[bold]{cmd.name} result:[/bold] "
        f"applied=[green]{result.applied}[/green] "
        f"failed=[red]{result.failed}[/red] "
        f"skipped=[yellow]{result.skipped}[/yellow] "
        f"restored=[yellow]{result.restored}[/yellow]"
    )
    if result.skipped:
        console.print(
            f"[yellow]{result.skipped} action(s) were undone:[/yellow] YT Music didn't show "
            "the playlist as expected, so the change was reverted and the finding marked "
            f"'skipped'. See [cyan]likesurgeon issues --type {cmd.issue_type}[/cyan]."
        )
    if result.reordered:
        console.print(
            f"[yellow]{result.reordered} repoint(s) in automatically sorted playlists:[/yellow] "
            "B went where each playlist's sort order puts it (not A's old position): "
            + ", ".join(escape(t) for t in result.sorted_playlists)
        )
    if result.stale_playlists:
        title = {a.playlist_id: a.playlist_title for a in actions}
        console.print(
            "[yellow]These playlists changed since the scan, so they got no writes:[/yellow] "
            + ", ".join(escape(title[pid]) for pid in result.stale_playlists)
            + ". Re-scan with [cyan]likesurgeon scan playlists[/cyan]."
        )
    if result.quota_exhausted:
        console.print(
            f"[red]YouTube daily quota exhausted — stopped early; {result.unattempted} "
            "action(s) not attempted.[/red] After it resets (midnight Pacific), re-scan and "
            "apply again."
        )
    if result.aborted:
        console.print(
            f"[red]Stopped early: {escape(result.aborted)}; {result.unattempted} action(s) "
            "not attempted.[/red]"
        )
    # Each independent of ``aborted``: a delete can go unconfirmed on a read error too.
    if result.left_inserted:
        console.print(
            "[bold red]A repoint inserted B and it may still be in the playlist (next to A, "
            "or where an automatically sorted playlist puts it); remove it by hand:[/bold red] "
            + "; ".join(f"{escape(t)} position {pos}: {b}" for t, pos, b in result.left_inserted)
        )
    if result.left_removed:
        console.print(
            "[bold red]A was deleted and it may not be back (B stays in); "
            "add A back by hand at its position:[/bold red] "
            + "; ".join(f"{escape(t)} position {pos}: {a}" for t, pos, a in result.left_removed)
        )
    if result.delete_unconfirmed:
        console.print(
            "[bold red]A's delete was sent but couldn't be confirmed, so nothing was undone "
            "and B was kept:[/bold red] "
            + "; ".join(
                f"{escape(t)} position {pos}: {a} (kept {b})"
                for t, pos, a, b in result.delete_unconfirmed
            )
            + ". Once the delete has had time to land, check by hand that A's item is gone "
            "from the playlist, and remove it if not."
        )
    console.print(
        f"Before the next [cyan]{cmd.command} --apply[/cyan], run "
        f"[cyan]likesurgeon scan playlists[/cyan] and [cyan]likesurgeon {cmd.command}[/cyan] "
        "again: the report no longer matches the playlists this run changed."
    )
    if result.failed or result.aborted or result.quota_exhausted or result.stale_playlists:
        raise typer.Exit(1)


def _set_findings_status(item_ids: list[int], *, to: str) -> None:
    """Flip findings between 'open' and 'skipped'.

    Ids must belong to the latest alignment diagnosis or the latest report of
    a command in ``_REPORTS``. All-or-nothing: every id is validated first, so
    a typo changes nothing. 'skipped' carries over to later diagnoses
    (``carry_over_skipped``), so this is the durable way to keep ``sync`` or
    an ``--apply`` off a finding.
    """
    from .models import DiagnosisItem

    source = "open" if to == "skipped" else "skipped"
    _, factory = _bootstrap()
    with session_scope(factory) as session:
        latest = {
            command: diag
            for kind, (_, command) in _REPORTS.items()
            if (diag := latest_diagnosis(session, kind=kind)) is not None
        }
        if not latest:
            commands = [f"`likesurgeon {command}`" for _, command in _REPORTS.values()]
            _fail(
                f"No diagnosis yet. Run {', '.join(commands[:-1])} or {commands[-1]} first.",
                code=1,
            )
        latest_ids = {diag.id for diag in latest.values()}
        named = " or ".join(f"#{diag.id} ({label})" for label, diag in latest.items())
        errors: list[str] = []
        targets: list[DiagnosisItem] = []
        for item_id in item_ids:
            it = session.get(DiagnosisItem, item_id)
            if it is None or it.diagnosis_id not in latest_ids:
                errors.append(
                    f"#{item_id} is not a finding of the latest diagnosis {named} "
                    "(ids come from `likesurgeon issues`)"
                )
            elif it.status not in (source, to):
                errors.append(f"#{item_id} is '{it.status}'; only '{source}' findings can change")
            else:
                targets.append(it)
        if errors:
            _fail("nothing changed:\n  " + "\n  ".join(errors), code=2)
        for it in targets:
            it.status = to
    console.print(f"[green]✓[/green] {len(targets)} finding(s) now '{to}'.")


_FINDING_IDS_HELP = (
    "Finding ids from `likesurgeon issues`: the latest compare-likes diagnosis, "
    "canonicalize, repoint-playlists or canonicalize-playlists report."
)


@app.command()
def skip(
    item_ids: Annotated[list[int], typer.Argument(help=_FINDING_IDS_HELP)],
) -> None:
    """Keep `sync`, `canonicalize --apply`, `repoint-playlists --apply` or
    `canonicalize-playlists --apply` off these findings, across future runs too."""
    _set_findings_status(item_ids, to="skipped")


@app.command()
def unskip(
    item_ids: Annotated[list[int], typer.Argument(help=_FINDING_IDS_HELP)],
) -> None:
    """Re-open skipped findings so the next `sync`, `canonicalize --apply`,
    `repoint-playlists --apply` or `canonicalize-playlists --apply` acts on them."""
    _set_findings_status(item_ids, to="open")


@app.command()
def sync(
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run/--no-dry-run",
            help="Print the plan and exit without applying any writes.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes/--no-yes",
            help="Skip the interactive confirmation prompt.",
        ),
    ] = False,
    include_playable: Annotated[
        bool,
        typer.Option(
            "--include-playable/--no-include-playable",
            help=(
                "Also act on findings whose YouTube video is still playable (an official "
                "MV, a fan upload): re-point rendered_as_other and unlike a playable "
                "shadow_duplicate. Off by default — it removes a like you made yourself; "
                "keep single findings out with `likesurgeon skip`."
            ),
        ),
    ] = False,
    relike_unrendered: Annotated[
        bool,
        typer.Option(
            "--relike-unrendered/--no-relike-unrendered",
            help=(
                "Also un-like and re-like each unrendered_music video on YouTube so YT Music "
                "picks it up (103 units each). Off by default: every re-like moves that video "
                "to the top of your Liked videos (and of Liked songs, if it then shows). "
                "Oldest first; a video YT Music still doesn't show afterwards is marked "
                "skipped (`likesurgeon unskip` to retry). Doesn't help while YT Music's "
                f'"{YOUTUBE_LIKES_SETTING}" setting is off.'
            ),
        ),
    ] = False,
    relike_via_ytmusic: Annotated[
        bool,
        typer.Option(
            "--relike-via-ytmusic/--no-relike-via-ytmusic",
            help=(
                "Only un-like and re-like each unrendered_music video, like "
                "--relike-unrendered but in YT Music itself, so it shows even while the "
                f'"{YOUTUBE_LIKES_SETTING}" setting is off (3 units each). Off by default, '
                "and every other finding is left for a run without it, as are skipped ones "
                "(`likesurgeon unskip`)."
            ),
        ),
    ] = False,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            min=0,
            help=(
                "Process at most N actions this run. Useful for ramped first runs; "
                "the next sync needs a re-scan of both sources (and compare-likes) first."
            ),
        ),
    ] = None,
) -> None:
    """Apply the latest diagnosis's write-eligible findings on YouTube (in YT Music
    with --relike-via-ytmusic)."""
    from datetime import UTC, datetime

    relike_kind: RelikeKind | None = "relike" if relike_unrendered else None
    if relike_via_ytmusic:
        if relike_unrendered or include_playable:
            _fail(
                "--relike-via-ytmusic only re-likes unrendered_music findings; run it without "
                "--relike-unrendered and --include-playable."
            )
        relike_kind = "relike_ytmusic"

    cfg, factory = _bootstrap()
    with session_scope(factory) as session:
        diag = latest_diagnosis(session)
        if diag is None:
            console.print(
                "[yellow]No diagnosis yet.[/yellow] "
                "Run [cyan]likesurgeon compare-likes[/cyan] first."
            )
            raise typer.Exit(1)
        items = diagnosis_items(session, diag.id)
        # Whether each A was playable at scan time decides if its shadow is
        # unliked by default; its position orders the relikes.
        ll = (
            get_snapshot_items(session, diag.youtube_snapshot_id)
            if diag.youtube_snapshot_id
            else []
        )
        actions, skips = plan(
            items,
            resolve_video_ids(session, items),
            {it.track_id: it.is_available for it in ll},
            include_playable=include_playable,
            relike_kind=relike_kind,
            ll_index={it.track_id: it.position for it in ll},
        )
        if limit is not None and limit < len(actions):
            console.print(
                f"[yellow]--limit {limit}: applying first {limit} of "
                f"{len(actions)} actions.[/yellow]"
            )
            actions = actions[:limit]
        console.print(summarize(actions, skips))
        if relike_kind == "relike_ytmusic" and (
            left_out := sum(
                it.issue_type == ISSUE_UNRENDERED_MUSIC and it.status == "skipped" for it in items
            )
        ):
            console.print(
                f"[yellow]{left_out} unrendered_music finding(s) marked 'skipped' are left "
                "out.[/yellow] --relike-unrendered marks a video that way when YT Music still "
                "doesn't show it; re-open those with [cyan]likesurgeon unskip <id>[/cyan] (ids: "
                "[cyan]likesurgeon issues --type unrendered_music[/cyan])."
            )
        for warning in diagnosis_staleness(session, diag, now=datetime.now(UTC)):
            console.print(f"[yellow]⚠ Stale diagnosis:[/yellow] {warning}")
        _warn_stranded(session)
        if attempts := sync_attempts_since_older_scan(session, diag):
            console.print(
                f"[bold red]Refusing to sync:[/bold red] {attempts} sync attempt(s) ran after "
                f"the older of the two scans diagnosis #{diag.id} is built from, so it no longer "
                "describes your likes (and a write between the scans misaligns them). Re-scan "
                "both sources ([cyan]scan youtube-likes[/cyan] and [cyan]scan ytmusic[/cyan]), "
                "then re-run [cyan]compare-likes[/cyan]."
            )
            raise typer.Exit(1)

        if dry_run:
            return

        # Function-local so tests can swap the class on the youtube_client module.
        from .youtube_client import YouTubeClient

        yt = YouTubeClient(
            client_secrets_path=cfg.youtube_oauth_client_path,
            token_path=cfg.youtube_token_path,
        )
        if actions and not yt.has_write_scope():
            console.print(
                "[yellow]YouTube write scope not granted.[/yellow] "
                "Run [cyan]likesurgeon auth youtube[/cyan] to re-grant it."
            )
            raise typer.Exit(1)

        ytm = _ytmusic_client(cfg)
        if actions:
            # Every action is checked against YT Music liked songs read before
            # and after it; cookies from a browser go stale fast, so fail here
            # (after the one automatic refresh) rather than mid-run.
            try:
                ytm.fetch_liked_songs(limit=1)
            except (AuthFileMissingError, UnexpectedResponseError) as e:
                console.print(f"[yellow]YouTube Music auth check failed:[/yellow] {escape(str(e))}")
                raise typer.Exit(1) from e
            # Relikes made in YT Music show with the setting off: nothing to warn about.
            if any(a.kind != "relike_ytmusic" for a in actions):
                relikes = any(a.kind == "relike" for a in actions)
                _warn_if_youtube_likes_hidden(
                    ytm, _HIDDEN_LIKES_WRITE_NOTE + (_HIDDEN_LIKES_RELIKE_NOTE if relikes else "")
                )

        if not yes and not typer.confirm("Proceed?", default=False):
            raise typer.Abort()

        result = execute(session, actions, skips, ytm=ytm, yt=yt)

    console.print(
        f"[bold]Sync result:[/bold] "
        f"applied=[green]{result.applied}[/green] "
        f"failed=[red]{result.failed}[/red] "
        f"skipped=[yellow]{result.skipped}[/yellow] "
        f"restored=[yellow]{result.restored}[/yellow]"
    )
    if result.restored:
        b_note = (
            "restored (undoing a B like this run added failed — see below)"
            if result.left_liked
            else "restored (and any B like this run added was removed)"
        )
        console.print(
            f"[yellow]{result.restored} action(s) were undone:[/yellow] the unlike didn't "
            f"take or YT Music liked songs didn't change as expected, so the YouTube like was "
            f"{b_note} and the finding marked "
            "'skipped'. The run stopped there: re-scan both sources and re-run compare-likes "
            "before syncing again. See [cyan]likesurgeon issues[/cyan]. " + _RESTORED_MAY_BE_HIDDEN
        )
    if result.quota_exhausted:
        console.print(
            f"[red]YouTube daily quota exhausted — stopped early; {result.unattempted} "
            "action(s) not attempted.[/red] After it resets (midnight Pacific), re-scan both "
            "sources and re-run compare-likes before syncing again."
        )
    if result.aborted:
        console.print(
            f"[red]Stopped early: {escape(result.aborted)}; {result.unattempted} action(s) "
            "not attempted.[/red]"
        )
    _print_left_behind(result)
    if result.failed or result.aborted:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
