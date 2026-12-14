from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

import app

CHANNEL = "UC" + "a" * 22
OTHER_CHANNEL = "UC" + "b" * 22
VIDEO = "a" * 11
OTHER_VIDEO = "b" * 11
COMMITTEE = {"name": "Aging", "channel_id": CHANNEL,
             "rss": f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL}"}
WEBHOOK = "https://discord.com/api/webhooks/123/fake-token"


def video(status="live", video_id=VIDEO, **details):
    return {"id": video_id, "snippet": {"channelId": CHANNEL,
            "liveBroadcastContent": status, "title": "Public hearing"},
            "liveStreamingDetails": details}


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        self.state = app.empty_state()
        self.feed = patch("app.fetch_feed", return_value=[VIDEO]).start()
        self.videos = patch("app.fetch_videos", return_value={VIDEO: video()}).start()
        self.discord = patch("app.post_discord", return_value="message-123").start()
        self.addCleanup(patch.stopall)
        patch("app.os.getenv", return_value=None).start()

    def run_check(self, dry_run=False, committees=None):
        return app.run_once(committees or [COMMITTEE], self.state, self.path,
                            "fake-key", WEBHOOK, dry_run)

    def test_live_posts_once_across_process_state_reload(self):
        self.assertEqual(self.run_check(), 0)
        self.assertEqual(self.state["notified"][VIDEO]["message_id"], "message-123")
        self.state = app.load_state(self.path)
        self.assertEqual(self.run_check(), 0)
        self.discord.assert_called_once()
        self.assertIn("https://www.youtube.com/watch?v=" + VIDEO, self.discord.call_args.args[1])

    def test_upcoming_is_retained_until_live_even_after_leaving_feed(self):
        self.videos.return_value = {VIDEO: video("upcoming")}
        self.assertEqual(self.run_check(), 0)
        self.discord.assert_not_called()
        self.assertIn(VIDEO, self.state["pending"])
        self.feed.return_value = []
        self.videos.return_value = {VIDEO: video()}
        self.state = app.load_state(self.path)
        self.assertEqual(self.run_check(), 0)
        self.discord.assert_called_once()

    def test_recordings_upcoming_and_finished_never_post(self):
        for item in (video("none"), video("upcoming"), video(actualEndTime="2026-01-01T00:00:00Z")):
            with self.subTest(item=item):
                self.state = app.empty_state()
                self.videos.return_value = {VIDEO: item}
                self.assertEqual(self.run_check(), 0)
        self.discord.assert_not_called()

    def test_failed_discord_delivery_is_retained_and_retried(self):
        self.discord.side_effect = app.NotifierError("Discord unavailable")
        self.assertEqual(self.run_check(), 1)
        self.assertNotIn(VIDEO, self.state["notified"])
        self.assertIn(VIDEO, app.load_state(self.path)["pending"])
        self.feed.return_value = []
        self.discord.side_effect = None
        self.assertEqual(self.run_check(), 0)
        self.assertIn(VIDEO, self.state["notified"])

    def test_partial_delivery_success_is_saved_when_later_delivery_fails(self):
        self.feed.return_value = [VIDEO, OTHER_VIDEO]
        self.videos.return_value = {VIDEO: video(), OTHER_VIDEO: video(video_id=OTHER_VIDEO)}
        self.discord.side_effect = ["first-message", app.NotifierError("Discord unavailable")]
        self.assertEqual(self.run_check(), 1)
        persisted = app.load_state(self.path)
        self.assertIn(VIDEO, persisted["notified"])
        self.assertIn(OTHER_VIDEO, persisted["pending"])

    def test_feed_failure_does_not_prevent_other_committee_notifications(self):
        other = dict(COMMITTEE, name="Other", channel_id=OTHER_CHANNEL)
        self.feed.side_effect = lambda c: [VIDEO] if c["channel_id"] == CHANNEL else (_ for _ in ()).throw(app.NotifierError("Feed failed"))
        self.assertEqual(self.run_check(committees=[COMMITTEE, other]), 1)
        self.discord.assert_called_once()

    def test_api_failure_preserves_candidates_for_next_run(self):
        self.videos.side_effect = app.NotifierError("Quota exceeded")
        self.assertEqual(self.run_check(), 1)
        self.assertIn(VIDEO, app.load_state(self.path)["pending"])
        self.discord.assert_not_called()

    def test_dry_run_never_posts_or_changes_state_file(self):
        app.save_state(self.path, self.state)
        before = self.path.read_bytes()
        self.assertEqual(self.run_check(dry_run=True), 0)
        self.assertEqual(self.path.read_bytes(), before)
        self.discord.assert_not_called()

    def test_mismatched_channel_never_posts(self):
        self.videos.return_value[VIDEO]["snippet"]["channelId"] = OTHER_CHANNEL
        self.assertEqual(self.run_check(), 1)
        self.discord.assert_not_called()

    def test_missing_video_is_removed_from_pending(self):
        self.videos.return_value = {}
        self.assertEqual(self.run_check(), 0)
        self.assertEqual(self.state["pending"], {})

    def test_api_requests_are_batched_at_fifty_ids(self):
        ids = [f"{i:011d}" for i in range(101)]
        self.feed.return_value = ids
        self.videos.return_value = {}
        self.assertEqual(self.run_check(), 0)
        self.assertEqual([len(call.args[0]) for call in self.videos.call_args_list], [50, 50, 1])


