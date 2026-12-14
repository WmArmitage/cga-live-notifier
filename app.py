"""Check public CGA YouTube feeds once and notify Discord about live streams."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET

import requests
import yaml

LOG = logging.getLogger("notifier")
ROOT = Path(__file__).resolve().parent
ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
API_URL = "https://www.googleapis.com/youtube/v3/videos"


class NotifierError(Exception):
    """An actionable error safe to display without request credentials."""


def load_config(path):
    try:
        cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        raise NotifierError("Cannot read config; expected a valid YAML file.") from None
    if not isinstance(cfg, dict) or not isinstance(cfg.get("committees"), list) or not cfg["committees"]:
        raise NotifierError("Config must contain a nonempty committees list.")
    channels = set()
    for committee in cfg["committees"]:
        if not isinstance(committee, dict) or not isinstance(committee.get("name"), str) or not committee["name"].strip():
            raise NotifierError("Each committee needs a name and a YouTube RSS URL.")
        url = urlparse(str(committee.get("rss", "")))
        channel = parse_qs(url.query).get("channel_id", [""])[0]
        if (url.scheme != "https" or url.netloc != "www.youtube.com"
                or url.path != "/feeds/videos.xml" or not CHANNEL_ID.fullmatch(channel)):
            raise NotifierError(f"Invalid YouTube feed for {committee['name']}.")
        if channel in channels:
            raise NotifierError(f"Duplicate YouTube channel for {committee['name']}.")
        channels.add(channel)
        committee["channel_id"] = channel
    return cfg["committees"]


def empty_state():
    return {"version": 1, "pending": {}, "notified": {}}


def load_state(path):
    if not Path(path).exists():
        return empty_state()
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
        if (not isinstance(state, dict) or state.get("version") != 1
                or any(not isinstance(state.get(key), dict) for key in ("pending", "notified"))):
            raise ValueError
        for key in ("pending", "notified"):
            for video_id, record in state[key].items():
                if (not VIDEO_ID.fullmatch(video_id) or not isinstance(record, dict)
                        or not isinstance(record.get("channel_id"), str)
                        or not CHANNEL_ID.fullmatch(record["channel_id"])):
                    raise ValueError
        return state
    except (OSError, ValueError, TypeError):
        raise NotifierError("Invalid state file; restore it before sending notifications.") from None


def save_state(path, state):
    """Replace atomically, including after each confirmed Discord delivery."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def request(method, url, *, label, **kwargs):
    """Retry reads and explicit rate limits; keep secret URLs out of errors."""
    for attempt in range(3):
        try:
            response = requests.request(method, url, timeout=(10, 25), **kwargs)
        except requests.RequestException:
            if method == "GET" and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise NotifierError(f"{label}: network error ({method}).") from None
        retryable = response.status_code == 429 or (method == "GET" and response.status_code in (500, 502, 503, 504))
        if retryable and attempt < 2:
            try:
                delay = float(response.headers.get("Retry-After", 2 ** attempt))
                if response.status_code == 429:
                    delay = float(response.json().get("retry_after", delay))
            except (ValueError, TypeError, AttributeError):
                delay = 2 ** attempt
            if not 0 <= delay <= 30:
                raise NotifierError(f"{label}: rate limited; try again next run.")
            time.sleep(delay)
            continue
        if not 200 <= response.status_code < 300:
            raise NotifierError(f"{label}: HTTP {response.status_code}; check credentials, quota or source.")
        return response
    raise AssertionError("unreachable")


def fetch_feed(committee):
    response = request("GET", committee["rss"], label=f"Feed for {committee['name']}")
    try:
        root = ET.fromstring(response.content)
        # YouTube's Atom feed may omit the UC prefix from yt:channelId.
        feed_channel = root.findtext(YT + "channelId", "")
        if root.tag != ATOM + "feed" or feed_channel not in (committee["channel_id"], committee["channel_id"][2:]):
            raise ValueError
        ids = [entry.findtext(YT + "videoId", "") for entry in root.findall(ATOM + "entry")]
        if any(not VIDEO_ID.fullmatch(vid) for vid in ids):
            raise ValueError
        return ids
    except (ET.ParseError, ValueError):
        raise NotifierError(f"Feed for {committee['name']}: invalid YouTube Atom feed.") from None


def fetch_videos(ids, api_key):
    response = request("GET", API_URL, label="YouTube API", params={
        "key": api_key, "part": "snippet,liveStreamingDetails", "id": ",".join(ids),
    })
    try:
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError
        items = {item["id"]: item for item in data["items"]}
        for video_id, item in items.items():
            snippet = item.get("snippet")
            if (not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id)
                    or not isinstance(snippet, dict)
                    or not isinstance(snippet.get("channelId"), str)
                    or not isinstance(snippet.get("title"), str)
                    or snippet.get("liveBroadcastContent") not in ("live", "upcoming", "none")
                    or not isinstance(item.get("liveStreamingDetails", {}), dict)):
                raise ValueError
        return items
    except (ValueError, TypeError, KeyError):
        raise NotifierError("YouTube API returned an invalid response.") from None


