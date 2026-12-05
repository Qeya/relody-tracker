#!/usr/bin/env python3
"""Relody Tracker — YouTube Music playlist auditor operated by @vowi for @Qeya.

Fetches playlist metadata and tracks via the YouTube Data API v3, diffs against
previous snapshots, logs any removed/unavailable/edited tracks to CHANGELOG.md,
and regenerates per-playlist Markdown files plus the root README.md dashboard.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import urlopen

API_BASE = "https://www.googleapis.com/youtube/v3"
PLAYLISTS_DIR = Path("playlists")
INDEX_FILE = PLAYLISTS_DIR / "index.json"
CHANGELOG_FILE = Path("CHANGELOG.md")
README_FILE = Path("README.md")

UNAVAILABLE_TITLES = {"Deleted video", "Private video"}


def parse_playlist_ids(raw: str) -> list[str]:
    """Extract unique playlist IDs from comma/newline/space-separated URLs or IDs."""
    tokens = [t.strip() for t in re.split(r"[\s,]+", raw.strip()) if t.strip()]
    ids: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if "://" in token or "list=" in token:
            parsed = urlparse(token)
            qs = parse_qs(parsed.query)
            pid = qs.get("list", [""])[0].strip()
        else:
            pid = token
        if pid and pid not in seen:
            seen.add(pid)
            ids.append(pid)
    return ids


def api_get(endpoint: str, params: dict[str, Any], api_key: str) -> dict[str, Any]:
    """Perform a GET request against YouTube Data API v3."""
    query = urlencode({**params, "key": api_key})
    url = f"{API_BASE}/{endpoint}?{query}"
    try:
        with urlopen(url, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"YouTube API HTTP {exc.code} on {endpoint}: {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"Network error on {endpoint}: {exc.reason}") from exc


def slugify(text: str, fallback: str) -> str:
    """Convert playlist title into a safe lowercase filename slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60] if slug else fallback.lower()


def parse_iso_duration(iso: str | None) -> str:
    """Convert ISO 8601 duration (e.g. PT3M45S) into MM:SS or HH:MM:SS."""
    if not iso:
        return "—"
    match = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", iso)
    if not match:
        return "—"
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def escape_md(text: str) -> str:
    """Escape pipe characters and newlines for Markdown table cells."""
    return text.replace("|", "\\|").replace("\n", " ").replace("\r", "").strip()


def fetch_playlist_info(playlist_id: str, api_key: str) -> dict[str, Any]:
    """Fetch top-level playlist title and privacy status."""
    data = api_get(
        "playlists",
        {"part": "snippet,status", "id": playlist_id, "maxResults": 1},
        api_key,
    )
    items = data.get("items", [])
    if not items:
        return {"title": playlist_id, "privacy": "unknown"}
    item = items[0]
    return {
        "title": item.get("snippet", {}).get("title") or playlist_id,
        "privacy": item.get("status", {}).get("privacyStatus", "unknown"),
    }