class IOTests(unittest.TestCase):
    def test_all_configured_channels_are_unique_and_well_formed(self):
        self.assertEqual(len(app.load_config(app.ROOT / "config.yml")), 23)

    def test_corrupt_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            for text in ("not json", "[]", '{"version":2}', '{"version":1,"pending":{},"notified":[]}'):
                path.write_text(text, encoding="utf-8")
                with self.subTest(text=text), self.assertRaises(app.NotifierError):
                    app.load_state(path)

    def test_atom_feed_reads_all_fifteen_entries(self):
        entries = "".join(f"<entry><yt:videoId>{i:011d}</yt:videoId></entry>" for i in range(15))
        xml = (f'<feed xmlns="{app.ATOM[1:-1]}" xmlns:yt="{app.YT[1:-1]}">'
               f'<yt:channelId>{CHANNEL[2:]}</yt:channelId>{entries}</feed>')
        with patch("app.request", return_value=Mock(content=xml.encode())):
            self.assertEqual(len(app.fetch_feed(COMMITTEE)), 15)

    def test_html_error_page_cannot_be_mistaken_for_empty_feed(self):
        with patch("app.request", return_value=Mock(content=b"<html>Blocked</html>")):
            with self.assertRaises(app.NotifierError):
                app.fetch_feed(COMMITTEE)

    def test_bad_webhook_fails_before_network_call(self):
        for value in ("", "http://discord.com/api/webhooks/123/token",
                      "https://example.com/api/webhooks/123/token"):
            with self.subTest(value=value), self.assertRaises(app.NotifierError):
                app.validate_webhook(value)
        app.validate_webhook(WEBHOOK)

    def test_discord_waits_for_confirmation_and_blocks_mentions(self):
        with patch("app.request", return_value=Mock(json=lambda: {"id": "123"})) as request:
            self.assertEqual(app.post_discord(WEBHOOK, "@everyone live!"), "123")
            self.assertEqual(request.call_args.kwargs["params"], {"wait": "true"})
            self.assertEqual(request.call_args.kwargs["json"]["allowed_mentions"], {"parse": []})

    def test_unconfirmed_discord_response_is_not_success(self):
        with patch("app.request", return_value=Mock(json=lambda: {})):
            with self.assertRaises(app.NotifierError):
                app.post_discord(WEBHOOK, "live")

    def test_rate_limit_retries_after_discord_delay(self):
        limited = Mock(status_code=429, headers={}, json=lambda: {"retry_after": 0.25})
        success = Mock(status_code=200)
        with patch("app.requests.request", side_effect=[limited, success]) as request, patch("app.time.sleep") as sleep:
            self.assertIs(app.request("POST", WEBHOOK, label="Discord"), success)
            sleep.assert_called_once_with(0.25)
            self.assertEqual(request.call_count, 2)

    def test_network_errors_do_not_expose_secrets_or_retry_ambiguous_posts(self):
        with patch("app.requests.request", side_effect=requests.Timeout(WEBHOOK)) as request:
            with self.assertRaises(app.NotifierError) as error:
                app.request("POST", WEBHOOK, label="Discord")
            self.assertNotIn("fake-token", str(error.exception))
            request.assert_called_once()

    def test_get_retries_transient_http_failures(self):
        with patch("app.requests.request", side_effect=[Mock(status_code=503, headers={}), Mock(status_code=200)]) as request, patch("app.time.sleep"):
            app.request("GET", "https://example.com", label="YouTube")
            self.assertEqual(request.call_count, 2)


if __name__ == "__main__":
    unittest.main()
