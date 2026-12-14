from datetime import datetime
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import Mock, patch

import app
import chambers

VIDEO = "a" * 11


def at(value):
    return chambers.parse_time(value)


def raw_event(chamber="house", day="2026-05-02", start="17:30", end="21:00", event_id=123):
    return {"id": event_id, "title": f"{chamber.upper()} SESSION ({chamber.upper()}C)",
            "start": f"{day}T{start}:00Z", "end": f"{day}T{end}:00Z"}


def session(chamber="house", day="2026-05-02", start="17:30", end="21:00"):
    return {"chamber": chamber, "title": f"{chamber.upper()} SESSION",
            "start": at(f"{day}T{start}:00").isoformat(),
            "end": at(f"{day}T{end}:00").isoformat(), "event_ids": ["123"]}


def video(status="live", start="2026-05-02T21:30:00Z", title="CT-N Live Stream 2"):
    return {"id": VIDEO, "snippet": {"title": title, "liveBroadcastContent": status},
            "liveStreamingDetails": {"actualStartTime": start}}


class CalendarTests(unittest.TestCase):
    def test_calendar_tls_context_requires_hostname_and_complete_trusted_chain(self):
        context = chambers.calendar_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertFalse(context.verify_flags & getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0))

    def test_cga_fake_utc_dates_are_eastern_in_winter_and_summer(self):
        for day, offset in (("2026-01-05", -5), ("2026-05-02", -4)):
            now = at(day + "T08:00:00")
            events = chambers.normalize_calendar([raw_event(day=day, start="10:00", end="17:00")], [], now)
            start = at(events[f"house:{day}"]["start"])
            self.assertEqual(start.hour, 10)
            self.assertEqual(start.utcoffset().total_seconds(), offset * 3600)

    def test_overrides_use_real_utc_and_replace_base_event(self):
        overrides = [{"id": 123, "start": "2026-05-02T23:00:00Z", "end": "2026-05-03T02:00:00Z"}]
        events = chambers.normalize_calendar([raw_event()], overrides, at("2026-05-02T08:00:00"))
        self.assertEqual(at(events["house:2026-05-02"]["start"]).hour, 19)
        self.assertEqual(at(events["house:2026-05-02"]["end"]).hour, 22)

    def test_duplicate_calendar_rows_and_time_changes_are_one_chamber_day(self):
        rows = [raw_event(), raw_event(start="18:00", end="22:00", event_id=124)]
        events = chambers.normalize_calendar(rows, [], at("2026-05-02T08:00:00"))
        self.assertEqual(len(events), 1)
        event = events["house:2026-05-02"]
        self.assertEqual(event["event_ids"], ["123", "124"])
        self.assertEqual(at(event["start"]).hour, 17)
        self.assertEqual(at(event["end"]).hour, 22)

    def test_cancellations_and_non_chamber_events_are_excluded(self):
        canceled = dict(raw_event(), title="HOUSE SESSION CANCELLED")
        committee = dict(raw_event(event_id=125), title="Appropriations Committee Meeting")
        events = chambers.normalize_calendar([canceled, committee], [], at("2026-05-02T08:00:00"))
        self.assertEqual(events, {})

    def test_override_can_cancel_or_add_a_session(self):
        overrides = [{"id": 123, "cancelled": True}, raw_event("senate", event_id=124)]
        events = chambers.normalize_calendar([raw_event()], overrides, at("2026-05-02T08:00:00"))
        self.assertEqual(list(events), ["senate:2026-05-02"])

    def test_special_and_veto_session_titles_are_supported(self):
        for title in ("SPECIAL HOUSE SESSION", "HOUSE SPECIAL SESSION", "SENATE VETO SESSION"):
            with self.subTest(title=title):
                events = chambers.normalize_calendar([dict(raw_event(), title=title)], [], at("2026-05-02T08:00:00"))
                self.assertEqual(len(events), 1)

    def test_feed_returning_all_dates_is_filtered_locally(self):
        rows = [raw_event(day="2026-01-01"), raw_event(), raw_event(day="2026-12-01", event_id=125)]
        events = chambers.normalize_calendar(rows, [], at("2026-05-02T08:00:00"))
        self.assertEqual(list(events), ["house:2026-05-02"])

    def test_malformed_chamber_dates_fail_instead_of_clearing_saved_plan(self):
        with self.assertRaises(app.NotifierError):
            chambers.normalize_calendar([dict(raw_event(), start="bad")], [], at("2026-05-02T08:00:00"))


