"""Thin wrapper around ``ytmusicapi`` for testability and clear errors.

MVP 0.1 supports the **browser-header** auth flow only. OAuth is deferred —
ytmusicapi >= 1.7 requires user-supplied Google Cloud credentials wrapped in
``OAuthCredentials``, which is more UX surface than this MVP wants to expose.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicServerError

from .fileio import write_private_text

# The YT Music setting that hides likes made outside YT Music, as its English
# settings page names it, and its language-independent id.
YOUTUBE_LIKES_SETTING = "Show your liked music from YouTube"
_YOUTUBE_LIKES_SETTING_ID = "MUSIC_SHOW_YT_LIKES"


class AuthFileMissingError(FileNotFoundError):
    """Raised when no usable auth file exists yet."""


class UnexpectedResponseError(RuntimeError):
    """Raised when a ytmusicapi read fails or returns a payload we can't
    safely interpret (server error, transport error, reshaped response).

    Surfacing this as an error (rather than silently returning ``[]``) keeps
    a 0-track snapshot from masquerading as a successful scan — that would
    make the next diff report every prior song as removed. It is also the
    single read-side failure type the ``sync`` dispatcher catches, so every
    ytmusicapi read failure must arrive wrapped as this (or as
    ``AuthFileMissingError``) to keep the continue-on-error contract.
    """


class StaleAuthError(UnexpectedResponseError):
    """A Liked songs or library playlists read failed the way stale cookies
    fail: a response ytmusicapi couldn't parse (logged-out page), a server
    error such as 401, or (library playlists only) an empty library whose
    account menu can't be read. Transport errors stay plain
    ``UnexpectedResponseError``: new cookies wouldn't fix them, so they never
    trigger a refresh."""


class CookieExtractionError(RuntimeError):
    """Raised when we can't pull usable YouTube cookies from a browser.

    Covers both "browser DB unreadable" (sandboxed, locked, decrypt failure)
    and "DB was readable but the user wasn't actually logged in" (no
    ``__Secure-3PAPISID`` cookie). Recovery is identical: log into
    music.youtube.com in the named browser and retry.
    """


# Browsers `browser_cookie3` 0.20.1 exposes as lowercase top-level functions.
# Listed explicitly so an unsupported value gives a friendly error instead
# of a generic AttributeError on the underlying lookup. Verified via probe;
# includes text-mode browsers (`w3m`, `lynx`) for completeness even though
# they're unlikely to have a usable music.youtube.com session.
SUPPORTED_BROWSERS = (
    "chrome",
    "chromium",
    "firefox",
    "edge",
    "brave",
    "safari",
    "opera",
    "opera_gx",
    "librewolf",
    "vivaldi",
    "arc",
    "w3m",
    "lynx",
)


_YTM_ORIGIN = "https://music.youtube.com"
_YTM_HOST = "music.youtube.com"


def _cookie_valid_for_music_youtube(cookie: Any) -> bool:
    """Whether a cookie's domain attribute would be sent on a request to
    https://music.youtube.com.

    `browser_cookie3` filters by a SQL `LIKE '%youtube.com%'` substring, so
    cookies from `notyoutube.com`, `youtube.com.evil`, or sibling
    subdomains (`accounts.youtube.com`, `studio.youtube.com`) can sneak
    through. Real browsers use full domain-matching: domain D matches host
    H iff `H == D` or `H` endswith `"." + D` (after stripping the leading
    dot from D, which only signals "include subdomains"). Apply that rule
    here so an unrelated `__Secure-3PAPISID` from a typosquatted host
    can't satisfy our validator.
    """
    domain = (getattr(cookie, "domain", "") or "").lstrip(".")
    if not domain:
        return False
    return domain == _YTM_HOST or _YTM_HOST.endswith("." + domain)


def _cookies_to_browser_json(cookies: Iterable[Any]) -> dict[str, str]:
    """Build a ytmusicapi-compatible browser.json header dict from cookies.

    Pure function — no I/O. Each cookie object must expose ``.name`` and
    ``.value`` (the public surface of both ``browser_cookie3``'s Cookie and
    the test stub). Validates that ``__Secure-3PAPISID`` is present, since
    ytmusicapi's ``sapisid_from_cookie`` reads exactly that name to build
    the per-request SAPISIDHASH.

    Also embeds an ``Authorization: SAPISIDHASH …`` header. ytmusicapi's
    ``determine_auth_type`` reads this *at YTMusic init time* to classify
    the file as ``AuthType.BROWSER`` — without it the file is treated as
    OAuth and the constructor errors out for missing ``oauth_credentials``.
    The hash is regenerated dynamically on every real request, so the
    value persisted to disk is only used for type detection.
    """
    from ytmusicapi.helpers import get_authorization

    raw = list(cookies)
    cookie_list = [c for c in raw if _cookie_valid_for_music_youtube(c)]
    if not cookie_list:
        if raw:
            raise CookieExtractionError(
                "Cookies were found in the browser, but none are valid for "
                "music.youtube.com (e.g. only `accounts.youtube.com` or "
                "third-party cookies). Sign into music.youtube.com in that "
                "browser, then retry."
            )
        raise CookieExtractionError(
            "No youtube.com cookies found in the browser. "
            "Make sure you're logged into music.youtube.com in that browser, "
            "then retry."
        )
    by_name = {c.name: c.value for c in cookie_list}
    if "__Secure-3PAPISID" not in by_name:
        raise CookieExtractionError(
            "Missing `__Secure-3PAPISID` cookie — that's what ytmusicapi "
            "hashes for the Authorization header. Are you actually signed in "
            "on that browser? (Sign-out wipes this cookie.)"
        )
    cookie_header = "; ".join(f"{name}={value}" for name, value in by_name.items())
    authorization = get_authorization(f"{by_name['__Secure-3PAPISID']} {_YTM_ORIGIN}")
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:88.0) Gecko/20100101 Firefox/88.0"
        ),
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.5",
        "Content-Type": "application/json",
        "X-Goog-AuthUser": "0",
        "x-origin": _YTM_ORIGIN,
        "Authorization": authorization,
        "Cookie": cookie_header,
    }


def extract_youtube_cookies(browser: str) -> list[Any]:
    """Read youtube.com cookies from the user's named browser DB.

    Wraps ``browser_cookie3.<browser>(domain_name="youtube.com")``. The
    ``domain_name`` filter substring-matches both ``.youtube.com`` and
    ``.music.youtube.com``, which is what ytmusicapi needs.

    Raises ``CookieExtractionError`` for unsupported browser names or any
    failure pulling the cookies. ``browser_cookie3`` calls into
    platform-specific decrypt code (DPAPI on Windows, libsecret/Keychain on
    Linux/macOS) and not all failures consolidate into ``BrowserCookieError``
    — we've seen ``OSError``, ``RuntimeError``, ``sqlite3.OperationalError``
    leak through in the wild. Catch broadly at this system boundary so the
    CLI gets one named exception regardless of which OS path failed.
    """
    if browser not in SUPPORTED_BROWSERS:
        raise CookieExtractionError(
            f"Unsupported browser: {browser!r}. Choose from: " + ", ".join(SUPPORTED_BROWSERS)
        )
    import browser_cookie3

    extractor = getattr(browser_cookie3, browser)
    try:
        jar = extractor(domain_name="youtube.com")
    except Exception as exc:  # noqa: BLE001 — system-boundary catch (see docstring)
        raise CookieExtractionError(
            f"Failed to read {browser} cookies: {type(exc).__name__}: {exc}. "
            f"Make sure {browser} is installed, you're logged into "
            "music.youtube.com, and the browser DB isn't locked by a running "
            "instance (especially on Windows)."
        ) from exc
    return list(jar)


class MissingSongsShelfError(UnexpectedResponseError):
    """A page other than a plain channel came back without its songs shelf.
    YT Music omits the shelf from real artist pages intermittently (ytmusicapi:
    "API sometimes does not return songs"), so this is an unreadable artist,
    not a page that has no songs list."""


@dataclass(frozen=True)
class ArtistSongs:
    """One artist's songs: Top songs ids, and the raw track dicts of the
    "Show all" songs playlist (empty when the shelf has no such link)."""

    top_video_ids: tuple[str, ...]
    songs: tuple[dict[str, Any], ...]


def parse_artist_page(response: dict[str, Any]) -> tuple[list[str], str | None] | None:
    """Read ``(top song ids, Show-all browse id)`` from a raw artist ``browse``
    response, or ``None`` when a plain channel (``musicVisualHeaderRenderer``)
    has no songs shelf.

    Keys on the first ``musicShelfRenderer`` anywhere in the section list
    rather than using ``get_artist``, which raises on plain channels and on
    headerless promo carousels. The Show-all id is ``None`` when the shelf has
    no browse endpoint. Raises ``MissingSongsShelfError`` for any other page
    without the shelf, ``UnexpectedResponseError`` when the tabs path is
    missing.
    """
    try:
        sections = response["contents"]["singleColumnBrowseResultsRenderer"]["tabs"][0][
            "tabRenderer"
        ]["content"]["sectionListRenderer"]["contents"]
    except (KeyError, IndexError, TypeError) as exc:
        raise UnexpectedResponseError(
            f"Unexpected artist page response: no section list found ({type(exc).__name__}: {exc})."
        ) from exc
    for section in sections:
        shelf = section.get("musicShelfRenderer")
        if shelf is None:
            continue
        top_ids = [
            video_id
            for row in shelf.get("contents", [])
            if (
                video_id := row.get("musicResponsiveListItemRenderer", {})
                .get("playlistItemData", {})
                .get("videoId")
            )
        ]
        runs = shelf.get("title", {}).get("runs") or [{}]
        browse_id = runs[0].get("navigationEndpoint", {}).get("browseEndpoint", {}).get("browseId")
        return top_ids, browse_id
    # Allow-list the plain-channel header: an unknown or missing header could
    # be an artist whose list was dropped, and must not read as "no songs".
    if "musicVisualHeaderRenderer" in (response.get("header") or {}):
        return None
    raise MissingSongsShelfError("the artist page came back without its songs list")


def _run_text(field: Any) -> str | None:
    """The text of a ``{"runs": [{"text": ...}, ...]}`` field, or None."""
    runs = field.get("runs") if isinstance(field, dict) else None
    if not isinstance(runs, list):
        return None
    text = "".join(
        r["text"] for r in runs if isinstance(r, dict) and isinstance(r.get("text"), str)
    )
    return text or None


def parse_account_menu(response: Any) -> str:
    """The account identity in a raw ``account/account_menu`` response.

    The channel handle when there is one: it is unique. Without one,
    ``<sha256 of the Google account email>|<display name>``. The email is the
    only stable unique value the menu carries for such accounts (the profile
    photo URL is re-signed between sessions, so 0.13.1's ``name|photo_url``
    stopped matching within hours); it is hashed so config.json never holds
    it. The name stays because brand accounts under one Google login share
    its email; two brand accounts under one login with the same name still
    pass, a known limit (every write's full Liked songs check still applies).
    Raises ``UnexpectedResponseError`` when neither is readable.
    """
    try:
        header = response["actions"][0]["openPopupAction"]["popup"]["multiPageMenuRenderer"][
            "header"
        ]["activeAccountHeaderRenderer"]
        if not isinstance(header, dict):
            raise TypeError(f"header is a {type(header).__name__}")
    except (KeyError, IndexError, TypeError) as exc:
        raise UnexpectedResponseError(
            "couldn't confirm the signed-in YT Music account "
            f"(no account header: {type(exc).__name__}: {exc})"
        ) from exc
    handle = _run_text(header.get("channelHandle"))
    if handle:
        return handle
    name = _run_text(header.get("accountName"))
    email = _run_text(header.get("email"))
    if name and email and "@" in email:
        digest = hashlib.sha256(email.strip().casefold().encode("utf-8")).hexdigest()
        return f"{digest}|{name}"
    raise UnexpectedResponseError(
        "couldn't confirm the signed-in YT Music account (no channel handle, "
        "and no name and account email to use instead)"
    )


def parse_shows_youtube_likes(response: Any) -> bool:
    """``YOUTUBE_LIKES_SETTING`` in a raw ``account/get_setting`` response (True:
    on, the default). Raises ``UnexpectedResponseError`` when it isn't there,
    e.g. signed out."""
    try:
        for category in response["items"]:
            for item in category["settingCategoryCollectionRenderer"]["items"]:
                toggle = item.get("settingBooleanRenderer", {})
                if toggle.get("itemId") == _YOUTUBE_LIKES_SETTING_ID:
                    if isinstance(toggle.get("enabled"), bool):
                        return toggle["enabled"]
                    raise TypeError("the setting has no on/off value")
    except (KeyError, TypeError, AttributeError) as exc:
        raise UnexpectedResponseError(
            f"unexpected YT Music settings response ({type(exc).__name__}: {exc})"
        ) from exc
    raise UnexpectedResponseError(f"YT Music's settings don't list {_YOUTUBE_LIKES_SETTING_ID}")


def _account_identity(client: YTMusic) -> str:
    """See ``YTMusicClient.account_identity``. Reads the menu raw because
    ``get_account_info`` doesn't return the email."""
    try:
        response = client._send_request("account/account_menu", {})
    except Exception as exc:  # noqa: BLE001 — system-boundary catch
        raise UnexpectedResponseError(
            f"couldn't confirm the signed-in YT Music account ({type(exc).__name__}: {exc})"
        ) from exc
    return parse_account_menu(response)


def _read(call: Callable[[], Any], what: str) -> Any:
    """``call()``, one ytmusicapi read, with its failures wrapped as
    ``UnexpectedResponseError`` (``StaleAuthError`` when stale cookies are the
    likely cause). ``what`` names the response in the parse-failure message."""
    try:
        return call()
    except (KeyError, IndexError) as exc:
        # ytmusicapi's response parser (`ytmusicapi.navigation.nav`) re-raises
        # whichever of KeyError / IndexError it caught — string keys vs. list
        # indices in the navigation path. Both surface from the same failure
        # mode (logged-out / shape-changed response), so we catch both rather
        # than try to fingerprint the cause at this boundary. Recovery is
        # identical for either.
        raise StaleAuthError(
            f"ytmusicapi failed to parse the {what} response. "
            "This usually means your ytmusicapi auth file is stale "
            "(browser-header cookies expired, or the YouTube session "
            "was signed out elsewhere), but it could also mean ytmusicapi's "
            "expected response shape has changed upstream. First try "
            "`likesurgeon auth ytmusic` to refresh; if that doesn't fix "
            "it, file an issue and include the original error."
        ) from exc
    except YTMusicServerError as exc:  # e.g. 401 on stale cookies
        raise StaleAuthError(
            f"ytmusicapi request failed ({type(exc).__name__}: {exc}). "
            "If this persists, refresh auth with `likesurgeon auth ytmusic`."
        ) from exc
    except Exception as exc:  # noqa: BLE001 — system-boundary catch
        # Transport errors, malformed JSON bodies, ...
        raise UnexpectedResponseError(
            f"ytmusicapi request failed ({type(exc).__name__}: {exc}). "
            "If this persists, refresh auth with `likesurgeon auth ytmusic`."
        ) from exc


class YTMusicClient:
    """Resolves the browser-header auth file and proxies calls.

    The wrapper exists so that:
      * tests can subclass and override ``_build`` to inject a fake YTMusic.
      * the CLI sees one clear exception when auth isn't set up yet, instead
        of leaking ytmusicapi internals.

    The Liked songs, library playlists and single playlist (``fetch_playlist``,
    behind every ``repoint-playlists --apply`` check) reads refresh stale
    cookies. Per-item reads (artist pages, ``fetch_playlists``) collect errors
    instead, so one page ytmusicapi can't parse doesn't re-extract cookies.
    """

    def __init__(
        self,
        browser_path: Path | None = None,
        refresh_browser: str | None = None,
        refresh_account: str | None = None,
        on_refresh: Callable[[str], None] | None = None,
    ) -> None:
        """``refresh_browser`` / ``refresh_account``: when a Liked songs,
        library playlists or single playlist read fails like stale cookies do (they go stale
        within the hour), re-extract cookies from this browser once, provided
        it is still signed in to this account (``account_identity``). Both are
        needed; ``on_refresh(browser)`` is told before the retry."""
        self._browser_path = browser_path
        self._refresh_browser = refresh_browser
        self._refresh_account = refresh_account
        self._on_refresh = on_refresh

    def _build(self, path: Path | None = None) -> YTMusic:
        """A YTMusic on the auth file, or on ``path`` (a refresh's candidate)."""
        path = path or self._browser_path
        if path is None or not path.exists():
            raise AuthFileMissingError(
                "No YouTube Music auth file found. "
                "Run `likesurgeon auth ytmusic` and follow the printed instructions."
            )
        try:
            return YTMusic(str(path))
        except Exception as exc:  # noqa: BLE001 — system-boundary catch
            # A corrupt/partial browser.json is "no usable auth file" too;
            # the recovery (re-run auth) is the same as the missing case.
            raise AuthFileMissingError(
                f"YouTube Music auth file {path} is unusable "
                f"({type(exc).__name__}: {exc}). Re-run `likesurgeon auth ytmusic`."
            ) from exc

    def fetch_liked_songs(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Fetch up to ``limit`` liked songs (``None``: all). Returns the raw track dicts.

        Raises ``UnexpectedResponseError`` if ytmusicapi returns anything
        other than a ``dict`` containing a list under ``"tracks"``. We'd
        rather surface "ytmusicapi behavior changed, please check" than
        silently store an empty snapshot that wipes the user's diff history.
        An *empty but well-formed* response (``{"tracks": []}``) is fine —
        that genuinely means "no liked songs."

        With ``refresh_browser`` and ``refresh_account``, a ``StaleAuthError``
        re-extracts the cookies into the auth file and the request is retried
        once; if the refresh or the retry fails, that raises
        ``UnexpectedResponseError``.
        """
        result = self._read_refreshing(lambda: self._request_liked_songs(limit))
        if not isinstance(result, dict):
            raise UnexpectedResponseError(
                f"ytmusicapi.get_liked_songs returned a {type(result).__name__}, "
                "expected a dict. The library's response shape may have changed; "
                "see https://github.com/sigma67/ytmusicapi/issues."
            )
        if "tracks" not in result:
            raise UnexpectedResponseError(
                "ytmusicapi.get_liked_songs response missing 'tracks' key. "
                f"Got keys: {sorted(result)}."
            )
        tracks = result["tracks"]
        if not isinstance(tracks, list):
            raise UnexpectedResponseError(
                f"ytmusicapi.get_liked_songs 'tracks' is a "
                f"{type(tracks).__name__}, expected a list."
            )
        return list(tracks)

    def _request_liked_songs(self, limit: int | None) -> Any:
        """One ``get_liked_songs`` call on a fresh client (see ``_read``); the
        payload is returned unchecked."""
        client = self._build()
        # Typed ``int`` upstream, but forwarded as-is to ``get_playlist``,
        # where ``None`` follows every continuation.
        return _read(lambda: client.get_liked_songs(limit=limit), "liked-songs")  # type: ignore[arg-type]

    def fetch_library_playlists(self) -> list[dict[str, Any]]:
        """Every playlist in the library (``get_library_playlists``), raw.

        Refreshes cookies like ``fetch_liked_songs``. Raises
        ``UnexpectedResponseError`` unless the result is a list of dicts each
        with a non-empty string ``playlistId``.
        """
        result = self._read_refreshing(self._request_library_playlists)
        if not isinstance(result, list):
            raise UnexpectedResponseError(
                f"ytmusicapi.get_library_playlists returned a {type(result).__name__}, "
                "expected a list. The library's response shape may have changed; "
                "see https://github.com/sigma67/ytmusicapi/issues."
            )
        for entry in result:
            playlist_id = entry.get("playlistId") if isinstance(entry, dict) else None
            if not isinstance(playlist_id, str) or not playlist_id:
                raise UnexpectedResponseError(
                    "ytmusicapi.get_library_playlists returned an entry without a "
                    f"playlistId: {entry!r}."
                )
        return list(result)

    def _request_library_playlists(self) -> Any:
        """One ``get_library_playlists`` call on a fresh client (see ``_read``);
        the payload is returned unchecked."""
        client = self._build()
        result = _read(lambda: client.get_library_playlists(limit=None), "library-playlists")
        if isinstance(result, list) and not result:
            # ytmusicapi parses a logged-out library page as no playlists
            # (where get_liked_songs would raise); only a signed-in session
            # can read its account menu.
            try:
                _account_identity(client)
            except UnexpectedResponseError as exc:
                raise StaleAuthError(
                    f"ytmusicapi returned no library playlists and {exc}. Your ytmusicapi "
                    "auth file is probably stale; refresh it with `likesurgeon auth ytmusic`."
                ) from exc
        return result

    def fetch_playlist(self, playlist_id: str) -> dict[str, Any]:
        """One playlist with every track (``get_playlist``), raw.

        Refreshes cookies like ``fetch_liked_songs``. Raises
        ``UnexpectedResponseError`` unless the result is a dict with a list
        under ``"tracks"``.
        """
        result = self._read_refreshing(lambda: self._request_playlist(playlist_id))
        if not isinstance(result, dict) or not isinstance(result.get("tracks"), list):
            raise UnexpectedResponseError(
                f"ytmusicapi.get_playlist({playlist_id}) returned no dict with a 'tracks' "
                "list. The library's response shape may have changed; "
                "see https://github.com/sigma67/ytmusicapi/issues."
            )
        return result

    def _request_playlist(self, playlist_id: str) -> Any:
        """One ``get_playlist`` call on a fresh client (see ``_read``); the
        payload is returned unchecked."""
        client = self._build()
        return _read(lambda: client.get_playlist(playlist_id, limit=None), "playlist")  # type: ignore[arg-type]

    def _read_refreshing(self, request: Callable[[], Any]) -> Any:
        """``request()``, refreshed and retried once (``_refresh_and_request``)
        on a ``StaleAuthError`` when a browser, an account and an auth file are
        all set; otherwise its error propagates."""
        try:
            return request()
        except StaleAuthError as exc:
            browser, account = self._refresh_browser, self._refresh_account
            target = self._browser_path
            if browser is None or account is None or target is None:
                raise
            return self._refresh_and_request(browser, account, target, request, exc)

    def shows_youtube_likes(self) -> bool:
        """Whether Liked songs includes likes made outside YT Music, the Data
        API's among them (``YOUTUBE_LIKES_SETTING``). Raises
        ``AuthFileMissingError`` or ``UnexpectedResponseError`` when it can't be
        read. Doesn't refresh cookies: call it after a read that does."""
        client = self._build()
        response = _read(lambda: client._send_request("account/get_setting", {}), "settings")
        return parse_shows_youtube_likes(response)

    def rate_song(self, video_id: str, rating: Literal["like", "none"]) -> None:
        """Like ``video_id`` or clear its rating in YT Music (``videos.rate``'s
        ``like`` / ``none``). The rating is the one YouTube has, but a like made
        here shows in Liked songs whatever ``YOUTUBE_LIKES_SETTING`` is. Liking a
        video that is already liked changes nothing: clear it first.

        For ``sync --relike-via-ytmusic`` only. Refreshes cookies like
        ``fetch_liked_songs``; sending a rating twice is harmless. Raises
        ``AuthFileMissingError`` or ``UnexpectedResponseError`` on failure, and
        such a call may still have landed.
        """
        status: Any = "LIKE" if rating == "like" else "INDIFFERENT"

        def request() -> Any:
            client = self._build()
            return _read(lambda: client.rate_song(video_id, status), "rating")

        self._read_refreshing(request)

    def account_identity(self) -> str:
        """The signed-in account's channel handle, or ``<email sha256>|name``
        when it has none (see ``parse_account_menu``). Raises ``AuthFileMissingError``
        without a usable auth file and ``UnexpectedResponseError`` when the
        account can't be read."""
        return _account_identity(self._build())

    def _refresh_and_request(
        self,
        browser: str,
        account: str,
        target: Path,
        request: Callable[[], Any],
        failure: Exception,
    ) -> Any:
        """Re-extract cookies from ``browser`` into the auth file ``target`` and
        repeat the request once.

        The new cookies are written to a candidate file beside ``target`` and
        moved over it only once they are confirmed to belong to ``account``: a
        browser now signed in to another account would make every later Liked
        songs read (and every sync LM check) describe that account. Any failure
        or interrupt before that leaves ``target`` untouched; a failure raises
        ``UnexpectedResponseError`` with ``failure`` as cause.
        """
        candidate: Path | None = None
        try:
            fd, name = tempfile.mkstemp(
                dir=str(target.parent), prefix=f".{target.stem}.", suffix=".candidate"
            )
            os.close(fd)
            candidate = Path(name)
            write_browser_json_from_browser(browser, candidate)
            identity = _account_identity(self._build(candidate))
            if identity != account:
                raise UnexpectedResponseError(
                    f"{browser} is now signed in to {identity}, not {account}, the account "
                    "`auth ytmusic --from-browser` recorded. If it is the same account (a "
                    "renamed account, one that gained a handle, or an identity recorded by an "
                    "older version), re-run that command"
                )
            os.replace(candidate, target)
        # Extraction boundary: browser_cookie3 and the OS decrypt paths raise
        # anything, and the sync dispatcher only handles the two read-error types.
        except Exception as exc:  # noqa: BLE001
            raise UnexpectedResponseError(
                f"{failure} (Refreshing cookies from {browser} failed, {target} unchanged: {exc})"
            ) from failure
        finally:
            if candidate is not None:
                # Gone after the replace. Otherwise it's only a leftover temp
                # file, and an error removing it mustn't hide the real outcome.
                with contextlib.suppress(OSError):
                    candidate.unlink(missing_ok=True)
        try:
            # A failing callback fails the read rather than being ignored: the
            # dispatcher then restores and stops, which is always safe.
            if self._on_refresh is not None:
                self._on_refresh(browser)
            return request()
        except Exception as retry_exc:  # noqa: BLE001 — incl. AuthFileMissingError on the new file
            raise UnexpectedResponseError(
                f"{retry_exc} (Retried once after refreshing cookies from {browser}.)"
            ) from retry_exc

    def fetch_artist_songs(
        self,
        channel_ids: Iterable[str],
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[dict[str, ArtistSongs | None], dict[str, str]]:
        """Read each artist's songs; returns ``(results, errors)`` by channel id.

        ``results[id]`` is ``None`` for a plain channel without a songs shelf
        (not an error). Any other page missing its shelf is read once more
        after a pause, since the omission is intermittent. After three such
        retries in a row have failed (an outage, where retrying only slows the
        run), there are no more retries until a page returns its shelf. A
        failing artist lands in ``errors`` with its message and the rest
        continue; only a missing auth file stops the run.
        """
        ids = list(channel_ids)
        client = self._build()
        results: dict[str, ArtistSongs | None] = {}
        errors: dict[str, str] = {}
        failed_retries = 0
        for done, channel_id in enumerate(ids, start=1):
            body = {"browseId": channel_id}
            try:
                try:
                    parsed = parse_artist_page(client._send_request("browse", body))
                except MissingSongsShelfError:
                    if failed_retries >= 3:
                        raise
                    time.sleep(1.0)
                    failed_retries += 1
                    parsed = parse_artist_page(client._send_request("browse", body))
                if parsed is None:
                    results[channel_id] = None
                else:
                    failed_retries = 0
                    top_ids, browse_id = parsed
                    songs: list[dict[str, Any]] = []
                    if browse_id is not None:
                        songs = client.get_playlist(browse_id, limit=None)["tracks"]  # type: ignore[arg-type]
                    results[channel_id] = ArtistSongs(tuple(top_ids), tuple(songs))
            except Exception as exc:  # noqa: BLE001 — per-artist boundary: one bad page mustn't abort the run
                errors[channel_id] = f"{type(exc).__name__}: {exc}"
            if on_progress is not None:
                on_progress(done, len(ids))
            if done < len(ids):
                time.sleep(0.2)
        return results, errors

    def fetch_playlists(
        self, playlist_ids: Iterable[str]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        """Read each playlist with all its tracks; returns ``(results, errors)``
        by playlist id. ``results[id]`` is the raw ``get_playlist`` dict, with a
        list under ``tracks``. A failing playlist lands in ``errors`` with its
        message and the rest continue; only a missing auth file stops the run.
        Never refreshes cookies (see the class docstring).
        """
        ids = list(playlist_ids)
        client = self._build()
        results: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}
        for done, playlist_id in enumerate(ids, start=1):
            try:
                playlist = client.get_playlist(playlist_id, limit=None)  # type: ignore[arg-type]
                if not isinstance(playlist, dict) or not isinstance(playlist.get("tracks"), list):
                    raise UnexpectedResponseError(
                        "ytmusicapi.get_playlist returned no list of tracks "
                        f"(got a {type(playlist).__name__})."
                    )
                results[playlist_id] = playlist
            except Exception as exc:  # noqa: BLE001 — per-playlist boundary: one bad playlist mustn't abort the run
                errors[playlist_id] = f"{type(exc).__name__}: {exc}"
            if done < len(ids):
                time.sleep(0.2)
        return results, errors


def write_browser_json_from_browser(browser: str, target: Path) -> None:
    """Read youtube.com cookies from ``browser``, build a ytmusicapi-compatible
    ``browser.json``, and write it to ``target`` via ``write_private_text``
    (atomic, ``0o600`` from creation on POSIX).
    """
    cookies = extract_youtube_cookies(browser)
    headers = _cookies_to_browser_json(cookies)
    write_private_text(target, json.dumps(headers, indent=2))
