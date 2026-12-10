#!/usr/bin/env python3
"""
SpaceX monitor -> Discord alerts

Watches:
  1. Specific video URLs (Starship documentary Ep005 etc.) and alerts when one goes live.
  2. The Starship media-playlist API and alerts when new items/links appear in it.

Usage:
  python spacex_monitor.py           run forever (Ctrl+C to stop)
  python spacex_monitor.py --test    send a test Discord message and do one check, then exit
  python spacex_monitor.py --once    do one check, then exit
"""

import json
import os
import random
import sys
import time
from datetime import datetime

import requests

# ----------------------------------------------------------------------------
# SETTINGS - edit these
# ----------------------------------------------------------------------------

# Paste your Discord webhook URL between the quotes
# (On GitHub Actions this is read from a secret instead, so leave this line as it is there.)
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL") or "PASTE_YOUR_DISCORD_WEBHOOK_URL_HERE"

# Your Discord user ID. Alerts start with an @mention of you so your phone notifies you.
# (Not a secret. Leave as "" to turn mentions off.)
PING_USER_ID = "1278128407804383376"

# How often to check, in seconds (15 = every ~15-20 seconds; a small random delay is added)
CHECK_EVERY_SECONDS = 15

BASE = "https://content.spacex.com/cms-assets/content-hub/documentary/"

# Files to watch. The first one is your main target.
# Add or remove lines freely.
WATCH_URLS = [
    # Episodes 2-4 were released as plain mp4 files, so Ep005 probably will be too
    BASE + "StarshipDoc_Ep005_720P.mp4",
    BASE + "StarshipDoc_Ep005_1080P.mp4",
    # Episode 1 used a streaming playlist (.m3u8) in its own folder, so watch that style too
    BASE + "StarshipDoc_Ep005/StarshipDoc_Ep005-720p.m3u8",
    BASE + "StarshipDoc_Ep005/StarshipDoc_Ep005.m3u8",
    # Next episode, in case Ep005 is skipped or uploaded after
    BASE + "StarshipDoc_Ep006_720P.mp4",
    BASE + "StarshipDoc_Ep006/StarshipDoc_Ep006-720p.m3u8",
]

# Reference only: logged so you can see the checks work. These NEVER send alerts.
# Ep001's playlist is a real, live file, so it should show LIVE.
REFERENCE_URLS = [
    BASE + "StarshipDoc_Ep001/StarshipDoc_Ep001-720p.m3u8",
    BASE + "StarshipDoc_Ep004_720P.mp4",
]

# API that the Starship documentary page loads. New episodes should show up here.
PLAYLIST_API = "https://content.spacex.com/api/spacex-website/media-playlist/starship"

# A file must be at least this big (bytes) to count as a real video
MIN_VIDEO_BYTES = 100_000

# ----------------------------------------------------------------------------

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    )
}

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor_state.json")


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------

def send_discord(message, ping=False):
    if "PASTE_YOUR" in WEBHOOK_URL:
        log("No Discord webhook set - would have sent: " + message)
        return False
    payload = {}
    if ping and PING_USER_ID:
        message = f"<@{PING_USER_ID}> " + message
        payload["allowed_mentions"] = {"users": [PING_USER_ID]}
    else:
        payload["allowed_mentions"] = {"parse": []}
    payload["content"] = message[:1900]
    for _ in range(3):
        try:
            r = requests.post(WEBHOOK_URL, json=payload, timeout=20)
            if r.status_code == 429:  # rate limited
                wait = 2
                try:
                    wait = float(r.json().get("retry_after", 2))
                except Exception:
                    pass
                time.sleep(wait + 0.5)
                continue
            if r.status_code >= 400:
                log(f"Discord error {r.status_code}: {r.text[:200]}")
                return False
            return True
        except requests.RequestException as e:
            log(f"Discord send failed: {e}")
            time.sleep(3)
    return False


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"urls": {}, "playlist_strings": None}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------------------
# Check 1: video URLs
# ---------------------------------------------------------------------------

