#!/usr/bin/env python3
"""Fetch Plex currently-playing sessions, currently-watching / up-next shows,
watched movies/shows, and basic stats for Drew & Cara from Tautulli (and
optionally Plex playlists for dynamic exclusion) for the Home Assistant
Plex Media UI.

Reads configuration from /config/secrets.yaml (never stored in Git):
  - tautulli_url             (optional, defaults to https://tautulli.elcarpenter.com)
  - tautulli_api_key         (required for watch history, up-next & stats)
  - plex_url                 (optional, defaults to https://plex.elcarpenter.com)
  - plex_token               (optional, enables live playlist sync for exclusions)
  - plex_excluded_playlists  (optional comma-separated list, defaults to "Shuffie Favies")
  - plex_excluded_shows      (optional extra comma-separated show titles to exclude)
  - plex_user_drew           (optional username or friendly_name match)
  - plex_user_cara           (optional username or friendly_name match)

Outputs a single JSON document to stdout for Home Assistant's shell_command.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("HA_CONFIG_DIR", "/config"))
SECRETS_PATH = Path(os.environ.get("HA_SECRETS_FILE", str(CONFIG_DIR / "secrets.yaml")))
DEFAULT_TAUTULLI_URL = "https://tautulli.elcarpenter.com"
DEFAULT_PLEX_URL = "https://plex.elcarpenter.com"
DEFAULT_EXCLUDED_PLAYLISTS = ("Shuffie Favies",)
HTTP_TIMEOUT = int(os.environ.get("PLEX_MEDIA_TIMEOUT", "12"))
POSTER_CACHE_DIR = Path(
    os.environ.get("PLEX_POSTER_DIR", str(CONFIG_DIR / "www" / "plex_posters"))
)
POSTER_URL_PREFIX = "/local/plex_posters"
POSTER_TIMEOUT = int(os.environ.get("PLEX_POSTER_TIMEOUT", "5"))
MAX_NEW_POSTERS_PER_RUN = int(os.environ.get("PLEX_MAX_NEW_POSTERS", "25"))
MAX_CACHED_POSTERS = 200

# Fallback list mirroring Kometa's "Shuffie Favies" shuffle playlist so these
# comfort/shuffle shows stay excluded from Currently Watching & Up Next even
# when live Plex playlist fetching is unavailable or plex_token is unset.
DEFAULT_SHUFFIE_FAVIES_SHOWS: tuple[str, ...] = (
    "Brooklyn Nine-Nine",
    "Bob's Burgers",
    "Futurama",
    "American Dad!",
    "The Office (US)",
    "The Office",
    "Parks and Recreation",
    "Ghosts (US)",
    "Ghosts",
    "Superstore",
    "The Last Man on Earth",
    "What We Do in the Shadows",
    "Happy Endings",
    "It's Always Sunny in Philadelphia",
    "Rick and Morty",
    "Family Guy",
    "Schitt's Creek",
    "Plebs",
    "Reno 911!",
)


def parse_simple_secrets(path: Path) -> dict[str, str]:
    """Read top-level key: value pairs from Home Assistant secrets.yaml without external deps."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return result

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        else:
            # Strip inline comment on unquoted value
            val = re.sub(r"\s+#.*$", "", val).strip()
        result[key] = val
    return result


def get_setting(secrets: dict[str, str], env_key: str, secret_key: str, default: str = "") -> str:
    val = os.environ.get(env_key, "").strip()
    if val:
        return val
    return secrets.get(secret_key, default).strip() or default


def normalize_show_title(title: str) -> str:
    """Normalize a show title for resilient comparison across Plex/Tautulli/Kometa."""
    s = str(title or "").strip().lower()
    # Strip trailing parenthetical region/year qualifiers like "(US)" or "(2021)"
    s = re.sub(r"\s*\((?:us|uk|\d{4})\)\s*$", "", s)
    # Remove punctuation & collapse whitespace
    s = re.sub(r"[^a-z0-9\s]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def is_show_excluded(
    show_title: str,
    excluded_titles: set[str],
    excluded_rating_keys: set[str] | None = None,
    grandparent_rating_key: str = "",
) -> bool:
    """Return True if a show belongs to an excluded playlist (e.g. Shuffie Favies)."""
    if excluded_rating_keys and grandparent_rating_key and grandparent_rating_key in excluded_rating_keys:
        return True
    norm = normalize_show_title(show_title)
    if not norm:
        return False
    if norm in excluded_titles:
        return True
    # Also match without leading "the " and handle Kometa's title.ends style
    norm_no_the = norm[4:] if norm.startswith("the ") else norm
    for ex in excluded_titles:
        ex_no_the = ex[4:] if ex.startswith("the ") else ex
        if norm_no_the == ex_no_the:
            return True
        if len(ex_no_the) >= 5 and norm.endswith(f" {ex_no_the}"):
            return True
    return False