def validate_webhook(webhook):
    url = urlparse(webhook)
    if (url.scheme != "https" or url.netloc not in ("discord.com", "discordapp.com")
            or not re.fullmatch(r"/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9_.-]+", url.path)
            or url.query or url.fragment):
        raise NotifierError("Set DISCORD_WEBHOOK_URL to a Discord channel webhook URL.")


def post_discord(webhook, content):
    response = request("POST", webhook, label="Discord webhook", params={"wait": "true"},
                       json={"content": content, "allowed_mentions": {"parse": []}})
    try:
        message = response.json()
        if not isinstance(message, dict) or not message.get("id"):
            raise ValueError
        return message["id"]
    except (ValueError, TypeError):
        raise NotifierError("Discord did not confirm message delivery.") from None


def escape_markdown(text):
    return re.sub(r"([\\`*_{}\[\]()<>|~])", r"\\\1", text.replace("\n", " "))


def run_once(committees, state, state_path, api_key, webhook, dry_run=False):
    by_channel = {committee["channel_id"]: committee for committee in committees}
    candidates = {vid: record for vid, record in state["pending"].items() if record["channel_id"] in by_channel}
    errors = feeds_ok = live = notified = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch_feed, committee): committee for committee in committees}
        for future in as_completed(futures):
            committee = futures[future]
            try:
                for video_id in future.result():
                    candidates[video_id] = {"channel_id": committee["channel_id"]}
                feeds_ok += 1
            except NotifierError as error:
                LOG.error("%s", error)
                errors += 1
    candidates = {vid: record for vid, record in candidates.items() if vid not in state["notified"]}
    # Retain discovered IDs on API/delivery failures, even after they leave RSS.
    state["pending"] = candidates.copy()
    if not dry_run:
        save_state(state_path, state)
    ids = sorted(candidates)
    for offset in range(0, len(ids), 50):
        batch = ids[offset:offset + 50]
        try:
            items = fetch_videos(batch, api_key)
        except NotifierError as error:
            LOG.error("%s", error)
            errors += 1
            continue
        for video_id in batch:
            item = items.get(video_id)
            if item is None:
                state["pending"].pop(video_id, None)
                continue
            channel_id = candidates[video_id]["channel_id"]
            if item["snippet"].get("channelId") != channel_id:
                LOG.error("YouTube returned a different channel for video %s", video_id)
                errors += 1
                continue
            status = item["snippet"].get("liveBroadcastContent", "none")
            details = item.get("liveStreamingDetails") or {}
            if details.get("actualEndTime") or status not in ("live", "upcoming"):
                state["pending"].pop(video_id, None)
                continue
            if status == "upcoming":
                continue
            live += 1
            name = by_channel[channel_id]["name"]
            title = item["snippet"].get("title", "Livestream")
            content = (f"**{escape_markdown(name[:120])} Committee is live!**\n"
                       f"{escape_markdown(title[:300])}\nhttps://www.youtube.com/watch?v={video_id}")
            if dry_run:
                LOG.info("Would notify: %s | %s | %s", name, title, video_id)
                continue
            try:
                message_id = post_discord(webhook, content)
            except NotifierError as error:
                LOG.error("%s (video %s)", error, video_id)
                errors += 1
                continue
            state["notified"][video_id] = {"channel_id": channel_id, "message_id": message_id}
            state["pending"].pop(video_id, None)
            save_state(state_path, state)
            notified += 1
            LOG.info("Notified: %s | %s", name, video_id)
    if not dry_run:
        save_state(state_path, state)
    summary = (f"Feeds: {feeds_ok}/{len(committees)}; videos checked: {len(ids)}; "
               f"live: {live}; notifications sent: {notified}; errors: {errors}.")
    LOG.info("%s%s", "DRY RUN — " if dry_run else "", summary)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as output:
            output.write(f"{'Dry run' if dry_run else 'Livestream check'}: {summary}\n")
    return 1 if errors else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.yml")
    parser.add_argument("--state", type=Path, default=ROOT / "data" / "state.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Check YouTube without posting or saving state.")
    mode.add_argument("--check-feeds", action="store_true", help="Validate feeds without credentials.")
    mode.add_argument("--test-discord", action="store_true", help="Send one connection test to Discord.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.test_discord:
            webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
            validate_webhook(webhook)
            post_discord(webhook, "CGA livestream notifier is connected to this Discord channel.")
            LOG.info("Discord confirmed the test message.")
            return 0
        committees = load_config(args.config)
        if args.check_feeds:
            errors = 0
            for committee in committees:
                try:
                    LOG.info("%s: %d videos", committee["name"], len(fetch_feed(committee)))
                except NotifierError as error:
                    LOG.error("%s", error)
                    errors += 1
            return 1 if errors else 0
        api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
        if not api_key:
            raise NotifierError("Set YOUTUBE_API_KEY to a key with YouTube Data API v3 enabled.")
        webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        if not args.dry_run:
            validate_webhook(webhook)
        return run_once(committees, load_state(args.state), args.state, api_key, webhook, args.dry_run)
    except (NotifierError, OSError) as error:
        LOG.error("%s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