def fetch_playlist_items(playlist_id: str, api_key: str) -> list[dict[str, Any]]:
    """Fetch all items in a playlist with pagination."""
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {
            "part": "snippet,status,contentDetails",
            "playlistId": playlist_id,
            "maxResults": 50,
        }
        if page_token:
            params["pageToken"] = page_token
        data = api_get("playlistItems", params, api_key)
        items.extend(data.get("items", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return items


def fetch_video_details(video_ids: list[str], api_key: str) -> dict[str, dict[str, Any]]:
    """Batch-fetch video metadata (duration, privacy, embeddability) in chunks of 50."""
    details: dict[str, dict[str, Any]] = {}
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i : i + 50]
        data = api_get(
            "videos",
            {"part": "snippet,contentDetails,status", "id": ",".join(chunk)},
            api_key,
        )
        for item in data.get("items", []):
            details[item["id"]] = item
    return details


def build_track_list(
    raw_items: list[dict[str, Any]], video_details: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Normalize raw YouTube API items into clean track records."""
    tracks: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_items, start=1):
        snippet = item.get("snippet", {})
        status_info = item.get("status", {})
        content = item.get("contentDetails", {})

        video_id = content.get("videoId") or snippet.get("resourceId", {}).get("videoId", "")
        title = snippet.get("title") or "Unknown Title"
        channel = (
            snippet.get("videoOwnerChannelTitle")
            or snippet.get("channelTitle")
            or "Unknown Artist"
        )
        privacy = status_info.get("privacyStatus", "unknown")

        v_detail = video_details.get(video_id)
        if v_detail:
            duration = parse_iso_duration(v_detail.get("contentDetails", {}).get("duration"))
            v_privacy = v_detail.get("status", {}).get("privacyStatus", privacy)
            available = title not in UNAVAILABLE_TITLES and v_privacy in {"public", "unlisted"}
        else:
            duration = "—"
            v_privacy = privacy
            available = False

        tracks.append(
            {
                "position": idx,
                "video_id": video_id,
                "title": title,
                "channel": channel,
                "duration": duration,
                "privacy": v_privacy,
                "available": available,
                "url": f"https://music.youtube.com/watch?v={video_id}" if video_id else "",
            }
        )
    return tracks


def diff_tracks(
    playlist_title: str,
    old_tracks: list[dict[str, Any]],
    new_tracks: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Compare previous and current track lists and return structured change events."""
    changes: list[dict[str, str]] = []
    old_by_id = {t["video_id"]: t for t in old_tracks if t.get("video_id")}
    new_by_id = {t["video_id"]: t for t in new_tracks if t.get("video_id")}

    for vid, old_t in old_by_id.items():
        if vid not in new_by_id:
            changes.append(
                {
                    "type": "REMOVED",
                    "playlist": playlist_title,
                    "title": old_t["title"],
                    "channel": old_t["channel"],
                    "url": old_t["url"],
                    "detail": "Track no longer present in playlist",
                }
            )
            continue

        new_t = new_by_id[vid]
        if old_t.get("available", True) and not new_t.get("available", True):
            changes.append(
                {
                    "type": "UNAVAILABLE",
                    "playlist": playlist_title,
                    "title": old_t["title"],
                    "channel": old_t["channel"],
                    "url": old_t["url"],
                    "detail": f"Became unavailable ({new_t['title']} / {new_t['privacy']})",
                }
            )
        elif old_t["title"] != new_t["title"] or old_t["channel"] != new_t["channel"]:
            changes.append(
                {
                    "type": "EDITED",
                    "playlist": playlist_title,
                    "title": new_t["title"],
                    "channel": new_t["channel"],
                    "url": new_t["url"],
                    "detail": f"Was `{old_t['title']}` by `{old_t['channel']}`",
                }
            )

    for vid, new_t in new_by_id.items():
        if vid not in old_by_id:
            changes.append(
                {
                    "type": "ADDED",
                    "playlist": playlist_title,
                    "title": new_t["title"],
                    "channel": new_t["channel"],
                    "url": new_t["url"],
                    "detail": "New track added to playlist",
                }
            )

    return changes


def write_playlist_markdown(
    md_path: Path, playlist_title: str, tracks: list[dict[str, Any]], checked_at: str
) -> None:
    """Write a clean Markdown table for a single playlist."""
    unavailable_count = sum(1 for t in tracks if not t["available"])
    lines = [
        f"# {playlist_title}",
        "",
        f"> Last audited by **@vowi** for **@Qeya** on `{checked_at}`  ",
        f"> **Tracks:** {len(tracks)} | **Unavailable / Flagged:** {unavailable_count}",
        "",
        "| # | Track | Artist / Channel | Duration | Status | Link |",
        "|---:|---|---|---:|---|---|",
    ]
    for t in tracks:
        status = "OK" if t["available"] else f"FLAGGED ({t['privacy']})"
        link = f"[Listen]({t['url']})" if t["url"] else "—"
        lines.append(
            f"| {t['position']} | {escape_md(t['title'])} | {escape_md(t['channel'])} "
            f"| {t['duration']} | {status} | {link} |"
        )
    lines.append("")
    md_path.write_text("\n".join(lines), encoding="utf-8")


def update_changelog(changes: list[dict[str, str]], checked_at: str) -> list[str]:
    """Prepend new change events to CHANGELOG.md and return recent alert lines."""
    header = (
        "# Playlist Audit Changelog\n\n"
        "Automated diff log maintained by **@vowi** for **@Qeya**. "
        "Tracks any songs silently removed, made private/unavailable, edited, or added.\n\n"
    )
    existing_body = ""
    if CHANGELOG_FILE.exists():
        content = CHANGELOG_FILE.read_text(encoding="utf-8")
        marker = "\n## "
        idx = content.find(marker)
        if idx != -1:
            existing_body = content[idx + 1 :]

    new_section = ""
    if changes:
        rows = [f"## {checked_at}", ""]
        for c in changes:
            link_part = f" ([link]({c['url']}))" if c["url"] else ""
            rows.append(
                f"- **[{c['type']}]** **{escape_md(c['playlist'])}** — "
                f"`{escape_md(c['title'])}` by {escape_md(c['channel'])}{link_part} — {c['detail']}"
            )
        rows.append("")
        new_section = "\n".join(rows) + "\n"

    CHANGELOG_FILE.write_text(header + new_section + existing_body, encoding="utf-8")

    # Collect up to 10 recent bullet lines for README.md
    full_body = new_section + existing_body
    recent = [line for line in full_body.splitlines() if line.startswith("- **[")][:10]
    return recent


def write_readme(
    summaries: list[dict[str, Any]], recent_alerts: list[str], checked_at: str
) -> None:
    """Regenerate the root README.md dashboard."""
    total_tracks = sum(s["count"] for s in summaries)
    total_flagged = sum(s["flagged"] for s in summaries)

    lines = [
        "# Relody Tracker",
        "",
        "Automated YouTube Music playlist integrity monitor operated by **[@vowi](https://github.com/vowi)** "
        "(machine account) for **[@Qeya](https://github.com/Qeya)**.",
        "",
        "### Why This Exists",
        "",
        "YouTube Music can silently delist, region-lock, privatize, or swap tracks inside playlists without notifying the owner. "
        "Every 12 hours, `@vowi` snapshots all tracked playlists via the official YouTube Data API v3, diffs every track against "
        "the previous run, and commits permanent receipts here.",
        "",
        "### Playlist Summary",
        "",
        f"> **Last Audit:** `{checked_at}` | **Total Tracks:** `{total_tracks}` | **Flagged / Unavailable:** `{total_flagged}`",
        "",
        "| Playlist | Tracks | Flagged | Tracklist |",
        "|---|---:|---:|---|",
    ]

    for s in summaries:
        lines.append(
            f"| {escape_md(s['title'])} | {s['count']} | {s['flagged']} | "
            f"[View Tracks]({s['md_rel']}) |"
        )

    lines.extend(["", "### Recent Alerts", ""])
    if recent_alerts:
        lines.extend(recent_alerts)
    else:
        lines.append("_No removals, edits, or unavailable tracks detected yet._")

    lines.extend(
        [
            "",
            "---",
            "",
            "<sub>Maintained automatically by [@vowi](https://github.com/vowi) · Owned by [@Qeya](https://github.com/Qeya) · Full history in [CHANGELOG.md](CHANGELOG.md)</sub>",
            "",
        ]
    )
    README_FILE.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    api_key = os.environ.get("YT_API_KEY", "").strip()
    raw_playlists = os.environ.get("PLAYLIST_IDS", "").strip()

    if not api_key:
        print("Error: YT_API_KEY environment variable is not set.", file=sys.stderr)
        return 1
    if not raw_playlists:
        print("Error: PLAYLIST_IDS environment variable is not set.", file=sys.stderr)
        return 1

    playlist_ids = parse_playlist_ids(raw_playlists)
    if not playlist_ids:
        print("Error: No valid playlist IDs found in PLAYLIST_IDS.", file=sys.stderr)
        return 1

    PLAYLISTS_DIR.mkdir(parents=True, exist_ok=True)
    index: dict[str, str] = {}
    if INDEX_FILE.exists():
        index = json.loads(INDEX_FILE.read_text(encoding="utf-8"))

    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    all_changes: list[dict[str, str]] = []
    summaries: list[dict[str, Any]] = []
    used_slugs: set[str] = set(index.values())

    for pid in playlist_ids:
        info = fetch_playlist_info(pid, api_key)
        title = info["title"]

        if pid in index:
            slug = index[pid]
        else:
            base_slug = slugify(title, pid)
            slug = base_slug
            counter = 2
            while slug in used_slugs:
                slug = f"{base_slug}-{counter}"
                counter += 1
            index[pid] = slug
            used_slugs.add(slug)

        json_path = PLAYLISTS_DIR / f"{slug}.json"
        md_path = PLAYLISTS_DIR / f"{slug}.md"

        old_tracks: list[dict[str, Any]] = []
        if json_path.exists():
            old_data = json.loads(json_path.read_text(encoding="utf-8"))
            old_tracks = old_data.get("tracks", [])

        raw_items = fetch_playlist_items(pid, api_key)
        video_ids = [
            it.get("contentDetails", {}).get("videoId")
            or it.get("snippet", {}).get("resourceId", {}).get("videoId", "")
            for it in raw_items
        ]
        video_ids = [vid for vid in video_ids if vid]
        video_details = fetch_video_details(video_ids, api_key) if video_ids else {}
        new_tracks = build_track_list(raw_items, video_details)

        if old_tracks:
            all_changes.extend(diff_tracks(title, old_tracks, new_tracks))

        snapshot = {
            "playlist_id": pid,
            "title": title,
            "privacy": info["privacy"],
            "checked_at": checked_at,
            "track_count": len(new_tracks),
            "tracks": new_tracks,
        }
        json_path.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        write_playlist_markdown(md_path, title, new_tracks, checked_at)

        flagged = sum(1 for t in new_tracks if not t["available"])
        summaries.append(
            {
                "title": title,
                "count": len(new_tracks),
                "flagged": flagged,
                "md_rel": f"playlists/{slug}.md",
            }
        )

    INDEX_FILE.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    recent_alerts = update_changelog(all_changes, checked_at)
    write_readme(summaries, recent_alerts, checked_at)

    print(f"Audited {len(summaries)} playlists at {checked_at}. Changes detected: {len(all_changes)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