def tautulli_call(
    base_url: str,
    tautulli_key: str,
    cmd: str,
    params: dict[str, Any] | None = None,
) -> Any:
    """Call Tautulli API v2 and return response.data."""
    query: dict[str, Any] = {"apikey": tautulli_key, "cmd": cmd}
    if params:
        query.update(params)
    url = f"{base_url.rstrip('/')}/api/v2?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(url, headers={"User-Agent": "HA-Plex-Media-UI/1.0"})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT, context=ctx) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    response = payload.get("response", {})
    if response.get("result") != "success":
        msg = response.get("message") or f"Tautulli command '{cmd}' failed"
        raise RuntimeError(msg)
    return response.get("data")


def plex_get_json(plex_url: str, plex_auth: str, path: str) -> dict[str, Any]:
    """Call a Plex Media Server endpoint and return parsed JSON."""
    headers = {
        "Accept": "application/json",
        "User-Agent": "HA-Plex-Media-UI/1.0",
    }
    if plex_auth:
        headers["X-Plex-Token"] = plex_auth
    url = f"{plex_url.rstrip('/')}{path}"
    req = urllib.request.Request(url, headers=headers)
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT, context=ctx) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def fetch_excluded_playlist_shows(
    plex_url: str,
    plex_auth: str,
    playlist_names: list[str],
) -> tuple[set[str], set[str]]:
    """Query Plex playlists and return (normalized_show_titles, grandparent_rating_keys)
    for any playlist matching playlist_names (e.g. 'Shuffie Favies')."""
    titles: set[str] = set()
    rating_keys: set[str] = set()
    if not plex_url or not playlist_names:
        return titles, rating_keys

    wanted = {normalize_show_title(name) for name in playlist_names if name.strip()}
    if not wanted:
        return titles, rating_keys

    try:
        playlists_data = plex_get_json(plex_url, plex_auth, "/playlists")
        containers = playlists_data.get("MediaContainer", {}).get("Metadata", []) or []
        for pl in containers:
            if not isinstance(pl, dict):
                continue
            pl_title = normalize_show_title(str(pl.get("title") or ""))
            if pl_title not in wanted:
                continue
            pl_key = str(pl.get("ratingKey") or "").strip()
            if not pl_key:
                continue
            items_data = plex_get_json(plex_url, plex_auth, f"/playlists/{pl_key}/items")
            items = items_data.get("MediaContainer", {}).get("Metadata", []) or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                show_name = str(item.get("grandparentTitle") or item.get("title") or "").strip()
                if show_name:
                    titles.add(normalize_show_title(show_name))
                gp_key = str(item.get("grandparentRatingKey") or "").strip()
                if gp_key:
                    rating_keys.add(gp_key)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        # Gracefully fall back to built-in Shuffie Favies list if Plex is unreachable
        pass

    return titles, rating_keys


def match_profile_user(
    users: list[dict[str, Any]],
    hint: str,
    fallback_keywords: tuple[str, ...],
) -> dict[str, Any] | None:
    """Resolve a Tautulli user record by configured hint or fallback keywords."""
    candidates = [hint.lower()] if hint else []
    candidates.extend(k.lower() for k in fallback_keywords)

    # Exact match on username, friendly_name, or user_id first
    for target in candidates:
        for user in users:
            uname = str(user.get("username", "")).lower()
            fname = str(user.get("friendly_name", "")).lower()
            uid = str(user.get("user_id", "")).lower()
            if target in (uname, fname, uid):
                return user

    # Substring match fallback
    for target in candidates:
        for user in users:
            uname = str(user.get("username", "")).lower()
            fname = str(user.get("friendly_name", "")).lower()
            if target and (target in uname or target in fname):
                return user
    return None


def safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def format_watched_date(ts: Any) -> str:
    epoch = safe_int(ts, 0)
    if epoch <= 0:
        return ""
    dt = datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d")