class BroadcastTests(unittest.TestCase):
    def test_stream_status_parser_ignores_rebroadcast_and_room_streams(self):
        parser = chambers.StreamLabels()
        parser.feed('''<div class="grayBar" onclick="launchStream(0)">CT-N Broadcast: House Session</div>
          <div class="grayBar" onclick="launchStream(1)">Currently Not Live</div>
          <div class="grayBar" onclick="launchStream(2)">Live: <b>House Session</b> May 2, 2026</div>
          <div class="grayBar" onclick="launchStream(3)">Live: Other event</div>''')
        self.assertEqual(parser.labels, {"1": "Currently Not Live", "2": "Live: House Session May 2, 2026"})

    def test_current_embedded_video_is_discovered_instead_of_hardcoded(self):
        html = f'<iframe src="https://www.youtube.com/embed/{VIDEO}?autoplay=1"></iframe>'
        with patch("chambers.request", return_value=Mock(text=html)):
            self.assertEqual(chambers.fetch_player("house"), VIDEO)

    def test_changed_player_or_status_markup_fails_visibly(self):
        with patch("chambers.request", return_value=Mock(text="<html>Unavailable</html>")):
            for function in (chambers.fetch_labels, lambda: chambers.fetch_player("house")):
                with self.assertRaises(app.NotifierError):
                    function()

    def test_generic_active_ctn_stream_and_other_programs_are_not_sessions(self):
        for label in ("Live: CT-N Live Stream 2", "Live: Veterinary Telemedicine Working Group",
                      "Live: House Committee Hearing May 2, 2026", "Live: Senate Caucus Press Conference"):
            with self.subTest(label=label):
                self.assertFalse(chambers.confirmed_live(session(), label, video()))

    def test_schedule_alone_upcoming_finished_and_offline_never_notify(self):
        for item, label in ((video("upcoming"), "Live: House Session May 2, 2026"),
                            (video("none"), "Live: House Session May 2, 2026"),
                            (video(), "Currently Not Live")):
            with self.subTest(item=item, label=label):
                self.assertFalse(chambers.confirmed_live(session(), label, item))
        ended = video()
        ended["liveStreamingDetails"]["actualEndTime"] = "2026-05-02T22:00:00Z"
        self.assertFalse(chambers.confirmed_live(session(), "Live: House Session May 2, 2026", ended))

    def test_reused_player_with_dated_current_program_is_accepted(self):
        self.assertTrue(chambers.confirmed_live(session(), "Live: House Session May 2nd, 2026",
                                               video(start="2026-01-01T00:00:00Z")))

    def test_stale_program_date_is_rejected_even_if_youtube_is_live(self):
        self.assertFalse(chambers.confirmed_live(session(), "Live: House Session May 1, 2026", video()))

    def test_undated_program_requires_current_video_start_date(self):
        self.assertTrue(chambers.confirmed_live(session(), "Live: House Session", video()))
        self.assertFalse(chambers.confirmed_live(session(), "Live: House Session",
                                                video(start="2026-01-01T00:00:00Z")))

    def test_house_and_senate_titles_cannot_be_confused(self):
        self.assertFalse(chambers.confirmed_live(session("senate"), "Live: House Session May 2, 2026", video()))
        self.assertTrue(chambers.confirmed_live(session("senate"), "Live: Connecticut State Senate May 2, 2026", video()))


class ChamberRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        self.now = at("2026-05-02T20:00:00")  # Saturday, after the committee cutoff.
        self.state = app.empty_state()
        self.state["calendar"] = {"checked_at": self.now.timestamp(), "events": {"house:2026-05-02": session()}}
        self.calendar = patch("chambers.fetch_calendar", return_value={"house:2026-05-02": session()}).start()
        self.labels = patch("chambers.fetch_labels", return_value={"1": "Currently Not Live", "2": "Live: House Session May 2, 2026"}).start()
        self.player = patch("chambers.fetch_player", return_value=VIDEO).start()
        self.videos = patch("chambers.fetch_videos", return_value={VIDEO: video()}).start()
        self.discord = patch("chambers.post_discord", return_value="123").start()
        patch("chambers.os.getenv", return_value=None).start()
        self.addCleanup(patch.stopall)

    def run_check(self, **kwargs):
        return chambers.run_once(self.state, self.path, "fake-key", "https://discord.com/api/webhooks/123/token",
                                 now=kwargs.pop("now", self.now), **kwargs)

    def test_saturday_evening_session_is_notified_and_survives_a_fresh_runner(self):
        self.assertEqual(self.run_check(), 0)
        self.state = app.load_state(self.path)
        self.assertEqual(self.run_check(), 0)
        self.discord.assert_called_once()
        self.assertIn(chambers.PLAYERS["house"], self.discord.call_args.args[1])
        self.assertIn("house:2026-05-02", self.state["sessions_notified"])

    def test_prestart_window_begins_fifteen_minutes_before_session(self):
        self.run_check(now=at("2026-05-02T17:14:59"))
        self.labels.assert_not_called()
        self.run_check(now=at("2026-05-02T17:15:00"))
        self.labels.assert_called_once()

    def test_delayed_start_remains_eligible_after_calendar_end_and_midnight(self):
        self.assertEqual(self.run_check(now=at("2026-05-03T02:00:00")), 0)
        self.discord.assert_called_once()

    def test_expired_or_absent_sessions_do_not_query_ctn_or_youtube(self):
        self.run_check(now=at("2026-05-04T12:00:00"))
        self.labels.assert_not_called()
        self.videos.assert_not_called()

    def test_calendar_refresh_is_hourly_and_valid_empty_feed_removes_cancelled_plan(self):
        self.run_check(dry_run=True)
        self.calendar.assert_not_called()
        self.calendar.return_value = {}
        self.run_check(now=self.now.replace(hour=21), dry_run=True)
        self.calendar.assert_called_once()
        self.assertEqual(self.state["calendar"]["events"], {})

    def test_calendar_outage_retains_plan_and_can_notify_with_failure_visible(self):
        self.state["calendar"]["checked_at"] = 0
        self.calendar.side_effect = app.NotifierError("CGA unavailable")
        self.assertEqual(self.run_check(), 1)
        self.discord.assert_called_once()
        self.assertIn("house:2026-05-02", self.state["calendar"]["events"])

    def test_failed_delivery_is_retried_on_next_run(self):
        self.discord.side_effect = app.NotifierError("Discord unavailable")
        self.assertEqual(self.run_check(), 1)
        self.assertEqual(self.state["sessions_notified"], {})
        self.discord.side_effect = None
        self.assertEqual(self.run_check(), 0)
        self.assertIn("house:2026-05-02", self.state["sessions_notified"])

    def test_no_repeat_after_recess_restart_or_new_video_for_same_session_day(self):
        self.run_check()
        self.player.return_value = "b" * 11
        self.run_check(now=self.now.replace(hour=21))
        self.discord.assert_called_once()

    def test_reusable_ctn_video_can_notify_a_different_session_day(self):
        self.run_check()
        tomorrow = at("2026-05-03T20:00:00")
        self.state["calendar"] = {"checked_at": tomorrow.timestamp(),
                                  "events": {"house:2026-05-03": session(day="2026-05-03")}}
        self.labels.return_value["2"] = "Live: House Session May 3, 2026"
        self.run_check(now=tomorrow)
        self.assertEqual(self.discord.call_count, 2)

    def test_partial_delivery_success_is_saved_when_other_chamber_fails(self):
        self.state["calendar"]["events"]["senate:2026-05-02"] = session("senate")
        self.labels.return_value["1"] = "Live: Senate Session May 2, 2026"
        self.discord.side_effect = ["123", app.NotifierError("Discord unavailable")]
        self.assertEqual(self.run_check(), 1)
        persisted = app.load_state(self.path)["sessions_notified"]
        self.assertIn("house:2026-05-02", persisted)
        self.assertNotIn("senate:2026-05-02", persisted)

    def test_dry_run_and_calendar_only_never_post_or_write_history(self):
        app.save_state(self.path, self.state)
        before = self.path.read_bytes()
        self.run_check(dry_run=True)
        self.run_check(calendar_only=True)
        self.assertEqual(before, self.path.read_bytes())
        self.discord.assert_not_called()

    def test_unrelated_active_program_does_not_even_query_video_api(self):
        self.labels.return_value["2"] = "Live: Veterinary Telemedicine Working Group"
        self.run_check()
        self.player.assert_not_called()
        self.videos.assert_not_called()
        self.discord.assert_not_called()

    def test_invalid_chamber_history_fails_closed(self):
        self.state["sessions_notified"] = {"house:2026-05-02": {"message_id": "123"}}
        with self.assertRaises(app.NotifierError):
            self.run_check()
        self.labels.assert_not_called()


if __name__ == "__main__":
    unittest.main()
