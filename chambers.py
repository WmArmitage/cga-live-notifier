"""Watch calendar-scheduled House/Senate sessions, independently of committees."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import urlopen
from zoneinfo import ZoneInfo

import requests

from app import (NotifierError, ROOT, VIDEO_ID, escape_markdown, fetch_videos,
                 load_state, post_discord, request, save_state, validate_webhook)

LOG = logging.getLogger("chambers")
EASTERN = ZoneInfo("America/New_York")
CALENDAR_URL = "https://www.cga.ct.gov/basin/api/v1/calendar-events/"
OVERRIDES_URL = "https://www.cga.ct.gov/basin/components/CalendarOverrides/calendar-overrides.json"
CTN_URL = "https://ct-n.com/ctn_web.asp"
PLAYERS = {"house": "https://ct-n.com/CTNplayer.asp?livestream=2",
           "senate": "https://ct-n.com/CTNplayer.asp?livestream=1"}
KEY = re.compile(r"(?:house|senate):\d{4}-\d{2}-\d{2}")
REFRESH_SECONDS = 3600


def parse_time(value, *, cga=False):
    # CGA's own calendar component strips a misleading trailing Z from its API
    # dates: these are Eastern wall times. Overrides use real ISO timezone rules.
    if not isinstance(value, str) or not value:
        raise ValueError("Missing date")
    value = value.strip()
    if cga and value.endswith("Z"):
        value = value[:-1]
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        result = result.replace(tzinfo=EASTERN)
    return result.astimezone(EASTERN)


def watch_until(event):
    start = parse_time(event["start"])
    # Calendar end times are estimates. Keep delayed starts eligible overnight,
    # without letting an obsolete event remain eligible indefinitely.
    return max(start + timedelta(hours=18), parse_time(event["end"]) + timedelta(hours=6))


def normalize_calendar(events, overrides, now):
    if not isinstance(events, list) or not isinstance(overrides, list):
        raise NotifierError("CGA calendar returned an invalid event list.")
    merged = {}
    for raw in events:
        if not isinstance(raw, dict) or "id" not in raw:
            raise NotifierError("CGA calendar returned a malformed event.")
        merged[str(raw["id"])] = (raw.copy(), set())
    for override in overrides:
        if not isinstance(override, dict) or "id" not in override:
            raise NotifierError("CGA calendar returned a malformed override.")
        key = str(override["id"])
        raw, fields = merged.get(key, ({}, set()))
        merged[key] = (dict(raw, **override), fields | set(override))
    sessions = {}
    earliest = now - timedelta(days=2)
    latest = now + timedelta(days=14)
    for event_id, (raw, override_fields) in merged.items():
        title = str(raw.get("title", "")).strip()
        chamber_match = re.match(r"^(?:(?:SPECIAL|VETO|REGULAR)\s+)?(HOUSE|SENATE)\s+"
                                 r"(?:(?:SPECIAL|VETO|REGULAR)\s+)?SESSION\b", title, re.I)
        if not chamber_match:
            continue
        if (re.search(r"\b(cancelled|canceled|postponed)\b", title, re.I)
                or raw.get("cancelled") or raw.get("canceled")):
            continue
        chamber = chamber_match[1].lower()
        try:
            start = parse_time(raw.get("start") or raw.get("str_date"), cga="start" not in override_fields)
            end = parse_time(raw.get("end") or start.isoformat(), cga="end" not in override_fields)
            if end < start or end - start > timedelta(days=1):
                raise ValueError
        except (ValueError, TypeError):
            raise NotifierError(f"Invalid date for CGA {chamber} session {event_id}.") from None
        if start < earliest or start > latest:
            continue
        # Stable across duplicate listings, time changes, and recess/restart videos.
        key = f"{chamber}:{start.date().isoformat()}"
        if key not in sessions:
            sessions[key] = {"chamber": chamber, "start": start.isoformat(), "end": end.isoformat(),
                             "event_ids": [event_id], "title": title}
        else:
            previous = sessions[key]
            previous["start"] = min(parse_time(previous["start"]), start).isoformat()
            previous["end"] = max(parse_time(previous["end"]), end).isoformat()
            previous["event_ids"] = sorted(set(previous["event_ids"]) | {event_id})
    return dict(sorted(sessions.items()))


def validate_state(state):
    try:
        calendar = state.get("calendar", {"checked_at": 0, "events": {}})
        if (not isinstance(calendar, dict) or not isinstance(calendar.get("checked_at"), (int, float))
                or not isinstance(calendar.get("events"), dict)):
            raise ValueError
        for key, event in calendar["events"].items():
            if (not KEY.fullmatch(key) or not isinstance(event, dict)
                    or event.get("chamber") not in PLAYERS or not isinstance(event.get("event_ids"), list)
                    or not isinstance(event.get("title"), str)
                    or key != f"{event['chamber']}:{parse_time(event['start']).date().isoformat()}"
                    or parse_time(event["end"]) < parse_time(event["start"])):
                raise ValueError
        notified = state.get("sessions_notified", {})
        if not isinstance(notified, dict):
            raise ValueError
        for key, record in notified.items():
            if (not KEY.fullmatch(key) or not isinstance(record, dict)
                    or not isinstance(record.get("message_id"), str)
                    or not isinstance(record.get("video_id"), str)
                    or not VIDEO_ID.fullmatch(record["video_id"])):
                raise ValueError
    except (ValueError, TypeError, KeyError):
        raise NotifierError("Invalid chamber history; restore it before sending notifications.") from None


def calendar_context():
    # CGA sends only its leaf certificate. Supply the missing public intermediate
    # and still require a complete chain to a trusted root and a matching hostname.
    pem = (ROOT / "certs" / "godaddy-g2-intermediate.pem").read_text(encoding="ascii")
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    if fingerprint != "973a41276ffd01e027a2aad49e34c37846d3e976ff6a620b6712e33832041aa6":
        raise NotifierError("Unexpected CGA intermediate certificate; refusing the calendar connection.")
    context = ssl.create_default_context(cafile=requests.certs.where())
    context.load_verify_locations(cadata=pem)
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    return context


def calendar_json(url, context):
    for attempt in range(3):
        try:
            with urlopen(url, timeout=25, context=context) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise NotifierError(f"CGA calendar: HTTP {error.code}.") from None
        except (URLError, OSError):
            if attempt == 2:
                raise NotifierError("CGA calendar: verified HTTPS connection failed.") from None
        except ValueError:
            raise NotifierError("CGA calendar returned invalid JSON.") from None
        time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def fetch_calendar(now):
    context = calendar_context()
    return normalize_calendar(calendar_json(CALENDAR_URL, context), calendar_json(OVERRIDES_URL, context), now)


class StreamLabels(HTMLParser):
    """Read only CT-N's per-stream grayBar labels, never the TV rebroadcast."""

    def __init__(self):
        super().__init__()
        self.labels = {}
        self.stream = None
        self.depth = 0
        self.text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.stream is not None:
            if tag == "div":
                self.depth += 1
            return
        if tag == "div" and "grayBar" in attrs.get("class", "").split():
            match = re.fullmatch(r"\s*launchStream\(([12])\);?\s*", attrs.get("onclick", ""))
            if match:
                self.stream, self.depth, self.text = match[1], 1, []

    def handle_data(self, data):
        if self.stream is not None:
            self.text.append(data)

    def handle_endtag(self, tag):
        if self.stream is not None and tag == "div":
            self.depth -= 1
            if self.depth == 0:
                self.labels[self.stream] = " ".join(" ".join(self.text).split())
                self.stream = None


