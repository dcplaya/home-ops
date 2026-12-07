#!/usr/bin/env python3
"""Fetch Plex currently-playing sessions, watched movies/shows, and basic stats
for Drew & Cara from Tautulli for the Home Assistant Plex Media UI.

Reads configuration from /config/secrets.yaml (never stored in Git):
  - tautulli_url       (optional, defaults to https://tautulli.elcarpenter.com)
  - tautulli_api_key   (required for watch history & stats)
  - plex_user_drew     (optional username or friendly_name match)
  - plex_user_cara     (optional username or friendly_name match)

Outputs a single JSON document to stdout for Home Assistant's shell_command.
"""

from __future__ import annotations

import datetime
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
HTTP_TIMEOUT = int(os.environ.get("PLEX_MEDIA_TIMEOUT", "12"))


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


def normalize_history_item(row: dict[str, Any], profile_key: str, display_name: str) -> dict[str, Any]:
    media_type = str(row.get("media_type", "")).lower()
    is_episode = media_type == "episode"
    parent_idx = safe_int(row.get("parent_media_index"), 0)
    media_idx = safe_int(row.get("media_index"), 0)
    ep_code = f"S{parent_idx:02d}E{media_idx:02d}" if (is_episode and parent_idx and media_idx) else ""

    title = str(row.get("title") or row.get("full_title") or "Untitled").strip()
    show_title = str(row.get("grandparent_title") or "").strip() if is_episode else ""
    duration_sec = safe_int(row.get("play_duration") or row.get("duration"), 0)

    return {
        "id": f"{profile_key}:{row.get('rating_key', '')}:{row.get('date', '')}",
        "media_type": "episode" if is_episode else "movie",
        "title": title,
        "show_title": show_title,
        "episode_code": ep_code,
        "year": safe_int(row.get("year"), 0) or None,
        "watched_by": profile_key,
        "watched_by_name": display_name,
        "watched_ts": safe_int(row.get("date"), 0),
        "watched_date": format_watched_date(row.get("date")),
        "duration_min": max(1, round(duration_sec / 60)) if duration_sec > 0 else 0,
        "percent_complete": min(100, max(0, safe_int(row.get("percent_complete"), 0))),
        "player": str(row.get("player") or "").strip(),
    }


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
    }


def fetch_media_payload(secrets: dict[str, str]) -> dict[str, Any]:
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    base_url = get_setting(secrets, "TAUTULLI_URL", "tautulli_url", DEFAULT_TAUTULLI_URL)
    api_key = get_setting(secrets, "TAUTULLI_API_KEY", "tautulli_api_key", "")
    drew_hint = get_setting(secrets, "PLEX_USER_DREW", "plex_user_drew", "")
    cara_hint = get_setting(secrets, "PLEX_USER_CARA", "plex_user_cara", "")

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

    if not api_key:
        return {
            "ok": True,
            "configured": False,
            "status": "Setup Needed",
            "message": (
                "Add `tautulli_api_key` (and optional `tautulli_url`, `plex_user_drew`, "
                "`plex_user_cara`) to /config/secrets.yaml to load watch history & stats."
            ),
            "updated": now_str,
            "now_playing": [],
            "stats": {
                "both": dict(empty_stats),
                "drew": dict(empty_stats),
                "cara": dict(empty_stats),
            },
            "watched": [],
            "users": {"drew": "Drew", "cara": "Cara"},
        }

    users_raw = tautulli_call(base_url, api_key, "get_users") or []
    users_list = [u for u in users_raw if isinstance(u, dict)]

    drew_user = match_profile_user(users_list, drew_hint, ("drew", "dcplaya"))
    cara_user = match_profile_user(users_list, cara_hint, ("cara",))

    profile_users: dict[str, tuple[dict[str, Any] | None, str]] = {
        "drew": (drew_user, "Drew"),
        "cara": (cara_user, "Cara"),
    }
    uid_to_profile: dict[str, str] = {}
    for pkey, (uobj, _) in profile_users.items():
        if uobj and uobj.get("user_id") is not None:
            uid_to_profile[str(uobj["user_id"])] = pkey

    # 1. Currently playing sessions
    activity = tautulli_call(base_url, api_key, "get_activity") or {}
    raw_sessions = activity.get("sessions") if isinstance(activity, dict) else []
    now_playing = [
        normalize_session(s, uid_to_profile)
        for s in (raw_sessions or [])
        if isinstance(s, dict)
    ]

    # 2. Per-user watch stats & recent watched movies/shows
    per_user_stats: dict[str, dict[str, Any]] = {}
    all_watched: list[dict[str, Any]] = []

    for pkey, (uobj, label) in profile_users.items():
        if not uobj:
            per_user_stats[pkey] = dict(empty_stats)
            continue
        uid = uobj.get("user_id")
        watch_time_raw = tautulli_call(
            base_url,
            api_key,
            "get_user_watch_time_stats",
            {"user_id": uid, "grouping": 1, "query_days": "7,30,0"},
        )
        history_raw = tautulli_call(
            base_url,
            api_key,
            "get_history",
            {"user_id": uid, "length": 40, "grouping": 1},
        )
        rows = history_raw.get("data", []) if isinstance(history_raw, dict) else []
        user_items = [
            normalize_history_item(r, pkey, label)
            for r in rows
            if isinstance(r, dict) and str(r.get("media_type", "")).lower() in ("movie", "episode")
        ]
        per_user_stats[pkey] = extract_watch_stats(watch_time_raw, user_items)
        all_watched.extend(user_items[:25])

    # Sort combined watched list newest-first and cap at 40 entries for snappy HA attributes
    all_watched.sort(key=lambda item: item["watched_ts"], reverse=True)
    all_watched = all_watched[:40]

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
        "message": f"Synced {active_count} active stream(s) and {len(all_watched)} recent watched items.",
        "updated": now_str,
        "now_playing": now_playing,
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
            "now_playing": [],
            "stats": {},
            "watched": [],
            "users": {"drew": "Drew", "cara": "Cara"},
        }
    print(json.dumps(payload, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
