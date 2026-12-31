"""Tests for the overdue-job warning.

Run with: python3 -m unittest discover -s tests
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import congress_monitor  # noqa: E402
import job_health  # noqa: E402


class JobHealthTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.sent = []
        for target, name, value in (
                (job_health, "HEALTH_DIR", self.dir),
                (job_health, "send_discord_message", lambda url, text: self.sent.append(text))):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def stamp(self, job, hours):
        last = datetime.now(timezone.utc) - timedelta(hours=hours)
        (self.dir / f"{job}.json").write_text(
            json.dumps({"last_success": last.isoformat(), "reported": False}))

    def test_overdue_jobs_share_one_message_sent_once_per_outage(self):
        self.stamp("congress_monitor", 75)
        self.stamp("daily_summary", 31)
        self.stamp("build_leaderboard", 25)  # daily job, not late yet
        job_health.report_stale_jobs("hook")
        job_health.report_stale_jobs("hook")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("`congress_monitor` last succeeded 75h ago", self.sent[0])
        self.assertIn("daily_summary", self.sent[0])
        self.assertNotIn("build_leaderboard", self.sent[0])

        job_health.record_success("congress_monitor")
        self.stamp("congress_monitor", 7)  # a second outage after recovering
        job_health.report_stale_jobs("hook")
        self.assertEqual(len(self.sent), 2)

    def test_never_run_or_unreadable_stamps_do_not_warn_or_raise(self):
        (self.dir / "congress_monitor.json").write_text("{")
        (self.dir / "daily_summary.json").write_text("[]")
        job_health.report_stale_jobs("hook")
        self.assertEqual(self.sent, [])

    def test_a_warning_that_fails_to_send_is_retried(self):
        self.stamp("watchlist_monitor", 10)
        with mock.patch.object(job_health, "send_discord_message",
                               side_effect=requests.ConnectionError("down")):
            job_health.report_stale_jobs("hook")
        job_health.report_stale_jobs("hook")
        self.assertEqual(len(self.sent), 1)

    def run_monitor(self, *argv, run=lambda args: None):
        with mock.patch.multiple(congress_monitor, run=run, run_lock=mock.MagicMock(),
                                 load_webhook_url=lambda: "hook"), \
                mock.patch.object(sys, "argv", ["congress_monitor.py", *argv]):
            congress_monitor.main()

    def test_a_monitor_that_always_crashes_reports_itself(self):
        self.stamp("congress_monitor", 10)
        with self.assertRaises(RuntimeError):
            self.run_monitor(run=mock.Mock(side_effect=RuntimeError("boom")))
        self.assertEqual(len(self.sent), 1)
        self.run_monitor()  # recovers, which clears the outage
        self.assertEqual(job_health.stale_jobs(datetime.now(timezone.utc)), {})

    def test_dry_run_neither_warns_nor_records(self):
        self.stamp("congress_monitor", 10)
        before = (self.dir / "congress_monitor.json").read_text()
        self.run_monitor("--dry-run")
        self.assertEqual(self.sent, [])
        self.assertEqual((self.dir / "congress_monitor.json").read_text(), before)


if __name__ == "__main__":
    unittest.main()