class PlayerVideo(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        if tag != "iframe":
            return
        url = urlparse(dict(attrs).get("src", ""))
        if url.hostname in ("www.youtube.com", "www.youtube-nocookie.com"):
            match = re.fullmatch(r"/embed/([A-Za-z0-9_-]{11})", url.path)
            if match:
                self.ids.add(match[1])


def fetch_labels():
    parser = StreamLabels()
    parser.feed(request("GET", CTN_URL, label="CT-N stream status").text)
    if set(parser.labels) != {"1", "2"} or any(not label for label in parser.labels.values()):
        raise NotifierError("CT-N stream-status format changed; cannot confirm chamber coverage.")
    return parser.labels


def fetch_player(chamber):
    parser = PlayerVideo()
    parser.feed(request("GET", PLAYERS[chamber], label=f"CT-N {chamber} player").text)
    if len(parser.ids) != 1:
        raise NotifierError(f"Cannot identify the current YouTube video for CT-N {chamber} coverage.")
    return parser.ids.pop()


def matches_chamber(title, chamber):
    if re.search(r"\b(committee|caucus|hearing|rebroadcast|replay|press)\b", title, re.I):
        return False
    if chamber == "house":
        return bool(re.search(r"\bhouse\s+(?:of\s+representatives|(?:(?:special|veto|regular)\s+)?session|chamber|floor)\b", title, re.I))
    return bool(re.search(r"\b(?:senate\s+(?:session|chamber|floor)|(?:connecticut|ct|state)\s+(?:state\s+)?senate)\b", title, re.I))


def title_date(title, year):
    """Read dates commonly used in CT-N program names; return None if absent."""
    match = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", title)
    if match:
        return datetime(*map(int, match.groups())).date()
    match = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", title)
    if match:
        month, day, named_year = map(int, match.groups())
        return datetime(named_year, month, day).date()
    months = r"January|February|March|April|May|June|July|August|September|October|November|December"
    match = re.search(rf"\b({months})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", title, re.I)
    if match:
        month = datetime.strptime(match[1].title(), "%B").month
        return datetime(int(match[3] or year), month, int(match[2])).date()
    return None


def confirmed_live(event, label, item):
    if not label.lower().startswith("live:") or not matches_chamber(label, event["chamber"]):
        return False
    snippet = item.get("snippet") or {}
    details = item.get("liveStreamingDetails") or {}
    if snippet.get("liveBroadcastContent") != "live" or details.get("actualEndTime"):
        return False
    try:
        expected = parse_time(event["start"]).date()
        # Explicit CT-N program dates take priority for reusable continuous players.
        broadcast_date = title_date(label, expected.year) or title_date(snippet.get("title", ""), expected.year)
        if broadcast_date is None:
            broadcast_date = parse_time(details.get("actualStartTime")).date()
        return broadcast_date == expected
    except (ValueError, TypeError):
        return False


def run_once(state, state_path, api_key, webhook, now=None, dry_run=False, calendar_only=False):
    now = (now or datetime.now(timezone.utc)).astimezone(EASTERN)
    validate_state(state)
    calendar = state.setdefault("calendar", {"checked_at": 0, "events": {}})
    notified = state.setdefault("sessions_notified", {})
    errors = sent = 0
    if calendar_only or not 0 <= now.timestamp() - calendar["checked_at"] < REFRESH_SECONDS:
        try:
            fresh = fetch_calendar(now)
            calendar.update(checked_at=int(now.timestamp()), events=fresh)
        except NotifierError as error:
            LOG.error("%s; retaining the last successful calendar plan.", error)
            errors += 1
    due = {key: event for key, event in calendar["events"].items()
           if key not in notified and parse_time(event["start"]) - timedelta(minutes=15) <= now <= watch_until(event)}
    if not dry_run and not calendar_only:
        save_state(state_path, state)
    if calendar_only:
        for event in calendar["events"].values():
            LOG.info("%s | %s | %s", event["chamber"].title(), event["start"], event["title"])
    elif due:
        if not api_key:
            raise NotifierError("Set YOUTUBE_API_KEY for chamber live-status verification.")
        if not dry_run:
            validate_webhook(webhook)
        try:
            labels = fetch_labels()
        except NotifierError as error:
            LOG.error("%s", error)
            labels = {}
            errors += 1
        for key, event in due.items():
            chamber = event["chamber"]
            label = labels.get("2" if chamber == "house" else "1", "")
            if not label.lower().startswith("live:") or not matches_chamber(label, chamber):
                continue
            try:
                video_id = fetch_player(chamber)
                item = fetch_videos([video_id], api_key).get(video_id)
                if item is None or not confirmed_live(event, label, item):
                    continue
                if dry_run:
                    LOG.info("Would notify: %s | %s", key, video_id)
                    continue
                content = (f"**Connecticut {chamber.title()} session coverage is live on CT-N!**\n"
                           f"{escape_markdown(label[5:].strip()[:300])}\n{PLAYERS[chamber]}")
                message_id = post_discord(webhook, content)
                notified[key] = {"message_id": message_id, "video_id": video_id,
                                 "notified_at": now.isoformat(), "event_ids": event["event_ids"]}
                save_state(state_path, state)
                sent += 1
                LOG.info("Notified: %s | %s", key, video_id)
            except NotifierError as error:
                LOG.error("%s (session %s)", error, key)
                errors += 1
    if not dry_run and not calendar_only:
        save_state(state_path, state)
    summary = (f"Calendar sessions: {len(calendar['events'])}; sessions due: {len(due)}; "
               f"notifications sent: {sent}; errors: {errors}.")
    LOG.info("%s%s", "DRY RUN — " if dry_run or calendar_only else "", summary)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as output:
            output.write(f"House/Senate check: {summary}\n")
    return 1 if errors else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=ROOT / "data" / "chambers.json")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--calendar", action="store_true", help="Read the calendar without credentials, posting or saving.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        return run_once(load_state(args.state), args.state,
                        os.environ.get("YOUTUBE_API_KEY", "").strip(),
                        os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
                        dry_run=args.dry_run, calendar_only=args.calendar)
    except (NotifierError, OSError) as error:
        LOG.error("%s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