def select_thumb_path(item: dict[str, Any], is_episode: bool, fallback: str = "") -> str:
    """Pick the best vertical poster thumb path from a Tautulli row (show poster for TV, movie poster for film)."""
    keys = (
        ("grandparent_thumb", "parent_thumb", "thumb")
        if is_episode
        else ("thumb", "parent_thumb", "grandparent_thumb")
    )
    for k in keys:
        val = str(item.get(k) or "").strip()
        if val.startswith("/") or val.startswith("http://") or val.startswith("https://"):
            return val
    fb = str(fallback or "").strip()
    if fb.startswith("/") or fb.startswith("http://") or fb.startswith("https://"):
        return fb
    return ""


def _download_image_bytes(url: str, headers: dict[str, str] | None = None) -> bytes | None:
    req_headers = {"User-Agent": "HA-Plex-Media-UI/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=POSTER_TIMEOUT, context=ctx) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if not ctype.startswith("image/"):
                return None
            data = resp.read(2_000_001)
            if len(data) < 200 or len(data) > 2_000_000:
                return None
            return data
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def cache_poster_image(
    thumb_path: str,
    base_url: str,
    tautulli_key: str,
    plex_url: str = "",
    plex_auth: str = "",
    poster_dir: Path | None = None,
    budget: dict[str, int] | None = None,
) -> str:
    """Download and cache Plex/Tautulli cover art locally under /config/www/plex_posters/
    and return its credential-free /local/plex_posters/<hash>.jpg URL."""
    thumb = str(thumb_path or "").strip()
    if not thumb:
        return ""

    target_dir = poster_dir or POSTER_CACHE_DIR
    digest = hashlib.sha256(thumb.encode("utf-8")).hexdigest()[:16]
    fname = f"{digest}.jpg"
    dest = target_dir / fname

    try:
        if dest.is_file() and dest.stat().st_size >= 200:
            return f"{POSTER_URL_PREFIX}/{fname}"
    except OSError:
        pass

    if budget is not None and budget.get("remaining", 0) <= 0:
        return ""

    data: bytes | None = None
    if base_url and tautulli_key:
        query = urllib.parse.urlencode(
            {
                "apikey": tautulli_key,
                "cmd": "pms_image_proxy",
                "img": thumb,
                "width": "300",
                "height": "450",
                "fallback": "poster",
            }
        )
        data = _download_image_bytes(f"{base_url.rstrip('/')}/api/v2?{query}")

    if data is None and plex_url and plex_auth and thumb.startswith("/"):
        query = urllib.parse.urlencode(
            {
                "width": "300",
                "height": "450",
                "minSize": "1",
                "upscale": "1",
                "url": thumb,
            }
        )
        data = _download_image_bytes(
            f"{plex_url.rstrip('/')}/photo/:/transcode?{query}",
            headers={"X-Plex-Token": plex_auth},
        )

    if data is None:
        return ""

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        tmp = target_dir / f".{fname}.tmp"
        tmp.write_bytes(data)
        tmp.replace(dest)
        if budget is not None:
            budget["remaining"] = max(0, budget.get("remaining", 0) - 1)
        return f"{POSTER_URL_PREFIX}/{fname}"
    except OSError:
        return ""


def prune_poster_cache(
    poster_dir: Path,
    keep_urls: set[str],
    max_files: int = MAX_CACHED_POSTERS,
) -> None:
    """Keep local poster cache bounded by removing oldest unreferenced thumbnails."""
    if not poster_dir.is_dir():
        return
    keep_names = {u.rsplit("/", 1)[-1] for u in keep_urls if u}
    try:
        jpgs = sorted(
            (p for p in poster_dir.glob("*.jpg") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    if len(jpgs) <= max_files:
        return
    for old in jpgs[max_files:]:
        if old.name in keep_names:
            continue
        try:
            old.unlink()
        except OSError:
            pass


def normalize_history_item(row: dict[str, Any], profile_key: str, display_name: str) -> dict[str, Any]:
    media_type = str(row.get("media_type", "")).lower()
    is_episode = media_type == "episode"
    parent_idx = safe_int(row.get("parent_media_index"), 0)
    media_idx = safe_int(row.get("media_index"), 0)
    ep_code = f"S{parent_idx:02d}E{media_idx:02d}" if (is_episode and parent_idx and media_idx) else ""

    title = str(row.get("title") or row.get("full_title") or "Untitled").strip()
    show_title = str(row.get("grandparent_title") or "").strip() if is_episode else ""
    duration_sec = safe_int(row.get("play_duration") or row.get("duration"), 0)
    default_lib = "TV - Shows" if is_episode else "Movies"
    library_name = str(row.get("library_name") or row.get("section_name") or default_lib).strip()

    return {
        "id": f"{profile_key}:{row.get('rating_key', '')}:{row.get('date', '')}",
        "rating_key": str(row.get("rating_key") or "").strip(),
        "library_name": library_name,
        "media_type": "episode" if is_episode else "movie",
        "title": title,
        "show_title": show_title,
        "episode_code": ep_code,
        "season": parent_idx if is_episode else 0,
        "episode": media_idx if is_episode else 0,
        "year": safe_int(row.get("year"), 0) or None,
        "watched_by": profile_key,
        "watched_by_name": display_name,
        "watched_ts": safe_int(row.get("date"), 0),
        "watched_date": format_watched_date(row.get("date")),
        "duration_min": max(1, round(duration_sec / 60)) if duration_sec > 0 else 0,
        "percent_complete": min(100, max(0, safe_int(row.get("percent_complete"), 0))),
        "player": str(row.get("player") or "").strip(),
        "_thumb": select_thumb_path(row, is_episode),
        "poster_url": "",
    }


def get_children_cached(
    base_url: str,
    tautulli_key: str,
    rating_key: str,
    cache: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Fetch child metadata (episodes in a season, or seasons in a show) with per-run cache."""
    if not rating_key:
        return []
    if rating_key in cache:
        return cache[rating_key]
    try:
        raw = tautulli_call(
            base_url,
            tautulli_key,
            "get_children_metadata",
            {"rating_key": rating_key},
        )
        children = raw.get("children_list", []) if isinstance(raw, dict) else []
        cleaned = [c for c in children if isinstance(c, dict)]
    except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError, OSError):
        cleaned = []
    cache[rating_key] = cleaned
    return cleaned


def find_next_episode(
    base_url: str,
    tautulli_key: str,
    season_rating_key: str,
    show_rating_key: str,
    current_season: int,
    current_episode: int,
    children_cache: dict[str, list[dict[str, Any]]],
) -> dict[str, Any] | None:
    """Resolve the next episode after (current_season, current_episode) via Tautulli metadata."""
    # 1. Check later episodes in the same season
    if season_rating_key:
        season_eps = get_children_cached(base_url, tautulli_key, season_rating_key, children_cache)
        later = [
            ep for ep in season_eps if safe_int(ep.get("media_index"), 0) > current_episode
        ]
        if later:
            later.sort(key=lambda ep: safe_int(ep.get("media_index"), 0))
            return later[0]

    # 2. Check the first episode of the next season (skip season 0 / Specials)
    if show_rating_key:
        seasons = get_children_cached(base_url, tautulli_key, show_rating_key, children_cache)
        next_seasons = [
            s for s in seasons if safe_int(s.get("media_index"), 0) > max(0, current_season)
        ]
        next_seasons.sort(key=lambda s: safe_int(s.get("media_index"), 0))
        for season in next_seasons:
            s_key = str(season.get("rating_key") or "").strip()
            if not s_key:
                continue
            eps = get_children_cached(base_url, tautulli_key, s_key, children_cache)
            valid_eps = [ep for ep in eps if safe_int(ep.get("media_index"), 0) > 0]
            if valid_eps:
                valid_eps.sort(key=lambda ep: safe_int(ep.get("media_index"), 0))
                return valid_eps[0]

    return None


def build_up_next_for_user(
    base_url: str,
    tautulli_key: str,
    history_rows: list[dict[str, Any]],
    profile_key: str,
    display_name: str,
    excluded_titles: set[str],
    excluded_rating_keys: set[str],
    children_cache: dict[str, list[dict[str, Any]]],
    max_shows: int = 8,
) -> list[dict[str, Any]]:
    """Build Currently Watching (in-progress) and Up Next TV shows for one user,
    strictly excluding shows in the Shuffie Favies playlist."""
    seen_shows: set[str] = set()
    entries: list[dict[str, Any]] = []

    for row in history_rows:
        if len(entries) >= max_shows:
            break
        if str(row.get("media_type", "")).lower() != "episode":
            continue

        show_title = str(row.get("grandparent_title") or "").strip()
        if not show_title:
            continue

        show_key = str(row.get("grandparent_rating_key") or "").strip()
        if is_show_excluded(show_title, excluded_titles, excluded_rating_keys, show_key):
            continue

        dedup_key = show_key or normalize_show_title(show_title)
        if dedup_key in seen_shows:
            continue
        seen_shows.add(dedup_key)

        pct = min(100, max(0, safe_int(row.get("percent_complete"), 0)))
        season_num = safe_int(row.get("parent_media_index"), 0)
        ep_num = safe_int(row.get("media_index"), 0)
        ep_code = f"S{season_num:02d}E{ep_num:02d}" if (season_num and ep_num) else ""
        watched_ts = safe_int(row.get("date"), 0)
        watched_date = format_watched_date(watched_ts)

        # Case 1: In Progress (currently watching this episode, not finished)
        library_name = str(row.get("library_name") or row.get("section_name") or "TV - Shows").strip()
        if 5 <= pct < 90:
            dur_sec = safe_int(row.get("duration") or row.get("play_duration"), 0)
            dur_min = max(1, round(dur_sec / 60)) if dur_sec > 0 else 0
            rem_min = max(1, round(dur_min * (100 - pct) / 100)) if dur_min > 0 else 0
            entries.append(
                {
                    "id": f"{profile_key}:inprog:{dedup_key}",
                    "rating_key": str(row.get("rating_key") or "").strip(),
                    "library_name": library_name,
                    "media_type": "episode",
                    "kind": "in_progress",
                    "show_title": show_title,
                    "episode_title": str(row.get("title") or "Untitled").strip(),
                    "episode_code": ep_code,
                    "season": season_num,
                    "episode": ep_num,
                    "year": safe_int(row.get("year"), 0) or None,
                    "profile": profile_key,
                    "profile_name": display_name,
                    "progress_percent": pct,
                    "duration_min": dur_min,
                    "remaining_min": rem_min,
                    "last_watched_ts": watched_ts,
                    "last_watched_date": watched_date,
                    "last_episode_code": ep_code,
                    "_thumb": select_thumb_path(row, is_episode=True),
                    "poster_url": "",
                }
            )
            continue

        # Case 2: Finished last episode -> look up the next unwatched episode
        if pct >= 90 and season_num > 0 and ep_num > 0:
            season_key = str(row.get("parent_rating_key") or "").strip()
            nxt = find_next_episode(
                base_url=base_url,
                tautulli_key=tautulli_key,
                season_rating_key=season_key,
                show_rating_key=show_key,
                current_season=season_num,
                current_episode=ep_num,
                children_cache=children_cache,
            )
            if not nxt:
                continue

            next_season = safe_int(nxt.get("parent_media_index"), season_num)
            next_ep = safe_int(nxt.get("media_index"), ep_num + 1)
            next_code = f"S{next_season:02d}E{next_ep:02d}" if (next_season and next_ep) else ""
            # Tautulli get_children_metadata returns duration in milliseconds
            raw_dur = safe_int(nxt.get("duration"), 0)
            dur_min = round(raw_dur / 60000) if raw_dur > 10000 else (round(raw_dur / 60) if raw_dur > 0 else 0)

            entries.append(
                {
                    "id": f"{profile_key}:next:{dedup_key}:{next_code}",
                    "rating_key": str(nxt.get("rating_key") or "").strip(),
                    "library_name": str(nxt.get("library_name") or library_name).strip(),
                    "media_type": "episode",
                    "kind": "next_up",
                    "show_title": show_title,
                    "episode_title": str(nxt.get("title") or "Next Episode").strip(),
                    "episode_code": next_code,
                    "season": next_season,
                    "episode": next_ep,
                    "year": safe_int(nxt.get("year") or row.get("year"), 0) or None,
                    "profile": profile_key,
                    "profile_name": display_name,
                    "progress_percent": 0,
                    "duration_min": dur_min,
                    "remaining_min": dur_min,
                    "last_watched_ts": watched_ts,
                    "last_watched_date": watched_date,
                    "last_episode_code": ep_code,
                    "_thumb": select_thumb_path(
                        nxt,
                        is_episode=True,
                        fallback=select_thumb_path(row, is_episode=True),
                    ),
                    "poster_url": "",
                }
            )

    return entries


def extract_watch_stats(
    stats_rows: Any,
    history_items: list[dict[str, Any]],
) -> dict[str, Any]:
    by_days: dict[int, dict[str, int]] = {}
    if isinstance(stats_rows, list):
        for entry in stats_rows:
            if not isinstance(entry, dict):
                continue
            qdays = safe_int(entry.get("query_days"), -1)
            by_days[qdays] = {
                "plays": safe_int(entry.get("total_plays"), 0),
                "seconds": safe_int(entry.get("total_time"), 0),
            }

    all_time = by_days.get(0, {"plays": 0, "seconds": 0})
    days_30 = by_days.get(30, {"plays": 0, "seconds": 0})
    days_7 = by_days.get(7, {"plays": 0, "seconds": 0})

    movies = [h for h in history_items if h["media_type"] == "movie"]
    episodes = [h for h in history_items if h["media_type"] == "episode"]
    unique_movies = {(m["title"], m["year"]) for m in movies}
    unique_shows = {e["show_title"] for e in episodes if e["show_title"]}

    return {
        "total_plays": all_time["plays"],
        "total_hours": round(all_time["seconds"] / 3600.0, 1),
        "plays_30d": days_30["plays"],
        "hours_30d": round(days_30["seconds"] / 3600.0, 1),
        "plays_7d": days_7["plays"],
        "hours_7d": round(days_7["seconds"] / 3600.0, 1),
        "recent_movies_count": len(unique_movies),
        "recent_episodes_count": len(episodes),
        "recent_shows_count": len(unique_shows),
    }


def normalize_session(sess: dict[str, Any], user_map: dict[str, str]) -> dict[str, Any]:
    media_type = str(sess.get("media_type", "")).lower()
    is_episode = media_type == "episode"
    parent_idx = safe_int(sess.get("parent_media_index"), 0)
    media_idx = safe_int(sess.get("media_index"), 0)
    ep_code = f"S{parent_idx:02d}E{media_idx:02d}" if (is_episode and parent_idx and media_idx) else ""

    uid = str(sess.get("user_id", ""))
    uname = str(sess.get("friendly_name") or sess.get("user") or "Viewer").strip()
    profile_key = user_map.get(uid, uname.lower())

    duration_ms = safe_int(sess.get("duration"), 0)
    offset_ms = safe_int(sess.get("view_offset"), 0)
    pct = safe_int(sess.get("progress_percent"), 0)
    if pct == 0 and duration_ms > 0:
        pct = min(100, round((offset_ms / duration_ms) * 100))

    resolution = str(sess.get("stream_video_full_resolution") or sess.get("video_full_resolution") or "").strip()
    decision = str(sess.get("transcode_decision") or sess.get("video_decision") or "").strip()

    return {
        "session_key": str(sess.get("session_key") or ""),
        "media_type": "episode" if is_episode else (media_type or "movie"),
        "title": str(sess.get("title") or sess.get("full_title") or "Now Playing").strip(),
        "show_title": str(sess.get("grandparent_title") or "").strip() if is_episode else "",
        "episode_code": ep_code,
        "year": safe_int(sess.get("year"), 0) or None,
        "state": str(sess.get("state") or "playing").lower(),
        "user": uname,
        "profile": profile_key,
        "player": str(sess.get("player") or sess.get("product") or "Plex").strip(),
        "progress_percent": pct,
        "elapsed_min": round(offset_ms / 60000) if offset_ms > 0 else 0,
        "duration_min": round(duration_ms / 60000) if duration_ms > 0 else 0,
        "resolution": resolution,
        "decision": decision.title() if decision else "",
        "_thumb": select_thumb_path(sess, is_episode),
        "poster_url": "",
    }


def fetch_media_payload(secrets: dict[str, str]) -> dict[str, Any]:
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    base_url = get_setting(secrets, "TAUTULLI_URL", "tautulli_url", DEFAULT_TAUTULLI_URL)
    tautulli_key = get_setting(secrets, "TAUTULLI_API_KEY", "tautulli_api_key", "")
    plex_url = get_setting(secrets, "PLEX_URL", "plex_url", DEFAULT_PLEX_URL)
    plex_auth = get_setting(secrets, "PLEX_TOKEN", "plex_token", "")
    drew_hint = get_setting(secrets, "PLEX_USER_DREW", "plex_user_drew", "")
    cara_hint = get_setting(secrets, "PLEX_USER_CARA", "plex_user_cara", "")

    excluded_pl_raw = get_setting(
        secrets,
        "PLEX_EXCLUDED_PLAYLISTS",
        "plex_excluded_playlists",
        ",".join(DEFAULT_EXCLUDED_PLAYLISTS),
    )
    excluded_playlists = [p.strip() for p in excluded_pl_raw.split(",") if p.strip()]

    excluded_shows_raw = get_setting(secrets, "PLEX_EXCLUDED_SHOWS", "plex_excluded_shows", "")
    extra_excluded_shows = [s.strip() for s in excluded_shows_raw.split(",") if s.strip()]

    empty_stats = {
        "total_plays": 0,
        "total_hours": 0.0,
        "plays_30d": 0,
        "hours_30d": 0.0,
        "plays_7d": 0,
        "hours_7d": 0.0,
        "recent_movies_count": 0,
        "recent_episodes_count": 0,
        "recent_shows_count": 0,
    }

    if not tautulli_key:
        return {
            "ok": True,
            "configured": False,
            "status": "Setup Needed",
            "message": (
                "Add `tautulli_api_key` (and optional `plex_token`, `tautulli_url`, "
                "`plex_user_drew`, `plex_user_cara`) to /config/secrets.yaml to load "
                "up-next shows, watch history & stats."
            ),
            "updated": now_str,
            "server_id": "",
            "now_playing": [],
            "up_next": [],
            "excluded_playlists": excluded_playlists,
            "stats": {
                "both": dict(empty_stats),
                "drew": dict(empty_stats),
                "cara": dict(empty_stats),
            },
            "watched": [],
            "users": {"drew": "Drew", "cara": "Cara"},
        }

    # Build combined exclusion set: built-in Shuffie Favies fallback + optional overrides + live Plex playlist
    excluded_titles: set[str] = {normalize_show_title(s) for s in extra_excluded_shows}
    if any(normalize_show_title(p) == "shuffie favies" for p in excluded_playlists):
        excluded_titles.update(normalize_show_title(s) for s in DEFAULT_SHUFFIE_FAVIES_SHOWS)

    live_titles, excluded_rating_keys = fetch_excluded_playlist_shows(
        plex_url, plex_auth, excluded_playlists
    )
    excluded_titles.update(live_titles)

    # Fetch Plex server machineIdentifier (used for native Plex app deep-link fallback on Shield)
    server_id = ""
    try:
        server_info = tautulli_call(base_url, tautulli_key, "get_server_info") or {}
        if isinstance(server_info, dict):
            server_id = str(server_info.get("pms_identifier") or "").strip()
    except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError, OSError):
        server_id = ""

    users_raw = tautulli_call(base_url, tautulli_key, "get_users") or []
    users_list = [u for u in users_raw if isinstance(u, dict)]

    drew_user = match_profile_user(users_list, drew_hint, ("drew", "dcplaya"))
    cara_user = match_profile_user(users_list, cara_hint, ("cara", "carashultz"))

    profile_users: dict[str, tuple[dict[str, Any] | None, str]] = {
        "drew": (drew_user, "Drew"),
        "cara": (cara_user, "Cara"),
    }
    uid_to_profile: dict[str, str] = {}
    for pkey, (uobj, _) in profile_users.items():
        if uobj and uobj.get("user_id") is not None:
            uid_to_profile[str(uobj["user_id"])] = pkey

    # 1. Currently playing sessions
    activity = tautulli_call(base_url, tautulli_key, "get_activity") or {}
    raw_sessions = activity.get("sessions") if isinstance(activity, dict) else []
    now_playing = [
        normalize_session(s, uid_to_profile)
        for s in (raw_sessions or [])
        if isinstance(s, dict)
    ]

    # 2. Per-user watch stats, recent watched movies/shows, and Currently Watching / Up Next
    per_user_stats: dict[str, dict[str, Any]] = {}
    all_watched: list[dict[str, Any]] = []
    all_up_next: list[dict[str, Any]] = []
    children_cache: dict[str, list[dict[str, Any]]] = {}

    for pkey, (uobj, label) in profile_users.items():
        if not uobj:
            per_user_stats[pkey] = dict(empty_stats)
            continue
        uid = uobj.get("user_id")
        watch_time_raw = tautulli_call(
            base_url,
            tautulli_key,
            "get_user_watch_time_stats",
            {"user_id": uid, "grouping": 1, "query_days": "7,30,0"},
        )
        history_raw = tautulli_call(
            base_url,
            tautulli_key,
            "get_history",
            {"user_id": uid, "length": 80, "grouping": 1},
        )
        rows = [
            r for r in (history_raw.get("data", []) if isinstance(history_raw, dict) else [])
            if isinstance(r, dict)
        ]
        user_items = [
            normalize_history_item(r, pkey, label)
            for r in rows
            if str(r.get("media_type", "")).lower() in ("movie", "episode")
        ]
        per_user_stats[pkey] = extract_watch_stats(watch_time_raw, user_items)
        all_watched.extend(user_items[:25])

        user_up_next = build_up_next_for_user(
            base_url=base_url,
            tautulli_key=tautulli_key,
            history_rows=rows,
            profile_key=pkey,
            display_name=label,
            excluded_titles=excluded_titles,
            excluded_rating_keys=excluded_rating_keys,
            children_cache=children_cache,
        )
        all_up_next.extend(user_up_next)

    # Sort Up Next: in-progress shows first (newest activity first), then next-up shows
    all_up_next.sort(
        key=lambda item: (
            0 if item["kind"] == "in_progress" else 1,
            -item["last_watched_ts"],
        )
    )
    all_up_next = all_up_next[:16]

    # Sort combined watched list newest-first and cap at 40 entries for snappy HA attributes
    all_watched.sort(key=lambda item: item["watched_ts"], reverse=True)
    all_watched = all_watched[:40]

    # Cache cover art locally under /config/www/plex_posters/ in priority order:
    # Now Playing -> Currently Watching & Up Next -> Watched History
    poster_budget = {"remaining": MAX_NEW_POSTERS_PER_RUN}
    resolved_thumbs: dict[str, str] = {}
    used_poster_urls: set[str] = set()
    for collection in (now_playing, all_up_next, all_watched):
        for item in collection:
            thumb = str(item.pop("_thumb", "") or "")
            if not thumb:
                continue
            if thumb not in resolved_thumbs:
                resolved_thumbs[thumb] = cache_poster_image(
                    thumb_path=thumb,
                    base_url=base_url,
                    tautulli_key=tautulli_key,
                    plex_url=plex_url,
                    plex_auth=plex_auth,
                    poster_dir=POSTER_CACHE_DIR,
                    budget=poster_budget,
                )
            poster_url = resolved_thumbs[thumb]
            if poster_url:
                item["poster_url"] = poster_url
                used_poster_urls.add(poster_url)

    prune_poster_cache(POSTER_CACHE_DIR, used_poster_urls)

    # Combined stats
    combined_movies = {(w["title"], w["year"]) for w in all_watched if w["media_type"] == "movie"}
    combined_shows = {w["show_title"] for w in all_watched if w["media_type"] == "episode" and w["show_title"]}
    combined_episodes = [w for w in all_watched if w["media_type"] == "episode"]

    both_stats = {
        "total_plays": per_user_stats["drew"]["total_plays"] + per_user_stats["cara"]["total_plays"],
        "total_hours": round(
            per_user_stats["drew"]["total_hours"] + per_user_stats["cara"]["total_hours"], 1
        ),
        "plays_30d": per_user_stats["drew"]["plays_30d"] + per_user_stats["cara"]["plays_30d"],
        "hours_30d": round(
            per_user_stats["drew"]["hours_30d"] + per_user_stats["cara"]["hours_30d"], 1
        ),
        "plays_7d": per_user_stats["drew"]["plays_7d"] + per_user_stats["cara"]["plays_7d"],
        "hours_7d": round(
            per_user_stats["drew"]["hours_7d"] + per_user_stats["cara"]["hours_7d"], 1
        ),
        "recent_movies_count": len(combined_movies),
        "recent_episodes_count": len(combined_episodes),
        "recent_shows_count": len(combined_shows),
    }

    active_count = len(now_playing)
    status = f"{active_count} Playing" if active_count else "Idle"

    return {
        "ok": True,
        "configured": True,
        "status": status,
        "message": (
            f"Synced {active_count} active stream(s), {len(all_up_next)} up-next show(s), "
            f"and {len(all_watched)} recent watched items."
        ),
        "updated": now_str,
        "server_id": server_id,
        "now_playing": now_playing,
        "up_next": all_up_next,
        "excluded_playlists": excluded_playlists,
        "stats": {
            "both": both_stats,
            "drew": per_user_stats["drew"],
            "cara": per_user_stats["cara"],
        },
        "watched": all_watched,
        "users": {
            "drew": str(drew_user.get("friendly_name") or "Drew") if drew_user else "Drew",
            "cara": str(cara_user.get("friendly_name") or "Cara") if cara_user else "Cara",
        },
    }


def main() -> int:
    secrets = parse_simple_secrets(SECRETS_PATH)
    try:
        payload = fetch_media_payload(secrets)
    except (urllib.error.URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
        payload = {
            "ok": False,
            "configured": True,
            "status": "Error",
            "message": f"Tautulli sync failed: {exc}",
            "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "server_id": "",
            "now_playing": [],
            "up_next": [],
            "excluded_playlists": list(DEFAULT_EXCLUDED_PLAYLISTS),
            "stats": {},
            "watched": [],
            "users": {"drew": "Drew", "cara": "Cara"},
        }
    print(json.dumps(payload, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