def check_playlist_file(url):
    """HLS playlists (.m3u8) are small text files. LIVE = HTTP 200 and the
    content starts with #EXTM3U (the standard first line of a playlist)."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=20, allow_redirects=True)
    except requests.RequestException as e:
        log(f"  network error for {url}: {e}")
        return "ERROR", None

    status = r.status_code
    body = r.text[:2000] if status == 200 else ""
    size = len(r.content) if status == 200 else None

    if status == 200:
        if body.lstrip().startswith("#EXTM3U"):
            return "LIVE", size
        return "STATUS_200_NOT_PLAYLIST", size
    if status == 404:
        return "NOT_FOUND", None
    if status == 403:
        return "BLOCKED_403", None
    return f"STATUS_{status}", None


def check_url(url):
    """Returns (label, size_bytes_or_None). Label is one of:
    LIVE, NOT_FOUND, BLOCKED_403, STATUS_<code>, ERROR (network problem)."""
    if url.lower().split("?")[0].endswith(".m3u8"):
        return check_playlist_file(url)

    try:
        r = requests.get(
            url,
            headers={**HEADERS, "Range": "bytes=0-1023"},
            stream=True,
            timeout=20,
            allow_redirects=True,
        )
    except requests.RequestException as e:
        log(f"  network error for {url}: {e}")
        return "ERROR", None

    status = r.status_code
    ctype = r.headers.get("Content-Type", "").lower()
    size = None
    content_range = r.headers.get("Content-Range", "")
    if "/" in content_range:
        tail = content_range.split("/")[-1]
        if tail.isdigit():
            size = int(tail)
    if size is None and status == 200:
        cl = r.headers.get("Content-Length", "")
        if cl.isdigit():
            size = int(cl)
    r.close()

    if status in (200, 206):
        looks_like_video = ("video" in ctype or "octet-stream" in ctype or "mp4" in ctype) and "html" not in ctype
        if looks_like_video and size is not None and size >= MIN_VIDEO_BYTES:
            return "LIVE", size
        return f"STATUS_{status}_NOT_VIDEO", size
    if status == 404:
        return "NOT_FOUND", None
    if status == 403:
        return "BLOCKED_403", None
    return f"STATUS_{status}", None


def human_size(n):
    if n is None:
        return "unknown size"
    return f"{n / (1024 * 1024):.1f} MB"


def run_url_checks(state):
    first_run_for = state["urls"]
    for url in WATCH_URLS:
        label, size = check_url(url)
        if label == "ERROR":
            continue  # don't change state on network blips
        prev = first_run_for.get(url)
        name = url.rsplit("/", 1)[-1]
        log(f"  {name}: {label}")

        if label != prev:
            if label == "LIVE":
                kind = "streaming playlist" if name.lower().endswith(".m3u8") else human_size(size)
                send_discord(
                    f"\U0001F680 **IT'S LIVE!** {name} ({kind})\n{url}",
                    ping=True,
                )
            elif prev is not None:
                send_discord(
                    f"\u26A0\uFE0F Status change for {name}: {prev} -> {label}\n{url}",
                    ping=True,
                )
            first_run_for[url] = label
            save_state(state)

    for url in REFERENCE_URLS:
        label, _ = check_url(url)
        log(f"  (reference) {url.rsplit('/', 1)[-1]}: {label}")


# ---------------------------------------------------------------------------
# Check 2: playlist API (structure-agnostic: watches every string in the JSON)
# ---------------------------------------------------------------------------

def extract_strings(obj, out):
    if isinstance(obj, dict):
        for v in obj.values():
            extract_strings(v, out)
    elif isinstance(obj, list):
        for v in obj:
            extract_strings(v, out)
    elif isinstance(obj, str):
        s = obj.strip()
        if 0 < len(s) < 500:
            out.add(s)


def run_playlist_check(state):
    try:
        r = requests.get(PLAYLIST_API, headers=HEADERS, timeout=20)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        log(f"  playlist API problem: {e}")
        return

    current = set()
    extract_strings(data, current)
    prev = state.get("playlist_strings")

    if prev is None:
        log(f"  playlist API: baseline saved ({len(current)} values)")
        state["playlist_strings"] = sorted(current)
        save_state(state)
        return

    new = current - set(prev)
    if new:
        links = sorted(s for s in new if s.startswith("http"))
        others = sorted(s for s in new if not s.startswith("http"))
        lines = ["\U0001F4E1 **Playlist API changed** - new content detected:"]
        for s in links[:10]:
            lines.append(s)
        for s in others[:10]:
            lines.append(f"- {s}")
        if len(new) > 20:
            lines.append(f"...and {len(new) - 20} more")
        lines.append(PLAYLIST_API)
        send_discord("\n".join(lines), ping=True)
        log(f"  playlist API: {len(new)} new values")
    else:
        log("  playlist API: no change")

    # Keep everything ever seen so removed-then-readded items don't re-alert
    state["playlist_strings"] = sorted(current | set(prev))
    save_state(state)


# ---------------------------------------------------------------------------

def run_checks(state):
    log("Checking...")
    # Once a week, change one value in the state file. On GitHub Actions this makes a small
    # commit, which counts as repository activity and keeps the schedule from being paused.
    week = datetime.utcnow().strftime("%G-W%V")
    if state.get("heartbeat") != week:
        state["heartbeat"] = week
        save_state(state)
    run_url_checks(state)
    run_playlist_check(state)


def main():
    args = sys.argv[1:]
    state = load_state()

    if "--test" in args:
        ok = send_discord("\u2705 Test message from your SpaceX monitor. Discord is connected.", ping=True)
        log("Discord test " + ("sent." if ok else "FAILED - check your webhook URL."))
        run_checks(state)
        return

    if "--once" in args:
        run_checks(state)
        return

    send_discord("\U0001F7E2 SpaceX monitor started. Watching for Ep005.")
    log("Monitor running. Press Ctrl+C to stop.")
    try:
        while True:
            try:
                run_checks(state)
            except Exception as e:  # never let one bad check kill the loop
                log(f"Unexpected error: {e}")
            time.sleep(CHECK_EVERY_SECONDS + random.uniform(0, 5))
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    main()
