"""Exercise real Git persistence against a temporary local bare remote."""

from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

import app

SCRIPT = app.ROOT / "scripts" / "state_store.py"


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "remote.git"
        self.command(self.root, "git", "init", "--bare", str(self.remote))
        self.first = self.checkout("first")
        self.second = self.checkout("second")

    def command(self, cwd, *args, check=True, env=None):
        result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", env=env)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def checkout(self, name):
        path = self.root / name
        path.mkdir()
        self.command(path, "git", "init")
        self.command(path, "git", "remote", "add", "origin", str(self.remote))
        return path

    def state_command(self, cwd, action, check=True):
        return self.command(cwd, sys.executable, str(SCRIPT), action, check=check)

    def record(self, cwd, video_id="a" * 11):
        path = cwd / "data" / "state.json"
        state = app.load_state(path)
        state["notified"][video_id] = {"channel_id": "UC" + "a" * 22, "message_id": "123"}
        app.save_state(path, state)

    def test_history_survives_a_fresh_runner_and_unchanged_run_does_not_commit(self):
        self.state_command(self.first, "restore")
        self.record(self.first)
        self.state_command(self.first, "save")
        before = self.command(self.remote, "git", "rev-parse", "notifier-state").stdout
        self.state_command(self.second, "restore")
        self.assertIn("a" * 11, app.load_state(self.second / "data/state.json")["notified"])
        self.state_command(self.second, "save")
        self.assertEqual(before, self.command(self.remote, "git", "rev-parse", "notifier-state").stdout)
        self.record(self.second, "c" * 11)
        self.state_command(self.second, "save")
        self.state_command(self.first, "restore")
        self.assertIn("c" * 11, app.load_state(self.first / "data/state.json")["notified"])

    def test_concurrent_writer_is_rejected_without_losing_history(self):
        self.state_command(self.first, "restore")
        self.state_command(self.first, "save")
        self.state_command(self.first, "restore")
        self.state_command(self.second, "restore")
        self.record(self.first)
        self.state_command(self.first, "save")
        self.record(self.second, "b" * 11)
        self.assertNotEqual(self.state_command(self.second, "save", check=False).returncode, 0)
        self.state_command(self.second, "restore")
        self.assertIn("a" * 11, app.load_state(self.second / "data/state.json")["notified"])

    def test_remote_failure_does_not_bootstrap_empty_state(self):
        self.command(self.first, "git", "remote", "set-url", "origin", str(self.root / "missing.git"))
        self.assertNotEqual(self.state_command(self.first, "restore", check=False).returncode, 0)
        self.assertFalse((self.first / "data/state-head").exists())

    def test_idle_repository_gets_monthly_activity_without_changing_history(self):
        self.state_command(self.first, "restore")
        dated_env = dict(os.environ, GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
        self.command(self.first, sys.executable, str(SCRIPT), "save", env=dated_env)
        before = self.command(self.remote, "git", "rev-parse", "notifier-state").stdout
        self.state_command(self.second, "restore")
        history = (self.second / "data/state.json").read_bytes()
        self.state_command(self.second, "save")
        after = self.command(self.remote, "git", "rev-parse", "notifier-state").stdout
        self.assertNotEqual(before, after)
        self.assertEqual(history, (self.second / "data/state.json").read_bytes())
        self.state_command(self.second, "save")
        self.assertEqual(after, self.command(self.remote, "git", "rev-parse", "notifier-state").stdout)

    def test_saving_without_restore_or_with_corrupt_state_is_rejected(self):
        self.assertNotEqual(self.state_command(self.first, "save", check=False).returncode, 0)
        self.state_command(self.first, "restore")
        (self.first / "data/state.json").write_text("broken", encoding="utf-8")
        self.assertNotEqual(self.state_command(self.first, "save", check=False).returncode, 0)

    def test_chamber_and_committee_branches_keep_independent_histories(self):
        self.state_command(self.first, "restore")
        self.record(self.first)
        self.state_command(self.first, "save")
        self.command(self.second, sys.executable, str(SCRIPT), "restore", "--branch", "chamber-state")
        state = app.load_state(self.second / "data/state.json")
        self.assertEqual(state["notified"], {})
        state["sessions_notified"] = {"house:2026-05-02": {"message_id": "456", "video_id": "c" * 11}}
        app.save_state(self.second / "data/state.json", state)
        self.command(self.second, sys.executable, str(SCRIPT), "save", "--branch", "chamber-state")
        self.state_command(self.first, "restore")
        self.assertIn("a" * 11, app.load_state(self.first / "data/state.json")["notified"])
        self.command(self.second, sys.executable, str(SCRIPT), "restore", "--branch", "chamber-state")
        self.assertIn("house:2026-05-02", app.load_state(self.second / "data/state.json")["sessions_notified"])


if __name__ == "__main__":
    unittest.main()
