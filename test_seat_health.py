import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import seat_health


class SeatHealthTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "seat-watches.json"
        self.config.write_text(json.dumps({"watches": {"one": {
            "enabled": True, "showtimes": {"one": {"enabled": True}}
        }}}))
        self.state = self.root / "state.json"
        self.state.write_text('{"movies":{"untouched":{}}}')
        self.log = self.root / "seat-watch.log"
        self.now = datetime.fromisoformat("2026-12-12T07:00:00+00:00").timestamp()
        self.send = Mock()

    def scan(self, clock, failures=0, prefix=""):
        with self.log.open("a") as log:
            log.write(prefix + f"[26-12-12 {clock}] [info] seat watcher scan completed "
                      f"watches=1 showtimes=13 failures={failures} new_seats=0\n")

    def check(self):
        seat_health.check(self.root, self.state, self.now, "test", "owner", self.send)

    def test_outage_and_recovery(self):
        self.scan("01:00:00")
        self.check()
        self.check()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args[1], "owner")
        self.assertIn("60 minutes", self.send.call_args.args[2])
        self.scan("01:47:00")
        self.check()
        self.assertEqual(self.send.call_count, 1)
        self.scan("01:52:00")
        self.scan("01:57:00")
        self.check()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("resumed", self.send.call_args.args[2])
        self.assertEqual(json.loads(self.state.read_text()), {"movies": {"untouched": {}}})

    def test_partial_and_delivery_failure(self):
        self.scan("01:57:00", failures=2, prefix="[26-12-12 01:56:59] [error] watch=X telegram delivery failed: ValueError\n")
        self.check()
        self.assertIn("2 failed showtime checks and 1 Telegram errors", self.send.call_args.args[2])

    def test_retry_telegram_failure(self):
        self.send.side_effect = ValueError
        with self.assertRaises(ValueError):
            self.check()
        self.assertNotIn(seat_health.HEALTH_KEY, json.loads(self.state.read_text()))
        self.send.side_effect = None
        self.check()
        self.assertEqual(self.send.call_count, 2)

    def test_github_alerts_distinguish_old_queued_and_recent_failures(self):
        def run(identifier, status, conclusion=None, created="2026-12-10T00:00:00+00:00"):
            return {"id": identifier, "run_number": identifier, "status": status, "conclusion": conclusion,
                    "created_at": created, "updated_at": "2026-12-12T06:55:00+00:00"}

        runs = [run(123, "queued"), run(234, "completed", "startup_failure"),
                run(345, "queued", created="2026-12-12T06:55:00+00:00"),
                run(456, "completed", "success"), run(567, "completed", "cancelled")]
        check = lambda: seat_health.check_github_runs(
            self.state, self.now, "test", "owner", lambda: runs, self.send
        )
        self.send.side_effect = ValueError
        with self.assertRaises(ValueError):
            check()
        self.assertNotIn(seat_health.SEEN_RUN_ALERTS, json.loads(self.state.read_text()))
        self.send.side_effect = None
        check()
        text = self.send.call_args.args[2]
        self.assertIn("Run #123: stuck in the queue", text)
        self.assertIn("Run #234: failed (startup failure)", text)
        self.assertIn("/actions/runs/234", text)
        self.assertNotIn("Run #345", text)
        self.assertNotIn("Run #456", text)
        self.assertNotIn("Run #567", text)
        check()
        self.assertEqual(self.send.call_count, 2)

    def test_idle_is_silent(self):
        self.config.write_text('{"watches":{}}')
        self.check()
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
